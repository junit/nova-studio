"""Declarative configuration-driven HTTP/RPC ProtocolDriver for enterprise & SaaS APIs."""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Any

from ..models import (
    CanonicalRequest,
    CompiledHttpRequest,
    ExecutionContext,
    InvocationError,
    InvocationResult,
    InvocationStatus,
    OperationSpec,
    ProtocolCapabilities,
    ResolvedCredentialProfile,
)
from ..transport import HttpTransport, RawHttpResponse
from .openapi_http import OpenApiHttpDriver


def _dig_path(data: Any, dot_path: str) -> Any:
    current = data
    for seg in str(dot_path or "").split("."):
        clean = seg.strip()
        if not clean:
            continue
        if isinstance(current, dict) and clean in current:
            current = current[clean]
        else:
            return None
    return current


def _matches_success_value(actual: Any, expected_values: list[Any]) -> bool:
    for expected in expected_values:
        if actual == expected:
            return True
        # Distinguish bool vs int cleanly before string fallback
        if isinstance(actual, bool) or isinstance(expected, bool):
            continue
        if str(actual) == str(expected):
            return True
    return False


class CustomHttpRpcDriver(OpenApiHttpDriver):
    """Configuration-driven HTTP/RPC driver supporting gateway dispatch, envelopes & custom success rules."""

    protocol_id = "custom_http_rpc"
    capabilities = ProtocolCapabilities(
        protocol_id="custom_http_rpc",
        display_name="自定义 HTTP / RPC 协议",
        provider="custom",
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
        supports_doc_sync=False,
        supports_xml=True,
        supports_token_exchange=True,
        supports_default_params=True,
    )

    @staticmethod
    def _merge_rpc_profile(
        op: OperationSpec,
        profile: ResolvedCredentialProfile,
    ) -> dict[str, Any]:
        prof_extra = (profile.extra or {}).get("rpc_profile")
        op_meta = (op.protocol_meta or {}).get("rpc_profile")
        merged: dict[str, Any] = {}
        if isinstance(prof_extra, dict):
            merged.update(prof_extra)
        if isinstance(op_meta, dict):
            merged.update(op_meta)
        return merged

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
        rpc_cfg = self._merge_rpc_profile(op, profile)
        dispatch_mode = str(rpc_cfg.get("dispatch_mode") or "rest").strip().lower()
        effective_op = op
        effective_req = req

        action_name = str(
            (op.protocol_meta or {}).get("action")
            or op.ref.operation_id
            or ""
        ).strip()
        next_query = list(req.query_params or [])
        next_headers = dict(req.headers or {})
        next_body_json = req.body_json
        next_body_mode = req.body_mode

        if dispatch_mode == "rpc":
            rpc_path = str(rpc_cfg.get("rpc_path") or op.path_template or "/").strip() or "/"
            if not rpc_path.startswith("/"):
                rpc_path = "/" + rpc_path
            effective_op = replace(op, path_template=rpc_path)

            action_in = str(rpc_cfg.get("action_in") or "header").strip().lower()
            action_param = str(rpc_cfg.get("action_param") or "X-Action").strip() or "X-Action"
            if action_name:
                if action_in == "header":
                    next_headers.setdefault(action_param, action_name)
                elif action_in == "query":
                    if not any(k == action_param for k, _ in next_query):
                        next_query.append((action_param, action_name))
                elif action_in == "body":
                    # Handled alongside body_envelope below
                    pass

            version_val = str(
                (op.protocol_meta or {}).get("version") or rpc_cfg.get("version") or ""
            ).strip()
            version_in = str(rpc_cfg.get("version_in") or "").strip().lower()
            version_param = str(rpc_cfg.get("version_param") or "X-Version").strip() or "X-Version"
            if version_val and version_in:
                if version_in == "header":
                    next_headers.setdefault(version_param, version_val)
                elif version_in == "query" and not any(k == version_param for k, _ in next_query):
                    next_query.append((version_param, version_val))

        envelope = rpc_cfg.get("body_envelope")
        should_wrap = isinstance(envelope, dict) and (
            bool(envelope.get("wrapper_key")) or bool(envelope.get("static_fields"))
        )
        inject_action_in_body = (
            dispatch_mode == "rpc"
            and str(rpc_cfg.get("action_in") or "").strip().lower() == "body"
            and bool(action_name)
        )
        if (should_wrap or inject_action_in_body) and (
            str(next_body_mode or "auto").lower() in {"auto", "json"}
            or (
                str(next_body_mode or "").lower() == "none"
                and effective_op.http_method.upper() not in {"GET", "HEAD", "OPTIONS"}
            )
        ):
            raw_payload = dict(next_body_json) if isinstance(next_body_json, dict) else (next_body_json if next_body_json is not None else {})
            if isinstance(envelope, dict) and (
                envelope.get("wrapper_key") or envelope.get("static_fields")
            ):
                wrapped: dict[str, Any] = {}
                if isinstance(envelope.get("static_fields"), dict):
                    wrapped.update(envelope["static_fields"])
                wrapper_key = str(envelope.get("wrapper_key") or "").strip()
                if wrapper_key:
                    wrapped[wrapper_key] = raw_payload
                elif isinstance(raw_payload, dict):
                    wrapped.update(raw_payload)
                raw_payload = wrapped
            if inject_action_in_body and isinstance(raw_payload, dict):
                action_param = str(rpc_cfg.get("action_param") or "action").strip() or "action"
                raw_payload.setdefault(action_param, action_name)
            next_body_json = raw_payload
            next_body_mode = "json"

        effective_req = replace(
            effective_req,
            query_params=next_query,
            headers=next_headers,
            body_mode=next_body_mode,
            body_json=next_body_json,
        )
        return super().compile_request(
            effective_op,
            effective_req,
            profile,
            include_secrets=include_secrets,
            transport=transport,
            ctx=ctx,
        )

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
        base_result = super()._normalize_response(
            op=op,
            compiled=compiled,
            raw_resp=raw_resp,
            profile=profile,
            redacted_url=redacted_url,
            env_snapshot=env_snapshot,
        )
        if not base_result.ok or base_result.payload.kind != "json":
            return base_result
        parsed = base_result.payload.data
        if not isinstance(parsed, dict):
            return base_result

        rpc_cfg = self._merge_rpc_profile(op, profile)
        resp_rule = rpc_cfg.get("response_rule")
        if not isinstance(resp_rule, dict):
            return base_result
        raw_mode = str(resp_rule.get("mode") or "").strip().lower()
        effective_mode = raw_mode or ("json_field" if str(resp_rule.get("success_field") or "").strip() else "http_status")
        if effective_mode != "json_field":
            return base_result

        success_field = str(resp_rule.get("success_field") or "code").strip() or "code"
        success_values = list(resp_rule.get("success_values") or [0, "0", "OK", True])
        actual_val = _dig_path(parsed, success_field)
        if actual_val is not None and _matches_success_value(actual_val, success_values):
            return base_result
        if actual_val is None and not resp_rule.get("require_field", True):
            return base_result

        err_code_field = str(resp_rule.get("error_code_field") or success_field).strip()
        raw_code = _dig_path(parsed, err_code_field)
        err_code: int | str = raw_code if raw_code not in (None, "") else -1

        err_msg_field = str(resp_rule.get("error_message_field") or "").strip()
        err_msg = ""
        if err_msg_field:
            val = _dig_path(parsed, err_msg_field)
            if val is not None:
                err_msg = str(val)
        if not err_msg:
            for candidate in ("msg", "message", "errmsg", "ErrorInfo", "error"):
                if candidate in parsed and parsed[candidate]:
                    err_msg = (
                        json.dumps(parsed[candidate], ensure_ascii=False)
                        if isinstance(parsed[candidate], (dict, list))
                        else str(parsed[candidate])
                    )
                    break
        if not err_msg:
            err_msg = f"业务错误码 {err_code}"

        retryable_codes = {str(c) for c in (resp_rule.get("retryable_codes") or [])}
        is_retryable = str(err_code) in retryable_codes
        category = "rate_limited" if is_retryable else "client_error"
        return replace(
            base_result,
            ok=False,
            status=InvocationStatus(
                code=err_code,
                label=f"FAIL ({err_code})",
                category=category,
            ),
            error=InvocationError(
                code=err_code,
                message=err_msg,
                retryable=is_retryable,
            ),
        )
