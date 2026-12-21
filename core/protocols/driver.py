"""ProtocolDriver interface and shared HTTP driver base implementation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import replace
import json
import re
import shlex
import time
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from .models import (
    CanonicalRequest,
    CompiledHttpRequest,
    ExecutionContext,
    HealthCheckResult,
    InvocationError,
    InvocationPayload,
    InvocationResult,
    InvocationStatus,
    OperationSpec,
    ProtocolCapabilities,
    REDACTED_VALUE,
    RequestPreview,
    ResolvedCredentialProfile,
)
from .signers import SignerRegistry, default_signer_registry
from .transport import HttpTransport, RawHttpResponse

_PATH_VAR_RE = re.compile(r"\{([^{}]+)\}")


def extract_path_template_vars(path_template: str) -> list[str]:
    """Return ordered unique variable names inside a ``/items/{id}`` template."""
    vars_out: list[str] = []
    seen: set[str] = set()
    for match in _PATH_VAR_RE.finditer(path_template or ""):
        name = match.group(1).strip()
        if name and name not in seen:
            seen.add(name)
            vars_out.append(name)
    return vars_out


def join_http_url(base_url: str, path_template: str, path_params: dict[str, Any]) -> str:
    """Safely render ``base_url + path_template`` with strict path-var validation."""
    base_clean = str(base_url or "").strip().rstrip("/")
    parsed_base = urlsplit(base_clean)
    if parsed_base.scheme not in {"http", "https"} or not parsed_base.netloc:
        raise ValueError(f"非法的服务基础地址: {base_url!r}")

    template = str(path_template or "/").strip()
    if not template.startswith("/"):
        template = "/" + template

    rendered_path = template
    for var_name in extract_path_template_vars(template):
        val = path_params.get(var_name)
        if val is None or (isinstance(val, str) and not val.strip()):
            raise ValueError(f"缺少必填路径参数: {var_name}")
        val_str = str(val)
        if ".." in val_str or "/" in val_str or "\\" in val_str:
            raise ValueError(f"非法路径参数 {var_name}: 不允许包含路径分隔符或 ..")
        encoded = quote(val_str, safe="")
        rendered_path = rendered_path.replace(f"{{{var_name}}}", encoded)

    base_path = parsed_base.path.rstrip("/")
    if base_path and (rendered_path == base_path or rendered_path.startswith(f"{base_path}/")):
        joined_path = rendered_path
    else:
        joined_path = f"{base_path}{rendered_path}" if base_path else rendered_path
    return urlunsplit((parsed_base.scheme, parsed_base.netloc, joined_path, "", ""))


def apply_default_params(
    op: OperationSpec,
    req: CanonicalRequest,
    profile: ResolvedCredentialProfile,
) -> CanonicalRequest:
    """Fill missing declared path/query defaults from ``profile.default_params`` without mutating ``req``."""
    defaults = profile.default_params or {}
    if not defaults:
        return req

    template_vars = set(extract_path_template_vars(op.path_template or ""))
    declared_path = {spec.name for spec in op.path_params if spec.name}
    path_candidates = template_vars | declared_path
    declared_query = {spec.name for spec in op.query_params if spec.name}

    next_path = dict(req.path_params)
    changed = False
    for pname in path_candidates:
        cur = next_path.get(pname)
        if (cur is None or str(cur).strip() == "") and pname in defaults:
            val = defaults[pname]
            if val is not None and str(val).strip() != "":
                next_path[pname] = val
                changed = True

    existing_query_keys = {k for k, _ in req.query_params}
    next_query = list(req.query_params)
    for qname in declared_query:
        if qname not in existing_query_keys and qname in defaults:
            val = defaults[qname]
            if val is not None and str(val) != "":
                next_query.append((qname, "true" if val is True else ("false" if val is False else str(val))))
                existing_query_keys.add(qname)
                changed = True

    if not changed:
        return req

    return replace(req, path_params=next_path, query_params=next_query)


def _format_summary_value(label: str, value: Any) -> str:
    if isinstance(value, list):
        return (
            f"{label}: {len(value)} 项 ({value[:3]})"
            if len(value) > 3
            else f"{label}: {value}"
        )
    return f"{label}: {value}"


class ProtocolDriver(ABC):
    """Unified protocol plugin contract implemented by every supported protocol."""

    protocol_id: str
    capabilities: ProtocolCapabilities

    @abstractmethod
    def compile_request(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool = True,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> CompiledHttpRequest:
        """Compile an OperationSpec + CanonicalRequest into a signed wire request."""

    @abstractmethod
    def build_preview(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        profile: ResolvedCredentialProfile,
        *,
        redact_secrets: bool = True,
    ) -> RequestPreview:
        """Produce a redacted or full dry-run preview without network I/O."""

    @abstractmethod
    def execute(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        timeout: float = 15.0,
    ) -> InvocationResult:
        """Compile, send via ``transport``, and normalize into InvocationResult."""

    @abstractmethod
    def test_connection(
        self,
        service_id: str,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        timeout: float = 10.0,
    ) -> HealthCheckResult:
        """Probe service connectivity and credentials using this protocol."""

    def extract_target_summary(self, op: OperationSpec, req: CanonicalRequest) -> list[str]:
        """Extract human-readable target identifiers for high-risk approval cards."""
        merged_values: dict[str, Any] = {}
        if isinstance(req.body_json, dict):
            merged_values.update(req.body_json)
        for k, v in req.query_params:
            merged_values.setdefault(k, v)
        merged_values.update(req.path_params)

        seen_keys: set[str] = set()
        summary: list[str] = []

        for key, label in op.summary_fields:
            if key in merged_values and key not in seen_keys and merged_values[key] not in (None, ""):
                seen_keys.add(key)
                val = merged_values[key]
                if key == "GroupIdList" and isinstance(val, list):
                    summary.append(f"{label}: {len(val)} 个群")
                else:
                    summary.append(_format_summary_value(label, val))

        for spec in op.all_parameters():
            if not spec.name or spec.name in seen_keys or spec.name not in merged_values:
                continue
            val = merged_values[spec.name]
            if val in (None, "") or isinstance(val, dict):
                continue
            if spec.required or spec.name.endswith(("Id", "ID", "Name", "Account")):
                seen_keys.add(spec.name)
                summary.append(_format_summary_value(spec.description or spec.name, val))
            if len(summary) >= 6:
                break

        return summary


class BaseHttpProtocolDriver(ProtocolDriver, ABC):
    """Shared HTTP driver mechanics: preview redaction, error mapping, cURL generation."""

    def __init__(self, signers: SignerRegistry | None = None) -> None:
        self.signers = signers or default_signer_registry()

    def build_preview(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        profile: ResolvedCredentialProfile,
        *,
        redact_secrets: bool = True,
    ) -> RequestPreview:
        raw_override_mode = str((req.auth_override or {}).get("mode") or "").strip().lower()
        effective_scheme = (
            raw_override_mode
            if raw_override_mode and raw_override_mode != "inherit"
            else str(profile.auth_scheme or "").strip().lower()
        )
        compile_include_secrets = (
            False
            if effective_scheme in {"oauth2_client_credentials", "endpoint_login", "gcp_service_account"}
            else (not redact_secrets)
        )
        compiled = self.compile_request(
            op,
            req,
            profile,
            include_secrets=compile_include_secrets,
        )
        preview_url = compiled.full_url(redact=redact_secrets)
        secret_lower = {h.lower() for h in compiled.secret_header_names}
        is_multipart = bool(compiled.curl_form_parts)

        redacted_headers: dict[str, str] = {}
        curl_parts = [f"curl -X {compiled.method.upper()} {shlex.quote(preview_url)}"]

        for key, value in compiled.headers.items():
            is_secret = key.lower() in secret_lower
            display_val = REDACTED_VALUE if (redact_secrets and is_secret) else value
            redacted_headers[key] = display_val
            if is_multipart and key.lower() == "content-type":
                continue
            curl_parts.append(f"  -H {shlex.quote(f'{key}: {display_val}')}")

        if compiled.curl_form_parts:
            for kind, fk, fv in compiled.curl_form_parts:
                if kind == "file":
                    curl_parts.append(f"  -F {shlex.quote(f'{fk}=@{fv}')}")
                else:
                    curl_parts.append(f"  -F {shlex.quote(f'{fk}={fv}')}")
        elif compiled.binary_filename:
            curl_parts.append(f"  --data-binary {shlex.quote('@' + compiled.binary_filename)}")
        elif compiled.curl_body_mode == "urlencoded" and compiled.raw_text_preview is not None:
            curl_parts.append(f"  -d {shlex.quote(compiled.raw_text_preview)}")
        elif compiled.curl_body_mode == "raw" and compiled.raw_text_preview is not None:
            curl_parts.append(f"  -d {shlex.quote(compiled.raw_text_preview)}")
        elif compiled.curl_body_mode == "json" and compiled.body_summary is not None:
            body_text = json.dumps(compiled.body_summary, ensure_ascii=False, indent=2)
            curl_parts.append(f"  -d {shlex.quote(body_text)}")
        elif compiled.body_bytes:
            curl_parts.append(
                f"  -d {shlex.quote(compiled.body_bytes.decode('utf-8', errors='replace'))}"
            )

        return RequestPreview(
            protocol_id=self.protocol_id,
            method=compiled.method.upper(),
            url=preview_url,
            headers=redacted_headers,
            body_summary=compiled.body_summary,
            curl_command=" \\\n".join(curl_parts),
            credentials_redacted=redact_secrets,
        )

    @staticmethod
    def _env_snapshot(profile: ResolvedCredentialProfile) -> dict[str, str]:
        return {
            "env_id": str(profile.env_id or ""),
            "env_name": str(profile.env_name or ""),
            "env_tag": str(profile.env_tag or ""),
        }

    def execute(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        timeout: float = 15.0,
    ) -> InvocationResult:
        t0 = time.monotonic()
        effective_timeout = float(timeout)
        if req.timeout is not None:
            effective_timeout = max(1.0, min(120.0, float(req.timeout)))

        env_snapshot = self._env_snapshot(profile)
        try:
            compiled = self.compile_request(
                op,
                req,
                profile,
                include_secrets=True,
                transport=transport,
                ctx=ctx,
            )
        except (ValueError, KeyError):
            raise
        except Exception as exc:
            cost_ms = int((time.monotonic() - t0) * 1000)
            fallback_compiled = CompiledHttpRequest(
                method=(op.http_method or "POST").upper(),
                base_and_path=profile.endpoint or "/",
            )
            return self._map_transport_exception(
                exc=exc,
                compiled=fallback_compiled,
                redacted_url=profile.endpoint or op.path_template or "/",
                env_snapshot=env_snapshot,
                cost_ms=cost_ms,
            )
        redacted_url = compiled.full_url(redact=True)

        try:
            raw_resp = transport.send(
                compiled,
                timeout=effective_timeout,
                ctx=ctx,
            )
        except Exception as exc:
            cost_ms = int((time.monotonic() - t0) * 1000)
            return self._map_transport_exception(
                exc=exc,
                compiled=compiled,
                redacted_url=redacted_url,
                env_snapshot=env_snapshot,
                cost_ms=cost_ms,
            )

        if int(raw_resp.status_code) == 401:
            override_mode = ""
            if isinstance(req.auth_override, dict):
                m = str(req.auth_override.get("mode") or "").strip().lower()
                if m and m != "inherit":
                    override_mode = m
            effective_scheme = override_mode or str(profile.auth_scheme or "none").strip().lower() or "none"
            signer = self.signers.get(effective_scheme)
            if signer is not None and signer.invalidate_cached_credentials(profile, ctx=ctx):
                try:
                    compiled = self.compile_request(
                        op,
                        req,
                        profile,
                        include_secrets=True,
                        transport=transport,
                        ctx=ctx,
                    )
                except (ValueError, KeyError):
                    raise
                except Exception as exc:
                    cost_ms = int((time.monotonic() - t0) * 1000)
                    fallback_compiled = CompiledHttpRequest(
                        method=(op.http_method or "POST").upper(),
                        base_and_path=profile.endpoint or "/",
                    )
                    return self._map_transport_exception(
                        exc=exc,
                        compiled=fallback_compiled,
                        redacted_url=profile.endpoint or op.path_template or "/",
                        env_snapshot=env_snapshot,
                        cost_ms=cost_ms,
                    )
                redacted_url = compiled.full_url(redact=True)
                try:
                    raw_resp = transport.send(
                        compiled,
                        timeout=effective_timeout,
                        ctx=ctx,
                    )
                except Exception as exc:
                    cost_ms = int((time.monotonic() - t0) * 1000)
                    return self._map_transport_exception(
                        exc=exc,
                        compiled=compiled,
                        redacted_url=redacted_url,
                        env_snapshot=env_snapshot,
                        cost_ms=cost_ms,
                    )

        return self._normalize_response(
            op=op,
            compiled=compiled,
            raw_resp=raw_resp,
            profile=profile,
            redacted_url=redacted_url,
            env_snapshot=env_snapshot,
        )

    def _map_transport_exception(
        self,
        *,
        exc: Exception,
        compiled: CompiledHttpRequest,
        redacted_url: str,
        env_snapshot: dict[str, str],
        cost_ms: int,
    ) -> InvocationResult:
        exc_type_name = type(exc).__name__
        is_policy_error = exc_type_name in {"NetworkPolicyError", "WebsitePolicyError"}
        if is_policy_error:
            return InvocationResult(
                ok=False,
                protocol_id=self.protocol_id,
                status=InvocationStatus(
                    code=-3,
                    label="POLICY_BLOCKED",
                    category="policy_blocked",
                ),
                payload=InvocationPayload(kind="empty", data="", content_type="", size_bytes=0),
                error=InvocationError(
                    code=-3,
                    message=f"网络安全策略拦截: {exc}",
                    retryable=False,
                ),
                cost_ms=cost_ms,
                executed_method=compiled.method.upper(),
                executed_url=redacted_url,
                env_snapshot=env_snapshot,
            )

        is_network_error = (
            exc_type_name in {"NetworkResolutionError", "TimeoutException", "ConnectError", "ReadTimeout", "HTTPError"}
            or isinstance(exc, (TimeoutError, OSError))
        )
        if is_network_error:
            return InvocationResult(
                ok=False,
                protocol_id=self.protocol_id,
                status=InvocationStatus(
                    code=-1,
                    label="NETWORK_ERROR",
                    category="network_error",
                ),
                payload=InvocationPayload(kind="empty", data="", content_type="", size_bytes=0),
                error=InvocationError(
                    code=-1,
                    message=f"网络请求失败或超时: {exc}",
                    retryable=True,
                ),
                cost_ms=cost_ms,
                executed_method=compiled.method.upper(),
                executed_url=redacted_url,
                env_snapshot=env_snapshot,
            )

        return InvocationResult(
            ok=False,
            protocol_id=self.protocol_id,
            status=InvocationStatus(
                code=-2,
                label="PROTOCOL_ERROR",
                category="protocol_error",
            ),
            payload=InvocationPayload(kind="empty", data="", content_type="", size_bytes=0),
            error=InvocationError(
                code=-2,
                message=str(exc),
                retryable=False,
            ),
            cost_ms=cost_ms,
            executed_method=compiled.method.upper(),
            executed_url=redacted_url,
            env_snapshot=env_snapshot,
        )

    @abstractmethod
    def _normalize_response(
        self,
        *,
        op: OperationSpec,
        compiled: CompiledHttpRequest,
        raw_resp: RawHttpResponse,
        profile: ResolvedCredentialProfile,
        redacted_url: str,
        env_snapshot: dict[str, str],
    ) -> InvocationResult:
        """Convert protocol-specific RawHttpResponse into a unified InvocationResult."""
