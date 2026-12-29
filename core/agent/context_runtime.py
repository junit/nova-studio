"""Protocol-level runtime primitives: native history messages, step folding, and sandbox pruning."""

from __future__ import annotations

import inspect
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .llm_types import ChatMessage, MessageRole

from .constants import (
    DEFAULT_SANDBOX_MAX_TOTAL_BYTES,
    DEFAULT_SANDBOX_MAX_VAR_BYTES,
    DEFAULT_SANDBOX_MAX_VARS,
    MAX_INTRA_RUN_OBSERVATION_CHARS,
    OLD_OBSERVATION_FOLD_THRESHOLD,
    RECENT_FULL_OBSERVATION_STEPS,
)

_SCRATCH_LOOP_NAMES = frozenset({"i", "j", "k", "v", "x", "y", "z", "idx", "tmp", "temp"})

AUTO_COMPACT_TOKEN_RATIO = 0.70

_CONTEXT_WINDOW_RULES: tuple[tuple[str, int], ...] = (
    ("claude", 200_000),
    ("gemini", 200_000),
    ("gpt-5", 128_000),
    ("gpt-4.1", 128_000),
    ("gpt-4o", 128_000),
    ("o1", 128_000),
    ("o3", 128_000),
    ("o4", 128_000),
    ("deepseek", 128_000),
    ("qwen", 128_000),
    ("kimi", 128_000),
    ("moonshot", 128_000),
    ("glm-5", 128_000),
    ("glm-4", 128_000),
    ("llama", 64_000),
)

_CONTEXT_OVERFLOW_RE = re.compile(
    r"context_length_exceeded|maximum context length|context window|too many tokens"
    r"|prompt is too long|input length.{0,32}exceed|exceeds? the maximum"
    r"|range of input length|token limit|max_tokens.{0,32}exceed|request too large"
    r"|request_too_large|input is too long for requested model"
    r"|exceeds the available context size|greater than the context length"
    r"|context window exceeds limit|model_context_window_exceeded"
    r"|上下文超长|长度超限|超出最大.{0,12}(?:长度|token)",
    re.IGNORECASE,
)

_NON_OVERFLOW_RE = re.compile(
    r"throttling|service unavailable|rate limit|too many requests",
    re.IGNORECASE,
)


def estimate_text_tokens(text: str) -> int:
    """Estimate token count with separate weights for CJK/non-ASCII vs ASCII text."""
    if not text:
        return 0
    cjk_chars = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - cjk_chars
    return max(1, int(cjk_chars / 1.5 + ascii_chars / 4.0))


def estimate_message_tokens(msg: Mapping[str, Any]) -> int:
    """Estimate token cost for a single OpenAI chat message dict."""
    total = 4
    content = msg.get("content")
    if isinstance(content, str):
        total += estimate_text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, Mapping):
                continue
            part_type = str(part.get("type") or "")
            if part_type == "image_url" or "image_url" in part:
                total += 256
            elif isinstance(part.get("text"), str):
                total += estimate_text_tokens(part["text"])
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        total += estimate_text_tokens(reasoning)
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function")
            if isinstance(fn, Mapping):
                total += estimate_text_tokens(str(fn.get("name") or ""))
                total += estimate_text_tokens(str(fn.get("arguments") or ""))
            total += 4
    return total


def estimate_messages_tokens(messages: list[Mapping[str, Any]]) -> int:
    """Estimate total token count across a message list."""
    if not messages:
        return 0
    return sum(estimate_message_tokens(m) for m in messages) + 2


def estimate_tools_tokens(tools: list[Mapping[str, Any]] | None) -> int:
    """Estimate token cost of tool JSON schemas."""
    if not tools:
        return 0
    total = 0
    for tool in tools:
        try:
            serialized = json.dumps(tool, ensure_ascii=False)
        except Exception:
            serialized = str(tool)
        total += estimate_text_tokens(serialized)
    return total


def has_image_parts(messages: list[Mapping[str, Any]]) -> bool:
    """Return True if any message contains image content parts."""
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, Mapping) and (part.get("type") == "image_url" or "image_url" in part):
                return True
    return False


def is_context_overflow_error(exc: BaseException) -> bool:
    """Detect provider context-window overflow errors eligible for compaction retry."""
    status_code = getattr(exc, "status_code", None)
    if status_code in {401, 403, 429}:
        return False
    msg = str(exc or "")
    if _NON_OVERFLOW_RE.search(msg):
        return False
    if status_code == 413:
        return True
    return bool(_CONTEXT_OVERFLOW_RE.search(msg))


def response_hit_context_limit(
    *,
    prompt_tokens: int,
    output_tokens: int,
    finish_reason: str | None,
    context_window: int,
    completion_budget: int = 0,
) -> bool:
    """Detect successful responses silently capped by a full context window (e.g. z.ai/GLM)."""
    from .model_streaming import is_length_finish_reason

    cw = max(0, int(context_window or 0))
    prompt = max(0, int(prompt_tokens or 0))
    output = max(0, int(output_tokens or 0))
    budget = max(0, int(completion_budget or 0))
    length_stop = is_length_finish_reason(finish_reason)

    if cw > 0 and prompt > cw:
        return True
    if cw > 0 and length_stop and output == 0 and prompt >= (cw * 99) // 100:
        return True
    return length_stop and budget > 0 and 0 < output < budget


@dataclass
class TokenCalibrator:
    """Learn provider-to-heuristic token ratio from consecutive prompt_tokens deltas."""

    MIN_PLAUSIBLE_TOKEN_RATIO = 0.3
    MAX_PLAUSIBLE_TOKEN_RATIO = 3.0
    MIN_CALIBRATION_TOKENS = 256

    scale: float = 1.0
    provider_sum: float = 0.0
    estimated_sum: float = 0.0
    prev_prompt: int = 0
    prev_msg_count: int = 0
    prev_tool_tokens: int = 0
    prev_rewrites: int = 0

    def observe(
        self,
        messages: list[Mapping[str, Any]],
        tool_tokens: int,
        prompt_tokens: int,
        rewrites: int,
    ) -> float:
        if prompt_tokens <= 0:
            return self.scale

        comparable = (
            self.prev_prompt > 0
            and prompt_tokens > self.prev_prompt
            and self.prev_rewrites == rewrites
            and self.prev_tool_tokens == tool_tokens
            and 0 < self.prev_msg_count < len(messages)
        )
        if comparable:
            appended = messages[self.prev_msg_count :]
            if not has_image_parts(appended):
                estimated = estimate_messages_tokens(appended)
                counted = prompt_tokens - self.prev_prompt
                if estimated > 0:
                    ratio = counted / estimated
                    if self.MIN_PLAUSIBLE_TOKEN_RATIO <= ratio <= self.MAX_PLAUSIBLE_TOKEN_RATIO:
                        self.provider_sum += float(counted)
                        self.estimated_sum += float(estimated)

        self.prev_prompt = int(prompt_tokens)
        self.prev_msg_count = len(messages)
        self.prev_tool_tokens = int(tool_tokens)
        self.prev_rewrites = int(rewrites)

        if self.estimated_sum >= self.MIN_CALIBRATION_TOKENS:
            self.scale = self.provider_sum / self.estimated_sum
        return self.scale

    def calibrated_tokens(
        self,
        messages: list[Mapping[str, Any]],
        tool_tokens: int = 0,
    ) -> int:
        return int(estimate_messages_tokens(messages) * self.scale) + int(tool_tokens)


def estimate_model_context_window(
    model_name: str | None,
    provider: str | None = None,
    base_url: str | None = None,
) -> int:
    """Return practical auto-compaction context ceiling for a model/provider pair."""
    if (provider or "").strip().lower() == "ollama":
        return 32_000
    try:
        from .model_catalog import resolve_model_capabilities

        caps = resolve_model_capabilities(provider, model_name, base_url=base_url)
        if caps.context_window and caps.context_window > 0:
            return int(caps.context_window)
    except Exception:
        pass
    normalized = (model_name or "").strip().lower()
    for prefix, window in _CONTEXT_WINDOW_RULES:
        if prefix in normalized:
            return window
    return 64_000


def _fold_observation_text(step_number: int, text: str, max_chars: int = OLD_OBSERVATION_FOLD_THRESHOLD) -> str:
    """Compact an older ActionStep observation while preserving head and tail clues."""
    if len(text) <= max_chars:
        return text
    head_len = min(300, max(120, max_chars // 2))
    tail_len = min(200, max(80, max_chars - head_len - 40))
    return (
        f"[已折叠早期第 {step_number} 步输出，原长 {len(text)} 字符]\n"
        f"{text[:head_len]}\n...\n{text[-tail_len:]}"
    )


def _merge_adjacent_same_role_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Coalesce adjacent USER or ASSISTANT text messages so strict chat APIs accept them."""
    merged: list[ChatMessage] = []
    for msg in messages:
        role = msg.role
        if (
            merged
            and role in (MessageRole.USER, MessageRole.ASSISTANT)
            and merged[-1].role == role
            and isinstance(merged[-1].content, list)
            and isinstance(msg.content, list)
        ):
            prev = merged[-1]
            combined_parts = list(prev.content)
            # Separate adjacent text segments with a blank line when both end/start with text.
            if (
                combined_parts
                and combined_parts[-1].get("type") == "text"
                and msg.content
                and msg.content[0].get("type") == "text"
            ):
                combined_parts[-1] = {
                    "type": "text",
                    "text": f"{combined_parts[-1].get('text', '')}\n\n{msg.content[0].get('text', '')}".strip(),
                }
                combined_parts.extend(msg.content[1:])
            else:
                combined_parts.extend(msg.content)
            merged[-1] = ChatMessage(role=role, content=combined_parts)
        else:
            merged.append(msg)
    return merged


@dataclass
class ConversationHistoryStep:
    """Carry topic background summary and recent dialogue as native role turns."""

    background_summary: str = ""
    messages: list[dict[str, str]] = field(default_factory=list)

    def to_messages(self, summary_mode: bool = False) -> list[ChatMessage]:
        raw: list[ChatMessage] = []
        summary = (self.background_summary or "").strip()
        if summary:
            raw.append(
                ChatMessage(
                    role=MessageRole.USER,
                    content=[{"type": "text", "text": summary}],
                )
            )
            raw.append(
                ChatMessage(
                    role=MessageRole.ASSISTANT,
                    content=[{"type": "text", "text": "已掌握上述前序上下文背景，请提供当前任务。"}],
                )
            )
        for item in self.messages:
            if not isinstance(item, Mapping):
                continue
            role_raw = str(item.get("role") or "").strip().lower()
            content = str(item.get("content") or "").strip()
            if not content or role_raw not in {"user", "assistant"}:
                continue
            role = MessageRole.USER if role_raw == "user" else MessageRole.ASSISTANT
            raw.append(
                ChatMessage(
                    role=role,
                    content=[{"type": "text", "text": content}],
                )
            )
        return _merge_adjacent_same_role_messages(raw)


def _merge_adjacent_plain_dicts(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coalesce consecutive plain user/assistant dicts for strict chat endpoints."""
    merged: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if (
            merged
            and role in {"user", "assistant"}
            and merged[-1].get("role") == role
            and isinstance(content, str)
            and isinstance(merged[-1].get("content"), str)
            and not msg.get("tool_calls")
            and not merged[-1].get("tool_calls")
        ):
            merged[-1] = {
                **merged[-1],
                "content": f"{merged[-1]['content']}\n\n{content}".strip(),
            }
        else:
            merged.append(dict(msg))
    return merged


def build_native_history_messages(
    background_summary: str,
    working_messages: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Convert topic background summary and recent turns into native OpenAI dicts."""
    raw: list[dict[str, Any]] = []
    summary = (background_summary or "").strip()
    if summary:
        raw.append({"role": "user", "content": summary})
        raw.append(
            {
                "role": "assistant",
                "content": "已掌握上述前序上下文背景，请提供当前任务。",
            }
        )
    for item in working_messages:
        if not isinstance(item, Mapping):
            continue
        role_raw = str(item.get("role") or "").strip().lower()
        content = str(item.get("content") or "").strip()
        if not content or role_raw not in {"user", "assistant"}:
            continue
        raw.append({"role": role_raw, "content": content})
    return _merge_adjacent_plain_dicts(raw)


@dataclass(frozen=True)
class FoldToolRoundsResult:
    """Result of cache-preserving wire-level folding for native tool rounds."""

    messages: list[dict[str, Any]]
    watermark: str | None
    watermark_advanced: bool
    folded_round_count: int


def compute_intra_run_fold_char_cap(context_window: int) -> int:
    """Scale intra-run tool-round folding cap with the model context window."""
    cw = int(context_window or 0)
    if cw <= 64_000:
        return MAX_INTRA_RUN_OBSERVATION_CHARS
    scaled = int(MAX_INTRA_RUN_OBSERVATION_CHARS * (cw / 64_000))
    return min(120_000, max(MAX_INTRA_RUN_OBSERVATION_CHARS, scaled))


def _round_watermark_key(rnd: Mapping[str, Any], idx: int) -> str:
    for tmsg in reversed(rnd.get("tool_messages") or []):
        cid = str(tmsg.get("tool_call_id") or "").strip()
        if cid:
            return cid
    return f"__round_step__:{int(rnd.get('step_number', idx + 1) or (idx + 1))}"


def _locate_round_by_watermark(
    rounds: list[Mapping[str, Any]],
    tool_round_indices: list[int],
    watermark: str | None,
) -> int:
    wm = str(watermark or "").strip()
    if not wm:
        return -1
    for idx in tool_round_indices:
        rnd = rounds[idx]
        if _round_watermark_key(rnd, idx) == wm:
            return idx
        for tmsg in rnd.get("tool_messages") or []:
            if str(tmsg.get("tool_call_id") or "").strip() == wm:
                return idx
    return -1


def fold_native_tool_rounds_with_watermark(
    rounds: list[Mapping[str, Any]],
    *,
    aggressive: bool = False,
    max_total_chars: int | None = None,
    existing_watermark: str | None = None,
    min_watermark: str | None = None,
) -> FoldToolRoundsResult:
    """Fold older tool-result observations using a monotonic batch watermark.

    Preserves byte-identical prefixes between sparse watermark advances so
    provider-side KV prompt caches remain valid across multi-step tool loops.
    """
    if not rounds:
        return FoldToolRoundsResult(
            messages=[],
            watermark=existing_watermark,
            watermark_advanced=False,
            folded_round_count=0,
        )
    tool_round_indices = [
        idx for idx, r in enumerate(rounds) if r.get("tool_messages")
    ]
    if aggressive:
        protected_count = 1
        fold_threshold = 320
        protected_budget = 1200
        total_cap = min(max_total_chars or 8000, 8000)
        protected = (
            set(tool_round_indices[-protected_count:])
            if protected_count > 0
            else set()
        )
        folded_tool_msgs: dict[int, list[dict[str, Any]]] = {}
        total_obs_chars = 0
        for idx in tool_round_indices:
            rnd = rounds[idx]
            step_num = int(rnd.get("step_number", idx + 1) or (idx + 1))
            copied_msgs: list[dict[str, Any]] = []
            for tmsg in rnd.get("tool_messages") or []:
                c = tmsg.get("content")
                if isinstance(c, str):
                    row_limit = protected_budget if idx in protected else fold_threshold
                    if "data:image/" not in c and len(c) > row_limit:
                        fc = _fold_observation_text(step_num, c, row_limit)
                        copied_msgs.append({**tmsg, "content": fc})
                        total_obs_chars += len(fc)
                    else:
                        copied_msgs.append(dict(tmsg))
                        total_obs_chars += len(c)
                else:
                    copied_msgs.append(dict(tmsg))
            folded_tool_msgs[idx] = copied_msgs

        if total_obs_chars > total_cap:
            for idx in tool_round_indices:
                if total_obs_chars <= total_cap:
                    break
                rnd = rounds[idx]
                step_num = int(rnd.get("step_number", idx + 1) or (idx + 1))
                target_budget = protected_budget if idx in protected else fold_threshold
                updated_msgs: list[dict[str, Any]] = []
                for tmsg in folded_tool_msgs[idx]:
                    c = tmsg.get("content")
                    if isinstance(c, str) and "data:image/" not in c and len(c) > target_budget:
                        fc = _fold_observation_text(step_num, c, target_budget)
                        total_obs_chars -= len(c) - len(fc)
                        updated_msgs.append({**tmsg, "content": fc})
                    else:
                        updated_msgs.append(tmsg)
                folded_tool_msgs[idx] = updated_msgs

        wire_messages: list[dict[str, Any]] = []
        for idx, rnd in enumerate(rounds):
            assistant_msg = rnd.get("assistant_message")
            if assistant_msg:
                copied_assistant = dict(assistant_msg)
                copied_assistant.pop("reasoning_content", None)
                copied_assistant.pop("_provider_metadata", None)
                wire_messages.append(copied_assistant)
            if idx in folded_tool_msgs:
                wire_messages.extend(folded_tool_msgs[idx])
            user_msg = rnd.get("user_message")
            if user_msg:
                wire_messages.append(dict(user_msg))
        return FoldToolRoundsResult(
            messages=wire_messages,
            watermark=existing_watermark,
            watermark_advanced=False,
            folded_round_count=len(tool_round_indices),
        )

    protected_count = RECENT_FULL_OBSERVATION_STEPS
    fold_threshold = OLD_OBSERVATION_FOLD_THRESHOLD
    protected_budget = 1600
    total_cap = max_total_chars if max_total_chars is not None else MAX_INTRA_RUN_OBSERVATION_CHARS

    max_foldable_idx = (
        tool_round_indices[-protected_count - 1]
        if len(tool_round_indices) > protected_count
        else -1
    )
    existing_wm_idx = _locate_round_by_watermark(rounds, tool_round_indices, existing_watermark)
    min_wm_idx = _locate_round_by_watermark(rounds, tool_round_indices, min_watermark)
    base_wm_idx = (
        min(max(existing_wm_idx, min_wm_idx), max_foldable_idx)
        if max_foldable_idx >= 0
        else -1
    )

    def _render(
        fold_through_idx: int,
    ) -> tuple[list[dict[str, Any]], int, int, dict[int, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
        effective_chars = 0
        folded_count = 0
        folded_tmsgs_by_idx: dict[int, list[dict[str, Any]]] = {}
        assistant_by_idx: dict[int, dict[str, Any]] = {}
        out_messages: list[dict[str, Any]] = []
        for idx, rnd in enumerate(rounds):
            is_folded = fold_through_idx >= 0 and idx <= fold_through_idx
            step_num = int(rnd.get("step_number", idx + 1) or (idx + 1))
            assistant_msg = rnd.get("assistant_message")
            if assistant_msg:
                copied_assistant = dict(assistant_msg)
                if is_folded:
                    copied_assistant.pop("reasoning_content", None)
                    copied_assistant.pop("_provider_metadata", None)
                reasoning = copied_assistant.get("reasoning_content")
                if isinstance(reasoning, str):
                    effective_chars += len(reasoning)
                assistant_by_idx[idx] = copied_assistant
                out_messages.append(copied_assistant)
            raw_tmsgs = rnd.get("tool_messages")
            if raw_tmsgs:
                if is_folded:
                    folded_count += 1
                copied_tmsgs: list[dict[str, Any]] = []
                for tmsg in raw_tmsgs:
                    c = tmsg.get("content")
                    if isinstance(c, str):
                        if is_folded and "data:image/" not in c and len(c) > fold_threshold:
                            fc = _fold_observation_text(step_num, c, fold_threshold)
                            copied_tmsgs.append({**tmsg, "content": fc})
                            effective_chars += len(fc)
                        else:
                            copied_tmsgs.append(dict(tmsg))
                            effective_chars += len(c)
                    else:
                        copied_tmsgs.append(dict(tmsg))
                folded_tmsgs_by_idx[idx] = copied_tmsgs
                out_messages.extend(copied_tmsgs)
            user_msg = rnd.get("user_message")
            if user_msg:
                out_messages.append(dict(user_msg))
        return out_messages, effective_chars, folded_count, folded_tmsgs_by_idx, assistant_by_idx

    wire_messages, effective_chars, folded_count, _tmsgs_by_idx, _asst_by_idx = _render(base_wm_idx)
    if effective_chars <= total_cap:
        advanced = base_wm_idx > existing_wm_idx and base_wm_idx >= 0
        wm_key = (
            _round_watermark_key(rounds[base_wm_idx], base_wm_idx)
            if base_wm_idx >= 0
            else existing_watermark
        )
        return FoldToolRoundsResult(
            messages=wire_messages,
            watermark=wm_key,
            watermark_advanced=advanced,
            folded_round_count=folded_count,
        )

    new_wm_idx = max(base_wm_idx, max_foldable_idx)
    wire_messages, effective_chars, folded_count, tmsgs_by_idx, asst_by_idx = _render(new_wm_idx)
    if effective_chars > total_cap:
        for idx in tool_round_indices:
            if effective_chars <= total_cap:
                break
            rnd = rounds[idx]
            step_num = int(rnd.get("step_number", idx + 1) or (idx + 1))
            target_budget = (
                fold_threshold
                if (new_wm_idx >= 0 and idx <= new_wm_idx)
                else protected_budget
            )
            updated_msgs: list[dict[str, Any]] = []
            for tmsg in tmsgs_by_idx[idx]:
                c = tmsg.get("content")
                if isinstance(c, str) and "data:image/" not in c and len(c) > target_budget:
                    fc = _fold_observation_text(step_num, c, target_budget)
                    effective_chars -= len(c) - len(fc)
                    updated_msgs.append({**tmsg, "content": fc})
                else:
                    updated_msgs.append(tmsg)
            tmsgs_by_idx[idx] = updated_msgs

        wire_messages = []
        for idx, rnd in enumerate(rounds):
            if idx in asst_by_idx:
                wire_messages.append(asst_by_idx[idx])
            if idx in tmsgs_by_idx:
                wire_messages.extend(tmsgs_by_idx[idx])
            user_msg = rnd.get("user_message")
            if user_msg:
                wire_messages.append(dict(user_msg))

    advanced = new_wm_idx > existing_wm_idx and new_wm_idx >= 0
    wm_key = (
        _round_watermark_key(rounds[new_wm_idx], new_wm_idx)
        if new_wm_idx >= 0
        else existing_watermark
    )
    return FoldToolRoundsResult(
        messages=wire_messages,
        watermark=wm_key,
        watermark_advanced=advanced,
        folded_round_count=folded_count,
    )


def fold_native_tool_rounds(
    rounds: list[Mapping[str, Any]],
    *,
    aggressive: bool = False,
    max_total_chars: int | None = None,
) -> list[dict[str, Any]]:
    """Fold older tool-result observations only on wire serialization without mutating stored steps."""
    return fold_native_tool_rounds_with_watermark(
        rounds,
        aggressive=aggressive,
        max_total_chars=max_total_chars,
    ).messages


def _estimate_var_bytes(value: Any, *, depth: int = 0, _seen: set[int] | None = None) -> int:
    """Safely estimate memory footprint of a Python sandbox value with tight recursion bounds."""
    if value is None or isinstance(value, (bool, int, float)):
        return 32
    if isinstance(value, (bytes, bytearray)):
        return len(value) + 32
    if isinstance(value, str):
        return len(value.encode("utf-8", errors="ignore")) + 40
    # DataFrame / Series check without forcing pandas import.
    if hasattr(value, "memory_usage") and callable(value.memory_usage):
        try:
            usage = value.memory_usage(deep=True)
            total = usage.sum() if hasattr(usage, "sum") else usage
            return max(64, int(total))
        except Exception:
            pass
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen or depth >= 3:
        return 64
    _seen.add(obj_id)
    if isinstance(value, dict):
        total = 64
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 200:
                total += max(0, len(value) - idx) * 64
                break
            total += _estimate_var_bytes(k, depth=depth + 1, _seen=_seen)
            total += _estimate_var_bytes(v, depth=depth + 1, _seen=_seen)
        return total
    if isinstance(value, (list, tuple, set, frozenset)):
        total = 64
        for idx, item in enumerate(value):
            if idx >= 200:
                total += max(0, len(value) - idx) * 32
                break
            total += _estimate_var_bytes(item, depth=depth + 1, _seen=_seen)
        return total
    try:
        return sys.getsizeof(value)
    except Exception:
        return 128


def prune_sandbox_state(
    state: Mapping[str, Any],
    *,
    max_vars: int = DEFAULT_SANDBOX_MAX_VARS,
    max_var_bytes: int = DEFAULT_SANDBOX_MAX_VAR_BYTES,
    max_total_bytes: int = DEFAULT_SANDBOX_MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Filter ephemeral scratch vars and bound persisted Layer 4 sandbox variables by LRU."""
    if not state:
        return {}
    kept_rev: list[tuple[str, Any]] = []
    running_bytes = 0
    for name, value in reversed(list(state.items())):
        key = str(name)
        if not key or key.startswith("_") or key in _SCRATCH_LOOP_NAMES:
            continue
        if inspect.ismodule(value) or callable(value):
            continue
        est = _estimate_var_bytes(value)
        if est > max_var_bytes:
            continue
        if len(kept_rev) >= max_vars:
            break
        if running_bytes + est > max_total_bytes and kept_rev:
            continue
        kept_rev.append((key, value))
        running_bytes += est
    kept_rev.reverse()
    return dict(kept_rev)


_SYNTHETIC_TOOL_ERROR_CONTENT = (
    "[系统修复] 该工具调用未产生有效返回结果（可能因中断或恢复丢失），请核查状态后再决定是否重试。"
)


def _extract_assistant_tool_call_ids(msg: Mapping[str, Any]) -> list[str]:
    if str(msg.get("role") or "").strip().lower() != "assistant":
        return []
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list) or not tool_calls:
        return []
    ids: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, Mapping):
            continue
        tc_id = str(tc.get("id") or "").strip()
        if tc_id:
            ids.append(tc_id)
    return ids


def sanitize_dangling_tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Repair unpaired ``assistant.tool_calls`` and drop orphan ``tool`` messages.

    Returns the exact original ``messages`` list unchanged (zero mutation, cache-prefix safe)
    when all tool call/result pairs are already valid.
    """
    if not messages:
        return messages

    needs_repair = False
    pending_ids: set[str] = set()
    for msg in messages:
        role = str(msg.get("role") or "").strip().lower()
        if role == "tool":
            tc_id = str(msg.get("tool_call_id") or "").strip()
            if not tc_id or tc_id not in pending_ids:
                needs_repair = True
                break
            pending_ids.discard(tc_id)
            continue
        if pending_ids:
            needs_repair = True
            break
        tc_ids = _extract_assistant_tool_call_ids(msg)
        if tc_ids:
            pending_ids = set(tc_ids)
    if pending_ids:
        needs_repair = True
    if not needs_repair:
        return messages

    repaired: list[dict[str, Any]] = []
    pending_order: list[str] = []
    pending_set: set[str] = set()

    def _flush_pending() -> None:
        nonlocal pending_order, pending_set
        for cid in pending_order:
            if cid in pending_set:
                repaired.append(
                    {
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": _SYNTHETIC_TOOL_ERROR_CONTENT,
                        "is_error": True,
                    }
                )
        pending_order = []
        pending_set = set()

    for msg in messages:
        role = str(msg.get("role") or "").strip().lower()
        if role == "tool":
            tc_id = str(msg.get("tool_call_id") or "").strip()
            if not tc_id or tc_id not in pending_set:
                continue
            pending_set.discard(tc_id)
            repaired.append(msg)
            continue
        if pending_set:
            _flush_pending()
        else:
            pending_order = []
        repaired.append(msg)
        tc_ids = _extract_assistant_tool_call_ids(msg)
        if tc_ids:
            pending_order = list(tc_ids)
            pending_set = set(tc_ids)

    if pending_set:
        _flush_pending()
    return repaired
