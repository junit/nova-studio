"""Tencent Cloud API 3.0 ProtocolDriver (TC3-HMAC-SHA256)."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from ..driver import BaseHttpProtocolDriver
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
from ..transport import HttpTransport, RawHttpResponse, classify_response_payload, parse_response_cookies

_SAFE_TC3_ENDPOINT_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.tencentcloudapi\.com$",
    re.IGNORECASE,
)


def clean_tc3_endpoint(endpoint: str | None, service: str) -> str:
    raw = str(endpoint or f"{service}.tencentcloudapi.com").strip()
    for prefix in ("https://", "http://"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix) :]
            break
    host = raw.strip().rstrip("/").lower()
    if not host or not _SAFE_TC3_ENDPOINT_RE.fullmatch(host):
        raise ValueError(f"非法的腾讯云 API 3.0 端点配置: {endpoint!r}")
    return host


class TencentApi3Driver(BaseHttpProtocolDriver):
    """Driver for Tencent Cloud API 3.0 services (CSS/Live, TRTC, VOD, CVM, etc.)."""

    protocol_id = "tc_api3"
    capabilities = ProtocolCapabilities(
        protocol_id="tc_api3",
        display_name="腾讯云 API 3.0",
        provider="tencent_cloud",
        transport_kind="http",
        credential_scope_mode="provider_shared",
        supports_custom_method=False,
        supports_path_params=False,
        supports_query_params=False,
        supports_custom_headers=False,
        supports_cookies=False,
        body_modes=("json",),
        auth_schemes=("tc3_hmac_sha256",),
        supports_auth_override=False,
        supports_response_headers=True,
        supports_binary_response=False,
        supports_doc_sync=True,
    )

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
        op_meta = op.protocol_meta or {}
        service = str(op_meta.get("service") or op.ref.service_id).strip().lower()
        action = str(op_meta.get("action") or op.ref.operation_id).strip()
        version = str(op_meta.get("version") or "").strip()
        host = clean_tc3_endpoint(profile.endpoint or None, service=service)

        payload_obj: Any = req.body_json if req.body_json is not None else {}
        body_bytes = json.dumps(
            payload_obj, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

        compiled = CompiledHttpRequest(
            method="POST",
            base_and_path=f"https://{host}",
            query_params=[],
            headers={},
            body_bytes=body_bytes,
            body_summary=payload_obj,
            curl_body_mode="json",
            protocol_meta={
                "service": service,
                "action": action,
                "version": version,
                "region": profile.region or op_meta.get("region") or "ap-guangzhou",
            },
        )
        signer = self.signers.require("tc3_hmac_sha256")
        signer.apply(compiled, profile, include_secrets=include_secrets, op=op)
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
        resp_obj = parsed.get("Response") if isinstance(parsed.get("Response"), dict) else {}
        tc3_err = resp_obj.get("Error") if isinstance(resp_obj.get("Error"), dict) else None
        request_id = str(resp_obj.get("RequestId") or "")
        protocol_meta = {"request_id": request_id} if request_id else {}

        http_ok = 200 <= raw_resp.status_code < 400
        if tc3_err is None and http_ok:
            return InvocationResult(
                ok=True,
                protocol_id=self.protocol_id,
                status=InvocationStatus(
                    code=raw_resp.status_code,
                    label=f"{raw_resp.status_code} OK",
                    category="success",
                ),
                payload=payload,
                error=None,
                http_status=raw_resp.status_code,
                headers=raw_resp.headers,
                cookies=cookies,
                cost_ms=raw_resp.cost_ms,
                executed_method=compiled.method,
                executed_url=redacted_url,
                env_snapshot=env_snapshot,
                protocol_meta=protocol_meta,
            )

        err_code = (
            str(tc3_err.get("Code") or raw_resp.status_code)
            if tc3_err
            else raw_resp.status_code
        )
        err_msg = (
            str(tc3_err.get("Message") or "")
            if tc3_err
            else f"HTTP {raw_resp.status_code}"
        )
        err_code_lower = str(err_code).lower()

        if raw_resp.status_code == 429 or "requestlimitexceeded" in err_code_lower:
            category = "rate_limited"
            retryable = True
        elif (
            raw_resp.status_code in {401, 403}
            or "authfailure" in err_code_lower
            or "unauthorized" in err_code_lower
        ):
            category = "auth_error"
            retryable = False
        elif raw_resp.status_code >= 500 or "internalerror" in err_code_lower:
            category = "server_error"
            retryable = True
        else:
            category = "client_error"
            retryable = False

        return InvocationResult(
            ok=False,
            protocol_id=self.protocol_id,
            status=InvocationStatus(
                code=err_code,
                label=f"FAIL ({err_code})",
                category=category,
            ),
            payload=payload,
            error=InvocationError(code=err_code, message=err_msg, retryable=retryable),
            http_status=raw_resp.status_code,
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
        probe_service = str(service_id or "cvm").strip().lower() or "cvm"
        probe_action = str(profile.extra.get("probe_action") or "").strip()
        probe_version = str(profile.extra.get("probe_version") or "").strip()
        probe_payload = profile.extra.get("probe_payload")

        probe_profile = profile
        if not probe_action:
            probe_service = "cvm"
            probe_action = "DescribeZones"
            probe_version = probe_version or "2017-03-12"
            probe_payload = {}
            from dataclasses import replace as _dc_replace

            probe_profile = _dc_replace(profile, endpoint=f"{probe_service}.tencentcloudapi.com")

        probe_op = OperationSpec(
            ref=OperationRef(service_id=probe_service, operation_id=probe_action),
            protocol_id=self.protocol_id,
            name="腾讯云 API 3.0 连通性探测",
            http_method="POST",
            path_template="/",
            access_level="read",
            protocol_meta={
                "service": probe_service,
                "action": probe_action,
                "version": probe_version,
            },
        )
        req = CanonicalRequest(
            body_mode="json",
            body_json=dict(probe_payload) if isinstance(probe_payload, dict) else {},
        )
        res = self.execute(probe_op, req, probe_profile, transport, ctx=ctx, timeout=timeout)
        cost_ms = res.cost_ms or int((time.monotonic() - t0) * 1000)
        return HealthCheckResult(
            ok=res.ok,
            protocol_id=self.protocol_id,
            env_id=profile.env_id,
            env_name=profile.env_name,
            endpoint=probe_profile.endpoint or f"{probe_service}.tencentcloudapi.com",
            http_status=res.http_status,
            error_code=0 if res.ok else (res.error.code if res.error else -1),
            error_message="" if res.ok else (res.error.message if res.error else res.status.label),
            cost_ms=cost_ms,
            details=res.protocol_meta,
        )
