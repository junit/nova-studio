"""OpenAPI 3.0/3.1 HTTP ProtocolDriver with partitioned params and multi-mode body encoding."""

from __future__ import annotations

import base64
import binascii
import json
import time
from typing import Any
from urllib.parse import urlencode
import uuid

from ..driver import BaseHttpProtocolDriver, apply_default_params, join_http_url
from ..models import (
    CanonicalRequest,
    CompiledHttpRequest,
    ExecutionContext,
    HealthCheckResult,
    InvocationError,
    InvocationResult,
    InvocationStatus,
    OperationRef,
    OperationSpec,
    ProtocolCapabilities,
    ResolvedCredentialProfile,
)
from ..signers import get_header_ci, set_header_ci, validate_header_text
from ..transport import HttpTransport, RawHttpResponse, classify_response_payload, parse_response_cookies
from ..xml_codec import extract_xml_cloud_error

DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_SENSITIVE_HEADER_KEYS = frozenset({"authorization", "x-api-key", "api-key", "api_key", "cookie"})
_NO_BODY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _fmt_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _decode_upload_base64(raw_b64: Any, *, field_label: str, remaining_bytes: int) -> bytes:
    text = str(raw_b64 or "").strip()
    if not text:
        return b""
    if "," in text and text[:64].lower().startswith("data:") and ";base64" in text[:64].lower():
        text = text.split(",", 1)[1]
    estimated = (len(text) * 3) // 4
    if estimated > remaining_bytes + 4:
        raise ValueError(
            f"上传文件 {field_label} 体积超过限制（单次请求上限 {DEFAULT_MAX_UPLOAD_BYTES // (1024 * 1024)} MiB）"
        )
    try:
        decoded = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"上传文件 {field_label} Base64 内容无效: {exc}") from exc
    if len(decoded) > remaining_bytes:
        raise ValueError(
            f"上传文件总大小超过上限（{DEFAULT_MAX_UPLOAD_BYTES // (1024 * 1024)} MiB）"
        )
    return decoded


def _sanitize_disposition_token(raw: str, fallback: str) -> str:
    cleaned = str(raw or "").replace("\r", "").replace("\n", "").replace('"', '\\"').strip()
    return cleaned or fallback


def _encode_multipart_form_data(parts: list[tuple[Any, ...]]) -> tuple[str, bytes]:
    boundary = f"----NovaStudioBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    b_bytes = boundary.encode("ascii")
    for part in parts:
        kind = part[0]
        chunks.append(b"--" + b_bytes + b"\r\n")
        if kind == "text":
            _, name, val = part
            safe_name = _sanitize_disposition_token(name, "field")
            chunks.append(
                f'Content-Disposition: form-data; name="{safe_name}"\r\n\r\n'.encode("utf-8")
            )
            chunks.append(str(val).encode("utf-8"))
            chunks.append(b"\r\n")
        elif kind == "file":
            _, name, filename, file_bytes, file_ct = part
            safe_name = _sanitize_disposition_token(name, "file")
            safe_file = _sanitize_disposition_token(filename, "upload.bin")
            safe_ct = validate_header_text(
                "文件 Content-Type", str(file_ct or "application/octet-stream")
            )
            chunks.append(
                f'Content-Disposition: form-data; name="{safe_name}"; filename="{safe_file}"\r\n'
                f"Content-Type: {safe_ct}\r\n\r\n".encode("utf-8")
            )
            chunks.append(file_bytes)
            chunks.append(b"\r\n")
    chunks.append(b"--" + b_bytes + b"--\r\n")
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _profile_with_auth_override(
    base_profile: ResolvedCredentialProfile,
    auth_override: dict[str, Any] | None,
) -> ResolvedCredentialProfile:
    if not isinstance(auth_override, dict):
        return base_profile
    mode = str(auth_override.get("mode") or "inherit").strip().lower()
    if mode == "inherit":
        return base_profile
    if mode not in {"none", "bearer", "api_key", "basic", "headers"}:
        raise ValueError(f"不支持的临时鉴权模式: {mode}")

    cfg: dict[str, Any] = {}
    sec: dict[str, Any] = {}
    if mode == "bearer":
        sec["token"] = str(auth_override.get("token") or "")
    elif mode == "api_key":
        cfg["in"] = str(auth_override.get("in") or "header").lower()
        cfg["name"] = str(auth_override.get("name") or "X-API-Key")
        sec["api_key"] = str(auth_override.get("value") or auth_override.get("api_key") or "")
    elif mode == "basic":
        cfg["username"] = str(auth_override.get("username") or "")
        sec["password"] = str(auth_override.get("password") or "")
    elif mode == "headers":
        raw_hdrs = auth_override.get("headers")
        sec["headers"] = raw_hdrs if isinstance(raw_hdrs, dict) else {}

    return ResolvedCredentialProfile(
        env_id=base_profile.env_id,
        env_name=base_profile.env_name,
        env_tag=base_profile.env_tag,
        endpoint=base_profile.endpoint,
        region=base_profile.region,
        auth_scheme=mode,
        auth_config=cfg,
        auth_secrets=sec,
        default_params=base_profile.default_params,
        extra=base_profile.extra,
    )


class OpenApiHttpDriver(BaseHttpProtocolDriver):
    """Driver for OpenAPI 3.0/3.1 HTTP services."""

    protocol_id = "openapi_http"
    capabilities = ProtocolCapabilities(
        protocol_id="openapi_http",
        display_name="OpenAPI 3.0 / HTTP REST",
        provider="generic",
        transport_kind="http",
        credential_scope_mode="service_scoped",
        supports_custom_method=True,
        supports_path_params=True,
        supports_query_params=True,
        supports_custom_headers=True,
        supports_cookies=True,
        body_modes=("none", "json", "form-data", "urlencoded", "raw", "binary"),
        auth_schemes=(
            "none",
            "bearer",
            "api_key",
            "basic",
            "headers",
            "oauth2_client_credentials",
            "endpoint_login",
            "gcp_service_account",
            "aws_sigv4",
            "hmac_template",
        ),
        supports_auth_override=True,
        supports_response_headers=True,
        supports_binary_response=True,
        supports_doc_sync=True,
        supports_xml=True,
        supports_token_exchange=True,
        supports_default_params=True,
    )

    def _resolve_body_mode(self, op: OperationSpec, req: CanonicalRequest) -> str:
        requested = str(req.body_mode or "auto").strip().lower()
        if requested != "auto":
            return requested
        primary = op.primary_body_variant()
        if primary is not None:
            return primary.body_mode
        if req.body_form_fields:
            return "form-data"
        if req.body_binary is not None:
            return "binary"
        if req.body_text is not None:
            return "raw"
        if req.body_json is not None:
            return "json"
        return "none"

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
        req = apply_default_params(op, req, profile)
        http_method = str(op.http_method or "POST").strip().upper() or "POST"
        base_and_path = join_http_url(
            profile.endpoint,
            op.path_template or "/",
            req.path_params,
        )

        headers: dict[str, str] = {}
        secret_header_names: set[str] = set()
        for raw_k, raw_v in (req.headers or {}).items():
            val_str = _fmt_scalar(raw_v)
            if not val_str.strip():
                continue
            hk = validate_header_text("请求头名称", str(raw_k).strip())
            hv = validate_header_text(f"请求头 {hk}", val_str)
            set_header_ci(headers, hk, hv)
            if hk.lower() in _SENSITIVE_HEADER_KEYS:
                secret_header_names.add(hk)

        if req.cookies:
            cookie_pairs: list[str] = []
            for raw_ck, raw_cv in req.cookies:
                ck = validate_header_text("Cookie 名称", str(raw_ck).strip())
                cv_str = _fmt_scalar(raw_cv)
                cv = validate_header_text(f"Cookie {ck}", cv_str) if cv_str else ""
                cookie_pairs.append(f"{ck}={cv}")
            if cookie_pairs:
                existing_cookie = get_header_ci(headers, "Cookie")
                joined = "; ".join(cookie_pairs)
                set_header_ci(
                    headers,
                    "Cookie",
                    f"{existing_cookie}; {joined}" if existing_cookie else joined,
                )
                secret_header_names.add("Cookie")

        body_mode = self._resolve_body_mode(op, req)
        allow_body = http_method not in _NO_BODY_METHODS

        body_bytes: bytes | None = None
        body_summary: Any = None
        curl_body_mode = "none"
        curl_form_parts: list[tuple[str, str, str]] = []
        binary_filename: str | None = None
        raw_text_preview: str | None = None

        explicit_ct = str(req.content_type or "").strip()
        if explicit_ct:
            set_header_ci(
                headers,
                "Content-Type",
                validate_header_text("Content-Type", explicit_ct),
            )

        if allow_body and body_mode == "json":
            if req.body_json is not None:
                body_summary = req.body_json
                body_bytes = json.dumps(req.body_json, ensure_ascii=False).encode("utf-8")
                curl_body_mode = "json"
                if get_header_ci(headers, "Content-Type") is None:
                    set_header_ci(headers, "Content-Type", "application/json; charset=utf-8")
        elif allow_body and body_mode == "urlencoded":
            pairs: list[tuple[str, str]] = []
            if req.body_form_fields:
                for row in req.body_form_fields:
                    if not isinstance(row, dict) or row.get("enabled") is False:
                        continue
                    fk = str(row.get("key") or "").strip()
                    if fk:
                        pairs.append((fk, _fmt_scalar(row.get("value") if row.get("value") is not None else "")))
            elif isinstance(req.body_json, dict):
                for bk, bv in req.body_json.items():
                    if isinstance(bv, list):
                        for item in bv:
                            if item is not None:
                                pairs.append((str(bk), _fmt_scalar(item)))
                    elif isinstance(bv, dict):
                        pairs.append((str(bk), json.dumps(bv, ensure_ascii=False)))
                    elif bv is not None:
                        pairs.append((str(bk), _fmt_scalar(bv)))
            if pairs:
                encoded = urlencode(pairs)
                body_bytes = encoded.encode("utf-8")
                raw_text_preview = encoded
                curl_body_mode = "urlencoded"
                body_summary = dict(pairs)
                if get_header_ci(headers, "Content-Type") is None:
                    set_header_ci(
                        headers,
                        "Content-Type",
                        "application/x-www-form-urlencoded; charset=utf-8",
                    )
        elif allow_body and body_mode == "form-data":
            parts: list[tuple[Any, ...]] = []
            remaining = DEFAULT_MAX_UPLOAD_BYTES
            summary_fields: list[dict[str, Any]] = []
            source_rows = list(req.body_form_fields)
            if not source_rows and isinstance(req.body_json, dict):
                source_rows = [
                    {"key": str(k), "kind": "text", "value": v}
                    for k, v in req.body_json.items()
                    if v is not None
                ]
            for row in source_rows:
                if not isinstance(row, dict) or row.get("enabled") is False:
                    continue
                fk = str(row.get("key") or "").strip()
                if not fk:
                    continue
                kind = str(row.get("kind") or row.get("type") or "text").strip().lower()
                if kind == "file":
                    fname = str(row.get("filename") or "upload.bin").strip() or "upload.bin"
                    fct = str(row.get("content_type") or "application/octet-stream").strip()
                    raw_b64 = row.get("data_base64")
                    if raw_b64 is None:
                        raw_b64 = row.get("base64")
                    if raw_b64 is None:
                        raw_b64 = row.get("value")
                    f_bytes = _decode_upload_base64(
                        raw_b64,
                        field_label=fk,
                        remaining_bytes=remaining,
                    )
                    remaining -= len(f_bytes)
                    parts.append(("file", fk, fname, f_bytes, fct))
                    curl_form_parts.append(("file", fk, fname))
                    summary_fields.append({"key": fk, "kind": "file", "filename": fname, "size_bytes": len(f_bytes)})
                else:
                    fval = _fmt_scalar(row.get("value") if row.get("value") is not None else "")
                    parts.append(("text", fk, fval))
                    curl_form_parts.append(("text", fk, fval))
                    summary_fields.append({"key": fk, "kind": "text", "value": fval})
            if parts:
                mp_ct, mp_bytes = _encode_multipart_form_data(parts)
                body_bytes = mp_bytes
                set_header_ci(headers, "Content-Type", mp_ct)
                curl_body_mode = "form-data"
                body_summary = {"multipart": summary_fields}
        elif allow_body and body_mode == "raw":
            text_val = (
                req.body_text
                if req.body_text is not None
                else (
                    json.dumps(req.body_json, ensure_ascii=False)
                    if req.body_json is not None
                    else ""
                )
            )
            body_bytes = str(text_val).encode("utf-8")
            raw_text_preview = str(text_val)
            curl_body_mode = "raw"
            body_summary = text_val
            if get_header_ci(headers, "Content-Type") is None:
                primary = op.primary_body_variant()
                default_ct = primary.media_type if primary and primary.media_type else "text/plain; charset=utf-8"
                set_header_ci(headers, "Content-Type", default_ct)
        elif allow_body and body_mode == "binary":
            if isinstance(req.body_binary, dict):
                fname = str(req.body_binary.get("filename") or "upload.bin").strip() or "upload.bin"
                fct = str(
                    req.body_binary.get("content_type")
                    or explicit_ct
                    or "application/octet-stream"
                ).strip()
                raw_bin_b64 = req.body_binary.get("data_base64")
                if raw_bin_b64 is None:
                    raw_bin_b64 = req.body_binary.get("base64")
                f_bytes = _decode_upload_base64(
                    raw_bin_b64,
                    field_label=fname,
                    remaining_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                )
                body_bytes = f_bytes
                binary_filename = fname
                curl_body_mode = "binary"
                body_summary = {"binary": {"filename": fname, "content_type": fct, "size_bytes": len(f_bytes)}}
                if get_header_ci(headers, "Content-Type") is None:
                    set_header_ci(headers, "Content-Type", validate_header_text("Content-Type", fct))

        compiled = CompiledHttpRequest(
            method=http_method,
            base_and_path=base_and_path,
            query_params=[(str(k), _fmt_scalar(v)) for k, v in (req.query_params or [])],
            headers=headers,
            body_bytes=body_bytes,
            body_summary=body_summary,
            secret_header_names=secret_header_names,
            curl_body_mode=curl_body_mode,
            curl_form_parts=curl_form_parts,
            binary_filename=binary_filename,
            raw_text_preview=raw_text_preview,
        )

        effective_profile = _profile_with_auth_override(profile, req.auth_override)
        signer = self.signers.require(effective_profile.auth_scheme or "none")
        signer.apply(
            compiled,
            effective_profile,
            include_secrets=include_secrets,
            op=op,
            transport=transport,
            ctx=ctx,
        )
        return compiled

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
        payload = classify_response_payload(raw_resp.body, raw_resp.headers)
        cookies = parse_response_cookies(raw_resp.headers)
        sc = int(raw_resp.status_code)
        ok = 200 <= sc < 400
        protocol_meta: dict[str, Any] = {}

        if ok:
            status = InvocationStatus(code=sc, label=f"{sc} OK", category="success")
            error = None
        else:
            if sc in {401, 403}:
                category = "auth_error"
                retryable = False
            elif sc == 429:
                category = "rate_limited"
                retryable = True
            elif sc in {502, 503, 504}:
                category = "server_error"
                retryable = True
            elif sc >= 500:
                category = "server_error"
                retryable = False
            else:
                category = "client_error"
                retryable = False
            err_code: int | str = sc
            err_msg = f"HTTP {sc}"
            if payload.kind == "xml":
                xml_err = extract_xml_cloud_error(raw_resp.body)
                if xml_err is not None:
                    xml_code, xml_msg, xml_req_id = xml_err
                    if xml_code:
                        err_code = xml_code
                    if xml_msg:
                        err_msg = xml_msg
                    if xml_req_id:
                        protocol_meta["request_id"] = xml_req_id
            status = InvocationStatus(code=err_code, label=f"HTTP {sc}", category=category)
            error = InvocationError(code=err_code, message=err_msg, retryable=retryable)

        return InvocationResult(
            ok=ok,
            protocol_id=self.protocol_id,
            status=status,
            payload=payload,
            error=error,
            http_status=sc,
            headers=raw_resp.headers,
            cookies=cookies,
            cost_ms=raw_resp.cost_ms,
            executed_method=compiled.method,
            executed_url=redacted_url,
            env_snapshot=env_snapshot,
            protocol_meta=protocol_meta,
        )

    def test_connection(
        self,
        service_id: str,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        timeout: float = 10.0,
    ) -> HealthCheckResult:
        t0 = time.monotonic()
        head_op = OperationSpec(
            ref=OperationRef(service_id=service_id, operation_id="__health_probe__"),
            protocol_id=self.protocol_id,
            name="OpenAPI 服务探活",
            http_method="HEAD",
            path_template="/",
            access_level="read",
        )
        try:
            res = self.execute(head_op, CanonicalRequest(body_mode="none"), profile, transport, ctx=ctx, timeout=timeout)
            if res.http_status in {405, 501}:
                get_op = OperationSpec(
                    ref=OperationRef(service_id=service_id, operation_id="__health_probe_get__"),
                    protocol_id=self.protocol_id,
                    name="OpenAPI 服务探活 (GET)",
                    http_method="GET",
                    path_template="/",
                    access_level="read",
                )
                res = self.execute(
                    get_op, CanonicalRequest(body_mode="none"), profile, transport, ctx=ctx, timeout=timeout
                )
        except (ValueError, KeyError) as exc:
            cost_ms = int((time.monotonic() - t0) * 1000)
            return HealthCheckResult(
                ok=False,
                protocol_id=self.protocol_id,
                env_id=profile.env_id,
                env_name=profile.env_name,
                endpoint=profile.endpoint,
                http_status=None,
                error_code=-1,
                error_message=str(exc),
                cost_ms=cost_ms,
            )

        cost_ms = res.cost_ms or int((time.monotonic() - t0) * 1000)
        if res.http_status in {401, 403}:
            return HealthCheckResult(
                ok=False,
                protocol_id=self.protocol_id,
                env_id=profile.env_id,
                env_name=profile.env_name,
                endpoint=profile.endpoint,
                http_status=res.http_status,
                error_code=res.http_status,
                error_message=f"网络可达，但鉴权被拒绝 (HTTP {res.http_status})，请检查 Token、密钥或登录配置",
                cost_ms=cost_ms,
            )

        ok = res.http_status is not None and res.http_status < 500
        return HealthCheckResult(
            ok=ok,
            protocol_id=self.protocol_id,
            env_id=profile.env_id,
            env_name=profile.env_name,
            endpoint=profile.endpoint,
            http_status=res.http_status,
            error_code=0 if ok else (res.http_status or (res.error.code if res.error else -1)),
            error_message="" if ok else (res.error.message if res.error else res.status.label),
            cost_ms=cost_ms,
        )
