"""Alibaba Cloud ACS3 ProtocolDriver supporting both RPC and ROA RESTful styles."""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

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

_SAFE_ALIYUN_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.aliyuncs\.com$",
    re.IGNORECASE,
)
_CUSTOM_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::\d{1,5})?$",
    re.IGNORECASE,
)
_NO_BODY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def clean_aliyun_endpoint(
    endpoint: str | None,
    *,
    product: str,
    region: str = "",
    allow_custom_endpoint: bool = False,
) -> str:
    raw = str(endpoint or "").strip()
    if not raw:
        prod = str(product or "ecs").strip().lower()
        reg = str(region or "").strip().lower()
        raw = f"{prod}.{reg}.aliyuncs.com" if reg else f"{prod}.aliyuncs.com"

    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(f"非法的阿里云端点配置: {endpoint!r}")
        host = parsed.netloc.lower()
    else:
        host = raw.strip().rstrip("/").lower()

    if allow_custom_endpoint:
        if not host or not _CUSTOM_HOST_RE.fullmatch(host):
            raise ValueError(f"非法的阿里云自定义端点配置: {endpoint!r}")
        return host

    if not host or not _SAFE_ALIYUN_HOST_RE.fullmatch(host):
        raise ValueError(f"非法的阿里云官方端点配置: {endpoint!r}")
    return host


class AliyunAcs3Driver(BaseHttpProtocolDriver):
    """Driver for Alibaba Cloud OpenAPI V3 (ACS3-HMAC-SHA256) RPC & ROA APIs."""

    protocol_id = "aliyun_acs3"
    capabilities = ProtocolCapabilities(
        protocol_id="aliyun_acs3",
        display_name="阿里云 OpenAPI (ACS3)",
        provider="alibaba_cloud",
        transport_kind="http",
        credential_scope_mode="provider_shared",
        supports_custom_method=False,
        supports_path_params=True,
        supports_query_params=True,
        supports_custom_headers=True,
        supports_cookies=False,
        body_modes=("none", "json", "urlencoded", "raw"),
        auth_schemes=("aliyun_acs3",),
        supports_auth_override=False,
        supports_response_headers=True,
        supports_binary_response=False,
        supports_doc_sync=True,
        supports_default_params=True,
    )

    @staticmethod
    def _fmt_scalar(val: Any) -> str:
        if isinstance(val, bool):
            return "true" if val else "false"
        return str(val)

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
        op_meta = op.protocol_meta or {}
        product = str(op_meta.get("product") or op.ref.service_id).strip().lower()
        action = str(op_meta.get("action") or op.ref.operation_id).strip()
        version = str(op_meta.get("version") or "").strip()
        style = str(op_meta.get("style") or "rpc").strip().lower()
        if style not in {"rpc", "roa"}:
            raise ValueError(f"不支持的阿里云接口风格: {style}")

        host = clean_aliyun_endpoint(
            profile.endpoint or None,
            product=product,
            region=profile.region,
            allow_custom_endpoint=bool(profile.extra.get("allow_custom_endpoint")),
        )
        base_url = f"https://{host}"
        http_method = str(op.http_method or "POST").strip().upper() or "POST"

        if style == "roa":
            base_and_path = join_http_url(base_url, op.path_template or "/", req.path_params)
        else:
            base_and_path = base_url + "/"

        headers: dict[str, str] = {}
        secret_header_names: set[str] = set()
        for raw_k, raw_v in (req.headers or {}).items():
            val_str = self._fmt_scalar(raw_v)
            if not val_str.strip():
                continue
            hk = validate_header_text("请求头名称", str(raw_k).strip())
            hv = validate_header_text(f"请求头 {hk}", val_str)
            set_header_ci(headers, hk, hv)
            if hk.lower() in {"authorization", "x-acs-security-token"}:
                secret_header_names.add(hk)

        query_params: list[tuple[str, str]] = [
            (str(k), self._fmt_scalar(v)) for k, v in (req.query_params or [])
        ]

        requested_mode = str(req.body_mode or "auto").strip().lower()
        primary = op.primary_body_variant()
        if requested_mode == "auto":
            if primary is not None:
                body_mode = primary.body_mode
            elif http_method in _NO_BODY_METHODS:
                body_mode = "none"
            elif req.body_text is not None:
                body_mode = "raw"
            elif req.body_json is not None:
                body_mode = "json"
            else:
                body_mode = "none"
        else:
            body_mode = requested_mode

        allow_body = http_method not in _NO_BODY_METHODS
        body_bytes: bytes | None = None
        body_summary: Any = None
        curl_body_mode = "none"
        raw_text_preview: str | None = None

        if allow_body and body_mode == "json" and req.body_json is not None:
            body_summary = req.body_json
            body_bytes = json.dumps(
                req.body_json, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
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
                        pairs.append((fk, self._fmt_scalar(row.get("value") if row.get("value") is not None else "")))
            elif isinstance(req.body_json, dict):
                for bk, bv in req.body_json.items():
                    if bv is None:
                        continue
                    if isinstance(bv, (dict, list)):
                        pairs.append((str(bk), json.dumps(bv, ensure_ascii=False)))
                    else:
                        pairs.append((str(bk), self._fmt_scalar(bv)))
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
        elif allow_body and body_mode == "raw":
            text_val = (
                req.body_text
                if req.body_text is not None
                else (json.dumps(req.body_json, ensure_ascii=False) if req.body_json is not None else "")
            )
            body_bytes = str(text_val).encode("utf-8")
            raw_text_preview = str(text_val)
            curl_body_mode = "raw"
            body_summary = text_val
            if get_header_ci(headers, "Content-Type") is None:
                set_header_ci(headers, "Content-Type", "text/plain; charset=utf-8")
        elif not allow_body and isinstance(req.body_json, dict):
            # If caller passed dict in body_json for a GET RPC call, promote to query_params.
            for bk, bv in req.body_json.items():
                if bv is not None:
                    query_params.append((str(bk), self._fmt_scalar(bv)))

        compiled = CompiledHttpRequest(
            method=http_method,
            base_and_path=base_and_path,
            query_params=query_params,
            headers=headers,
            body_bytes=body_bytes,
            body_summary=body_summary,
            secret_header_names=secret_header_names,
            curl_body_mode=curl_body_mode,
            raw_text_preview=raw_text_preview,
            rfc3986_query=True,
            protocol_meta={
                "product": product,
                "action": action,
                "version": version,
                "style": style,
            },
        )
        signer = self.signers.require("aliyun_acs3")
        signer.apply(
            compiled,
            profile,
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
        parsed = payload.data if isinstance(payload.data, dict) else {}

        protocol_meta: dict[str, Any] = {}
        if parsed.get("RequestId"):
            protocol_meta["request_id"] = str(parsed["RequestId"])
        if parsed.get("HostId"):
            protocol_meta["host_id"] = str(parsed["HostId"])

        sc = int(raw_resp.status_code)
        ok = 200 <= sc < 400
        if ok:
            return InvocationResult(
                ok=True,
                protocol_id=self.protocol_id,
                status=InvocationStatus(code=sc, label=f"{sc} OK", category="success"),
                payload=payload,
                error=None,
                http_status=sc,
                headers=raw_resp.headers,
                cookies=cookies,
                cost_ms=raw_resp.cost_ms,
                executed_method=compiled.method,
                executed_url=redacted_url,
                env_snapshot=env_snapshot,
                protocol_meta=protocol_meta,
            )

        err_code: int | str = parsed.get("Code") or sc
        err_msg = str(parsed.get("Message") or f"HTTP {sc}")
        code_lower = str(err_code).lower()

        if sc == 429 or code_lower.startswith(("throttling", "flowcontrol")):
            category = "rate_limited"
            retryable = True
        elif (
            sc in {401, 403}
            or code_lower.startswith(("invalidaccesskeyid", "signaturedoesnotmatch", "forbidden"))
        ):
            category = "auth_error"
            retryable = False
        elif sc >= 500:
            category = "server_error"
            retryable = sc in {502, 503, 504}
        else:
            category = "client_error"
            retryable = False

        return InvocationResult(
            ok=False,
            protocol_id=self.protocol_id,
            status=InvocationStatus(code=err_code, label=f"FAIL ({err_code})", category=category),
            payload=payload,
            error=InvocationError(code=err_code, message=err_msg, retryable=retryable),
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
        probe_product = str(profile.extra.get("probe_product") or "sts").strip().lower()
        probe_action = str(profile.extra.get("probe_action") or "GetCallerIdentity").strip()
        probe_version = str(profile.extra.get("probe_version") or "2015-04-01").strip()
        probe_endpoint = str(profile.extra.get("probe_endpoint") or f"{probe_product}.aliyuncs.com").strip()

        probe_profile = ResolvedCredentialProfile(
            env_id=profile.env_id,
            env_name=profile.env_name,
            env_tag=profile.env_tag,
            endpoint=probe_endpoint,
            region=profile.region,
            auth_scheme=profile.auth_scheme,
            auth_config=profile.auth_config,
            auth_secrets=profile.auth_secrets,
            extra=profile.extra,
        )
        probe_op = OperationSpec(
            ref=OperationRef(service_id=service_id or probe_product, operation_id=probe_action),
            protocol_id=self.protocol_id,
            name="阿里云 ACS3 连通性探测",
            http_method="POST",
            path_template="/",
            access_level="read",
            protocol_meta={
                "product": probe_product,
                "action": probe_action,
                "version": probe_version,
                "style": "rpc",
            },
        )
        res = self.execute(
            probe_op,
            CanonicalRequest(body_mode="none"),
            probe_profile,
            transport,
            ctx=ctx,
            timeout=timeout,
        )
        cost_ms = res.cost_ms or int((time.monotonic() - t0) * 1000)
        return HealthCheckResult(
            ok=res.ok,
            protocol_id=self.protocol_id,
            env_id=profile.env_id,
            env_name=profile.env_name,
            endpoint=probe_endpoint,
            http_status=res.http_status,
            error_code=0 if res.ok else (res.error.code if res.error else -1),
            error_message="" if res.ok else (res.error.message if res.error else res.status.label),
            cost_ms=cost_ms,
            details=res.protocol_meta,
        )
