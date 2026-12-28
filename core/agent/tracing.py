"""Fail-open, non-blocking trace exporter for Langfuse and OTLP HTTP/JSON sinks.

Uses Nova Studio's guarded ``httpx2`` client (IP-pinned, no proxy env, no redirects).
Disabled by default when neither an OTLP endpoint nor Langfuse credentials are configured.
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .model_url_guard import UnsafeModelUrlError, create_guarded_httpx_client, validate_model_base_url
from .secret_redaction import redact_secrets
from .security_guardrails import seal_settings_secrets, unseal_settings_secrets
from ..namespace import get_env
from ..runtime_context import runtime_auth_scope

logger = logging.getLogger("tim.agent.tracing")

TRACING_SETTINGS_KEY = "agent.tracing.config"
_MAX_PREVIEW_CHARS = 500
_MAX_QUEUE_SIZE = 256
_HTTP_TIMEOUT_SECONDS = 5.0

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "sk-[REDACTED]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{12,}\b"), r"\1 [REDACTED]"),
    (
        re.compile(r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|password)\s*[:=]\s*['\"]?[^\s,'\";}]{6,}"),
        r"\1=[REDACTED]",
    ),
)


def redact_preview(text: Any, *, max_chars: int = _MAX_PREVIEW_CHARS) -> str:
    """Redact secret patterns via shared redactor and bound string length before exporting traces."""
    raw = str(text or "")
    if not raw:
        return ""
    raw = redact_secrets(raw)
    for pattern, repl in _SECRET_PATTERNS:
        raw = pattern.sub(repl, raw)
    if len(raw) > max_chars:
        return raw[:max_chars] + "…"
    return raw


def _parse_headers(raw: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for pair in str(raw or "").split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        key = k.strip()
        val = v.strip()
        if key and val:
            headers[key] = val
    return headers


def _ns_to_iso(ns: int) -> str:
    dt = datetime.fromtimestamp(max(0, ns) / 1_000_000_000.0, tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _hex_id(seed: str, length: int) -> str:
    clean = re.sub(r"[^0-9a-f]", "", str(seed or "").lower())
    if len(clean) >= length:
        return clean[:length]
    return uuid.uuid5(uuid.NAMESPACE_URL, str(seed or uuid.uuid4().hex)).hex[:length]


@dataclass(frozen=True)
class TracingConfig:
    otlp_endpoint: str = ""
    otlp_headers: dict[str, str] = field(default_factory=dict)
    otlp_service_name: str = "nova-studio"
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    @property
    def otlp_enabled(self) -> bool:
        return bool(self.otlp_endpoint)

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_host and self.langfuse_public_key and self.langfuse_secret_key)

    @property
    def enabled(self) -> bool:
        return self.otlp_enabled or self.langfuse_enabled


class TracingStoredSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    otlp_enabled: bool = False
    otlp_endpoint: str = Field(default="", max_length=1024)
    otlp_service_name: str = Field(default="nova-studio", max_length=128)
    otlp_headers: str = Field(default="", max_length=2048)
    langfuse_enabled: bool = False
    langfuse_host: str = Field(default="", max_length=1024)
    langfuse_public_key: str = Field(default="", max_length=512)
    langfuse_secret_key: str = Field(default="", max_length=512)


def _mask_secret(secret: str) -> str:
    clean = str(secret or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "*" * len(clean)
    return f"{clean[:4]}...{clean[-4:]}"


def _is_masked_secret(raw: str) -> bool:
    clean = str(raw or "").strip()
    return (not clean) or ("..." in clean) or (clean in {"[redacted]", "***"})


def _validate_http_url(url: str, label: str, *, db_path: str | None = None) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(f"{label} 不能包含空白或控制字符")
    parsed = urlsplit(clean)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{label} 必须是有效的 http:// 或 https:// 地址")
    try:
        return validate_model_base_url(clean, db_path=db_path).rstrip("/")
    except UnsafeModelUrlError as exc:
        raise ValueError(f"{label} 未通过安全校验: {exc}") from exc


def _read_raw_tracing_settings(settings_store: Any | None) -> dict[str, Any] | None:
    if settings_store is None or not hasattr(settings_store, "get"):
        return None
    scope = runtime_auth_scope.get()
    raw = None
    try:
        raw = settings_store.get(
            TRACING_SETTINGS_KEY,
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
        )
    except TypeError:
        try:
            raw = settings_store.get(TRACING_SETTINGS_KEY)
        except Exception:
            return None
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    payload = raw["value"] if isinstance(raw.get("value"), dict) else raw
    return dict(payload) if isinstance(payload, dict) else None


def load_tracing_stored_settings(settings_store: Any | None) -> tuple[TracingStoredSettings | None, bool]:
    """Return ``(settings, from_database)`` for persisted tracing configuration."""
    raw = _read_raw_tracing_settings(settings_store)
    if raw is None:
        return None, False
    data = dict(raw)
    secrets_env = data.pop("secrets", None)
    db_path = getattr(settings_store, "path", None) or getattr(settings_store, "db_path", None)
    unsealed = unseal_settings_secrets(
        str(db_path) if db_path else None,
        record_kind="tracing_config",
        record_id="global",
        envelope=secrets_env,
    )
    if "otlp_headers" in unsealed:
        data["otlp_headers"] = str(unsealed.get("otlp_headers") or "")
    if "langfuse_secret_key" in unsealed:
        data["langfuse_secret_key"] = str(unsealed.get("langfuse_secret_key") or "")
    try:
        return TracingStoredSettings.model_validate(data), True
    except Exception:
        return None, False


def _load_env_tracing_config() -> TracingConfig:
    import os

    otlp_endpoint = (
        get_env("NOVA_STUDIO_OTLP_ENDPOINT")
        or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        or ""
    ).strip()
    otlp_headers = _parse_headers(
        get_env("NOVA_STUDIO_OTLP_HEADERS") or os.getenv("OTEL_EXPORTER_OTLP_HEADERS")
    )
    otlp_service = (get_env("NOVA_STUDIO_OTLP_SERVICE_NAME") or "nova-studio").strip() or "nova-studio"

    langfuse_host = (
        get_env("NOVA_STUDIO_LANGFUSE_HOST") or os.getenv("LANGFUSE_HOST") or ""
    ).strip().rstrip("/")
    langfuse_pk = (
        get_env("NOVA_STUDIO_LANGFUSE_PUBLIC_KEY") or os.getenv("LANGFUSE_PUBLIC_KEY") or ""
    ).strip()
    langfuse_sk = (
        get_env("NOVA_STUDIO_LANGFUSE_SECRET_KEY") or os.getenv("LANGFUSE_SECRET_KEY") or ""
    ).strip()

    return TracingConfig(
        otlp_endpoint=otlp_endpoint,
        otlp_headers=otlp_headers,
        otlp_service_name=otlp_service,
        langfuse_host=langfuse_host,
        langfuse_public_key=langfuse_pk,
        langfuse_secret_key=langfuse_sk,
    )


def _stored_to_runtime_config(stored: TracingStoredSettings) -> TracingConfig:
    if not stored.enabled:
        return TracingConfig(otlp_service_name=stored.otlp_service_name or "nova-studio")
    return TracingConfig(
        otlp_endpoint=stored.otlp_endpoint.strip() if stored.otlp_enabled else "",
        otlp_headers=_parse_headers(stored.otlp_headers) if stored.otlp_enabled else {},
        otlp_service_name=(stored.otlp_service_name or "nova-studio").strip() or "nova-studio",
        langfuse_host=stored.langfuse_host.strip().rstrip("/") if stored.langfuse_enabled else "",
        langfuse_public_key=stored.langfuse_public_key.strip() if stored.langfuse_enabled else "",
        langfuse_secret_key=stored.langfuse_secret_key.strip() if stored.langfuse_enabled else "",
    )


def load_tracing_config(settings_store: Any | None = None) -> TracingConfig:
    """Load OTLP / Langfuse exporter config from app_settings, falling back to environment variables."""
    stored, from_db = load_tracing_stored_settings(settings_store)
    if from_db and stored is not None:
        return _stored_to_runtime_config(stored)
    return _load_env_tracing_config()


def save_tracing_config(
    settings_store: Any,
    *,
    enabled: bool,
    otlp_enabled: bool,
    otlp_endpoint: str = "",
    otlp_service_name: str = "nova-studio",
    otlp_headers: str | None = None,
    clear_otlp_headers: bool = False,
    langfuse_enabled: bool,
    langfuse_host: str = "",
    langfuse_public_key: str = "",
    langfuse_secret_key: str | None = None,
    clear_langfuse_secret: bool = False,
    updated_by: str = "admin",
) -> TracingStoredSettings:
    """Validate and persist Langfuse / OTLP tracing configuration in app_settings."""
    existing, _ = load_tracing_stored_settings(settings_store)
    prev = existing or TracingStoredSettings()

    if clear_otlp_headers:
        final_headers = ""
    elif otlp_headers is None or _is_masked_secret(otlp_headers):
        final_headers = prev.otlp_headers
    else:
        final_headers = str(otlp_headers).strip()

    if clear_langfuse_secret:
        final_lf_secret = ""
    elif langfuse_secret_key is None or _is_masked_secret(langfuse_secret_key):
        final_lf_secret = prev.langfuse_secret_key
    else:
        final_lf_secret = str(langfuse_secret_key).strip()

    db_path = getattr(settings_store, "path", None) or getattr(settings_store, "db_path", None)
    clean_db_path = str(db_path) if db_path else None
    clean_otlp_endpoint = _validate_http_url(otlp_endpoint, "OTLP 端点地址", db_path=clean_db_path)
    clean_lf_host = _validate_http_url(langfuse_host, "Langfuse Host 地址", db_path=clean_db_path)
    clean_service = str(otlp_service_name or "nova-studio").strip()[:128] or "nova-studio"
    clean_lf_pk = str(langfuse_public_key or "").strip()[:512]

    if enabled and otlp_enabled and not clean_otlp_endpoint:
        raise ValueError("启用 OTLP 导出时，请填写有效的 OTLP 端点地址")
    if enabled and langfuse_enabled:
        if not clean_lf_host:
            raise ValueError("启用 Langfuse 导出时，请填写 Langfuse Host 地址")
        if not clean_lf_pk or not final_lf_secret:
            raise ValueError("启用 Langfuse 导出时，请填写完整的 Public Key 与 Secret Key")

    saved = TracingStoredSettings(
        enabled=bool(enabled),
        otlp_enabled=bool(otlp_enabled),
        otlp_endpoint=clean_otlp_endpoint,
        otlp_service_name=clean_service,
        otlp_headers=final_headers,
        langfuse_enabled=bool(langfuse_enabled),
        langfuse_host=clean_lf_host,
        langfuse_public_key=clean_lf_pk,
        langfuse_secret_key=final_lf_secret,
    )
    scope = runtime_auth_scope.get()
    stored_payload = saved.model_dump(mode="json")
    if clean_db_path:
        secrets_envelope = (
            seal_settings_secrets(
                clean_db_path,
                record_kind="tracing_config",
                record_id="global",
                secrets_payload={
                    "otlp_headers": final_headers,
                    "langfuse_secret_key": final_lf_secret,
                },
            )
            or {}
        )
        stored_payload["otlp_headers"] = ""
        stored_payload["langfuse_secret_key"] = ""
        stored_payload["secrets"] = secrets_envelope
    try:
        settings_store.set(
            TRACING_SETTINGS_KEY,
            stored_payload,
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            updated_by=updated_by,
        )
    except TypeError:
        settings_store.set(TRACING_SETTINGS_KEY, stored_payload)
    return saved


@dataclass(frozen=True)
class RunTracePayload:
    run_id: str
    bot_id: str
    bot_name: str
    user_id: str
    model: str
    provider: str
    status: str
    started_at_ns: int
    ended_at_ns: int
    input_preview: str = ""
    output_preview: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    tool_spans: list[dict[str, Any]] = field(default_factory=list)
    rag_traces: list[dict[str, Any]] = field(default_factory=list)
    read_only_mode: bool = False
    citation_count: int = 0
    browser_event_count: int = 0
    error: str = ""


def _otlp_attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": redact_preview(value)}}


def build_otlp_payload(trace: RunTracePayload, *, service_name: str = "nova-studio") -> dict[str, Any]:
    """Build an OTLP/HTTP JSON ExportTraceServiceRequest payload for one agent run."""
    trace_id = _hex_id(trace.run_id or f"{trace.bot_id}:{trace.started_at_ns}", 32)
    root_span_id = _hex_id(f"root:{trace.run_id}", 16)
    ended_ns = max(trace.ended_at_ns, trace.started_at_ns)

    metrics = dict(trace.metrics or {})
    root_attrs = [
        _otlp_attr("nova.run_id", trace.run_id),
        _otlp_attr("nova.bot_id", trace.bot_id),
        _otlp_attr("nova.bot_name", trace.bot_name),
        _otlp_attr("enduser.id", trace.user_id),
        _otlp_attr("gen_ai.system", trace.provider or "unknown"),
        _otlp_attr("gen_ai.request.model", trace.model or "unknown"),
        _otlp_attr("gen_ai.usage.input_tokens", int(metrics.get("input_tokens") or 0)),
        _otlp_attr("gen_ai.usage.output_tokens", int(metrics.get("output_tokens") or 0)),
        _otlp_attr("nova.read_only_mode", bool(trace.read_only_mode)),
        _otlp_attr("nova.citation_count", int(trace.citation_count or 0)),
        _otlp_attr("nova.browser_event_count", int(trace.browser_event_count or 0)),
        _otlp_attr("nova.input_preview", trace.input_preview),
        _otlp_attr("nova.output_preview", trace.output_preview),
    ]
    if metrics.get("ttft_ms") is not None:
        root_attrs.append(_otlp_attr("nova.ttft_ms", int(metrics["ttft_ms"])))
    cache_econ = metrics.get("cache_economics")
    if isinstance(cache_econ, dict):
        root_attrs.append(_otlp_attr("nova.cache.divergence_count", int(cache_econ.get("divergence_count") or 0)))
        root_attrs.append(_otlp_attr("nova.cache.estimated_saved_ratio", float(cache_econ.get("estimated_saved_ratio") or 0.0)))
    if trace.error:
        root_attrs.append(_otlp_attr("error.message", trace.error))

    spans: list[dict[str, Any]] = [
        {
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": "agent.run",
            "kind": 1,
            "startTimeUnixNano": str(trace.started_at_ns),
            "endTimeUnixNano": str(ended_ns),
            "attributes": root_attrs,
            "status": {
                "code": 2 if trace.status == "error" else 1,
                **({"message": redact_preview(trace.error)} if trace.status == "error" and trace.error else {}),
            },
        }
    ]

    step_cursor_ns = trace.started_at_ns
    for step_info in metrics.get("steps") or []:
        if not isinstance(step_info, dict):
            continue
        step_num = int(step_info.get("step") or 0)
        llm_ms = max(0, int(step_info.get("llm_ms") or 0))
        tool_ms = max(0, int(step_info.get("tool_ms") or 0))
        step_start = step_cursor_ns
        step_end = step_start + (llm_ms + tool_ms) * 1_000_000
        step_cursor_ns = step_end
        attrs = [
            _otlp_attr("gen_ai.request.model", trace.model or "unknown"),
            _otlp_attr("gen_ai.usage.input_tokens", int(step_info.get("prompt_tokens") or 0)),
            _otlp_attr("gen_ai.usage.output_tokens", int(step_info.get("output_tokens") or 0)),
            _otlp_attr("nova.cached_input_tokens", int(step_info.get("cached_input_tokens") or 0)),
        ]
        if step_info.get("ttft_ms") is not None:
            attrs.append(_otlp_attr("nova.ttft_ms", int(step_info["ttft_ms"])))
        if step_info.get("prefix_diverged_at"):
            attrs.append(_otlp_attr("nova.prefix_diverged_at", str(step_info["prefix_diverged_at"])))
        spans.append(
            {
                "traceId": trace_id,
                "spanId": _hex_id(f"step:{trace.run_id}:{step_num}", 16),
                "parentSpanId": root_span_id,
                "name": f"agent.step.{step_num}",
                "kind": 3,
                "startTimeUnixNano": str(step_start),
                "endTimeUnixNano": str(max(step_end, step_start)),
                "attributes": attrs,
                "status": {"code": 1},
            }
        )

    for idx, tspan in enumerate(trace.tool_spans or []):
        if not isinstance(tspan, dict):
            continue
        call_id = str(tspan.get("call_id") or f"call-{idx}")
        tool_name = str(tspan.get("tool_name") or "tool")
        t_start = int(tspan.get("started_at_ns") or trace.started_at_ns)
        t_end = max(int(tspan.get("ended_at_ns") or t_start), t_start)
        is_err = str(tspan.get("status") or "") == "error"
        t_attrs = [
            _otlp_attr("nova.tool.name", tool_name),
            _otlp_attr("nova.tool.call_id", call_id),
            _otlp_attr("nova.tool.step", int(tspan.get("step") or 0)),
        ]
        if is_err and tspan.get("error_preview"):
            t_attrs.append(_otlp_attr("error.message", tspan["error_preview"]))
        spans.append(
            {
                "traceId": trace_id,
                "spanId": _hex_id(f"tool:{trace.run_id}:{call_id}", 16),
                "parentSpanId": root_span_id,
                "name": f"tool.{tool_name}",
                "kind": 3,
                "startTimeUnixNano": str(t_start),
                "endTimeUnixNano": str(t_end),
                "attributes": t_attrs,
                "status": {
                    "code": 2 if is_err else 1,
                    **({"message": redact_preview(tspan.get("error_preview"))} if is_err and tspan.get("error_preview") else {}),
                },
            }
        )

    for idx, rtrace in enumerate(trace.rag_traces or []):
        if not isinstance(rtrace, dict):
            continue
        r_start = int(rtrace.get("started_at_ns") or trace.started_at_ns)
        r_end = max(int(rtrace.get("ended_at_ns") or r_start), r_start)
        r_attrs = [
            _otlp_attr("nova.rag.backend", str(rtrace.get("backend") or "unknown")),
            _otlp_attr("nova.rag.mode", str(rtrace.get("mode") or "bm25")),
            _otlp_attr("nova.rag.result_count", int(rtrace.get("result_count") or 0)),
            _otlp_attr("nova.rag.elapsed_ms", float(rtrace.get("elapsed_ms") or 0.0)),
            _otlp_attr("nova.rag.query_preview", str(rtrace.get("query_preview") or "")),
        ]
        spans.append(
            {
                "traceId": trace_id,
                "spanId": _hex_id(f"rag:{trace.run_id}:{idx}", 16),
                "parentSpanId": root_span_id,
                "name": "rag.search",
                "kind": 3,
                "startTimeUnixNano": str(r_start),
                "endTimeUnixNano": str(r_end),
                "attributes": r_attrs,
                "status": {"code": 1},
            }
        )

    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _otlp_attr("service.name", service_name),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "nova-studio.agent"},
                        "spans": spans,
                    }
                ],
            }
        ]
    }


def build_langfuse_batch_payload(trace: RunTracePayload) -> dict[str, Any]:
    """Build a Langfuse ``/api/public/ingestion`` batch payload for one agent run."""
    trace_id = trace.run_id or f"run-{uuid.uuid4().hex}"
    now_iso = _ns_to_iso(max(trace.ended_at_ns, trace.started_at_ns))
    metrics = dict(trace.metrics or {})

    batch: list[dict[str, Any]] = [
        {
            "id": f"evt-trace-{uuid.uuid4().hex[:16]}",
            "type": "trace-create",
            "timestamp": now_iso,
            "body": {
                "id": trace_id,
                "name": f"agent.run:{trace.bot_id}",
                "userId": trace.user_id or "anonymous",
                "timestamp": _ns_to_iso(trace.started_at_ns),
                "input": redact_preview(trace.input_preview),
                "output": redact_preview(trace.output_preview),
                "metadata": {
                    "bot_id": trace.bot_id,
                    "bot_name": trace.bot_name,
                    "provider": trace.provider,
                    "model": trace.model,
                    "status": trace.status,
                    "read_only_mode": bool(trace.read_only_mode),
                    "citation_count": int(trace.citation_count or 0),
                    "browser_event_count": int(trace.browser_event_count or 0),
                    "elapsed_seconds": metrics.get("elapsed_seconds"),
                    "ttft_ms": metrics.get("ttft_ms"),
                    **(
                        {"cache_economics": dict(metrics["cache_economics"])}
                        if isinstance(metrics.get("cache_economics"), dict)
                        else {}
                    ),
                    **({"error": redact_preview(trace.error)} if trace.error else {}),
                },
            },
        }
    ]

    step_cursor_ns = trace.started_at_ns
    for step_info in metrics.get("steps") or []:
        if not isinstance(step_info, dict):
            continue
        step_num = int(step_info.get("step") or 0)
        llm_ms = max(0, int(step_info.get("llm_ms") or 0))
        s_start = step_cursor_ns
        s_end = s_start + llm_ms * 1_000_000
        step_cursor_ns = s_end + max(0, int(step_info.get("tool_ms") or 0)) * 1_000_000
        prompt_tokens = int(step_info.get("prompt_tokens") or 0)
        output_tokens = int(step_info.get("output_tokens") or 0)
        batch.append(
            {
                "id": f"evt-gen-{uuid.uuid4().hex[:16]}",
                "type": "generation-create",
                "timestamp": now_iso,
                "body": {
                    "id": f"{trace_id}:step:{step_num}",
                    "traceId": trace_id,
                    "name": f"agent.step.{step_num}",
                    "model": trace.model or "unknown",
                    "startTime": _ns_to_iso(s_start),
                    "endTime": _ns_to_iso(s_end),
                    "usage": {
                        "input": prompt_tokens,
                        "output": output_tokens,
                        "total": prompt_tokens + output_tokens,
                    },
                    "metadata": {
                        "ttft_ms": step_info.get("ttft_ms"),
                        "cached_input_tokens": int(step_info.get("cached_input_tokens") or 0),
                        **(
                            {"prefix_diverged_at": str(step_info["prefix_diverged_at"])}
                            if step_info.get("prefix_diverged_at")
                            else {}
                        ),
                    },
                },
            }
        )

    for idx, tspan in enumerate(trace.tool_spans or []):
        if not isinstance(tspan, dict):
            continue
        call_id = str(tspan.get("call_id") or f"call-{idx}")
        tool_name = str(tspan.get("tool_name") or "tool")
        t_start = int(tspan.get("started_at_ns") or trace.started_at_ns)
        t_end = max(int(tspan.get("ended_at_ns") or t_start), t_start)
        is_err = str(tspan.get("status") or "") == "error"
        batch.append(
            {
                "id": f"evt-span-{uuid.uuid4().hex[:16]}",
                "type": "span-create",
                "timestamp": now_iso,
                "body": {
                    "id": f"{trace_id}:tool:{call_id}",
                    "traceId": trace_id,
                    "name": f"tool.{tool_name}",
                    "startTime": _ns_to_iso(t_start),
                    "endTime": _ns_to_iso(t_end),
                    "level": "ERROR" if is_err else "DEFAULT",
                    **({"statusMessage": redact_preview(tspan.get("error_preview"))} if is_err and tspan.get("error_preview") else {}),
                    "metadata": {
                        "step": int(tspan.get("step") or 0),
                        "call_id": call_id,
                    },
                },
            }
        )

    for idx, rtrace in enumerate(trace.rag_traces or []):
        if not isinstance(rtrace, dict):
            continue
        r_start = int(rtrace.get("started_at_ns") or trace.started_at_ns)
        r_end = max(int(rtrace.get("ended_at_ns") or r_start), r_start)
        batch.append(
            {
                "id": f"evt-rag-{uuid.uuid4().hex[:16]}",
                "type": "span-create",
                "timestamp": now_iso,
                "body": {
                    "id": f"{trace_id}:rag:{idx}",
                    "traceId": trace_id,
                    "name": "rag.search",
                    "startTime": _ns_to_iso(r_start),
                    "endTime": _ns_to_iso(r_end),
                    "metadata": {
                        "backend": str(rtrace.get("backend") or "unknown"),
                        "mode": str(rtrace.get("mode") or "bm25"),
                        "result_count": int(rtrace.get("result_count") or 0),
                        "elapsed_ms": float(rtrace.get("elapsed_ms") or 0.0),
                        "query_preview": redact_preview(rtrace.get("query_preview") or ""),
                    },
                },
            }
        )

    return {"batch": batch}


def build_langfuse_auth_header(public_key: str, secret_key: str) -> str:
    token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _default_post_json(url: str, headers: dict[str, str], body: dict[str, Any]) -> int:
    safe_url = validate_model_base_url(url)
    with create_guarded_httpx_client(timeout=_HTTP_TIMEOUT_SECONDS) as client:
        resp = client.post(
            safe_url,
            headers={"Content-Type": "application/json", **headers},
            json=body,
        )
        return int(resp.status_code)


_STATS_LOCK = threading.Lock()
_STATS = {"enqueued": 0, "exported": 0, "failed": 0, "dropped": 0}


def _bump_stat(name: str, delta: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[name] = int(_STATS.get(name, 0)) + delta


def export_run_trace(
    trace: RunTracePayload,
    *,
    config: TracingConfig | None = None,
    sender: Callable[[str, dict[str, str], dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Synchronously export one trace payload to configured sinks (fail-open)."""
    cfg = config or load_tracing_config()
    post = sender or _default_post_json
    results: dict[str, Any] = {}

    if cfg.otlp_enabled:
        try:
            payload = build_otlp_payload(trace, service_name=cfg.otlp_service_name)
            status = post(cfg.otlp_endpoint, dict(cfg.otlp_headers), payload)
            results["otlp"] = {"ok": 200 <= status < 300, "status": status}
            if 200 <= status < 300:
                _bump_stat("exported")
            else:
                _bump_stat("failed")
        except Exception as exc:
            _bump_stat("failed")
            logger.debug("OTLP trace export failed (ignored): %s", exc)
            results["otlp"] = {"ok": False, "error": str(exc)[:200]}

    if cfg.langfuse_enabled:
        try:
            url = f"{cfg.langfuse_host.rstrip('/')}/api/public/ingestion"
            headers = {"Authorization": build_langfuse_auth_header(cfg.langfuse_public_key, cfg.langfuse_secret_key)}
            payload = build_langfuse_batch_payload(trace)
            status = post(url, headers, payload)
            results["langfuse"] = {"ok": 200 <= status < 300, "status": status}
            if 200 <= status < 300:
                _bump_stat("exported")
            else:
                _bump_stat("failed")
        except Exception as exc:
            _bump_stat("failed")
            logger.debug("Langfuse trace export failed (ignored): %s", exc)
            results["langfuse"] = {"ok": False, "error": str(exc)[:200]}

    return results


_QUEUE: queue.Queue[tuple[RunTracePayload, TracingConfig]] = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
_WORKER_LOCK = threading.Lock()
_WORKER_STARTED = False


def _worker_loop() -> None:
    while True:
        item, cfg = _QUEUE.get()
        try:
            export_run_trace(item, config=cfg)
        except Exception as exc:
            _bump_stat("failed")
            logger.debug("Trace worker unexpected error (ignored): %s", exc)
        finally:
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER_STARTED
    if _WORKER_STARTED:
        return
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        threading.Thread(target=_worker_loop, daemon=True, name="NovaTraceExporter").start()
        _WORKER_STARTED = True


def emit_run_trace(trace: RunTracePayload, *, settings_store: Any | None = None) -> bool:
    """Enqueue a trace for async background export; returns False immediately if disabled."""
    cfg = load_tracing_config(settings_store)
    if not cfg.enabled:
        return False
    _ensure_worker()
    try:
        _QUEUE.put_nowait((trace, cfg))
        _bump_stat("enqueued")
        return True
    except queue.Full:
        _bump_stat("dropped")
        return False


def test_tracing_connection(
    config: TracingConfig,
    *,
    sender: Callable[[str, dict[str, str], dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Send a synthetic ping trace to configured sinks and return per-sink connectivity results."""
    if not config.enabled:
        return {
            "ok": False,
            "latency_ms": 0,
            "results": {},
            "error": "请先至少启用并填写一个导出目标（OTLP 或 Langfuse）",
        }
    now_ns = time.time_ns()
    ping = RunTracePayload(
        run_id=f"ping-{uuid.uuid4().hex[:16]}",
        bot_id="tracing_probe",
        bot_name="Nova Studio 连通性测试",
        user_id="admin",
        model="probe",
        provider="nova-studio",
        status="success",
        started_at_ns=now_ns - 10_000_000,
        ended_at_ns=now_ns,
        input_preview="tracing connectivity probe",
        output_preview="ok",
    )
    started = time.monotonic()
    results = export_run_trace(ping, config=config, sender=sender)
    latency_ms = int((time.monotonic() - started) * 1000)
    ok = bool(results) and all(bool(item.get("ok")) for item in results.values())
    errors = [
        f"{name}: {item.get('error') or 'HTTP ' + str(item.get('status') or '')}"
        for name, item in results.items()
        if not item.get("ok")
    ]
    return {
        "ok": ok,
        "latency_ms": latency_ms,
        "results": results,
        "error": "; ".join(errors) if errors else None,
    }


def get_tracing_status(settings_store: Any | None = None) -> dict[str, Any]:
    """Return non-sensitive exporter configuration status, masked form values, and delivery counters."""
    stored, from_db = load_tracing_stored_settings(settings_store)
    if from_db and stored is not None:
        cfg = _stored_to_runtime_config(stored)
        source = "database"
        config_view = {
            "enabled": bool(stored.enabled),
            "otlp_enabled": bool(stored.otlp_enabled),
            "otlp_endpoint": stored.otlp_endpoint,
            "otlp_service_name": stored.otlp_service_name or "nova-studio",
            "otlp_headers_configured": bool(stored.otlp_headers),
            "langfuse_enabled": bool(stored.langfuse_enabled),
            "langfuse_host": stored.langfuse_host,
            "langfuse_public_key": stored.langfuse_public_key,
            "langfuse_secret_key_masked": _mask_secret(stored.langfuse_secret_key),
            "has_langfuse_secret_key": bool(stored.langfuse_secret_key),
        }
    else:
        cfg = _load_env_tracing_config()
        source = "environment" if cfg.enabled else "none"
        config_view = {
            "enabled": cfg.enabled,
            "otlp_enabled": cfg.otlp_enabled,
            "otlp_endpoint": cfg.otlp_endpoint,
            "otlp_service_name": cfg.otlp_service_name or "nova-studio",
            "otlp_headers_configured": bool(cfg.otlp_headers),
            "langfuse_enabled": cfg.langfuse_enabled,
            "langfuse_host": cfg.langfuse_host,
            "langfuse_public_key": cfg.langfuse_public_key,
            "langfuse_secret_key_masked": _mask_secret(cfg.langfuse_secret_key),
            "has_langfuse_secret_key": bool(cfg.langfuse_secret_key),
        }
    with _STATS_LOCK:
        stats = dict(_STATS)
    return {
        "enabled": cfg.enabled,
        "source": source,
        "config": config_view,
        "otlp": {
            "enabled": cfg.otlp_enabled,
            "endpoint": cfg.otlp_endpoint,
            "service_name": cfg.otlp_service_name,
            "headers_configured": bool(cfg.otlp_headers),
        },
        "langfuse": {
            "enabled": cfg.langfuse_enabled,
            "host": cfg.langfuse_host,
            "credentials_configured": bool(cfg.langfuse_public_key and cfg.langfuse_secret_key),
        },
        "stats": stats,
        "queue_depth": _QUEUE.qsize(),
    }


__all__ = [
    "TRACING_SETTINGS_KEY",
    "RunTracePayload",
    "TracingConfig",
    "TracingStoredSettings",
    "build_langfuse_auth_header",
    "build_langfuse_batch_payload",
    "build_otlp_payload",
    "emit_run_trace",
    "export_run_trace",
    "get_tracing_status",
    "load_tracing_config",
    "load_tracing_stored_settings",
    "redact_preview",
    "save_tracing_config",
    "test_tracing_connection",
]
