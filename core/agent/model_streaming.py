"""Cancellation-aware OpenAI-compatible model streaming."""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import openai

from ..runtime_context import runtime_capability_cancelled
from .llm_types import (
    REMOVE_PARAMETER,
    ChatMessage,
    ChatMessageStreamDelta,
    ChatMessageToolCallStreamDelta,
    MessageRole,
    TokenUsage,
    remove_content_after_stop_sequences,
)
from .model_catalog import (
    ModelCapabilities,
    build_reasoning_request_params,
    normalize_reasoning_effort,
    resolve_model_capabilities,
)
from .model_parsing import strip_think_content
from .multimodal import is_vision_unsupported_error


logger = logging.getLogger("tim.agent.model_streaming")

DEFAULT_MAX_REASONING_CHARS = 24_000
DEFAULT_MAX_CONTENT_CHARS = 64_000
DEFAULT_MAX_TOOL_ARGS_CHARS = 64_000
DEFAULT_MAX_STREAM_DURATION_SECONDS = 1800.0
DEFAULT_STREAM_STALL_TIMEOUT_SECONDS = 60.0
DEFAULT_REPEAT_WINDOW_CHARS = 4_096


def _resolve_default_max_stream_duration() -> float:
    raw = os.environ.get("NOVA_STUDIO_MAX_STREAM_DURATION_SECONDS", "").strip()
    if not raw:
        return DEFAULT_MAX_STREAM_DURATION_SECONDS
    try:
        val = float(raw)
        return val if math.isfinite(val) and val >= 0 else DEFAULT_MAX_STREAM_DURATION_SECONDS
    except ValueError:
        return DEFAULT_MAX_STREAM_DURATION_SECONDS


def _resolve_default_stall_timeout() -> float:
    raw = os.environ.get("NOVA_STUDIO_STREAM_STALL_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_STREAM_STALL_TIMEOUT_SECONDS
    try:
        val = float(raw)
        return val if val >= 0 else DEFAULT_STREAM_STALL_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_STREAM_STALL_TIMEOUT_SECONDS


class _StreamStallWatchdog:
    """Monitors idle gaps (TTFT and inter-chunk stalls) and aborts hung streams."""

    def __init__(self, timeout_seconds: float, on_stall: Callable[[], None]) -> None:
        self.timeout_seconds = float(timeout_seconds or 0.0)
        self.stalled = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_activity = time.monotonic()
        self._on_stall = on_stall
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.timeout_seconds <= 0:
            return
        poll = max(0.01, min(self.timeout_seconds / 4.0, 2.0))

        def _watch() -> None:
            while not self._stop.wait(timeout=poll):
                with self._lock:
                    idle = time.monotonic() - self._last_activity
                if idle >= self.timeout_seconds:
                    self.stalled.set()
                    with suppress(Exception):
                        self._on_stall()
                    return

        self._thread = threading.Thread(
            target=_watch,
            daemon=True,
            name="StreamStallWatchdog",
        )
        self._thread.start()

    def touch(self) -> None:
        with self._lock:
            self._last_activity = time.monotonic()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            self._thread = None

_OPEN_THINK_RE = re.compile(r"<think>", re.IGNORECASE)
_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)

_REASONING_EXTRA_KEYS = frozenset(
    {"thinking", "enable_thinking", "thinking_budget", "think", "chat_template_kwargs", "reasoning"}
)
_UNSUPPORTED_PARAM_RE = re.compile(
    r"reasoning_effort|enable_thinking|thinking_budget|chat_template_kwargs|reasoning_content|prompt_cache_key"
    r"|\bthinking\b|\bthink\b|\btemperature\b|max_tokens|max_completion_tokens"
    r"|unknown field|unrecognized|extra inputs|unsupported|not supported|invalid param",
    re.IGNORECASE,
)


def _extract_delta_reasoning(obj: Any, fields: tuple[str, ...] = ("reasoning_content", "reasoning", "reasoning_text")) -> str:
    """Extract reasoning text from the first populated vendor reasoning field."""
    if obj is None:
        return ""
    model_extra = getattr(obj, "model_extra", None)
    for field_name in fields:
        value = obj.get(field_name) if isinstance(obj, dict) else getattr(obj, field_name, None)
        if not value and isinstance(model_extra, dict):
            value = model_extra.get(field_name)
        if isinstance(value, str) and value:
            return value
    return ""


def _has_message_reasoning_content(completion_kwargs: dict[str, Any]) -> bool:
    messages = completion_kwargs.get("messages")
    if not isinstance(messages, list):
        return False
    return any(isinstance(msg, dict) and "reasoning_content" in msg for msg in messages)


def _strip_message_reasoning_content(completion_kwargs: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    messages = completion_kwargs.get("messages")
    if not isinstance(messages, list):
        return completion_kwargs, False
    changed = False
    cleaned_messages: list[Any] = []
    for msg in messages:
        if isinstance(msg, dict) and "reasoning_content" in msg:
            copied = dict(msg)
            copied.pop("reasoning_content", None)
            cleaned_messages.append(copied)
            changed = True
        else:
            cleaned_messages.append(msg)
    if not changed:
        return completion_kwargs, False
    cleaned = dict(completion_kwargs)
    cleaned["messages"] = cleaned_messages
    return cleaned, True


def _merge_reasoning_kwargs(completion_kwargs: dict[str, Any], params: dict[str, Any]) -> None:
    if not params:
        return
    if "reasoning_effort" in params and "reasoning_effort" not in completion_kwargs:
        completion_kwargs["reasoning_effort"] = params["reasoning_effort"]
    extra = params.get("extra_body")
    if isinstance(extra, dict) and extra:
        merged = dict(completion_kwargs.get("extra_body") or {})
        for k, v in extra.items():
            merged.setdefault(k, v)
        completion_kwargs["extra_body"] = merged


def _has_reasoning_kwargs(completion_kwargs: dict[str, Any]) -> bool:
    if "reasoning_effort" in completion_kwargs:
        return True
    extra = completion_kwargs.get("extra_body")
    return isinstance(extra, dict) and any(k in extra for k in _REASONING_EXTRA_KEYS)


def _strip_reasoning_kwargs(completion_kwargs: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    cleaned = dict(completion_kwargs)
    removed = cleaned.pop("reasoning_effort", None) is not None
    extra = cleaned.get("extra_body")
    if isinstance(extra, dict):
        next_extra = {k: v for k, v in extra.items() if k not in _REASONING_EXTRA_KEYS}
        if len(next_extra) != len(extra):
            removed = True
        if next_extra:
            cleaned["extra_body"] = next_extra
        else:
            cleaned.pop("extra_body", None)
    return cleaned, removed


def _is_unsupported_param_error(exc: BaseException) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code in {400, 422}:
        return True
    return bool(_UNSUPPORTED_PARAM_RE.search(str(exc or "")))
_STRAY_THINK_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
_THINK_TAG_CANDIDATES = ("<think>", "</think>")
_MAX_THINK_TAG_PREFIX = max(len(t) for t in _THINK_TAG_CANDIDATES) - 1
_REASONING_TOOL_CALL_RE = re.compile(r"Calling tools:\s*\[\s*\{['\"]id['\"]\s*:")


def _trailing_prefix_len(buf: str, candidates: tuple[str, ...] | list[str], *, case_insensitive: bool = False) -> int:
    max_len = max((len(c) for c in candidates), default=0) - 1
    if max_len <= 0 or not buf:
        return 0
    hay = buf.lower() if case_insensitive else buf
    targets = [c.lower() for c in candidates] if case_insensitive else list(candidates)
    limit = min(len(hay), max_len)
    for k in range(limit, 0, -1):
        suffix = hay[-k:]
        if any(target.startswith(suffix) for target in targets):
            return k
    return 0


def _has_repetition_loop(tail: str) -> bool:
    """Detect short- or medium-period repetition loops at the end of a stream tail."""
    tail_len = len(tail)
    if tail_len < 72:
        return False

    needle = tail[-12:]
    search_end = tail_len - 12
    for _ in range(32):
        if search_end < 12:
            break
        pos = tail.rfind(needle, 0, search_end)
        if pos == -1:
            break
        period = tail_len - 12 - pos
        if period > 1500:
            break
        if period >= 12:
            required_repeats = 6 if period <= 120 else 3
            if tail_len >= period * required_repeats:
                unit = tail[-period:]
                if any(ch.isalnum() for ch in unit):
                    compact = re.sub(r"\s+", "", unit)
                    if len(set(compact)) >= 4 and tail.endswith(unit * required_repeats):
                        return True
        search_end = pos + 11
    return False


class _TagStripFilter:
    """Incrementally strip literal <think> / </think> tags across stream chunks."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        buf = self._pending + chunk
        while True:
            cleaned = _STRAY_THINK_TAG_RE.sub("", buf)
            if cleaned == buf:
                break
            buf = cleaned

        hold = 0
        max_check = min(len(buf), _MAX_THINK_TAG_PREFIX)
        lowered = buf.lower()
        for k in range(max_check, 0, -1):
            suffix = lowered[-k:]
            if any(tag.startswith(suffix) for tag in _THINK_TAG_CANDIDATES):
                hold = k
                break

        if hold > 0:
            self._pending = buf[-hold:]
            return buf[:-hold]
        self._pending = ""
        return buf

    def flush(self) -> str:
        rem = self._pending
        self._pending = ""
        return rem


class _InlineThinkSplitter:
    """Incrementally route inline <think>...</think> segments out of delta.content."""

    def __init__(self) -> None:
        self._pending = ""
        self._in_think = False

    def feed(self, chunk: str) -> tuple[str, str]:
        if not chunk:
            return "", ""
        buf = self._pending + chunk
        self._pending = ""
        reasoning_parts: list[str] = []
        content_parts: list[str] = []

        while buf:
            if self._in_think:
                close_match = _CLOSE_THINK_RE.search(buf)
                if close_match:
                    if close_match.start() > 0:
                        reasoning_parts.append(buf[: close_match.start()])
                    self._in_think = False
                    buf = buf[close_match.end() :]
                    continue
                hold = _trailing_prefix_len(buf, ("</think>",), case_insensitive=True)
                if hold > 0:
                    if len(buf) > hold:
                        reasoning_parts.append(buf[:-hold])
                    self._pending = buf[-hold:]
                else:
                    reasoning_parts.append(buf)
                break

            open_match = _OPEN_THINK_RE.search(buf)
            if open_match:
                if open_match.start() > 0:
                    content_parts.append(buf[: open_match.start()])
                self._in_think = True
                buf = buf[open_match.end() :]
                continue
            hold = _trailing_prefix_len(buf, ("<think>",), case_insensitive=True)
            if hold > 0:
                if len(buf) > hold:
                    content_parts.append(buf[:-hold])
                self._pending = buf[-hold:]
            else:
                content_parts.append(buf)
            break

        return "".join(reasoning_parts), "".join(content_parts)

    def flush(self) -> tuple[str, str]:
        rem = self._pending
        self._pending = ""
        if not rem:
            return "", ""
        if self._in_think:
            return rem, ""
        return "", rem


@dataclass
class NativeToolCall:
    """Completed tool call returned by an OpenAI-compatible or native model."""

    id: str
    name: str
    arguments: str
    provider_metadata: dict[str, Any] | None = None


@dataclass
class NativeToolCallDelta:
    """Incremental tool call delta yielded while streaming native responses."""

    index: int
    id: str | None = None
    name: str | None = None
    arguments: str | None = None
    provider_metadata: dict[str, Any] | None = None


@dataclass
class NativeStreamDelta:
    """Single streaming chunk for NativeToolCallingAgent."""

    reasoning: str = ""
    content: str = ""
    tool_calls: list[NativeToolCallDelta] | None = None
    token_usage: TokenUsage | None = None
    provider_metadata: dict[str, Any] | None = None
    finish_reason: str | None = None


@dataclass
class NativeModelResponse:
    """Non-streaming completion result for NativeToolCallingAgent."""

    content: str = ""
    reasoning: str = ""
    tool_calls: list[NativeToolCall] = field(default_factory=list)
    token_usage: TokenUsage = field(default_factory=lambda: TokenUsage(0, 0))
    provider_metadata: dict[str, Any] | None = None
    finish_reason: str | None = None


_LENGTH_FINISH_REASONS = frozenset(
    {"length", "max_tokens", "max_output_tokens", "incomplete", "model_context_window_exceeded"}
)


def is_length_finish_reason(reason: str | None) -> bool:
    """Return True when a provider finish/stop reason indicates output truncation."""
    norm = str(reason or "").strip().lower()
    return norm in _LENGTH_FINISH_REASONS


class _StopSequenceFilter:
    """Client-side stop_sequences guard that ignores matches inside <think>...</think>."""

    def __init__(self, stop_sequences: list[str] | None) -> None:
        self._stops = [s for s in (stop_sequences or []) if s]
        self._pending = ""
        self._in_think = False

    def feed(self, chunk: str) -> tuple[str, bool]:
        if not chunk:
            return "", False
        if not self._stops:
            return chunk, False

        buf = self._pending + chunk
        self._pending = ""
        out_parts: list[str] = []

        while buf:
            if self._in_think:
                close_match = _CLOSE_THINK_RE.search(buf)
                if close_match:
                    out_parts.append(buf[: close_match.end()])
                    self._in_think = False
                    buf = buf[close_match.end() :]
                    continue
                hold = _trailing_prefix_len(buf, ("</think>",), case_insensitive=True)
                if hold > 0:
                    out_parts.append(buf[:-hold])
                    self._pending = buf[-hold:]
                else:
                    out_parts.append(buf)
                break

            open_match = _OPEN_THINK_RE.search(buf)
            open_pos = open_match.start() if open_match else None

            earliest_stop: int | None = None
            for stop in self._stops:
                idx = buf.find(stop)
                if idx != -1 and (earliest_stop is None or idx < earliest_stop):
                    earliest_stop = idx

            if earliest_stop is not None and (open_pos is None or earliest_stop < open_pos):
                out_parts.append(buf[:earliest_stop])
                self._pending = ""
                return "".join(out_parts), True

            if open_match is not None:
                out_parts.append(buf[: open_match.end()])
                self._in_think = True
                buf = buf[open_match.end() :]
                continue

            hold_stop = _trailing_prefix_len(buf, self._stops, case_insensitive=False)
            hold_think = _trailing_prefix_len(buf, ("<think>",), case_insensitive=True)
            hold = max(hold_stop, hold_think)
            if hold > 0:
                out_parts.append(buf[:-hold])
                self._pending = buf[-hold:]
            else:
                out_parts.append(buf)
            break

        return "".join(out_parts), False

    def flush(self) -> str:
        rem = self._pending
        self._pending = ""
        return rem


def _sanitize_assistant_messages(messages: Any) -> Any:
    if not isinstance(messages, list):
        return messages
    sanitized_messages = []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "tool" and "is_error" in msg:
            cleaned_tool = dict(msg)
            cleaned_tool.pop("is_error", None)
            sanitized_messages.append(cleaned_tool)
            continue
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            sanitized_messages.append(msg)
            continue

        # Strip opaque native-protocol replay envelopes without mutating stored history.
        has_msg_meta = "_provider_metadata" in msg
        raw_tool_calls = msg.get("tool_calls")
        has_tc_meta = isinstance(raw_tool_calls, list) and any(
            isinstance(tc, dict) and "_provider_metadata" in tc for tc in raw_tool_calls
        )
        base_msg = msg
        if has_msg_meta or has_tc_meta:
            base_msg = dict(msg)
            base_msg.pop("_provider_metadata", None)
            if has_tc_meta:
                base_msg["tool_calls"] = [
                    {k: v for k, v in tc.items() if k != "_provider_metadata"}
                    if isinstance(tc, dict) and "_provider_metadata" in tc
                    else tc
                    for tc in raw_tool_calls
                ]

        content = base_msg.get("content")
        if isinstance(content, str):
            lowered = content.lower()
            if "<think" in lowered or "</think>" in lowered:
                updated = dict(base_msg)
                updated["content"] = strip_think_content(content)
                sanitized_messages.append(updated)
            else:
                sanitized_messages.append(base_msg)
        elif isinstance(content, list):
            changed = False
            new_parts = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ):
                    text = part["text"]
                    lowered = text.lower()
                    if "<think" in lowered or "</think>" in lowered:
                        changed = True
                        cleaned = strip_think_content(text)
                        if cleaned:
                            new_part = dict(part)
                            new_part["text"] = cleaned
                            new_parts.append(new_part)
                        continue
                new_parts.append(part)
            if changed:
                updated = dict(base_msg)
                if not new_parts and not base_msg.get("tool_calls"):
                    new_parts = [{"type": "text", "text": ""}]
                updated["content"] = new_parts
                sanitized_messages.append(updated)
            else:
                sanitized_messages.append(base_msg)
        else:
            sanitized_messages.append(base_msg)
    return sanitized_messages


def check_model_cancellation() -> None:
    cancelled = runtime_capability_cancelled.get()
    if cancelled and cancelled():
        raise RuntimeError("模型请求已取消")


def _extract_token_usage(usage: Any) -> TokenUsage:
    if not usage:
        return TokenUsage(0, 0, 0)
    input_tokens = int(getattr(usage, "prompt_tokens", None) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", None) or 0)
    details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = int(getattr(details, "cached_tokens", None) or 0) if details else 0
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_tokens,
    )


def _encode_image_part(img: Any) -> dict[str, Any] | None:
    if isinstance(img, dict):
        return img
    if hasattr(img, "save") and callable(img.save):
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
    return None


def _normalize_openai_messages(
    messages: list[Any],
    custom_role_conversions: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    conversions = custom_role_conversions or {}
    out: list[dict[str, Any]] = []
    for raw_msg in messages or []:
        if isinstance(raw_msg, ChatMessage):
            msg_dict = raw_msg.dict()
        elif isinstance(raw_msg, dict):
            msg_dict = deepcopy(raw_msg)
        else:
            role_attr = getattr(raw_msg, "role", "user")
            msg_dict = {
                "role": role_attr.value if isinstance(role_attr, MessageRole) else str(role_attr),
                "content": getattr(raw_msg, "content", ""),
            }
            tc = getattr(raw_msg, "tool_calls", None)
            if tc is not None:
                msg_dict["tool_calls"] = tc
        role_raw = msg_dict.get("role", "user")
        role_str = role_raw.value if isinstance(role_raw, MessageRole) else str(role_raw)
        if role_str in conversions:
            role_str = conversions[role_str]
        elif role_str == "tool-call":
            role_str = "assistant"
        elif role_str == "tool-response":
            role_str = "tool"
        msg_dict["role"] = role_str

        content = msg_dict.get("content")
        if isinstance(content, list):
            new_parts: list[dict[str, Any]] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image" and "image" in part:
                    encoded = _encode_image_part(part["image"])
                    if encoded is not None:
                        new_parts.append(encoded)
                elif isinstance(part, dict):
                    new_parts.append(part)
                else:
                    new_parts.append({"type": "text", "text": str(part)})
            msg_dict["content"] = new_parts
        out.append(msg_dict)
    return out


def _tool_to_openai_schema(tool: Any) -> dict[str, Any]:
    if isinstance(tool, dict) and "function" in tool:
        return tool
    name = str(getattr(tool, "name", "") or "")
    description = str(getattr(tool, "description", "") or "")
    inputs = getattr(tool, "inputs", None) or {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    if isinstance(inputs, dict):
        for param, spec in inputs.items():
            if not isinstance(spec, dict):
                continue
            prop: dict[str, Any] = {
                "type": spec.get("type", "string"),
                "description": spec.get("description", ""),
            }
            if "enum" in spec:
                prop["enum"] = spec["enum"]
            properties[param] = prop
            if not spec.get("nullable", False):
                required.append(param)
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def _model_supports_stop(model_id: str) -> bool:
    low = (model_id or "").strip().lower()
    return not any(low.startswith(prefix) or f"/{prefix}" in low for prefix in ("o1", "o3", "o4", "gpt-5"))


class _ModelRetryer:
    """Self-owned transient retryer for OpenAICompatModel."""

    def __init__(
        self,
        max_attempts: int = 1,
        wait_seconds: float = 1.0,
        exponential_base: float = 2.0,
        jitter: bool = True,
        check_cancelled: Callable[[], None] | None = None,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.wait_seconds = float(wait_seconds)
        self.exponential_base = float(exponential_base)
        self.jitter = bool(jitter)
        self._check_cancelled = check_cancelled

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        from .error_classifier import classify_error

        classified = classify_error(exc)
        return bool(classified.retryable and not classified.should_compress)

    def __call__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        from .error_classifier import classify_error

        attempts = max(1, int(self.max_attempts))
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                last_exc = exc
                classified = classify_error(exc)
                if attempt + 1 >= attempts or not (
                    classified.retryable and not classified.should_compress
                ):
                    raise
                if self._check_cancelled is not None:
                    self._check_cancelled()
                delay = self.wait_seconds * (self.exponential_base ** attempt)
                if classified.retry_after_explicit and self.wait_seconds > 0:
                    delay = max(delay, min(classified.retry_after_seconds, 30.0))
                if delay > 0:
                    time.sleep(delay)
        assert last_exc is not None
        raise last_exc


class OpenAICompatModel:
    """Thin self-owned OpenAI-compatible client replacing smolagents.OpenAIServerModel."""

    def __init__(
        self,
        model_id: str,
        api_base: str | None = None,
        api_key: str | None = None,
        organization: str | None = None,
        project: str | None = None,
        client_kwargs: dict[str, Any] | None = None,
        custom_role_conversions: dict[str, str] | None = None,
        requests_per_minute: float | None = None,
        client: Any = None,
        retry: bool = False,
        **kwargs: Any,
    ) -> None:
        self.model_id = model_id
        self.api_base = api_base
        self.api_key = api_key
        self.custom_role_conversions = custom_role_conversions
        self.requests_per_minute = requests_per_minute
        self.supports_stop_parameter = _model_supports_stop(model_id)
        self.kwargs: dict[str, Any] = dict(kwargs)
        self._rate_lock = threading.Lock()
        self._last_request_ts = 0.0
        self.retryer = _ModelRetryer(max_attempts=3 if retry else 1, wait_seconds=1.0)

        if client is not None:
            self.client = client
        else:
            opts = dict(client_kwargs or {})
            self.client = openai.OpenAI(
                base_url=api_base,
                api_key=api_key or "not-required",
                organization=organization,
                project=project,
                **opts,
            )

    def _apply_rate_limit(self) -> None:
        rpm = self.requests_per_minute
        if not rpm or rpm <= 0:
            return
        min_interval = 60.0 / float(rpm)
        with self._rate_lock:
            now = time.monotonic()
            wait = min_interval - (now - self._last_request_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_request_ts = time.monotonic()

    def close(self) -> None:
        close_fn = getattr(self.client, "close", None)
        if callable(close_fn):
            with suppress(Exception):
                close_fn()

    def _prepare_completion_kwargs(
        self,
        messages: list[Any],
        stop_sequences: list[str] | None = None,
        response_format: Any = None,
        tools_to_call_from: list[Any] | None = None,
        model: str | None = None,
        custom_role_conversions: dict[str, str] | None = None,
        convert_images_to_image_urls: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del convert_images_to_image_urls
        normalized = _normalize_openai_messages(
            messages,
            custom_role_conversions=custom_role_conversions or self.custom_role_conversions,
        )
        completion_kwargs: dict[str, Any] = {
            "model": model or self.model_id,
            "messages": _sanitize_assistant_messages(normalized),
        }
        if stop_sequences and self.supports_stop_parameter:
            completion_kwargs["stop"] = list(stop_sequences)
        if response_format is not None:
            completion_kwargs["response_format"] = response_format
        if tools_to_call_from:
            completion_kwargs["tools"] = [_tool_to_openai_schema(t) for t in tools_to_call_from]
        completion_kwargs.update(kwargs)
        for kwarg_name, kwarg_value in self.kwargs.items():
            if kwarg_value is REMOVE_PARAMETER:
                completion_kwargs.pop(kwarg_name, None)
            elif kwarg_name not in completion_kwargs:
                completion_kwargs[kwarg_name] = kwarg_value
        return completion_kwargs

    def generate(
        self,
        messages: list[Any],
        stop_sequences: list[str] | None = None,
        response_format: Any = None,
        tools_to_call_from: list[Any] | None = None,
        **kwargs: Any,
    ) -> ChatMessage:
        completion_kwargs = self._prepare_completion_kwargs(
            messages=messages,
            stop_sequences=stop_sequences,
            response_format=response_format,
            tools_to_call_from=tools_to_call_from,
            **kwargs,
        )
        self._apply_rate_limit()
        response = self.retryer(self.client.chat.completions.create, **completion_kwargs)
        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError("模型返回为空（缺少 choices）")
        message = choices[0].message
        content = message.content
        if content is not None and stop_sequences is not None and not self.supports_stop_parameter:
            content = remove_content_after_stop_sequences(content, stop_sequences)
        return ChatMessage(
            role=message.role,
            content=content,
            tool_calls=getattr(message, "tool_calls", None),
            raw=response,
            token_usage=_extract_token_usage(getattr(response, "usage", None)),
        )

    def __call__(self, messages: list[Any], **kwargs: Any) -> ChatMessage:
        return self.generate(messages, **kwargs)


OpenAIServerModel = OpenAICompatModel


class RobustStreamingOpenAIServerModel(OpenAICompatModel):
    """支持推理链流式输出、取消和提供商降级的模型包装器。"""

    def __init__(self, *args, **kwargs):
        self._max_reasoning_chars = int(
            kwargs.pop("max_reasoning_chars", DEFAULT_MAX_REASONING_CHARS)
        )
        self._max_content_chars = int(
            kwargs.pop("max_content_chars", DEFAULT_MAX_CONTENT_CHARS)
        )
        self._max_tool_args_chars = int(
            kwargs.pop("max_tool_args_chars", DEFAULT_MAX_TOOL_ARGS_CHARS)
        )
        raw_max_duration = kwargs.pop("max_stream_duration_seconds", None)
        self._max_stream_duration_seconds = (
            _resolve_default_max_stream_duration()
            if raw_max_duration is None
            else max(0.0, float(raw_max_duration))
        )
        raw_stall = kwargs.pop("stream_stall_timeout_seconds", None)
        self._stream_stall_timeout_seconds = (
            _resolve_default_stall_timeout()
            if raw_stall is None
            else max(0.0, float(raw_stall))
        )
        self._provider: str | None = kwargs.pop("provider", None)
        self._reasoning_effort: str = normalize_reasoning_effort(
            kwargs.pop("reasoning_effort", "default")
        )
        self._reasoning_params_disabled = False
        self._reasoning_replay_disabled = False
        self._prompt_cache_key: str = str(kwargs.pop("prompt_cache_key", "") or "").strip()[:64]
        raw_retention = str(kwargs.pop("cache_retention", "short") or "").strip().lower()
        self._cache_retention: str = raw_retention if raw_retention in {"none", "short", "long"} else "short"
        self._prompt_cache_key_disabled = False
        self._temperature_disabled = False
        self._max_completion_tokens_fallback = False
        self._capabilities: ModelCapabilities | None = None
        super().__init__(*args, **kwargs)
        self._response_lock = threading.Lock()
        self._active_responses: dict[int, Any] = {}
        self._cancelled = threading.Event()
        self.retryer._check_cancelled = self._check_cancelled

    def _get_capabilities(self) -> ModelCapabilities:
        if self._capabilities is None:
            self._capabilities = resolve_model_capabilities(
                self._provider,
                self.model_id,
                base_url=getattr(self, "api_base", None),
            )
        return self._capabilities

    def _apply_message_reasoning_policy(
        self,
        completion_kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        if self._reasoning_replay_disabled or not self._get_capabilities().replay_reasoning_content:
            cleaned, _ = _strip_message_reasoning_content(completion_kwargs)
            return cleaned
        return completion_kwargs

    def _apply_prompt_cache_key(self, completion_kwargs: dict[str, Any]) -> dict[str, Any]:
        if self._cache_retention == "none":
            return completion_kwargs
        if (
            self._prompt_cache_key
            and not self._prompt_cache_key_disabled
            and self._get_capabilities().supports_prompt_cache_key
        ):
            completion_kwargs.setdefault("prompt_cache_key", self._prompt_cache_key)
        return completion_kwargs

    def _apply_sampling_and_compat_policy(self, completion_kwargs: dict[str, Any]) -> dict[str, Any]:
        caps = self._get_capabilities()
        if self._temperature_disabled or not caps.supports_temperature:
            completion_kwargs.pop("temperature", None)
        elif caps.fixed_temperature is not None:
            completion_kwargs["temperature"] = caps.fixed_temperature

        if (
            (caps.max_tokens_field == "max_completion_tokens" or self._max_completion_tokens_fallback)
            and "max_tokens" in completion_kwargs
        ):
            max_tok = completion_kwargs.pop("max_tokens")
            completion_kwargs.setdefault("max_completion_tokens", max_tok)

        vendor = str(self._provider or "").strip().lower()
        raw_base = str(getattr(self, "api_base", "") or "").strip()
        host = ""
        if raw_base:
            try:
                host = (urlparse(raw_base).hostname or "").strip().lower()
            except ValueError:
                host = ""
        if caps.supports_developer_role and (vendor == "openai" or host == "api.openai.com"):
            msgs = completion_kwargs.get("messages")
            if isinstance(msgs, list) and any(
                isinstance(m, dict) and m.get("role") == "system" for m in msgs
            ):
                completion_kwargs["messages"] = [
                    {**m, "role": "developer"} if isinstance(m, dict) and m.get("role") == "system" else m
                    for m in msgs
                ]
        return completion_kwargs

    def _apply_reasoning_params(
        self,
        completion_kwargs: dict[str, Any],
        *,
        stream: bool = True,
        reasoning_effort_override: str | None = None,
    ) -> dict[str, Any]:
        if not self._reasoning_params_disabled:
            effective_effort = (
                reasoning_effort_override
                if reasoning_effort_override is not None
                else self._reasoning_effort
            )
            params = build_reasoning_request_params(
                self._provider,
                self.model_id,
                effective_effort,
                stream=stream,
                base_url=getattr(self, "api_base", None),
            )
            _merge_reasoning_kwargs(completion_kwargs, params)
        return completion_kwargs

    def _prepare_completion_kwargs(self, *args, **kwargs):
        reasoning_effort_override = kwargs.pop("reasoning_effort_override", None)
        for_stream = bool(kwargs.pop("_for_stream", False))
        completion_kwargs = super()._prepare_completion_kwargs(*args, **kwargs)
        if "messages" in completion_kwargs:
            completion_kwargs["messages"] = _sanitize_assistant_messages(
                completion_kwargs["messages"]
            )
        completion_kwargs = self._apply_message_reasoning_policy(completion_kwargs)
        completion_kwargs = self._apply_prompt_cache_key(completion_kwargs)
        completion_kwargs = self._apply_sampling_and_compat_policy(completion_kwargs)
        return self._apply_reasoning_params(
            completion_kwargs,
            stream=for_stream,
            reasoning_effort_override=reasoning_effort_override,
        )

    def _prepare_native_completion_kwargs(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> dict[str, Any]:
        reasoning_effort_override = kwargs.pop("reasoning_effort_override", None)
        for_stream = bool(kwargs.pop("_for_stream", False))
        cleaned_messages = _sanitize_assistant_messages(deepcopy(list(messages)))
        completion_kwargs: dict[str, Any] = {
            "model": self.model_id,
            "messages": cleaned_messages,
        }
        if tools:
            completion_kwargs["tools"] = list(tools)
            if tool_choice is not None:
                completion_kwargs["tool_choice"] = tool_choice
        completion_kwargs.update(kwargs)
        for kwarg_name, kwarg_value in self.kwargs.items():
            if kwarg_value is REMOVE_PARAMETER:
                completion_kwargs.pop(kwarg_name, None)
            else:
                completion_kwargs[kwarg_name] = kwarg_value
        completion_kwargs = self._apply_message_reasoning_policy(completion_kwargs)
        completion_kwargs = self._apply_prompt_cache_key(completion_kwargs)
        completion_kwargs = self._apply_sampling_and_compat_policy(completion_kwargs)
        return self._apply_reasoning_params(
            completion_kwargs,
            stream=for_stream,
            reasoning_effort_override=reasoning_effort_override,
        )

    def _call_with_reasoning_fallback(self, fn: Callable[..., Any], completion_kwargs: dict[str, Any]) -> Any:
        current_kwargs = completion_kwargs
        for _attempt in range(6):
            try:
                return self.retryer(fn, **current_kwargs)
            except Exception as exc:
                self._check_cancelled()
                if not _is_unsupported_param_error(exc):
                    raise
                msg_low = str(exc).lower()
                if "temperature" in current_kwargs and "temperature" in msg_low:
                    current_kwargs = {k: v for k, v in current_kwargs.items() if k != "temperature"}
                    self._temperature_disabled = True
                    logger.warning(
                        "Model '%s' rejected temperature (%s); retrying without temperature",
                        self.model_id,
                        exc,
                    )
                    continue
                if (
                    "max_tokens" in current_kwargs
                    and "max_tokens" in msg_low
                    and "max_completion_tokens" in msg_low
                ):
                    current_kwargs = dict(current_kwargs)
                    current_kwargs["max_completion_tokens"] = current_kwargs.pop("max_tokens")
                    self._max_completion_tokens_fallback = True
                    logger.warning(
                        "Model '%s' rejected max_tokens (%s); retrying with max_completion_tokens",
                        self.model_id,
                        exc,
                    )
                    continue
                if "prompt_cache_key" in current_kwargs and "prompt_cache_key" in msg_low:
                    current_kwargs = {k: v for k, v in current_kwargs.items() if k != "prompt_cache_key"}
                    self._prompt_cache_key_disabled = True
                    logger.warning(
                        "Model '%s' rejected prompt_cache_key (%s); retrying without prompt_cache_key",
                        self.model_id,
                        exc,
                    )
                    continue
                if _has_message_reasoning_content(current_kwargs) and "reasoning_content" in msg_low:
                    stripped, removed = _strip_message_reasoning_content(current_kwargs)
                    if removed:
                        self._reasoning_replay_disabled = True
                        current_kwargs = stripped
                        logger.warning(
                            "Model '%s' rejected reasoning_content in message history (%s); retrying without replay",
                            self.model_id,
                            exc,
                        )
                        continue
                if _has_reasoning_kwargs(current_kwargs):
                    stripped, removed = _strip_reasoning_kwargs(current_kwargs)
                    if removed:
                        self._reasoning_params_disabled = True
                        current_kwargs = stripped
                        logger.warning(
                            "Model '%s' rejected reasoning parameter (%s); retrying without reasoning params",
                            self.model_id,
                            exc,
                        )
                        continue
                if _has_message_reasoning_content(current_kwargs):
                    stripped, removed = _strip_message_reasoning_content(current_kwargs)
                    if removed:
                        self._reasoning_replay_disabled = True
                        current_kwargs = stripped
                        logger.warning(
                            "Model '%s' rejected reasoning_content in message history (%s); retrying without replay",
                            self.model_id,
                            exc,
                        )
                        continue
                if "prompt_cache_key" in current_kwargs:
                    current_kwargs = {k: v for k, v in current_kwargs.items() if k != "prompt_cache_key"}
                    self._prompt_cache_key_disabled = True
                    logger.warning(
                        "Model '%s' rejected prompt_cache_key (%s); retrying without prompt_cache_key",
                        self.model_id,
                        exc,
                    )
                    continue
                raise
        raise RuntimeError("模型请求失败")

    @staticmethod
    def _extract_native_tool_calls(raw_tool_calls: Any) -> list[NativeToolCall]:
        parsed: list[NativeToolCall] = []
        for idx, tc in enumerate(raw_tool_calls or []):
            if isinstance(tc, dict):
                tc_id = tc.get("id")
                fn = tc.get("function") or {}
                name = fn.get("name") or tc.get("name") or ""
                arguments = fn.get("arguments")
            else:
                tc_id = getattr(tc, "id", None)
                fn = getattr(tc, "function", None)
                name = getattr(fn, "name", None) or getattr(tc, "name", None) or ""
                arguments = getattr(fn, "arguments", None)
            if arguments is None:
                arguments = "{}"
            elif isinstance(arguments, (dict, list)):
                arguments = json.dumps(arguments, ensure_ascii=False)
            elif not isinstance(arguments, str):
                arguments = str(arguments)
            parsed.append(
                NativeToolCall(
                    id=str(tc_id or f"call_{idx}_{uuid.uuid4().hex[:8]}"),
                    name=str(name),
                    arguments=arguments,
                )
            )
        return parsed

    @staticmethod
    def _convert_native_tool_call_deltas(
        tool_calls: Any,
    ) -> list[NativeToolCallDelta] | None:
        if not tool_calls:
            return None
        deltas: list[NativeToolCallDelta] = []
        for idx, delta in enumerate(tool_calls):
            if isinstance(delta, dict):
                fn = delta.get("function") or {}
                deltas.append(
                    NativeToolCallDelta(
                        index=int(delta.get("index", idx) or 0),
                        id=delta.get("id"),
                        name=fn.get("name"),
                        arguments=fn.get("arguments"),
                    )
                )
            else:
                fn = getattr(delta, "function", None)
                deltas.append(
                    NativeToolCallDelta(
                        index=int(getattr(delta, "index", idx) or 0),
                        id=getattr(delta, "id", None),
                        name=getattr(fn, "name", None) if fn is not None else None,
                        arguments=getattr(fn, "arguments", None) if fn is not None else None,
                    )
                )
        return deltas

    def generate_native(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> NativeModelResponse:
        self._check_cancelled()
        completion_kwargs = self._prepare_native_completion_kwargs(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            _for_stream=False,
            **kwargs,
        )
        self._apply_rate_limit()
        response = self._call_with_reasoning_fallback(
            self._request_completion,
            completion_kwargs,
        )
        self._check_cancelled()
        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError("模型返回为空（缺少 choices）")
        message = choices[0].message
        caps = self._get_capabilities()
        raw_reasoning = _STRAY_THINK_TAG_RE.sub(
            "", _extract_delta_reasoning(message, caps.reasoning_fields)
        )
        splitter = _InlineThinkSplitter()
        inline_r, visible_c = splitter.feed(getattr(message, "content", None) or "")
        rem_r, rem_c = splitter.flush()
        usage = getattr(response, "usage", None)
        choice_finish = str(getattr(choices[0], "finish_reason", None) or "").strip() or None
        return NativeModelResponse(
            content=visible_c + rem_c,
            reasoning=raw_reasoning + inline_r + rem_r,
            tool_calls=self._extract_native_tool_calls(
                getattr(message, "tool_calls", None)
            ),
            token_usage=_extract_token_usage(usage),
            finish_reason=choice_finish,
        )

    def generate_native_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> Iterator[NativeStreamDelta]:
        self._check_cancelled()
        completion_kwargs = self._prepare_native_completion_kwargs(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            _for_stream=True,
            **kwargs,
        )
        self._apply_rate_limit()

        stream_kwargs = dict(completion_kwargs)
        stream_kwargs["stream"] = True
        include_usage = True
        stream_response = None
        for _attempt in range(5):
            call_kwargs = dict(stream_kwargs)
            if include_usage:
                call_kwargs["stream_options"] = {"include_usage": True}
            try:
                stream_response = self.retryer(self._request_completion, **call_kwargs)
                break
            except Exception as exc:
                self._check_cancelled()
                msg_low = str(exc).lower()
                is_param_err = _is_unsupported_param_error(exc)
                if not is_param_err and "stream_options" not in msg_low:
                    raise
                if "prompt_cache_key" in stream_kwargs and "prompt_cache_key" in msg_low:
                    stream_kwargs = {k: v for k, v in stream_kwargs.items() if k != "prompt_cache_key"}
                    self._prompt_cache_key_disabled = True
                    logger.warning(
                        "Model '%s' rejected prompt_cache_key (%s); retrying without prompt_cache_key",
                        self.model_id,
                        exc,
                    )
                    continue
                if _has_message_reasoning_content(stream_kwargs) and "reasoning_content" in msg_low:
                    stream_kwargs, removed = _strip_message_reasoning_content(stream_kwargs)
                    if removed:
                        self._reasoning_replay_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning_content in message history (%s); retrying without replay",
                            self.model_id,
                            exc,
                        )
                        continue
                if _has_reasoning_kwargs(stream_kwargs) and (
                    "stream_options" not in msg_low
                    or any(k in msg_low for k in ("thinking", "reasoning", "think", "extra", "chat_template_kwargs"))
                ):
                    stream_kwargs, removed = _strip_reasoning_kwargs(stream_kwargs)
                    if removed:
                        self._reasoning_params_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning parameter (%s); retrying without reasoning params",
                            self.model_id,
                            exc,
                        )
                        continue
                if include_usage:
                    include_usage = False
                    continue
                if _has_reasoning_kwargs(stream_kwargs):
                    stream_kwargs, removed = _strip_reasoning_kwargs(stream_kwargs)
                    if removed:
                        self._reasoning_params_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning parameter (%s); retrying without reasoning params",
                            self.model_id,
                            exc,
                        )
                        continue
                if _has_message_reasoning_content(stream_kwargs):
                    stream_kwargs, removed = _strip_message_reasoning_content(stream_kwargs)
                    if removed:
                        self._reasoning_replay_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning_content in message history (%s); retrying without replay",
                            self.model_id,
                            exc,
                        )
                        continue
                if "prompt_cache_key" in stream_kwargs:
                    stream_kwargs = {k: v for k, v in stream_kwargs.items() if k != "prompt_cache_key"}
                    self._prompt_cache_key_disabled = True
                    logger.warning(
                        "Model '%s' rejected prompt_cache_key (%s); retrying without prompt_cache_key",
                        self.model_id,
                        exc,
                    )
                    continue
                raise
        if stream_response is None:
            raise RuntimeError("模型流式请求失败")

        watchdog = _StreamStallWatchdog(
            self._stream_stall_timeout_seconds,
            lambda: self._close_response(stream_response),
        )
        try:
            with self._response_lock:
                self._check_cancelled()
                self._active_responses[id(stream_response)] = stream_response
            watchdog.start()
            aborted_early = False
            tag_filter = _TagStripFilter()
            think_splitter = _InlineThinkSplitter()
            reasoning_chars = 0
            content_chars = 0
            tool_args_chars = 0
            reasoning_tail = ""
            content_tail = ""
            tool_args_tail = ""
            reasoning_since_check = 0
            content_since_check = 0
            tool_args_since_check = 0
            stream_started_at = time.monotonic()

            def _check_reasoning_breaker(piece: str) -> str | None:
                nonlocal reasoning_chars, reasoning_tail, reasoning_since_check
                reasoning_chars += len(piece)
                reasoning_tail = (reasoning_tail + piece)[-DEFAULT_REPEAT_WINDOW_CHARS:]
                reasoning_since_check += len(piece)
                if reasoning_chars > self._max_reasoning_chars:
                    return f"reasoning exceeded {self._max_reasoning_chars} chars"
                if reasoning_since_check >= 64:
                    reasoning_since_check = 0
                    if len(_REASONING_TOOL_CALL_RE.findall(reasoning_tail)) >= 2:
                        return "repeated hallucinated Calling tools block in reasoning"
                    if _has_repetition_loop(reasoning_tail):
                        return "repetition loop detected in reasoning"
                return None

            def _check_content_breaker(piece: str) -> str | None:
                nonlocal content_chars, content_tail, content_since_check
                content_chars += len(piece)
                content_tail = (content_tail + piece)[-DEFAULT_REPEAT_WINDOW_CHARS:]
                content_since_check += len(piece)
                if content_chars > self._max_content_chars:
                    return f"content exceeded {self._max_content_chars} chars"
                if content_since_check >= 64:
                    content_since_check = 0
                    if _has_repetition_loop(content_tail):
                        return "repetition loop detected in content"
                return None

            def _check_tool_args_breaker(piece: str) -> str | None:
                nonlocal tool_args_chars, tool_args_tail, tool_args_since_check
                tool_args_chars += len(piece)
                tool_args_tail = (tool_args_tail + piece)[-DEFAULT_REPEAT_WINDOW_CHARS:]
                tool_args_since_check += len(piece)
                if tool_args_chars > self._max_tool_args_chars:
                    return f"tool call arguments exceeded {self._max_tool_args_chars} chars"
                if tool_args_since_check >= 64:
                    tool_args_since_check = 0
                    if _has_repetition_loop(tool_args_tail):
                        return "repetition loop detected in tool call arguments"
                return None

            try:
                for event in stream_response:
                    watchdog.touch()
                    self._check_cancelled()
                    if (
                        self._max_stream_duration_seconds > 0
                        and (time.monotonic() - stream_started_at) > self._max_stream_duration_seconds
                    ):
                        logger.warning(
                            "Aborting model stream early: stream exceeded max duration %.1fs",
                            self._max_stream_duration_seconds,
                        )
                        raise TimeoutError(
                            f"单步模型流式响应超过总时长上限（{int(self._max_stream_duration_seconds)}秒），已自动中止"
                        )
                    usage = getattr(event, "usage", None)
                    if usage:
                        yield NativeStreamDelta(
                            token_usage=_extract_token_usage(usage),
                        )
                    choices = getattr(event, "choices", None)
                    if not choices:
                        continue
                    choice = choices[0]
                    choice_finish = str(getattr(choice, "finish_reason", None) or "").strip() or None
                    delta = getattr(choice, "delta", None)
                    if not delta:
                        if choice_finish:
                            yield NativeStreamDelta(finish_reason=choice_finish)
                        continue
                    caps = self._get_capabilities()
                    reasoning = _extract_delta_reasoning(delta, caps.reasoning_fields)
                    content = getattr(delta, "content", None)
                    tool_call_deltas = self._convert_native_tool_call_deltas(
                        getattr(delta, "tool_calls", None)
                    )

                    if reasoning:
                        cleaned_r = tag_filter.feed(reasoning)
                        if cleaned_r:
                            tripped = _check_reasoning_breaker(cleaned_r)
                            if tripped:
                                logger.warning("Aborting model stream early: %s", tripped)
                                aborted_early = True
                                break
                            yield NativeStreamDelta(reasoning=cleaned_r)

                    if content:
                        rem_r = tag_filter.flush()
                        if rem_r:
                            yield NativeStreamDelta(reasoning=rem_r)
                        inline_r, visible_c = think_splitter.feed(content)
                        if inline_r:
                            tripped = _check_reasoning_breaker(inline_r)
                            if tripped:
                                logger.warning("Aborting model stream early: %s", tripped)
                                aborted_early = True
                                if tool_call_deltas:
                                    yield NativeStreamDelta(tool_calls=tool_call_deltas)
                                break
                            yield NativeStreamDelta(reasoning=inline_r)
                        if visible_c:
                            tripped = _check_content_breaker(visible_c)
                            if tripped:
                                logger.warning("Aborting model stream early: %s", tripped)
                                aborted_early = True
                                if tool_call_deltas:
                                    yield NativeStreamDelta(tool_calls=tool_call_deltas)
                                break
                            yield NativeStreamDelta(
                                content=visible_c,
                                tool_calls=tool_call_deltas,
                            )
                            tool_call_deltas = None

                    if tool_call_deltas:
                        tripped_args = None
                        for tc_delta in tool_call_deltas:
                            if tc_delta.arguments:
                                tripped_args = _check_tool_args_breaker(tc_delta.arguments)
                                if tripped_args:
                                    break
                        if tripped_args:
                            logger.warning("Aborting model stream early: %s", tripped_args)
                            aborted_early = True
                            break
                        rem_r = tag_filter.flush()
                        if rem_r:
                            yield NativeStreamDelta(reasoning=rem_r)
                        yield NativeStreamDelta(tool_calls=tool_call_deltas)

                    if choice_finish:
                        yield NativeStreamDelta(finish_reason=choice_finish)
            except Exception as exc:
                if watchdog.stalled.is_set() and not self._cancelled.is_set():
                    raise TimeoutError(
                        f"模型流式响应空闲超时（连续 {self._stream_stall_timeout_seconds:g} 秒无输出），已自动熔断"
                    ) from exc
                raise

            if watchdog.stalled.is_set() and not self._cancelled.is_set():
                raise TimeoutError(
                    f"模型流式响应空闲超时（连续 {self._stream_stall_timeout_seconds:g} 秒无输出），已自动熔断"
                )

            if aborted_early:
                yield NativeStreamDelta(finish_reason="length")
            else:
                rem_r = tag_filter.flush()
                inline_rem_r, rem_c = think_splitter.flush()
                if rem_r or inline_rem_r or rem_c:
                    yield NativeStreamDelta(
                        reasoning=rem_r + inline_rem_r,
                        content=rem_c,
                    )
        finally:
            watchdog.stop()
            with self._response_lock:
                self._active_responses.pop(id(stream_response), None)
            self._close_response(stream_response)

    def _check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise RuntimeError("模型请求已取消")
        check_model_cancellation()

    @staticmethod
    def _close_response(response) -> None:
        close = getattr(response, "close", None)
        if close:
            with suppress(Exception):
                close()

    def cancel(self) -> None:
        """Close registered HTTP responses without waiting for provider reads."""
        with self._response_lock:
            self._cancelled.set()
            responses = list(self._active_responses.values())
            self._active_responses.clear()
        for response in responses:
            self._close_response(response)

    def _request_completion(self, **kwargs):
        self._check_cancelled()
        return self.client.chat.completions.create(**kwargs)

    def generate(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        self._check_cancelled()
        completion_kwargs = self._prepare_completion_kwargs(
            messages=messages,
            stop_sequences=stop_sequences,
            response_format=response_format,
            tools_to_call_from=tools_to_call_from,
            model=self.model_id,
            custom_role_conversions=self.custom_role_conversions,
            convert_images_to_image_urls=True,
            _for_stream=False,
            **kwargs,
        )
        self._apply_rate_limit()
        response = self._call_with_reasoning_fallback(
            self._request_completion,
            completion_kwargs,
        )
        self._check_cancelled()
        choices = getattr(response, "choices", None)
        if not choices:
            raise RuntimeError("模型返回为空（缺少 choices）")
        message = choices[0].message
        content = message.content
        if content is not None and stop_sequences is not None and not self.supports_stop_parameter:
            content = remove_content_after_stop_sequences(content, stop_sequences)
        usage = getattr(response, "usage", None)
        return ChatMessage(
            role=message.role,
            content=content,
            tool_calls=message.tool_calls,
            raw=response,
            token_usage=_extract_token_usage(usage),
        )

    @staticmethod
    def _convert_tool_call_deltas(tool_calls: Any) -> list[ChatMessageToolCallStreamDelta] | None:
        if not tool_calls:
            return None
        return [
            ChatMessageToolCallStreamDelta(
                index=delta.index,
                id=delta.id,
                type=delta.type,
                function=delta.function,
            )
            for delta in tool_calls
        ]

    def generate_stream(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        self._check_cancelled()
        completion_kwargs = self._prepare_completion_kwargs(
            messages=messages,
            stop_sequences=stop_sequences,
            response_format=response_format,
            tools_to_call_from=tools_to_call_from,
            model=self.model_id,
            custom_role_conversions=self.custom_role_conversions,
            convert_images_to_image_urls=True,
            _for_stream=True,
            **kwargs,
        )
        self._apply_rate_limit()

        stream_kwargs = dict(completion_kwargs)
        stream_kwargs["stream"] = True
        include_usage = True
        stream_response = None
        for _attempt in range(5):
            call_kwargs = dict(stream_kwargs)
            if include_usage:
                call_kwargs["stream_options"] = {"include_usage": True}
            try:
                stream_response = self.retryer(self._request_completion, **call_kwargs)
                break
            except Exception as exc:
                self._check_cancelled()
                msg_low = str(exc).lower()
                is_param_err = _is_unsupported_param_error(exc)
                if not is_param_err and "stream_options" not in msg_low:
                    raise
                if "prompt_cache_key" in stream_kwargs and "prompt_cache_key" in msg_low:
                    stream_kwargs = {k: v for k, v in stream_kwargs.items() if k != "prompt_cache_key"}
                    self._prompt_cache_key_disabled = True
                    logger.warning(
                        "Model '%s' rejected prompt_cache_key (%s); retrying without prompt_cache_key",
                        self.model_id,
                        exc,
                    )
                    continue
                if _has_message_reasoning_content(stream_kwargs) and "reasoning_content" in msg_low:
                    stream_kwargs, removed = _strip_message_reasoning_content(stream_kwargs)
                    if removed:
                        self._reasoning_replay_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning_content in message history (%s); retrying without replay",
                            self.model_id,
                            exc,
                        )
                        continue
                if _has_reasoning_kwargs(stream_kwargs) and (
                    "stream_options" not in msg_low
                    or any(k in msg_low for k in ("thinking", "reasoning", "think", "extra", "chat_template_kwargs"))
                ):
                    stream_kwargs, removed = _strip_reasoning_kwargs(stream_kwargs)
                    if removed:
                        self._reasoning_params_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning parameter (%s); retrying without reasoning params",
                            self.model_id,
                            exc,
                        )
                        continue
                if include_usage:
                    include_usage = False
                    continue
                if _has_reasoning_kwargs(stream_kwargs):
                    stream_kwargs, removed = _strip_reasoning_kwargs(stream_kwargs)
                    if removed:
                        self._reasoning_params_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning parameter (%s); retrying without reasoning params",
                            self.model_id,
                            exc,
                        )
                        continue
                if _has_message_reasoning_content(stream_kwargs):
                    stream_kwargs, removed = _strip_message_reasoning_content(stream_kwargs)
                    if removed:
                        self._reasoning_replay_disabled = True
                        logger.warning(
                            "Model '%s' rejected reasoning_content in message history (%s); retrying without replay",
                            self.model_id,
                            exc,
                        )
                        continue
                if "prompt_cache_key" in stream_kwargs:
                    stream_kwargs = {k: v for k, v in stream_kwargs.items() if k != "prompt_cache_key"}
                    self._prompt_cache_key_disabled = True
                    logger.warning(
                        "Model '%s' rejected prompt_cache_key (%s); retrying without prompt_cache_key",
                        self.model_id,
                        exc,
                    )
                    continue
                raise
        if stream_response is None:
            raise RuntimeError("模型流式请求失败")

        watchdog = _StreamStallWatchdog(
            self._stream_stall_timeout_seconds,
            lambda: self._close_response(stream_response),
        )
        try:
            with self._response_lock:
                self._check_cancelled()
                self._active_responses[id(stream_response)] = stream_response
            watchdog.start()
            in_reasoning = False
            aborted_early = False
            tag_filter = _TagStripFilter()
            stop_filter = _StopSequenceFilter(stop_sequences)
            reasoning_chars = 0
            content_chars = 0
            reasoning_tail = ""
            content_tail = ""
            reasoning_since_check = 0
            content_since_check = 0
            stream_started_at = time.monotonic()

            try:
                for event in stream_response:
                    watchdog.touch()
                    self._check_cancelled()
                    if (
                        self._max_stream_duration_seconds > 0
                        and (time.monotonic() - stream_started_at) > self._max_stream_duration_seconds
                    ):
                        logger.warning(
                            "Aborting model stream early: stream exceeded max duration %.1fs",
                            self._max_stream_duration_seconds,
                        )
                        raise TimeoutError(
                            f"单步模型流式响应超过总时长上限（{int(self._max_stream_duration_seconds)}秒），已自动中止"
                        )
                    usage = getattr(event, "usage", None)
                    if usage:
                        yield ChatMessageStreamDelta(
                            content="",
                            token_usage=_extract_token_usage(usage),
                        )
                    choices = getattr(event, "choices", None)
                    if choices and len(choices) > 0:
                        choice = choices[0]
                        if choice.delta:
                            caps = self._get_capabilities()
                            reasoning = _extract_delta_reasoning(choice.delta, caps.reasoning_fields)
                            content = choice.delta.content
                            tool_call_deltas = self._convert_tool_call_deltas(
                                getattr(choice.delta, "tool_calls", None)
                            )
                            if reasoning:
                                cleaned_reasoning = tag_filter.feed(reasoning)
                                if cleaned_reasoning:
                                    reasoning_chars += len(cleaned_reasoning)
                                    reasoning_tail = (reasoning_tail + cleaned_reasoning)[
                                        -DEFAULT_REPEAT_WINDOW_CHARS:
                                    ]
                                    reasoning_since_check += len(cleaned_reasoning)

                                    tripped_reason = None
                                    if reasoning_chars > self._max_reasoning_chars:
                                        tripped_reason = (
                                            f"reasoning exceeded {self._max_reasoning_chars} chars"
                                        )
                                    elif reasoning_since_check >= 64:
                                        reasoning_since_check = 0
                                        if len(_REASONING_TOOL_CALL_RE.findall(reasoning_tail)) >= 2:
                                            tripped_reason = (
                                                "repeated hallucinated Calling tools block in reasoning"
                                            )
                                        elif _has_repetition_loop(reasoning_tail):
                                            tripped_reason = "repetition loop detected in reasoning"

                                    if tripped_reason:
                                        logger.warning(
                                            "Aborting model stream early: %s", tripped_reason
                                        )
                                        aborted_early = True
                                        break

                                    if not in_reasoning:
                                        yield ChatMessageStreamDelta(content="<think>")
                                        in_reasoning = True
                                    yield ChatMessageStreamDelta(content=cleaned_reasoning)

                            if content:
                                rem_reasoning = tag_filter.flush()
                                if rem_reasoning:
                                    if not in_reasoning:
                                        yield ChatMessageStreamDelta(content="<think>")
                                        in_reasoning = True
                                    yield ChatMessageStreamDelta(content=rem_reasoning)
                                if in_reasoning:
                                    yield ChatMessageStreamDelta(content="</think>")
                                    in_reasoning = False

                                emitted_content, hit_stop = stop_filter.feed(content)
                                if emitted_content:
                                    content_chars += len(emitted_content)
                                    content_tail = (content_tail + emitted_content)[
                                        -DEFAULT_REPEAT_WINDOW_CHARS:
                                    ]
                                    content_since_check += len(emitted_content)

                                    tripped_content = None
                                    if content_chars > self._max_content_chars:
                                        tripped_content = (
                                            f"content exceeded {self._max_content_chars} chars"
                                        )
                                    elif content_since_check >= 64:
                                        content_since_check = 0
                                        if _has_repetition_loop(content_tail):
                                            tripped_content = "repetition loop detected in content"

                                    if tripped_content:
                                        logger.warning(
                                            "Aborting model stream early: %s", tripped_content
                                        )
                                        aborted_early = True
                                        if tool_call_deltas:
                                            yield ChatMessageStreamDelta(
                                                content="",
                                                tool_calls=tool_call_deltas,
                                            )
                                        break

                                    yield ChatMessageStreamDelta(
                                        content=emitted_content,
                                        tool_calls=tool_call_deltas,
                                    )
                                elif tool_call_deltas:
                                    yield ChatMessageStreamDelta(
                                        content="",
                                        tool_calls=tool_call_deltas,
                                    )

                                if hit_stop:
                                    aborted_early = True
                                    break
                            elif tool_call_deltas:
                                rem_reasoning = tag_filter.flush()
                                if rem_reasoning:
                                    if not in_reasoning:
                                        yield ChatMessageStreamDelta(content="<think>")
                                        in_reasoning = True
                                    yield ChatMessageStreamDelta(content=rem_reasoning)
                                if in_reasoning:
                                    yield ChatMessageStreamDelta(content="</think>")
                                    in_reasoning = False
                                yield ChatMessageStreamDelta(
                                    content="",
                                    tool_calls=tool_call_deltas,
                                )
            except Exception as exc:
                if watchdog.stalled.is_set() and not self._cancelled.is_set():
                    raise TimeoutError(
                        f"模型流式响应空闲超时（连续 {self._stream_stall_timeout_seconds:g} 秒无输出），已自动熔断"
                    ) from exc
                raise

            if watchdog.stalled.is_set() and not self._cancelled.is_set():
                raise TimeoutError(
                    f"模型流式响应空闲超时（连续 {self._stream_stall_timeout_seconds:g} 秒无输出），已自动熔断"
                )

            if not aborted_early:
                if in_reasoning:
                    rem_reasoning = tag_filter.flush()
                    if rem_reasoning:
                        yield ChatMessageStreamDelta(content=rem_reasoning)
                    yield ChatMessageStreamDelta(content="</think>")
                    in_reasoning = False
                rem_content = stop_filter.flush()
                if rem_content:
                    yield ChatMessageStreamDelta(content=rem_content)
            elif in_reasoning:
                yield ChatMessageStreamDelta(content="</think>")
        finally:
            watchdog.stop()
            with self._response_lock:
                self._active_responses.pop(id(stream_response), None)
            self._close_response(stream_response)


_FAILOVER_NON_RETRYABLE_CODES = frozenset({400, 422})


def is_failover_eligible_error(exc: BaseException) -> bool:
    """Return True when a model error warrants failing over to a backup model."""
    from .error_classifier import FailoverReason, classify_error

    if isinstance(exc, KeyboardInterrupt):
        return False
    if is_vision_unsupported_error(exc):
        return False
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and status_code in _FAILOVER_NON_RETRYABLE_CODES:
        return False
    classified = classify_error(exc)
    if isinstance(status_code, int) and status_code == 404 and classified.reason != FailoverReason.MODEL_NOT_FOUND:
        return False
    if classified.reason in {
        FailoverReason.CANCELLED,
        FailoverReason.CIRCUIT_BREAKER,
        FailoverReason.CONTEXT_OVERFLOW,
        FailoverReason.MALFORMED_MESSAGES,
    }:
        return False
    return bool(
        classified.should_fallback_model
        or classified.reason
        in {
            FailoverReason.AUTH_INVALID,
            FailoverReason.PERMISSION_DENIED,
            FailoverReason.TIMEOUT,
            FailoverReason.NETWORK_TRANSIENT,
        }
    )


class FallbackModelProxy:
    """Lazy sticky-failover wrapper across a primary model and fallback model factories."""

    def __init__(
        self,
        primary_model: Any,
        fallback_specs: list[tuple[str, Callable[[], Any]]] | None = None,
    ) -> None:
        self.primary_model = primary_model
        self.fallback_specs: list[tuple[str, Callable[[], Any]]] = list(fallback_specs or [])
        self.model_id: str = str(getattr(primary_model, "model_id", "") or "")
        self._owns_client: bool = bool(getattr(primary_model, "_owns_client", False))
        self._lock = threading.Lock()
        self._cancelled = False
        self._active_index = 0
        self._instances: dict[int, Any] = {0: primary_model}

    def _candidate_count(self) -> int:
        return 1 + len(self.fallback_specs)

    def _candidate_name(self, idx: int) -> str:
        if idx == 0:
            return str(getattr(self.primary_model, "model_id", "") or "primary")
        return str(self.fallback_specs[idx - 1][0])

    def _get_or_create(self, idx: int) -> Any:
        with self._lock:
            if self._cancelled:
                raise RuntimeError("模型请求已取消")
            existing = self._instances.get(idx)
            if existing is not None:
                return existing
            if idx == 0:
                return self.primary_model
            _name, factory = self.fallback_specs[idx - 1]
            inst = factory()
            self._instances[idx] = inst
            if getattr(inst, "_owns_client", False):
                self._owns_client = True
            return inst

    def _order_indices(self) -> list[int]:
        with self._lock:
            start = self._active_index
        total = self._candidate_count()
        return [idx for idx in range(start, total)]

    def _promote(self, idx: int) -> None:
        with self._lock:
            self._active_index = idx
            inst = self._instances.get(idx)
            self.model_id = str(getattr(inst, "model_id", None) or self._candidate_name(idx))

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            instances = list(self._instances.values())
        for inst in instances:
            cancel_fn = getattr(inst, "cancel", None)
            if callable(cancel_fn):
                with suppress(Exception):
                    cancel_fn()

    def close(self) -> None:
        with self._lock:
            instances = list(self._instances.values())
            self._instances.clear()
        for inst in instances:
            if getattr(inst, "_owns_client", False):
                client = getattr(inst, "client", None)
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    with suppress(Exception):
                        close_fn()

    def generate_native_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> Iterator[NativeStreamDelta]:
        indices = self._order_indices()
        last_exc: BaseException | None = None
        for pos, idx in enumerate(indices):
            model = self._get_or_create(idx)
            emitted_visible = False
            try:
                if pos > 0:
                    prev_name = self._candidate_name(indices[pos - 1])
                    cur_name = self._candidate_name(idx)
                    reason = str(last_exc or "服务异常")[:120]
                    yield NativeStreamDelta(
                        reasoning=f"⚠️ 模型 [{prev_name}] 暂时不可用（{reason}），已自动切换至备选模型 [{cur_name}] 继续执行。\n"
                    )
                for delta in model.generate_native_stream(
                    messages, tools=tools, tool_choice=tool_choice, **kwargs
                ):
                    if delta.content or delta.tool_calls:
                        emitted_visible = True
                    yield delta
                self._promote(idx)
                return
            except Exception as exc:
                if emitted_visible or pos == len(indices) - 1 or not is_failover_eligible_error(exc):
                    raise
                last_exc = exc
                logger.warning(
                    "Model '%s' failed before visible output (%s); failing over",
                    self._candidate_name(idx),
                    exc,
                )

    def generate_stream(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        indices = self._order_indices()
        for pos, idx in enumerate(indices):
            model = self._get_or_create(idx)
            emitted_visible = False
            try:
                for delta in model.generate_stream(
                    messages,
                    stop_sequences=stop_sequences,
                    response_format=response_format,
                    tools_to_call_from=tools_to_call_from,
                    **kwargs,
                ):
                    delta_content = getattr(delta, "content", None) or ""
                    delta_tools = getattr(delta, "tool_calls", None)
                    if (delta_content and delta_content not in {"<think>", "</think>"}) or delta_tools:
                        emitted_visible = True
                    yield delta
                self._promote(idx)
                return
            except Exception as exc:
                if emitted_visible or pos == len(indices) - 1 or not is_failover_eligible_error(exc):
                    raise
                logger.warning(
                    "Model '%s' failed before visible output (%s); failing over",
                    self._candidate_name(idx),
                    exc,
                )

    def generate_native(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        **kwargs: Any,
    ) -> NativeModelResponse:
        indices = self._order_indices()
        for pos, idx in enumerate(indices):
            model = self._get_or_create(idx)
            try:
                res = model.generate_native(
                    messages, tools=tools, tool_choice=tool_choice, **kwargs
                )
                self._promote(idx)
                return res
            except Exception as exc:
                if pos == len(indices) - 1 or not is_failover_eligible_error(exc):
                    raise
                logger.warning(
                    "Model '%s' failed (%s); failing over",
                    self._candidate_name(idx),
                    exc,
                )
        raise RuntimeError("所有备选模型均不可用")

    def generate(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        indices = self._order_indices()
        for pos, idx in enumerate(indices):
            model = self._get_or_create(idx)
            try:
                res = model.generate(
                    messages,
                    stop_sequences=stop_sequences,
                    response_format=response_format,
                    tools_to_call_from=tools_to_call_from,
                    **kwargs,
                )
                self._promote(idx)
                return res
            except Exception as exc:
                if pos == len(indices) - 1 or not is_failover_eligible_error(exc):
                    raise
                logger.warning(
                    "Model '%s' failed (%s); failing over",
                    self._candidate_name(idx),
                    exc,
                )
        raise RuntimeError("所有备选模型均不可用")

    def __call__(self, messages, **kwargs):
        indices = self._order_indices()
        for pos, idx in enumerate(indices):
            model = self._get_or_create(idx)
            try:
                res = model(messages, **kwargs)
                self._promote(idx)
                return res
            except Exception as exc:
                if pos == len(indices) - 1 or not is_failover_eligible_error(exc):
                    raise
                logger.warning(
                    "Model '%s' failed (%s); failing over",
                    self._candidate_name(idx),
                    exc,
                )
        raise RuntimeError("所有备选模型均不可用")


__all__ = [
    "DEFAULT_MAX_CONTENT_CHARS",
    "DEFAULT_MAX_REASONING_CHARS",
    "DEFAULT_MAX_STREAM_DURATION_SECONDS",
    "DEFAULT_STREAM_STALL_TIMEOUT_SECONDS",
    "FallbackModelProxy",
    "NativeModelResponse",
    "NativeStreamDelta",
    "NativeToolCall",
    "NativeToolCallDelta",
    "OpenAICompatModel",
    "OpenAIServerModel",
    "RobustStreamingOpenAIServerModel",
    "check_model_cancellation",
    "build_reasoning_request_params",
    "is_failover_eligible_error",
    "is_length_finish_reason",
    "normalize_reasoning_effort",
]
