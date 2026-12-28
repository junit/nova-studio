"""Shared base class and SSE framing helpers for native LLM wire protocols."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import suppress
from copy import deepcopy
from typing import Any

import httpx2

from ..llm_types import (
    ChatMessage,
    ChatMessageStreamDelta,
    ChatMessageToolCallStreamDelta,
    TokenUsage,
)
from ..model_catalog import normalize_reasoning_effort
from ..model_streaming import (
    DEFAULT_MAX_CONTENT_CHARS,
    DEFAULT_MAX_REASONING_CHARS,
    DEFAULT_MAX_STREAM_DURATION_SECONDS,
    DEFAULT_MAX_TOOL_ARGS_CHARS,
    NativeModelResponse,
    NativeStreamDelta,
    _StreamStallWatchdog,
    _has_repetition_loop,
    _resolve_default_max_stream_duration,
    _resolve_default_stall_timeout,
    check_model_cancellation,
)
from ..native_agent import tool_to_openai_schema

logger = logging.getLogger("tim.agent.protocols")

VALID_CACHE_RETENTIONS = frozenset({"none", "short", "long"})


def normalize_cache_retention(value: str | None) -> str:
    """Normalize cache retention mode to ``none`` / ``short`` / ``long``."""
    raw = str(value or "").strip().lower()
    if raw in VALID_CACHE_RETENTIONS:
        return raw
    return "short"


_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504, 529})
_THINKING_REJECTION_RE = re.compile(
    r"\bthinking\b|\breasoning\b|budget_tokens|thinkingconfig|thinking_config|output_config|\beffort\b|interleaved-thinking",
    re.IGNORECASE,
)
_CACHE_CONTROL_REJECTION_RE = re.compile(
    r"cache_control|prompt.?cache|prompt_cache_retention|ephemeral|\bttl\b.*cache|cache.*\bttl\b|invalid.*ttl|extra inputs are not permitted.*cache|unknown (?:field|parameter).*cache",
    re.IGNORECASE,
)
_MAX_CACHE_FALLBACK_ENTRIES = 256
_CACHE_FALLBACK_LOCK = threading.Lock()
_CACHE_CONTROL_UNSUPPORTED_ENDPOINTS: dict[tuple[str, str], float] = {}
_EXTENDED_TTL_UNSUPPORTED_ENDPOINTS: dict[tuple[str, str], float] = {}


def _is_thinking_param_rejection(status_code: int, body: str) -> bool:
    return int(status_code) == 400 and bool(_THINKING_REJECTION_RE.search(str(body or "")))


def _is_cache_control_rejection(status_code: int, body: str) -> bool:
    if int(status_code) not in (200, 400, 422):
        return False
    return bool(_CACHE_CONTROL_REJECTION_RE.search(str(body or "")))


def _endpoint_cache_key(api_base: str, model_id: str) -> tuple[str, str]:
    return (str(api_base or "").strip().rstrip("/").lower(), str(model_id or "").strip().lower())


def is_cache_control_unsupported(api_base: str, model_id: str) -> bool:
    key = _endpoint_cache_key(api_base, model_id)
    if not key[0] and not key[1]:
        return False
    with _CACHE_FALLBACK_LOCK:
        return key in _CACHE_CONTROL_UNSUPPORTED_ENDPOINTS


def mark_cache_control_unsupported(api_base: str, model_id: str) -> None:
    key = _endpoint_cache_key(api_base, model_id)
    if not key[0] and not key[1]:
        return
    with _CACHE_FALLBACK_LOCK:
        if key not in _CACHE_CONTROL_UNSUPPORTED_ENDPOINTS and len(_CACHE_CONTROL_UNSUPPORTED_ENDPOINTS) >= _MAX_CACHE_FALLBACK_ENTRIES:
            oldest = min(_CACHE_CONTROL_UNSUPPORTED_ENDPOINTS, key=_CACHE_CONTROL_UNSUPPORTED_ENDPOINTS.get)
            _CACHE_CONTROL_UNSUPPORTED_ENDPOINTS.pop(oldest, None)
        _CACHE_CONTROL_UNSUPPORTED_ENDPOINTS[key] = time.time()


def clear_extended_ttl_fallback_cache() -> None:
    with _CACHE_FALLBACK_LOCK:
        _EXTENDED_TTL_UNSUPPORTED_ENDPOINTS.clear()


def is_extended_ttl_unsupported(api_base: str, model_id: str) -> bool:
    key = _endpoint_cache_key(api_base, model_id)
    if not key[0] and not key[1]:
        return False
    with _CACHE_FALLBACK_LOCK:
        return key in _EXTENDED_TTL_UNSUPPORTED_ENDPOINTS


def mark_extended_ttl_unsupported(api_base: str, model_id: str) -> None:
    key = _endpoint_cache_key(api_base, model_id)
    if not key[0] and not key[1]:
        return
    with _CACHE_FALLBACK_LOCK:
        if (
            key not in _EXTENDED_TTL_UNSUPPORTED_ENDPOINTS
            and len(_EXTENDED_TTL_UNSUPPORTED_ENDPOINTS) >= _MAX_CACHE_FALLBACK_ENTRIES
        ):
            oldest = min(_EXTENDED_TTL_UNSUPPORTED_ENDPOINTS, key=_EXTENDED_TTL_UNSUPPORTED_ENDPOINTS.get)
            _EXTENDED_TTL_UNSUPPORTED_ENDPOINTS.pop(oldest, None)
        _EXTENDED_TTL_UNSUPPORTED_ENDPOINTS[key] = time.time()


def clear_cache_control_fallback_cache() -> None:
    with _CACHE_FALLBACK_LOCK:
        _CACHE_CONTROL_UNSUPPORTED_ENDPOINTS.clear()
        _EXTENDED_TTL_UNSUPPORTED_ENDPOINTS.clear()


def strip_extended_cache_ttl_inplace(obj: Any) -> bool:
    """Remove extended cache TTL fields (``cache_control.ttl`` & ``prompt_cache_retention``)."""
    removed = False

    def _walk(node: Any, *, is_root: bool = False) -> None:
        nonlocal removed
        if isinstance(node, dict):
            if is_root and "prompt_cache_retention" in node:
                node.pop("prompt_cache_retention", None)
                removed = True
            cc = node.get("cache_control")
            if isinstance(cc, dict) and "ttl" in cc:
                cc.pop("ttl", None)
                removed = True
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj, is_root=True)
    return removed


def strip_cache_control_inplace(obj: Any) -> bool:
    """Recursively remove ``cache_control`` keys from request payload dicts in place."""
    removed = False
    if isinstance(obj, dict):
        if "cache_control" in obj:
            obj.pop("cache_control", None)
            removed = True
        for val in obj.values():
            if strip_cache_control_inplace(val):
                removed = True
    elif isinstance(obj, list):
        for item in obj:
            if strip_cache_control_inplace(item):
                removed = True
    return removed


class StreamEarlyError(RuntimeError):
    """Protocol-level error emitted on an HTTP 200 SSE stream before any output delta."""

    def __init__(self, message: str, *, error_type: str = "") -> None:
        self.error_type = str(error_type or "")
        super().__init__(message)


def _parse_retry_after(response: Any) -> float | None:
    headers = getattr(response, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        if val >= 0:
            return min(5.0, val)
    except (TypeError, ValueError):
        return None
    return None


class NativeProtocolHTTPError(RuntimeError):
    """HTTP error raised by a native protocol endpoint with status code attached."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = int(status_code)
        super().__init__(message)


def iter_sse_events(response: Any) -> Iterator[tuple[str, str]]:
    """Yield ``(event_name, data_payload)`` pairs from an SSE ``httpx2`` response."""
    event_name = ""
    data_lines: list[str] = []

    for raw_line in response.iter_lines():
        if isinstance(raw_line, bytes):
            line = raw_line.decode("utf-8", errors="replace")
        else:
            line = str(raw_line)

        if not line:
            if data_lines:
                payload = "\n".join(data_lines)
                if payload != "[DONE]":
                    yield event_name or "message", payload
                event_name = ""
                data_lines = []
            continue

        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))

    if data_lines:
        payload = "\n".join(data_lines)
        if payload != "[DONE]":
            yield event_name or "message", payload


def _extract_error_body(response: Any) -> str:
    try:
        text = response.text or ""
    except Exception:
        try:
            text = response.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
    return text.strip()[:600]


def _normalize_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not tools:
        return []
    out: list[dict[str, Any]] = []
    for item in tools:
        if isinstance(item, dict) and item.get("type") == "function" and isinstance(item.get("function"), dict):
            out.append(item)
        else:
            out.append(tool_to_openai_schema(item))
    return out


class BaseNativeProtocolModel(ABC):
    """Base HTTP/SSE client matching ``RobustStreamingOpenAIServerModel`` contract."""

    def __init__(
        self,
        *,
        model_id: str,
        api_base: str,
        api_key: str,
        temperature: float = 0.2,
        provider: str | None = None,
        reasoning_effort: str = "default",
        prompt_cache_key: str = "",
        cache_retention: str = "short",
        http_client: httpx2.Client | None = None,
        stream_stall_timeout_seconds: float | None = None,
        max_stream_duration_seconds: float | None = None,
        max_reasoning_chars: int = DEFAULT_MAX_REASONING_CHARS,
        max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS,
        max_tool_args_chars: int = DEFAULT_MAX_TOOL_ARGS_CHARS,
        max_stream_retries: int = 2,
        requests_per_minute: float | None = None,
    ) -> None:
        self.model_id = str(model_id or "").strip()
        self.api_base = str(api_base or "").strip().rstrip("/")
        self.api_key = str(api_key or "").strip()
        self.temperature = float(temperature)
        self._provider = str(provider or "").strip().lower() or None
        self._reasoning_effort = normalize_reasoning_effort(reasoning_effort)
        self._prompt_cache_key = str(prompt_cache_key or "").strip()[:64]
        self._cache_retention = normalize_cache_retention(cache_retention)
        self._stream_stall_timeout_seconds = (
            _resolve_default_stall_timeout()
            if stream_stall_timeout_seconds is None
            else max(0.0, float(stream_stall_timeout_seconds))
        )
        self._max_stream_duration_seconds = (
            _resolve_default_max_stream_duration()
            if max_stream_duration_seconds is None
            else max(0.0, float(max_stream_duration_seconds))
        )
        self._max_reasoning_chars = int(max_reasoning_chars or 0)
        self._max_content_chars = int(max_content_chars or 0)
        self._max_tool_args_chars = int(max_tool_args_chars or 0)
        self._max_stream_retries = max(0, int(max_stream_retries))
        self._thinking_params_disabled = False
        self._cache_control_disabled = False
        self._extended_ttl_disabled = False
        self.requests_per_minute = requests_per_minute
        self.client: httpx2.Client = http_client or httpx2.Client(timeout=60.0)
        self._owns_client = http_client is None
        self._cancelled = threading.Event()
        self._response_lock = threading.Lock()
        self._active_responses: dict[int, Any] = {}
        self._rate_lock = threading.Lock()
        self._last_request_ts = 0.0

    def _check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise RuntimeError("模型请求已取消")
        check_model_cancellation()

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

    @staticmethod
    def _close_response(response: Any) -> None:
        close = getattr(response, "close", None)
        if callable(close):
            with suppress(Exception):
                close()

    def cancel(self) -> None:
        with self._response_lock:
            self._cancelled.set()
            responses = list(self._active_responses.values())
            self._active_responses.clear()
        for response in responses:
            self._close_response(response)

    def close(self) -> None:
        self.cancel()
        if getattr(self, "_owns_client", False):
            close_fn = getattr(self.client, "close", None)
            if callable(close_fn):
                with suppress(Exception):
                    close_fn()

    def _effective_reasoning_effort(self, override: str | None) -> str:
        if override is not None:
            return normalize_reasoning_effort(override)
        return self._reasoning_effort

    @abstractmethod
    def build_request(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        stream: bool = True,
        reasoning_effort_override: str | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Return ``(url, headers, json_payload)`` for the protocol call."""

    @abstractmethod
    def parse_sse_stream(
        self,
        events: Iterator[tuple[str, str]],
        *,
        on_chunk: Callable[[], None] | None = None,
    ) -> Iterator[NativeStreamDelta]:
        """Convert SSE events into ``NativeStreamDelta`` chunks."""

    @abstractmethod
    def parse_sync_response(self, data: dict[str, Any]) -> NativeModelResponse:
        """Convert non-streaming JSON body into ``NativeModelResponse``."""

    def _strip_thinking_from_request(
        self,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> bool:
        """Strip provider thinking/reasoning fields after an HTTP 400 rejection."""
        del headers, payload
        return False

    def _retry_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            self._check_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def _guard_delta_output(
        self,
        delta: NativeStreamDelta,
        state: dict[str, Any],
    ) -> None:
        if delta.reasoning:
            state["reasoning_chars"] += len(delta.reasoning)
            state["tail_reasoning"] = (state["tail_reasoning"] + delta.reasoning)[-4600:]
            if self._max_reasoning_chars > 0 and state["reasoning_chars"] > self._max_reasoning_chars:
                raise RuntimeError(
                    f"模型思考内容超过单步上限（{self._max_reasoning_chars} 字符），已自动中止"
                )
            if _has_repetition_loop(state["tail_reasoning"]):
                raise RuntimeError("检测到模型思考内容陷入重复循环，已自动熔断")

        if delta.content:
            state["content_chars"] += len(delta.content)
            state["tail_content"] = (state["tail_content"] + delta.content)[-4600:]
            if self._max_content_chars > 0 and state["content_chars"] > self._max_content_chars:
                raise RuntimeError(
                    f"模型回复内容超过单步上限（{self._max_content_chars} 字符），已自动中止"
                )
            if _has_repetition_loop(state["tail_content"]):
                raise RuntimeError("检测到模型回复内容陷入重复循环，已自动熔断")

        if delta.tool_calls:
            for tc in delta.tool_calls:
                if tc.arguments:
                    state["tool_args_chars"] += len(tc.arguments)
            if self._max_tool_args_chars > 0 and state["tool_args_chars"] > self._max_tool_args_chars:
                raise RuntimeError(
                    f"模型工具调用参数超过单步上限（{self._max_tool_args_chars} 字符），已自动中止"
                )

    def _post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        thinking_stripped = False
        cache_control_stripped = False
        extended_ttl_stripped = False
        transient_attempt = 0
        req_headers = dict(headers)
        req_payload = deepcopy(payload)
        if self._cache_control_disabled or is_cache_control_unsupported(self.api_base, self.model_id):
            if strip_cache_control_inplace(req_payload):
                cache_control_stripped = True
        elif self._extended_ttl_disabled or is_extended_ttl_unsupported(self.api_base, self.model_id):
            if strip_extended_cache_ttl_inplace(req_payload):
                extended_ttl_stripped = True
        while True:
            self._check_cancelled()
            try:
                response = self.client.post(url, headers=req_headers, json=req_payload)
            except Exception as exc:
                last_exc = exc
                if transient_attempt < self._max_stream_retries:
                    delay = min(2.0, 0.3 * (2 ** transient_attempt))
                    transient_attempt += 1
                    self._retry_sleep(delay)
                    continue
                raise
            if response.status_code >= 400:
                detail = _extract_error_body(response)
                err = NativeProtocolHTTPError(
                    response.status_code,
                    f"HTTP {response.status_code}: {detail or 'request failed'}",
                )
                if (
                    not extended_ttl_stripped
                    and _is_cache_control_rejection(response.status_code, detail)
                    and strip_extended_cache_ttl_inplace(req_payload)
                ):
                    extended_ttl_stripped = True
                    self._extended_ttl_disabled = True
                    mark_extended_ttl_unsupported(self.api_base, self.model_id)
                    logger.warning(
                        "Model '%s' rejected extended cache TTL (%s); retrying with standard cache TTL",
                        self.model_id,
                        detail[:200],
                    )
                    continue
                if (
                    not cache_control_stripped
                    and _is_cache_control_rejection(response.status_code, detail)
                    and strip_cache_control_inplace(req_payload)
                ):
                    cache_control_stripped = True
                    self._cache_control_disabled = True
                    mark_cache_control_unsupported(self.api_base, self.model_id)
                    logger.warning(
                        "Model '%s' rejected cache_control (%s); retrying without cache_control",
                        self.model_id,
                        detail[:200],
                    )
                    continue
                if (
                    not thinking_stripped
                    and _is_thinking_param_rejection(response.status_code, detail)
                    and self._strip_thinking_from_request(req_headers, req_payload)
                ):
                    thinking_stripped = True
                    self._thinking_params_disabled = True
                    logger.warning(
                        "Model '%s' rejected thinking parameters (%s); retrying without thinking params",
                        self.model_id,
                        detail[:200],
                    )
                    continue
                if (
                    transient_attempt < self._max_stream_retries
                    and response.status_code in _TRANSIENT_HTTP_CODES
                ):
                    last_exc = err
                    retry_after = _parse_retry_after(response)
                    delay = (
                        retry_after
                        if retry_after is not None
                        else min(2.0, 0.3 * (2 ** transient_attempt))
                    )
                    transient_attempt += 1
                    self._retry_sleep(delay)
                    continue
                raise err
            return response.json()
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("模型请求失败")

    def generate_native(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        reasoning_effort_override: str | None = None,
        **kwargs: Any,
    ) -> NativeModelResponse:
        del kwargs
        self._check_cancelled()
        url, headers, payload = self.build_request(
            messages,
            tools=_normalize_tools(tools),
            tool_choice=tool_choice,
            stream=False,
            reasoning_effort_override=reasoning_effort_override,
        )
        self._apply_rate_limit()
        data = self._post_json(url, headers, payload)
        self._check_cancelled()
        return self.parse_sync_response(data)

    def generate_native_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        reasoning_effort_override: str | None = None,
        **kwargs: Any,
    ) -> Iterator[NativeStreamDelta]:
        del kwargs
        self._check_cancelled()
        url, headers, payload = self.build_request(
            messages,
            tools=_normalize_tools(tools),
            tool_choice=tool_choice,
            stream=True,
            reasoning_effort_override=reasoning_effort_override,
        )
        self._apply_rate_limit()

        req_headers = dict(headers)
        req_payload = deepcopy(payload)
        transient_attempt = 0
        thinking_stripped = False
        cache_control_stripped = False
        extended_ttl_stripped = False
        if self._cache_control_disabled or is_cache_control_unsupported(self.api_base, self.model_id):
            if strip_cache_control_inplace(req_payload):
                cache_control_stripped = True
        elif self._extended_ttl_disabled or is_extended_ttl_unsupported(self.api_base, self.model_id):
            if strip_extended_cache_ttl_inplace(req_payload):
                extended_ttl_stripped = True

        while True:
            self._check_cancelled()
            stream_started_at = time.monotonic()
            yielded_any = False
            guard_state: dict[str, Any] = {
                "reasoning_chars": 0,
                "content_chars": 0,
                "tool_args_chars": 0,
                "tail_reasoning": "",
                "tail_content": "",
            }
            retry_delay: float | None = None
            retry_without_thinking = False
            retry_without_cache_control = False

            try:
                with self.client.stream("POST", url, headers=req_headers, json=req_payload) as response:
                    if response.status_code >= 400:
                        detail = _extract_error_body(response)
                        if (
                            not extended_ttl_stripped
                            and _is_cache_control_rejection(response.status_code, detail)
                            and strip_extended_cache_ttl_inplace(req_payload)
                        ):
                            extended_ttl_stripped = True
                            self._extended_ttl_disabled = True
                            mark_extended_ttl_unsupported(self.api_base, self.model_id)
                            retry_without_cache_control = True
                            logger.warning(
                                "Model '%s' rejected extended cache TTL on stream (%s); retrying with standard cache TTL",
                                self.model_id,
                                detail[:200],
                            )
                        elif (
                            not cache_control_stripped
                            and _is_cache_control_rejection(response.status_code, detail)
                            and strip_cache_control_inplace(req_payload)
                        ):
                            cache_control_stripped = True
                            self._cache_control_disabled = True
                            mark_cache_control_unsupported(self.api_base, self.model_id)
                            retry_without_cache_control = True
                            logger.warning(
                                "Model '%s' rejected cache_control on stream (%s); retrying without cache_control",
                                self.model_id,
                                detail[:200],
                            )
                        elif (
                            not thinking_stripped
                            and _is_thinking_param_rejection(response.status_code, detail)
                            and self._strip_thinking_from_request(req_headers, req_payload)
                        ):
                            thinking_stripped = True
                            self._thinking_params_disabled = True
                            retry_without_thinking = True
                            logger.warning(
                                "Model '%s' rejected thinking parameters on stream (%s); retrying without thinking params",
                                self.model_id,
                                detail[:200],
                            )
                        elif (
                            response.status_code in _TRANSIENT_HTTP_CODES
                            and transient_attempt < self._max_stream_retries
                        ):
                            retry_after = _parse_retry_after(response)
                            retry_delay = (
                                retry_after
                                if retry_after is not None
                                else min(2.0, 0.3 * (2 ** transient_attempt))
                            )
                            transient_attempt += 1
                        else:
                            raise NativeProtocolHTTPError(
                                response.status_code,
                                f"HTTP {response.status_code}: {detail or 'stream request failed'}",
                            )
                    else:
                        watchdog = _StreamStallWatchdog(
                            self._stream_stall_timeout_seconds,
                            lambda: self._close_response(response),
                        )
                        with self._response_lock:
                            self._check_cancelled()
                            self._active_responses[id(response)] = response
                        watchdog.start()
                        try:
                            def _touch_and_guard() -> None:
                                watchdog.touch()
                                self._check_cancelled()
                                if (
                                    self._max_stream_duration_seconds > 0
                                    and (time.monotonic() - stream_started_at) > self._max_stream_duration_seconds
                                ):
                                    raise TimeoutError(
                                        f"单步模型流式响应超过总时长上限（{int(self._max_stream_duration_seconds)}秒），已自动中止"
                                    )

                            def _guarded_events() -> Iterator[tuple[str, str]]:
                                for event_name, raw_data in iter_sse_events(response):
                                    _touch_and_guard()
                                    yield event_name, raw_data

                            try:
                                for delta in self.parse_sse_stream(_guarded_events(), on_chunk=_touch_and_guard):
                                    self._guard_delta_output(delta, guard_state)
                                    yielded_any = True
                                    yield delta
                            except StreamEarlyError as exc:
                                if not yielded_any:
                                    err_text = str(exc)
                                    if (
                                        not extended_ttl_stripped
                                        and _is_cache_control_rejection(200, err_text)
                                        and strip_extended_cache_ttl_inplace(req_payload)
                                    ):
                                        extended_ttl_stripped = True
                                        self._extended_ttl_disabled = True
                                        mark_extended_ttl_unsupported(self.api_base, self.model_id)
                                        retry_without_cache_control = True
                                        logger.warning(
                                            "Model '%s' rejected extended cache TTL in HTTP 200 SSE (%s); retrying with standard cache TTL",
                                            self.model_id,
                                            err_text[:200],
                                        )
                                    elif (
                                        not cache_control_stripped
                                        and _is_cache_control_rejection(200, err_text)
                                        and strip_cache_control_inplace(req_payload)
                                    ):
                                        cache_control_stripped = True
                                        self._cache_control_disabled = True
                                        mark_cache_control_unsupported(self.api_base, self.model_id)
                                        retry_without_cache_control = True
                                        logger.warning(
                                            "Model '%s' rejected cache_control in HTTP 200 SSE (%s); retrying without cache_control",
                                            self.model_id,
                                            err_text[:200],
                                        )
                                    elif (
                                        not thinking_stripped
                                        and _is_thinking_param_rejection(400, err_text)
                                        and self._strip_thinking_from_request(req_headers, req_payload)
                                    ):
                                        thinking_stripped = True
                                        self._thinking_params_disabled = True
                                        retry_without_thinking = True
                                        logger.warning(
                                            "Model '%s' rejected thinking parameters in HTTP 200 SSE (%s); retrying without thinking params",
                                            self.model_id,
                                            err_text[:200],
                                        )
                                    else:
                                        raise
                                else:
                                    raise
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
                        finally:
                            watchdog.stop()
                            with self._response_lock:
                                self._active_responses.pop(id(response), None)
            except httpx2.TransportError:
                if not yielded_any and transient_attempt < self._max_stream_retries:
                    retry_delay = min(2.0, 0.3 * (2 ** transient_attempt))
                    transient_attempt += 1
                else:
                    raise

            if retry_without_cache_control or retry_without_thinking:
                continue
            if retry_delay is not None:
                self._retry_sleep(retry_delay)
                continue
            return

    def generate_stream(
        self,
        messages: list[Any],
        stop_sequences: list[str] | None = None,
        response_format: Any = None,
        tools_to_call_from: list[Any] | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatMessageStreamDelta]:
        del stop_sequences, response_format
        tool_schemas = _normalize_tools(tools_to_call_from) if tools_to_call_from else None
        for delta in self.generate_native_stream(messages, tools=tool_schemas, **kwargs):
            tc_deltas = (
                [
                    ChatMessageToolCallStreamDelta(
                        index=tc.index,
                        id=tc.id,
                        type="function",
                        function={"name": tc.name, "arguments": tc.arguments},
                    )
                    for tc in delta.tool_calls
                ]
                if delta.tool_calls
                else None
            )
            content = f"<think>{delta.reasoning}</think>{delta.content}" if delta.reasoning else delta.content
            yield ChatMessageStreamDelta(
                content=content,
                tool_calls=tc_deltas,
                token_usage=delta.token_usage,
            )

    def generate(
        self,
        messages: list[Any],
        stop_sequences: list[str] | None = None,
        response_format: Any = None,
        tools_to_call_from: list[Any] | None = None,
        **kwargs: Any,
    ) -> ChatMessage:
        del stop_sequences, response_format
        tool_schemas = _normalize_tools(tools_to_call_from) if tools_to_call_from else None
        resp = self.generate_native(messages, tools=tool_schemas, **kwargs)
        return ChatMessage(
            role="assistant",
            content=resp.content,
            tool_calls=resp.tool_calls or None,
            token_usage=resp.token_usage,
        )

    def __call__(self, messages: list[Any], **kwargs: Any) -> ChatMessage:
        return self.generate(messages, **kwargs)


__all__ = [
    "BaseNativeProtocolModel",
    "NativeProtocolHTTPError",
    "StreamEarlyError",
    "VALID_CACHE_RETENTIONS",
    "clear_cache_control_fallback_cache",
    "clear_extended_ttl_fallback_cache",
    "is_cache_control_unsupported",
    "is_extended_ttl_unsupported",
    "iter_sse_events",
    "mark_cache_control_unsupported",
    "mark_extended_ttl_unsupported",
    "normalize_cache_retention",
    "strip_cache_control_inplace",
    "strip_extended_cache_ttl_inplace",
]
