"""Unified ``FailoverReason`` error classifier for runtime recovery and routing
(inspired by hermes-agent ``agent/error_classifier.py``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

_RETRY_AFTER_HINT_RE = re.compile(r"retry[_ -]?after[=:\s]+(\d+(?:\.\d+)?)", re.IGNORECASE)
_CIRCUIT_BREAKER_RE = re.compile(
    r"repeated_action|circuit[_ -]?breaker|approval_denial|uncertain",
    re.IGNORECASE,
)
_CANCELLED_RE = re.compile(
    r"\b(?:cancelled|canceled|aborted|stop requested|user stopped)\b|已取消|已停止",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"\b(?:429|rate[_ -]?limit|too many requests|quota per minute|tpm|rpm)\b",
    re.IGNORECASE,
)
_OVERLOADED_RE = re.compile(
    r"\b(?:529|overloaded|capacity|temporarily unavailable|server busy)\b",
    re.IGNORECASE,
)
_BILLING_QUOTA_RE = re.compile(
    r"\b(?:402|insufficient[_ -]?quota|quota exceeded|billing|credit balance|payment required)\b",
    re.IGNORECASE,
)
_AUTH_INVALID_RE = re.compile(
    r"\b(?:401|unauthorized|invalid[_ -]?api[_ -]?key|missing[_ -]?api[_ -]?key|authentication|credential)\b",
    re.IGNORECASE,
)
_PERMISSION_DENIED_RE = re.compile(
    r"\b(?:403|forbidden|permission denied|access denied)\b",
    re.IGNORECASE,
)
_MODEL_NOT_FOUND_RE = re.compile(
    r"model.{0,24}(?:not found|does not exist|unavailable)|unknown model|deployment.{0,24}not found",
    re.IGNORECASE,
)
_CONTEXT_OVERFLOW_RE = re.compile(
    r"context[_ -]?length|maximum context|too many tokens|prompt is too long|exceeds.*context",
    re.IGNORECASE,
)
_MALFORMED_MESSAGES_RE = re.compile(
    r"malformed.*message|orphan.*tool|invalid.*messages|tool_use_id|tool_call_id.*missing",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(
    r"\b(?:read timeout|timed out|deadline exceeded|request timeout)\b",
    re.IGNORECASE,
)
_NETWORK_TRANSIENT_RE = re.compile(
    r"connection reset|broken pipe|worker restart|process restart|sigterm|server disconnected|eof occurred|remote protocol error",
    re.IGNORECASE,
)
_SERVER_ERROR_RE = re.compile(
    r"\b(?:500|502|503|504|internal server error|bad gateway|service unavailable|gateway timeout)\b",
    re.IGNORECASE,
)


class FailoverReason(str, Enum):
    RATE_LIMIT = "rate_limit"
    OVERLOADED = "overloaded"
    AUTH_INVALID = "auth_invalid"
    PERMISSION_DENIED = "permission_denied"
    BILLING_QUOTA = "billing_quota"
    MODEL_NOT_FOUND = "model_not_found"
    CONTEXT_OVERFLOW = "context_overflow"
    MALFORMED_MESSAGES = "malformed_messages"
    TIMEOUT = "timeout"
    NETWORK_TRANSIENT = "network_transient"
    SERVER_ERROR = "server_error"
    CIRCUIT_BREAKER = "circuit_breaker"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


_TIMEOUT_EXC_NAMES = frozenset(
    {
        "TimeoutError",
        "TimeoutException",
        "APITimeoutError",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
    }
)
_NETWORK_EXC_NAMES = frozenset(
    {
        "ConnectionResetError",
        "BrokenPipeError",
        "APIConnectionError",
        "ConnectError",
        "RemoteProtocolError",
    }
)
_SERVER_EXC_NAMES = frozenset({"InternalServerError", "ServiceUnavailableError"})


@dataclass(frozen=True)
class ErrorClassification:
    reason: FailoverReason
    retryable: bool
    should_compress: bool
    should_fallback_model: bool
    should_handoff: bool
    retry_after_seconds: float
    summary: str
    retry_after_explicit: bool = False


def _exc_mro_names(error: BaseException | str | None) -> set[str]:
    if not isinstance(error, BaseException):
        return set()
    return {cls.__name__ for cls in type(error).__mro__}


def _extract_status_code(error: BaseException | str | None, explicit: int | None) -> int | None:
    if isinstance(explicit, int):
        return explicit
    if isinstance(error, BaseException):
        code = getattr(error, "status_code", None)
        if code is None:
            resp = getattr(error, "response", None)
            code = getattr(resp, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def _extract_retry_after(
    error: BaseException | str | None,
    text: str,
    explicit: float,
) -> tuple[float, bool]:
    if explicit and float(explicit) > 0:
        return float(explicit), True
    if isinstance(error, BaseException):
        resp = getattr(error, "response", None)
        headers = getattr(resp, "headers", None)
        if headers is not None and hasattr(headers, "items"):
            for key, val in headers.items():
                if str(key).strip().lower() == "retry-after":
                    try:
                        parsed = float(str(val).strip())
                        if parsed > 0:
                            return parsed, True
                    except (TypeError, ValueError):
                        pass
    match = _RETRY_AFTER_HINT_RE.search(text)
    if match:
        try:
            parsed = float(match.group(1))
            if parsed > 0:
                return parsed, True
        except ValueError:
            pass
    return 0.0, False


def classify_error(
    error: BaseException | str | None,
    *,
    status_code: int | None = None,
    retry_after_seconds: float = 0.0,
) -> ErrorClassification:
    """Classify an exception or error message into a structured ``ErrorClassification``."""
    text = str(error or "").strip()
    code = _extract_status_code(error, status_code)
    hint_delay, has_explicit_delay = _extract_retry_after(error, text, retry_after_seconds)
    mro_names = _exc_mro_names(error)

    if _CIRCUIT_BREAKER_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.CIRCUIT_BREAKER,
            retryable=False,
            should_compress=False,
            should_fallback_model=False,
            should_handoff=True,
            retry_after_seconds=0.0,
            summary="触发安全熔断或不确定执行状态，已移交人工决策。",
        )

    if _CANCELLED_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.CANCELLED,
            retryable=False,
            should_compress=False,
            should_fallback_model=False,
            should_handoff=False,
            retry_after_seconds=0.0,
            summary="任务已取消。",
        )

    if code == 429 or "RateLimitError" in mro_names or _RATE_LIMIT_RE.search(text):
        delay = max(1.0, min(300.0, hint_delay or 15.0))
        return ErrorClassification(
            reason=FailoverReason.RATE_LIMIT,
            retryable=True,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=False,
            retry_after_seconds=delay,
            summary=f"命中模型限流，将在 {delay:g} 秒后从安全边界自动续跑。",
            retry_after_explicit=has_explicit_delay,
        )

    if code == 529 or _OVERLOADED_RE.search(text):
        delay = max(1.0, min(300.0, hint_delay or 15.0))
        return ErrorClassification(
            reason=FailoverReason.OVERLOADED,
            retryable=True,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=False,
            retry_after_seconds=delay,
            summary=f"模型服务过载，将在 {delay:g} 秒后从安全边界自动续跑。",
            retry_after_explicit=has_explicit_delay,
        )

    if code == 402 or _BILLING_QUOTA_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.BILLING_QUOTA,
            retryable=False,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=True,
            retry_after_seconds=0.0,
            summary="模型额度或计费异常，请核查配额或切换备选模型。",
        )

    if code == 401 or "AuthenticationError" in mro_names or _AUTH_INVALID_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.AUTH_INVALID,
            retryable=False,
            should_compress=False,
            should_fallback_model=False,
            should_handoff=False,
            retry_after_seconds=0.0,
            summary="认证凭据或模型配置异常，修复配置后可从当前检查点继续。",
        )

    if code == 403 or "PermissionDeniedError" in mro_names or _PERMISSION_DENIED_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.PERMISSION_DENIED,
            retryable=False,
            should_compress=False,
            should_fallback_model=False,
            should_handoff=False,
            retry_after_seconds=0.0,
            summary="权限不足或访问被拒绝，调整授权后可从当前检查点继续。",
        )

    if _MODEL_NOT_FOUND_RE.search(text) or (code == 404 and "model" in text.lower()):
        return ErrorClassification(
            reason=FailoverReason.MODEL_NOT_FOUND,
            retryable=False,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=False,
            retry_after_seconds=0.0,
            summary="目标模型不存在或不可用，请检查模型配置或切换备选模型。",
        )

    if _CONTEXT_OVERFLOW_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.CONTEXT_OVERFLOW,
            retryable=True,
            should_compress=True,
            should_fallback_model=False,
            should_handoff=False,
            retry_after_seconds=0.0,
            summary="上下文超限，压缩修复消息后可继续执行。",
        )

    if _MALFORMED_MESSAGES_RE.search(text):
        return ErrorClassification(
            reason=FailoverReason.MALFORMED_MESSAGES,
            retryable=True,
            should_compress=True,
            should_fallback_model=False,
            should_handoff=False,
            retry_after_seconds=0.0,
            summary="消息结构或工具配对异常，修复消息后可继续执行。",
        )

    if (
        code == 408
        or isinstance(error, TimeoutError)
        or bool(mro_names & _TIMEOUT_EXC_NAMES)
        or _TIMEOUT_RE.search(text)
    ):
        return ErrorClassification(
            reason=FailoverReason.TIMEOUT,
            retryable=True,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=False,
            retry_after_seconds=max(1.0, min(60.0, hint_delay)) if has_explicit_delay else 0.0,
            summary="遇到请求超时，且停在安全边界，可自动恢复。",
            retry_after_explicit=has_explicit_delay,
        )

    if (
        isinstance(error, (ConnectionResetError, BrokenPipeError))
        or bool(mro_names & _NETWORK_EXC_NAMES)
        or _NETWORK_TRANSIENT_RE.search(text)
    ):
        return ErrorClassification(
            reason=FailoverReason.NETWORK_TRANSIENT,
            retryable=True,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=False,
            retry_after_seconds=max(1.0, min(60.0, hint_delay)) if has_explicit_delay else 0.0,
            summary="遇到进程重启或网络中断，且停在安全边界，可自动恢复。",
            retry_after_explicit=has_explicit_delay,
        )

    if (
        (isinstance(code, int) and code in {500, 502, 503, 504})
        or bool(mro_names & _SERVER_EXC_NAMES)
        or _SERVER_ERROR_RE.search(text)
    ):
        return ErrorClassification(
            reason=FailoverReason.SERVER_ERROR,
            retryable=True,
            should_compress=False,
            should_fallback_model=True,
            should_handoff=False,
            retry_after_seconds=max(1.0, min(60.0, hint_delay or 5.0)),
            summary="上游服务临时故障，可重试或回退到备选模型。",
            retry_after_explicit=has_explicit_delay,
        )

    return ErrorClassification(
        reason=FailoverReason.UNKNOWN,
        retryable=False,
        should_compress=False,
        should_fallback_model=False,
        should_handoff=True,
        retry_after_seconds=0.0,
        summary="未知异常，为避免重复副作用已转为人工接手。",
    )


__all__ = [
    "ErrorClassification",
    "FailoverReason",
    "classify_error",
]
