"""Protocol-agnostic core data contracts for multi-cloud and OpenAPI invocation."""

from __future__ import annotations

from contextlib import contextmanager
from contextlib import suppress
from dataclasses import dataclass, field
import json
import math
from typing import Any, Iterator, Literal
from urllib.parse import quote, urlencode

from core.runtime_context import (
    AuthScope,
    runtime_auth_scope,
    runtime_is_admin,
    runtime_is_operator,
    runtime_openapi_env_pins,
    runtime_user_id,
)

REDACTED_VALUE = "<redacted>"

ParamLocation = Literal["path", "query", "header", "cookie", "body"]
BodyMode = Literal["none", "json", "form-data", "urlencoded", "raw", "binary"]
AccessLevel = Literal["read", "write", "high_risk"]
StatusCategory = Literal[
    "success",
    "client_error",
    "server_error",
    "auth_error",
    "rate_limited",
    "network_error",
    "policy_blocked",
    "protocol_error",
]
PayloadKind = Literal["json", "xml", "html", "text", "image", "binary", "empty"]


def _norm_key(name: str) -> str:
    return str(name or "").strip().lower().replace("_", "")


def _coerce_param_value(spec: ParameterSpec, val: Any) -> Any:
    """Coerce flat string/UI values according to declared ParameterSpec type."""
    p_type = (spec.type or "string").strip().lower()
    if p_type in {"number", "int", "integer", "float", "double"}:
        if isinstance(val, str):
            raw = val.strip()
            if not raw:
                return spec.default
            unsigned = raw[1:] if raw[:1] in {"-", "+"} else raw
            with suppress(ValueError, TypeError):
                val = int(raw) if unsigned.isdigit() else float(raw)
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError(f"参数 {spec.name} 必须是有限数值")
        return val
    if p_type in {"boolean", "bool"}:
        if isinstance(val, str):
            return val.strip().lower() in {"true", "1", "yes"}
        return bool(val)
    if p_type in {"list", "array"}:
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                return []
            if stripped.startswith("[") and stripped.endswith("]"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, list):
                        return parsed
                except Exception:
                    pass
                return [item.strip() for item in stripped[1:-1].split(",") if item.strip()]
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return val
    if p_type in {"json", "object", "dict"} and isinstance(val, str):
        try:
            return json.loads(val)
        except (TypeError, json.JSONDecodeError):
            return val
    return val


def _lookup_flat_value(
    spec: ParameterSpec, data: dict[str, Any]
) -> tuple[bool, str | None, Any]:
    """Resolve parameter value from a flat dictionary using exact, alias, or fuzzy matching."""
    if spec.name in data and data[spec.name] is not None:
        return True, spec.name, data[spec.name]
    for alias in spec.aliases:
        if alias in data and data[alias] is not None:
            return True, alias, data[alias]
    target_norm = _norm_key(spec.name)
    if target_norm:
        for key, value in data.items():
            if _norm_key(key) == target_norm and value is not None:
                return True, key, value
    return False, None, None


@dataclass(frozen=True)
class OperationRef:
    """Unique composite identifier for an API operation within a service."""

    service_id: str
    operation_id: str

    def __post_init__(self) -> None:
        sid = str(self.service_id or "").strip().lower()
        oid = str(self.operation_id or "").strip()
        if not sid:
            raise ValueError("service_id 不能为空")
        if not oid:
            raise ValueError("operation_id 不能为空")
        object.__setattr__(self, "service_id", sid)
        object.__setattr__(self, "operation_id", oid)

    @property
    def canonical_id(self) -> str:
        return f"{self.service_id}/{self.operation_id}"


@dataclass(frozen=True)
class ParameterSpec:
    """Single parameter definition scoped to an explicit wire location."""

    name: str
    location: ParamLocation
    type: str = "string"
    required: bool = False
    default: Any = None
    description: str = ""
    enum: tuple[Any, ...] = ()
    format: str = ""
    style: str = ""
    explode: bool | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class BodyVariantSpec:
    """Request body variant for a specific media type and encoding mode."""

    media_type: str
    body_mode: BodyMode
    schema_type: str = "object"
    fields: tuple[ParameterSpec, ...] = ()
    sample: Any = None


@dataclass(frozen=True)
class ResponseSpec:
    """Declared response schema/example metadata for documentation and validation."""

    status_code: str
    description: str = ""
    media_types: tuple[str, ...] = ()
    sample: Any = None


@dataclass(frozen=True)
class OperationSpec:
    """Protocol-agnostic API operation contract with partitioned parameter spaces."""

    ref: OperationRef
    protocol_id: str
    name: str
    description: str = ""
    category: str = ""
    subcategory: str = ""
    path: tuple[str, ...] = ()
    http_method: str = "POST"
    path_template: str = "/"
    path_params: tuple[ParameterSpec, ...] = ()
    query_params: tuple[ParameterSpec, ...] = ()
    header_params: tuple[ParameterSpec, ...] = ()
    cookie_params: tuple[ParameterSpec, ...] = ()
    body_variants: tuple[BodyVariantSpec, ...] = ()
    response_specs: tuple[ResponseSpec, ...] = ()
    access_level: AccessLevel = "write"
    is_destructive: bool = False
    doc_url: str = ""
    summary_fields: tuple[tuple[str, str], ...] = ()
    protocol_meta: dict[str, Any] = field(default_factory=dict)

    def primary_body_variant(self) -> BodyVariantSpec | None:
        if not self.body_variants:
            return None
        return self.body_variants[0]

    def all_parameters(self) -> tuple[ParameterSpec, ...]:
        body_fields = tuple(
            field_spec
            for variant in self.body_variants
            for field_spec in variant.fields
        )
        return (
            *self.path_params,
            *self.query_params,
            *self.header_params,
            *self.cookie_params,
            *body_fields,
        )


@dataclass(frozen=True)
class ProtocolCapabilities:
    """Declarative protocol capability flags consumed by orchestration and UI layers."""

    protocol_id: str
    display_name: str
    provider: str
    transport_kind: Literal["http", "grpc", "graphql", "custom"] = "http"
    credential_scope_mode: Literal["provider_shared", "service_scoped", "hybrid"] = (
        "service_scoped"
    )
    supports_custom_method: bool = False
    supports_path_params: bool = False
    supports_query_params: bool = False
    supports_custom_headers: bool = False
    supports_cookies: bool = False
    body_modes: tuple[str, ...] = ("json",)
    auth_schemes: tuple[str, ...] = ()
    supports_auth_override: bool = False
    supports_response_headers: bool = True
    supports_binary_response: bool = False
    supports_doc_sync: bool = False
    supports_xml: bool = False
    supports_token_exchange: bool = False
    supports_default_params: bool = False
    pagination_style: str = "none"
    lro_style: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "display_name": self.display_name,
            "provider": self.provider,
            "transport_kind": self.transport_kind,
            "credential_scope_mode": self.credential_scope_mode,
            "supports_custom_method": self.supports_custom_method,
            "supports_path_params": self.supports_path_params,
            "supports_query_params": self.supports_query_params,
            "supports_custom_headers": self.supports_custom_headers,
            "supports_cookies": self.supports_cookies,
            "body_modes": list(self.body_modes),
            "auth_schemes": list(self.auth_schemes),
            "supports_auth_override": self.supports_auth_override,
            "supports_response_headers": self.supports_response_headers,
            "supports_binary_response": self.supports_binary_response,
            "supports_doc_sync": self.supports_doc_sync,
            "supports_xml": self.supports_xml,
            "supports_token_exchange": self.supports_token_exchange,
            "supports_default_params": self.supports_default_params,
            "pagination_style": self.pagination_style,
            "lro_style": self.lro_style,
        }


@dataclass(frozen=True)
class ResolvedCredentialProfile:
    """Resolved environment endpoint and decrypted credential snapshot for one invocation."""

    env_id: str
    env_name: str
    env_tag: str = "PROD"
    endpoint: str = ""
    region: str = ""
    auth_scheme: str = "none"
    auth_config: dict[str, Any] = field(default_factory=dict)
    auth_secrets: dict[str, Any] = field(default_factory=dict)
    default_params: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    service_id: str = ""


@dataclass(frozen=True)
class ExecutionContext:
    """Immutable tenant, actor, and environment snapshot carried across thread/worker boundaries."""

    auth_scope: AuthScope = field(default_factory=AuthScope)
    actor_subject: str = "local"
    is_operator: bool = True
    is_admin: bool = False
    service_env_bindings: dict[str, str] = field(default_factory=dict)
    credential_profiles: dict[str, ResolvedCredentialProfile] = field(default_factory=dict)

    def get_profile(self, service_id: str) -> ResolvedCredentialProfile | None:
        key = str(service_id or "").strip().lower()
        return self.credential_profiles.get(key)

    @contextmanager
    def activate(self) -> Iterator[None]:
        """Bind contextvars for the current thread/task and cleanly restore previous state."""
        t_scope = runtime_auth_scope.set(self.auth_scope)
        t_user = runtime_user_id.set(self.actor_subject)
        t_op = runtime_is_operator.set(bool(self.is_operator))
        t_admin = runtime_is_admin.set(bool(self.is_admin))

        normalized_pins = {
            str(k).strip().lower(): str(v).strip()
            for k, v in self.service_env_bindings.items()
            if str(k).strip() and str(v).strip()
        }
        t_pins = runtime_openapi_env_pins.set(normalized_pins or None)
        try:
            yield
        finally:
            runtime_openapi_env_pins.reset(t_pins)
            runtime_is_admin.reset(t_admin)
            runtime_is_operator.reset(t_op)
            runtime_user_id.reset(t_user)
            runtime_auth_scope.reset(t_scope)


@dataclass
class CanonicalRequest:
    """Unified structured request input shared by Workbench, Agent, MCP, and Batch."""

    path_params: dict[str, Any] = field(default_factory=dict)
    query_params: list[tuple[str, str]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[tuple[str, str]] = field(default_factory=list)
    body_mode: str = "auto"
    body_json: Any = None
    body_text: str | None = None
    body_form_fields: list[dict[str, Any]] = field(default_factory=list)
    body_binary: dict[str, Any] | None = None
    content_type: str = ""
    auth_override: dict[str, Any] | None = None
    timeout: float | None = None

    @classmethod
    def from_flat_dict(cls, op: OperationSpec, data: dict[str, Any]) -> CanonicalRequest:
        """Adapt legacy flat key-value payloads (Agent/MCP/Batch) into partitioned request data."""
        raw = dict(data or {})
        consumed_keys: set[str] = set()
        path_params: dict[str, Any] = {}
        query_params: list[tuple[str, str]] = []
        headers: dict[str, str] = {}
        cookies: list[tuple[str, str]] = []
        body_payload: dict[str, Any] = {}

        def _fmt_scalar(val: Any) -> str:
            if isinstance(val, bool):
                return "true" if val else "false"
            return str(val)

        for spec in op.path_params:
            found, matched_key, raw_val = _lookup_flat_value(spec, raw)
            if found and matched_key is not None:
                consumed_keys.add(matched_key)
                coerced = _coerce_param_value(spec, raw_val)
                if coerced is not None and not (isinstance(coerced, str) and not coerced.strip()):
                    path_params[spec.name] = coerced
            elif spec.default is not None:
                path_params[spec.name] = spec.default

        for spec in op.query_params:
            found, matched_key, raw_val = _lookup_flat_value(spec, raw)
            if found and matched_key is not None:
                consumed_keys.add(matched_key)
                coerced = _coerce_param_value(spec, raw_val)
            else:
                coerced = spec.default
            if coerced is None or (isinstance(coerced, str) and coerced == ""):
                continue
            if isinstance(coerced, list):
                for item in coerced:
                    if item is not None and item != "":
                        query_params.append((spec.name, _fmt_scalar(item)))
            else:
                query_params.append((spec.name, _fmt_scalar(coerced)))

        for spec in op.header_params:
            found, matched_key, raw_val = _lookup_flat_value(spec, raw)
            if found and matched_key is not None:
                consumed_keys.add(matched_key)
                coerced = _coerce_param_value(spec, raw_val)
            else:
                coerced = spec.default
            if coerced is not None and str(coerced).strip():
                headers[spec.name] = _fmt_scalar(coerced)

        for spec in op.cookie_params:
            found, matched_key, raw_val = _lookup_flat_value(spec, raw)
            if found and matched_key is not None:
                consumed_keys.add(matched_key)
                coerced = _coerce_param_value(spec, raw_val)
            else:
                coerced = spec.default
            if coerced is not None and str(coerced).strip():
                cookies.append((spec.name, _fmt_scalar(coerced)))

        primary_body = op.primary_body_variant()
        body_fields = primary_body.fields if primary_body else ()
        for spec in body_fields:
            found, matched_key, raw_val = _lookup_flat_value(spec, raw)
            if found and matched_key is not None:
                consumed_keys.add(matched_key)
                coerced = _coerce_param_value(spec, raw_val)
                if coerced is not None:
                    body_payload[spec.name] = coerced
            elif spec.default is not None:
                body_payload[spec.name] = spec.default

        method_upper = (op.http_method or "POST").strip().upper()
        default_to_query = method_upper in {"GET", "HEAD", "OPTIONS", "DELETE"} and primary_body is None

        for key, value in raw.items():
            if key in consumed_keys or str(key).startswith("_") or value is None:
                continue
            if default_to_query:
                if isinstance(value, list):
                    for item in value:
                        if item is not None and item != "":
                            query_params.append((str(key), _fmt_scalar(item)))
                elif value != "":
                    query_params.append((str(key), _fmt_scalar(value)))
            elif key not in body_payload:
                body_payload[str(key)] = value

        body_mode = "auto"
        body_json: Any = body_payload if body_payload else None
        if primary_body and primary_body.body_mode == "none" and not body_payload:
            body_mode = "none"

        return cls(
            path_params=path_params,
            query_params=query_params,
            headers=headers,
            cookies=cookies,
            body_mode=body_mode,
            body_json=body_json,
        )


def _default_encode_query(pairs: list[tuple[str, str]], *, rfc3986: bool = False) -> str:
    if not pairs:
        return ""
    if rfc3986:
        return "&".join(
            f"{quote(str(k), safe='-_.~')}={quote(str(v), safe='-_.~')}"
            for k, v in pairs
        )
    return urlencode([(str(k), str(v)) for k, v in pairs])


@dataclass
class CompiledHttpRequest:
    """Wire-ready HTTP request produced by a ProtocolDriver and AuthSigner."""

    method: str
    base_and_path: str
    query_params: list[tuple[str, str]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    body_bytes: bytes | None = None
    body_summary: Any = None
    secret_header_names: set[str] = field(default_factory=set)
    secret_query_names: set[str] = field(default_factory=set)
    curl_body_mode: str = "none"
    curl_form_parts: list[tuple[str, str, str]] = field(default_factory=list)
    binary_filename: str | None = None
    raw_text_preview: str | None = None
    rfc3986_query: bool = False
    protocol_meta: dict[str, Any] = field(default_factory=dict)

    def full_url(self, *, redact: bool = False) -> str:
        if not self.query_params:
            return self.base_and_path
        secret_q = {name.lower() for name in self.secret_query_names}
        parts: list[str] = []
        for k, v in self.query_params:
            if redact and str(k).strip().lower() in secret_q:
                parts.append(f"{quote(str(k), safe='-_.~') if self.rfc3986_query else urlencode([(str(k), '')]).rstrip('=')}={REDACTED_VALUE}")
            else:
                parts.append(_default_encode_query([(str(k), str(v))], rfc3986=self.rfc3986_query))
        qs = "&".join(p for p in parts if p)
        sep = "&" if "?" in self.base_and_path else "?"
        return f"{self.base_and_path}{sep}{qs}" if qs else self.base_and_path


@dataclass(frozen=True)
class RequestPreview:
    """Redacted or full dry-run request preview for UI, Agent, and MCP."""

    protocol_id: str
    method: str
    url: str
    headers: dict[str, str]
    body_summary: Any
    curl_command: str
    credentials_redacted: bool


@dataclass(frozen=True)
class InvocationStatus:
    """Protocol-independent execution outcome classification."""

    code: int | str
    label: str
    category: StatusCategory


@dataclass(frozen=True)
class InvocationError:
    """Normalized error envelope with explicit retryability semantics."""

    code: int | str
    message: str
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InvocationPayload:
    """Typed response body container supporting JSON, XML, HTML, text, and binary."""

    kind: PayloadKind
    data: Any
    content_type: str = ""
    size_bytes: int = 0
    base64: str | None = None
    filename: str = ""
    parsed_data: Any = None


@dataclass(frozen=True)
class InvocationResult:
    """Protocol-independent execution result returned by every ProtocolDriver."""

    ok: bool
    protocol_id: str
    status: InvocationStatus
    payload: InvocationPayload
    error: InvocationError | None = None
    http_status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, str]] = field(default_factory=list)
    cost_ms: int = 0
    executed_method: str = ""
    executed_url: str = ""
    env_snapshot: dict[str, str] = field(default_factory=dict)
    protocol_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "protocol_id": self.protocol_id,
            "status": {
                "code": self.status.code,
                "label": self.status.label,
                "category": self.status.category,
            },
            "error": (
                {
                    "code": self.error.code,
                    "message": self.error.message,
                    "retryable": self.error.retryable,
                    "details": self.error.details,
                }
                if self.error is not None
                else None
            ),
            "http_status": self.http_status,
            "payload": {
                "kind": self.payload.kind,
                "data": self.payload.data,
                "parsed_data": self.payload.parsed_data,
                "content_type": self.payload.content_type,
                "size_bytes": self.payload.size_bytes,
                "base64": self.payload.base64,
                "filename": self.payload.filename,
            },
            "headers": self.headers,
            "cookies": self.cookies,
            "cost_ms": self.cost_ms,
            "executed_method": self.executed_method,
            "executed_url": self.executed_url,
            "env_snapshot": self.env_snapshot,
            "protocol_meta": self.protocol_meta,
        }

    def to_legacy_dict(self) -> dict[str, Any]:
        """Transitional bridge for Phase 1/2 callers expecting ActionStatus/ErrorCode shape."""
        out: dict[str, Any] = {
            "ActionStatus": "OK" if self.ok else "FAIL",
            "ErrorCode": 0 if self.ok else (self.error.code if self.error else -1),
            "ErrorInfo": "" if self.ok else (self.error.message if self.error else self.status.label),
            "_cost_ms": self.cost_ms,
            "_protocol": self.protocol_id,
            "_method": self.executed_method,
            "_url": self.executed_url,
            "_retryable": bool(self.error.retryable) if self.error else False,
        }
        if self.http_status is not None:
            out["HttpStatus"] = self.http_status
        if self.headers:
            out["ResponseHeaders"] = self.headers
        if self.cookies:
            out["ResponseCookies"] = self.cookies
        out["ResponseContentType"] = self.payload.content_type
        out["ResponseKind"] = self.payload.kind
        out["ResponseSizeBytes"] = self.payload.size_bytes
        if self.payload.base64:
            out["ResponseBase64"] = self.payload.base64
        if self.payload.filename:
            out["ResponseFilename"] = self.payload.filename
        if self.env_snapshot:
            out["_env_id"] = self.env_snapshot.get("env_id", "")
            out["_env_name"] = self.env_snapshot.get("env_name", "")
            out["_env_tag"] = self.env_snapshot.get("env_tag", "")
        if self.protocol_id == "tc_im_v4" and isinstance(self.payload.data, dict):
            # IM callers historically read top-level fields returned by TIM REST API.
            for k, v in self.payload.data.items():
                out.setdefault(k, v)
        elif self.protocol_id == "tc_api3" and isinstance(self.payload.data, dict):
            out["Response"] = self.payload.data.get("Response", self.payload.data)
        else:
            out["Response"] = self.payload.data
        return out


@dataclass(frozen=True)
class HealthCheckResult:
    """Normalized connectivity probe result for any protocol/environment."""

    ok: bool
    protocol_id: str
    env_id: str
    env_name: str
    endpoint: str
    http_status: int | None = None
    error_code: int | str = 0
    error_message: str = ""
    cost_ms: int = 0
    details: dict[str, Any] = field(default_factory=dict)
