"""Structured semantic compaction for out-of-window conversation history."""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from typing import Any

from .constants import DEFAULT_SUMMARY_MAX_CHARS
from .compaction.gap_check import (
    check_summary_gaps,
    extract_critical_identifiers,
    repair_summary_with_gaps,
)
from .secret_redaction import redact_secrets, redact_structured

logger = logging.getLogger(__name__)

EMPTY_STATE: dict[str, Any] = {
    "goals": [],
    "decisions": [],
    "completed_actions": [],
    "open_items": [],
    "key_entities": {
        "groups": [],
        "apis": [],
        "identifiers": [],
    },
}

_LOW_INFO_FILLERS = frozenset(
    {
        "好",
        "好的",
        "谢谢",
        "感谢",
        "收到",
        "明白",
        "了解",
        "嗯",
        "嗯嗯",
        "ok",
        "okay",
        "thanks",
        "thank you",
        "got it",
        "继续",
        "可以",
        "没问题",
    }
)

_COMPACTION_SYSTEM_PROMPT = (
    "你是一个严谨的对话状态压缩器。你的唯一职责是将已有结构化记忆状态与新增历史对话合并为简洁、高保真的 JSON。\n"
    "严格遵守以下规则：\n"
    "1. 只输出合法 JSON 对象，不要输出任何额外说明或代码块标记；\n"
    "2. 固定结构为：{\"goals\": [...], \"decisions\": [...], \"completed_actions\": [...], \"open_items\": [...], "
    "\"key_entities\": {\"groups\": [...], \"apis\": [...], \"identifiers\": [...]}}；\n"
    "3. 新决定或新参数若与旧状态冲突，必须用新事实覆盖或移除旧条目；\n"
    "4. 已完成的待办必须从 open_items 移除并移入 completed_actions；\n"
    "5. 过滤寒暄、确认语与重复过程废话，每条保持 60 字以内，数组上限："
    "goals<=5, decisions<=8, completed_actions<=8, open_items<=5, groups<=10, apis<=8, identifiers<=16。"
)

MAX_COMPACTED_IDENTIFIERS = 16

_UUID_ANCHOR_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_CLOUD_ERROR_ANCHOR_RE = re.compile(
    r"\b(?:FailedOperation|InvalidParameter|InvalidParameterValue|AuthFailure|ResourceNotFound|LimitExceeded|UnauthorizedOperation|InternalError)\.[A-Za-z0-9_]+\b"
    r"|ErrorCode[\"']?\s*[:=]\s*-?\d+"
    r"|\bHTTP\s+[45]\d{2}\b"
)
_BIZ_IDENT_ANCHOR_RE = re.compile(
    r"\b(?:SdkAppId|AppId|StreamName|DomainName|GroupId|UserId|RequestId|TraceId|RunId|ApprovalId)\s*[:=]\s*[\"']?([A-Za-z0-9_@.#:\-]{3,64})[\"']?",
    re.IGNORECASE,
)
_ARTIFACT_FILE_ANCHOR_RE = re.compile(
    r"\b[A-Za-z0-9_\-]{2,64}\.(?:pdf|xlsx|csv|docx|json|py|md|log)\b"
)
_URL_PATH_ANCHOR_RE = re.compile(r"https?://[^\s?#\"'<>]{6,96}")


def extract_hard_anchors(
    messages: list[dict[str, Any]],
    *,
    limit: int = MAX_COMPACTED_IDENTIFIERS,
) -> list[str]:
    """Deterministically extract exact identifiers/error codes that must survive summarization."""
    if not messages or limit <= 0:
        return []
    anchors: list[str] = []
    seen: set[str] = set()

    def _add(raw_item: str) -> None:
        item = re.sub(r"\s+", " ", str(raw_item or "")).strip()
        if not item:
            return
        item = item[:80]
        key = item.lower()
        if key in seen:
            return
        seen.add(key)
        anchors.append(item)

    def _scan_text(raw_text: str) -> None:
        safe = redact_secrets(raw_text)
        if not safe:
            return
        for match in _CLOUD_ERROR_ANCHOR_RE.findall(safe):
            _add(match)
        for match in _UUID_ANCHOR_RE.findall(safe):
            _add(match)
        for match in _BIZ_IDENT_ANCHOR_RE.finditer(safe):
            _add(match.group(0).replace('"', "").replace("'", ""))
        for match in _ARTIFACT_FILE_ANCHOR_RE.findall(safe):
            _add(match)
        for match in _URL_PATH_ANCHOR_RE.findall(safe):
            _add(match)

    for msg in messages:
        if len(anchors) >= limit * 2:
            break
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            _scan_text(content)
        meta = msg.get("metadata")
        if not isinstance(meta, Mapping):
            continue
        for block in meta.get("code_blocks") or []:
            code_txt = block.get("code", "") if isinstance(block, Mapping) else str(block)
            if code_txt:
                _scan_text(str(code_txt))
        for log in meta.get("execution_logs") or []:
            log_txt = log.get("output", "") if isinstance(log, Mapping) else str(log)
            if log_txt:
                _scan_text(str(log_txt))
        for tc in meta.get("tool_calls") or []:
            if isinstance(tc, Mapping):
                args_txt = str(tc.get("args") or tc.get("arguments") or "")
                if args_txt:
                    _scan_text(args_txt)

    return anchors[:limit]


def empty_compaction_state() -> dict[str, Any]:
    return copy.deepcopy(EMPTY_STATE)


def _normalize_str_list(values: Any, *, limit: int, item_max_len: int = 120) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        text = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not text:
            continue
        text = text[:item_max_len]
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    if len(out) > limit:
        out = out[-limit:]
    return out


def normalize_compaction_state(raw: Any) -> dict[str, Any]:
    state = empty_compaction_state()
    if not isinstance(raw, Mapping):
        return state
    state["goals"] = _normalize_str_list(raw.get("goals"), limit=5)
    state["decisions"] = _normalize_str_list(raw.get("decisions"), limit=8)
    state["completed_actions"] = _normalize_str_list(raw.get("completed_actions"), limit=8)
    state["open_items"] = _normalize_str_list(raw.get("open_items"), limit=5)
    entities = raw.get("key_entities")
    if isinstance(entities, Mapping):
        state["key_entities"] = {
            "groups": _normalize_str_list(entities.get("groups"), limit=10, item_max_len=80),
            "apis": _normalize_str_list(entities.get("apis"), limit=8, item_max_len=96),
            "identifiers": _normalize_str_list(
                entities.get("identifiers"),
                limit=MAX_COMPACTED_IDENTIFIERS,
                item_max_len=80,
            ),
        }
    return redact_structured(state)


def render_compacted_summary(
    state: Mapping[str, Any],
    total_compacted: int,
    *,
    max_chars: int = DEFAULT_SUMMARY_MAX_CHARS,
    lightweight: bool = False,
) -> str:
    """Render structured compaction state into bounded prompt-ready text."""
    normalized = normalize_compaction_state(state)
    parts: list[str] = [
        f"【会话至今已推进 {total_compacted} 轮连续对话】"
        if lightweight
        else f"【会话至今已累计推进 {total_compacted} 轮长周期演进】"
    ]

    if normalized["goals"]:
        parts.append("■ 核心话题与目标:" if lightweight else "■ 核心业务脉络与阶段目标:")
        for item in normalized["goals"]:
            parts.append(f"  - {item}")

    if normalized["decisions"]:
        parts.append("■ 关键约定与偏好:" if lightweight else "■ 关键约定与决策:")
        for item in normalized["decisions"]:
            parts.append(f"  - {item}")

    if normalized["completed_actions"]:
        parts.append("■ 已完成事项:" if lightweight else "■ 阶段性执行成果与关键发现:")
        for item in normalized["completed_actions"]:
            parts.append(f"  - {item}")

    if normalized["open_items"]:
        parts.append("■ 待跟进事项:" if lightweight else "■ 待办与未决事项:")
        for item in normalized["open_items"]:
            parts.append(f"  - {item}")

    ke = normalized["key_entities"]
    if lightweight:
        if ke["identifiers"]:
            parts.append("■ 历史关键提及:")
            parts.append(f"  - 关键标识: {', '.join(ke['identifiers'][:MAX_COMPACTED_IDENTIFIERS])}")
    elif ke["groups"] or ke["apis"] or ke["identifiers"]:
        parts.append("■ 历史重点关联资产与接口:")
        if ke["groups"]:
            parts.append(f"  - 涉案群组: {', '.join(ke['groups'][:10])}")
        if ke["apis"]:
            parts.append(f"  - 核心接口: {', '.join(ke['apis'][:8])}")
        if ke["identifiers"]:
            parts.append(f"  - 关键标识: {', '.join(ke['identifiers'][:MAX_COMPACTED_IDENTIFIERS])}")

    rendered = redact_secrets("\n".join(parts))
    if len(rendered) > max_chars:
        rendered = rendered[: max_chars - 12].rstrip() + "\n...(已精简)"
    return rendered


def _is_low_info_text(text: str) -> bool:
    cleaned = re.sub(r"[。！!？?，,\s]+", " ", (text or "").strip()).strip().lower()
    return not cleaned or cleaned in _LOW_INFO_FILLERS or len(cleaned) <= 2


def compact_deterministic(
    older_history: list[dict[str, Any]],
    existing_state: Mapping[str, Any] | None = None,
    *,
    total_compacted: int | None = None,
    extract_entities_fn: Callable[[list[dict[str, Any]]], dict[str, set[str]]] | None = None,
    topic_id: str | None = None,
    lightweight: bool = False,
) -> dict[str, Any]:
    """Deterministic fallback compactor filtering fillers and merging structured state."""
    state = normalize_compaction_state(existing_state)
    goals = list(state["goals"])
    completed = list(state["completed_actions"])

    for msg in older_history:
        role = msg.get("role")
        content = redact_secrets((msg.get("content") or "").strip())
        if _is_low_info_text(content):
            continue
        if role == "user":
            clean_q = re.sub(r"\s+", " ", content)[:100]
            if clean_q and clean_q not in goals:
                goals.append(clean_q)
        elif role == "assistant":
            lines = [
                line.strip()
                for line in content.split("\n")
                if line.strip() and not line.strip().startswith(("#", "```", ">"))
            ]
            chosen = ""
            for candidate in lines:
                if not _is_low_info_text(candidate):
                    chosen = candidate[:120]
                    break
            if chosen and chosen not in completed:
                completed.append(chosen)

    state["goals"] = _normalize_str_list(goals, limit=5)
    state["completed_actions"] = _normalize_str_list(completed, limit=8)

    extracted = extract_entities_fn(older_history) if extract_entities_fn else {"groups": set(), "apis": set(), "accounts": set()}
    hard_anchors = extract_hard_anchors(older_history)
    ke = state["key_entities"]
    ke["groups"] = _normalize_str_list(list(ke["groups"]) + sorted(extracted.get("groups", set())), limit=10, item_max_len=80)
    ke["apis"] = _normalize_str_list(list(ke["apis"]) + sorted(extracted.get("apis", set())), limit=8, item_max_len=96)
    ke["identifiers"] = _normalize_str_list(
        list(ke["identifiers"]) + hard_anchors,
        limit=MAX_COMPACTED_IDENTIFIERS,
        item_max_len=80,
    )
    state = redact_structured(state)

    effective_total = len(older_history) if total_compacted is None else total_compacted
    summary_text = render_compacted_summary(state, effective_total, lightweight=lightweight)
    source_ids = extract_critical_identifiers(older_history)
    gap_report = check_summary_gaps(
        summary_text,
        source_ids,
        prior_open_items=state.get("open_items") or (),
    )
    if gap_report.has_gaps:
        summary_text = repair_summary_with_gaps(summary_text, gap_report)
    last_msg_id = older_history[-1].get("id") if older_history else None
    return {
        "schema_version": 2,
        "mode": "fallback",
        "degraded": False,
        "topic_id": str(topic_id or ""),
        "last_compacted_msg_id": last_msg_id,
        "total_compacted_count": effective_total,
        "state": state,
        "summary": summary_text,
        "gap_report": gap_report.to_summary_dict(repaired=gap_report.has_gaps),
        "entities": {
            "groups": list(ke["groups"]),
            "apis": list(ke["apis"]),
            "accounts": [],
        },
        "updated_at": datetime.now().isoformat(),
    }


def _extract_response_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [str(part.get("text") or "") for part in content if isinstance(part, Mapping) and part.get("type") == "text"]
        return "\n".join(texts)
    return str(response or "")


def _parse_compaction_json(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("压缩响应未包含有效 JSON 对象")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("压缩结果根节点必须为 JSON 对象")
    return normalize_compaction_state(parsed)


def compact_with_llm(
    model: Any,
    delta_messages: list[dict[str, Any]],
    existing_state: Mapping[str, Any] | None,
    total_compacted: int,
    *,
    last_compacted_msg_id: str | None = None,
    extract_entities_fn: Callable[[list[dict[str, Any]]], dict[str, set[str]]] | None = None,
    topic_id: str | None = None,
    lightweight: bool = False,
) -> dict[str, Any]:
    """Use an LLM to incrementally merge existing state with newly slid-out messages."""
    base_state = normalize_compaction_state(existing_state)
    formatted_delta: list[str] = []
    for msg in delta_messages:
        role = "用户" if msg.get("role") == "user" else "助手"
        content = redact_secrets(re.sub(r"\s+", " ", str(msg.get("content") or "")).strip())[:1200]
        if content:
            formatted_delta.append(f"[{role}] {content}")
    if not formatted_delta:
        raise ValueError("无新增可压缩消息")

    delta_block = redact_secrets("\n".join(formatted_delta))
    if len(delta_block) > 12000:
        delta_block = delta_block[-12000:]

    user_prompt = (
        f"当前已有结构化记忆状态:\n{json.dumps(redact_structured(base_state), ensure_ascii=False)}\n\n"
        f"新增滑出工作窗口的历史对话增量:\n{delta_block}\n\n"
        "请输出合并更新后的完整 JSON。"
    )
    response = model(
        [
            {"role": "system", "content": _COMPACTION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
    )
    merged_state = _parse_compaction_json(_extract_response_text(response))
    extracted = extract_entities_fn(delta_messages) if extract_entities_fn else {"groups": set(), "apis": set()}
    hard_anchors = extract_hard_anchors(delta_messages)
    ke = merged_state["key_entities"]
    ke["groups"] = _normalize_str_list(list(ke["groups"]) + sorted(extracted.get("groups", set())), limit=10, item_max_len=80)
    ke["apis"] = _normalize_str_list(list(ke["apis"]) + sorted(extracted.get("apis", set())), limit=8, item_max_len=96)
    ke["identifiers"] = _normalize_str_list(
        list(ke["identifiers"]) + hard_anchors,
        limit=MAX_COMPACTED_IDENTIFIERS,
        item_max_len=80,
    )
    merged_state = redact_structured(merged_state)

    effective_last_id = last_compacted_msg_id or (delta_messages[-1].get("id") if delta_messages else None)
    summary_text = render_compacted_summary(merged_state, total_compacted, lightweight=lightweight)
    source_ids = extract_critical_identifiers(delta_messages)
    gap_report = check_summary_gaps(
        summary_text,
        source_ids,
        prior_open_items=base_state.get("open_items") or (),
    )
    if gap_report.has_gaps:
        summary_text = repair_summary_with_gaps(summary_text, gap_report)
    return {
        "schema_version": 2,
        "mode": "llm",
        "degraded": False,
        "topic_id": str(topic_id or ""),
        "last_compacted_msg_id": effective_last_id,
        "total_compacted_count": total_compacted,
        "state": merged_state,
        "summary": summary_text,
        "gap_report": gap_report.to_summary_dict(repaired=gap_report.has_gaps),
        "entities": {
            "groups": list(ke["groups"]),
            "apis": list(ke["apis"]),
            "accounts": [],
        },
        "updated_at": datetime.now().isoformat(),
    }


def close_owned_model_client(model: Any) -> None:
    if model is None:
        return
    proxy_close = getattr(model, "close", None)
    if callable(proxy_close) and hasattr(model, "fallback_specs"):
        with suppress(Exception):
            proxy_close()
        return
    if getattr(model, "_owns_client", False):
        client = getattr(model, "client", None)
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            with suppress(Exception):
                close_fn()


class CompactionFailureCooldown:
    """Bounded per-scope escalating cooldown (60s -> 300s -> 900s) for failed LLM compactions."""

    _STEPS_SECONDS: tuple[float, ...] = (60.0, 300.0, 900.0)
    _MAX_SCOPES = 256

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, ...], tuple[int, float]] = OrderedDict()

    def is_in_cooldown(self, scope_key: tuple[str, ...]) -> bool:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(scope_key)
            if not entry:
                return False
            _, until = entry
            if now >= until:
                return False
            self._entries.move_to_end(scope_key)
            return True

    def record_failure(self, scope_key: tuple[str, ...]) -> float:
        now = self._clock()
        with self._lock:
            prev = self._entries.get(scope_key)
            failures = (prev[0] + 1) if prev else 1
            delay = self._STEPS_SECONDS[min(failures - 1, len(self._STEPS_SECONDS) - 1)]
            self._entries[scope_key] = (failures, now + delay)
            self._entries.move_to_end(scope_key)
            while len(self._entries) > self._MAX_SCOPES:
                self._entries.popitem(last=False)
            return delay

    def record_success(self, scope_key: tuple[str, ...]) -> None:
        with self._lock:
            self._entries.pop(scope_key, None)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


compaction_cooldown = CompactionFailureCooldown()


class AsyncCompactionScheduler:
    """Bounded per-scope background scheduler coalescing overlapping compaction requests."""

    def __init__(self, max_workers: int = 2) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="memory-compact")
        self._lock = threading.Lock()
        self._active: set[tuple[str, ...]] = set()
        self._pending: dict[tuple[str, ...], Callable[[], None]] = {}

    def schedule(self, scope_key: tuple[str, ...], work_fn: Callable[[], None]) -> bool:
        with self._lock:
            self._pending[scope_key] = work_fn
            if scope_key in self._active:
                return False
            self._active.add(scope_key)
        self._executor.submit(self._drain, scope_key)
        return True

    def _drain(self, scope_key: tuple[str, ...]) -> None:
        while True:
            with self._lock:
                fn = self._pending.pop(scope_key, None)
                if fn is None:
                    self._active.discard(scope_key)
                    return
            try:
                fn()
            except Exception as exc:
                logger.warning("Async memory compaction failed for %s: %s", scope_key, exc)


compaction_scheduler = AsyncCompactionScheduler()
