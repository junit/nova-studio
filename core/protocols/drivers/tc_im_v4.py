"""Tencent Cloud IM v4 REST ProtocolDriver (UserSig query auth)."""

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

_SAFE_TIM_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_TIM_DOMAIN = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?:tim\.qq\.com|im\.qcloud\.com)(?::443)?$",
    re.IGNORECASE,
)
DEFAULT_TIM_DOMAIN = "console.tim.qq.com"


def clean_tim_domain(domain: str | None) -> str:
    value = str(domain or DEFAULT_TIM_DOMAIN).strip()
    for prefix in ("https://", "http://"):
        if value.lower().startswith(prefix):
            value = value[len(prefix) :]
            break
    value = value.strip().rstrip("/")
    if not value or not _SAFE_TIM_DOMAIN.fullmatch(value):
        raise ValueError(f"非法的腾讯云 IM 域名配置: {domain!r}")
    return value


def validate_tim_path(service_name: str, command: str) -> tuple[str, str]:
    cmd = str(command or "").strip()
    svc = str(service_name or "").strip()
    if cmd.startswith("v4/"):
        cmd = cmd[3:]
    if "/" in cmd:
        parts = cmd.split("/", 1)
        svc = parts[0]
        cmd = parts[1]
    if (
        not svc
        or not cmd
        or svc in {".", ".."}
        or cmd in {".", ".."}
        or not _SAFE_TIM_SEGMENT.fullmatch(svc)
        or not _SAFE_TIM_SEGMENT.fullmatch(cmd)
    ):
        raise ValueError(f"非法的腾讯云 IM 接口路径: {service_name}/{command}")
    return svc, cmd


class TencentImV4Driver(BaseHttpProtocolDriver):
    """Driver for Tencent Cloud IM v4 REST APIs."""

    protocol_id = "tc_im_v4"
    capabilities = ProtocolCapabilities(
        protocol_id="tc_im_v4",
        display_name="腾讯云 IM v4 REST",
        provider="tencent_cloud",
        transport_kind="http",
        credential_scope_mode="service_scoped",
        supports_custom_method=False,
        supports_path_params=False,
        supports_query_params=False,
        supports_custom_headers=False,
        supports_cookies=False,
        body_modes=("json",),
        auth_schemes=("tc_im_usersig",),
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
        domain = clean_tim_domain(profile.endpoint or DEFAULT_TIM_DOMAIN)
        op_meta = op.protocol_meta or {}
        raw_svc = str(op_meta.get("service_name") or "")
        raw_cmd = str(op_meta.get("command") or op.path_template or op.ref.operation_id)
        svc, cmd = validate_tim_path(raw_svc, raw_cmd)

        payload_obj: Any = req.body_json if req.body_json is not None else {}
        body_bytes = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")

        compiled = CompiledHttpRequest(
            method="POST",
            base_and_path=f"https://{domain}/v4/{svc}/{cmd}",
            query_params=list(req.query_params),
            headers={"Content-Type": "application/json;charset=utf-8"},
            body_bytes=body_bytes,
            body_summary=payload_obj,
            curl_body_mode="json",
            protocol_meta={"service_name": svc, "command": cmd},
        )
        signer = self.signers.require("tc_im_usersig")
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

        action_status = str(parsed.get("ActionStatus") or "").upper()
        raw_err_code = parsed.get("ErrorCode")
        err_info = str(parsed.get("ErrorInfo") or "")

        http_ok = 200 <= raw_resp.status_code < 400
        if parsed and "ActionStatus" in parsed:
            ok = http_ok and action_status == "OK" and raw_err_code in (0, None)
        else:
            ok = http_ok

        if ok:
            status = InvocationStatus(
                code=raw_resp.status_code,
                label=f"{raw_resp.status_code} OK",
                category="success",
            )
            error = None
        else:
            err_code = raw_err_code if raw_err_code not in (None, 0) else raw_resp.status_code
            err_msg = err_info or f"HTTP {raw_resp.status_code}"
            err_code_str = str(err_code)
            is_rate_limited = raw_resp.status_code == 429 or err_code_str == "90001"
            is_auth_error = raw_resp.status_code in {401, 403} or (
                err_code_str.isdigit() and 70001 <= int(err_code_str) <= 70020
            )
            if is_rate_limited:
                category = "rate_limited"
                retryable = True
            elif is_auth_error:
                category = "auth_error"
                retryable = False
            elif raw_resp.status_code >= 500:
                category = "server_error"
                retryable = True
            else:
                category = "client_error"
                retryable = False

            status = InvocationStatus(
                code=err_code,
                label=f"FAIL ({err_code})",
                category=category,
            )
            error = InvocationError(code=err_code, message=err_msg, retryable=retryable)

        return InvocationResult(
            ok=ok,
            protocol_id=self.protocol_id,
            status=status,
            payload=payload,
            error=error,
            http_status=raw_resp.status_code,
            headers=raw_resp.headers,
            cookies=cookies,
            cost_ms=raw_resp.cost_ms,
            executed_method=compiled.method,
            executed_url=redacted_url,
            env_snapshot=env_snapshot,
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
        admin_user = str(
            profile.auth_config.get("admin_user")
            or profile.extra.get("admin_user")
            or "administrator"
        ).strip()
        probe_op = OperationSpec(
            ref=OperationRef(service_id=service_id or "im", operation_id="openim/querystate"),
            protocol_id=self.protocol_id,
            name="IM 连通性探测",
            http_method="POST",
            path_template="/v4/openim/querystate",
            access_level="read",
            protocol_meta={"service_name": "openim", "command": "querystate"},
        )
        req = CanonicalRequest(body_mode="json", body_json={"To_Account": [admin_user]})
        res = self.execute(probe_op, req, profile, transport, ctx=ctx, timeout=timeout)
        cost_ms = res.cost_ms or int((time.monotonic() - t0) * 1000)
        return HealthCheckResult(
            ok=res.ok,
            protocol_id=self.protocol_id,
            env_id=profile.env_id,
            env_name=profile.env_name,
            endpoint=profile.endpoint or DEFAULT_TIM_DOMAIN,
            http_status=res.http_status,
            error_code=0 if res.ok else (res.error.code if res.error else -1),
            error_message="" if res.ok else (res.error.message if res.error else res.status.label),
            cost_ms=cost_ms,
        )
