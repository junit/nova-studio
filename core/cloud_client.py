# -*- coding: utf-8 -*-
"""
统一云服务客户端工厂与调度网关 (Universal Cloud Client)
负责根据 API 的服务类型 (IM vs API 3.0 / 云直播等) 智能路由到对应客户端驱动
"""

from contextlib import nullcontext
import json
import random
from typing import Any, Optional

from .config import (
    DEFAULT_ADMIN_USER,
    DEFAULT_SDK_APP_ID,
    DEFAULT_TC_REGION,
    DEFAULT_TIM_DOMAIN,
    load_config,
)
from .runtime_context import runtime_openapi_env_pins
from .protocols import (
    CanonicalRequest,
    ExecutionContext,
    GuardedHttpTransport,
    HealthCheckResult,
    HttpTransport,
    InvocationResult,
    OperationSpec,
    RequestPreview,
    ResolvedCredentialProfile,
    UnifiedCredentialVault,
    api_meta_to_operation_spec,
    protocol_id_for_api,
    protocol_registry,
    request_options_to_canonical_request,
)
from .service_registry import default_version_for_service, is_openapi_protocol, is_rest_protocol
from .tim_client import TimClient
from .tc3_client import TencentCloudApi3Client

_LEGACY_CLIENT_PROTOCOLS = frozenset({"tc_im_v4", "tc_api3"})


def resolve_legacy_config_for_service(
    service_id: str,
    protocol_id: str,
    *,
    env_id: str | None = None,
    scope: Any | None = None,
    db_path: str | None = None,
    vault: UnifiedCredentialVault | None = None,
) -> dict:
    """Resolve effective config for Tencent IM/API3 from UnifiedCredentialVault first.

    When ``env_id`` is explicitly provided, errors (missing/cross-scope env) propagate
    fail-closed (note that ``resolve_credential_profile`` still checks legacy
    ``load_config_for_env`` for unmigrated Tencent environments before raising).
    """
    base = dict(load_config())
    clean_sid = str(service_id or "im").strip().lower()
    clean_proto = str(protocol_id or "tc_api3").strip().lower()
    explicit_env_id = str(env_id or "").strip() or None
    active_vault = vault or (UnifiedCredentialVault(db_path) if db_path else UnifiedCredentialVault())
    try:
        profile = active_vault.resolve_credential_profile(
            clean_sid,
            clean_proto,
            env_id=explicit_env_id,
            scope=scope,
            include_secrets=True,
        )
    except Exception:
        if explicit_env_id is not None:
            raise
        if scope is not None:
            from core.runtime_context import runtime_auth_scope

            tok = runtime_auth_scope.set(scope)
            try:
                return dict(load_config())
            finally:
                runtime_auth_scope.reset(tok)
        return base

    base["id"] = profile.env_id
    base["active_env_id"] = profile.env_id
    base["name"] = profile.env_name
    base["tag"] = profile.env_tag
    if clean_proto == "tc_im_v4":
        if profile.endpoint:
            base["domain"] = profile.endpoint
        if profile.auth_config.get("sdkappid"):
            base["sdkappid"] = profile.auth_config["sdkappid"]
        if profile.auth_config.get("admin_user"):
            base["admin_user"] = profile.auth_config["admin_user"]
        if profile.auth_secrets.get("secret_key"):
            base["secret_key"] = profile.auth_secrets["secret_key"]
        if isinstance(profile.extra, dict) and profile.extra.get("delay_sec") is not None:
            base["delay_sec"] = profile.extra["delay_sec"]
    else:
        if profile.region:
            base["tc_region"] = profile.region
        if profile.endpoint:
            base[f"tc_{clean_sid}_endpoint"] = profile.endpoint
            if clean_sid == "live":
                base["tc_endpoint"] = profile.endpoint
        secret_id = profile.auth_secrets.get("secret_id") or profile.auth_config.get("secret_id")
        if secret_id:
            base["tc_secret_id"] = secret_id
        if profile.auth_secrets.get("secret_key"):
            base["tc_secret_key"] = profile.auth_secrets["secret_key"]
        if isinstance(profile.extra, dict):
            for key in ("live_push_domain", "live_play_domain"):
                if profile.extra.get(key):
                    base[key] = profile.extra[key]
        for key in ("live_push_key", "live_play_key"):
            val = profile.auth_secrets.get(key) or (profile.extra.get(key) if isinstance(profile.extra, dict) else None)
            if val:
                base[key] = val
    return base


class UniversalCloudClient:
    def __init__(
        self,
        config: Optional[dict] = None,
        *,
        execution_context: Optional[ExecutionContext] = None,
        transport: Optional[HttpTransport] = None,
        vault: Optional[UnifiedCredentialVault] = None,
    ):
        self._custom_config = config
        self.execution_context = execution_context
        self._transport = transport
        self._vault = vault
        self.tim_client = TimClient(config)
        self.tc3_client = TencentCloudApi3Client(config)

    def _get_vault(self) -> UnifiedCredentialVault:
        return self._vault or UnifiedCredentialVault()

    def _get_transport(self) -> HttpTransport:
        return self._transport or GuardedHttpTransport()

    def _resolve_profile(
        self,
        service_id: str,
        protocol_id: str,
        *,
        env_id: str | None = None,
        include_secrets: bool = True,
    ) -> ResolvedCredentialProfile:
        clean_sid = str(service_id or "").strip().lower()
        ctx = self.execution_context
        runtime_pins = runtime_openapi_env_pins.get() or {}
        pinned_eid = (
            ctx.service_env_bindings.get(clean_sid)
            if ctx is not None and clean_sid in ctx.service_env_bindings
            else runtime_pins.get(clean_sid)
        )
        target_eid = (env_id or "").strip() or (str(pinned_eid or "").strip() or None)

        if ctx is not None and env_id is None:
            ctx_profile = ctx.get_profile(clean_sid)
            if ctx_profile is not None and (
                not include_secrets
                or bool(ctx_profile.auth_secrets)
                or ctx_profile.auth_scheme == "none"
            ):
                return ctx_profile

        scope = ctx.auth_scope if ctx is not None else None
        return self._get_vault().resolve_credential_profile(
            clean_sid,
            protocol_id,
            env_id=target_eid,
            scope=scope,
            include_secrets=include_secrets,
            legacy_config=self._custom_config,
        )

    def execute_operation(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        *,
        env_id: str | None = None,
        timeout: float = 15.0,
    ) -> InvocationResult:
        """Execute a protocol-agnostic OperationSpec via ProtocolRegistry."""
        driver = protocol_registry.require(op.protocol_id)
        profile = self._resolve_profile(
            op.ref.service_id,
            op.protocol_id,
            env_id=env_id,
            include_secrets=True,
        )
        ctx = self.execution_context
        cm = ctx.activate() if ctx is not None else nullcontext()
        with cm:
            return driver.execute(
                op,
                req,
                profile,
                self._get_transport(),
                ctx=ctx,
                timeout=float(timeout),
            )

    def preview_operation(
        self,
        op: OperationSpec,
        req: CanonicalRequest,
        *,
        env_id: str | None = None,
        redact_secrets: bool = True,
    ) -> RequestPreview:
        """Generate a redacted or full dry-run RequestPreview via ProtocolRegistry."""
        driver = protocol_registry.require(op.protocol_id)
        profile = self._resolve_profile(
            op.ref.service_id,
            op.protocol_id,
            env_id=env_id,
            include_secrets=not redact_secrets,
        )
        ctx = self.execution_context
        cm = ctx.activate() if ctx is not None else nullcontext()
        with cm:
            return driver.build_preview(
                op,
                req,
                profile,
                redact_secrets=redact_secrets,
            )

    def test_protocol_connection(
        self,
        service_id: str,
        protocol_id: str,
        *,
        env_id: str | None = None,
        timeout: float = 10.0,
    ) -> HealthCheckResult:
        """Run connectivity probe for any registered ProtocolDriver."""
        driver = protocol_registry.require(protocol_id)
        profile = self._resolve_profile(
            service_id,
            protocol_id,
            env_id=env_id,
            include_secrets=True,
        )
        ctx = self.execution_context
        cm = ctx.activate() if ctx is not None else nullcontext()
        with cm:
            return driver.test_connection(
                service_id,
                profile,
                self._get_transport(),
                ctx=ctx,
                timeout=float(timeout),
            )

    @property
    def config(self) -> dict:
        if self._custom_config is not None:
            return self._custom_config
        return load_config()

    def resolve_endpoint(self, service: str, api_meta: Optional[Any] = None) -> str:
        """根据 service 类型与元数据动态计算合法的 endpoint Host (防劫持与协议前缀清理)"""
        meta_ep = getattr(api_meta, "endpoint", None) if api_meta else None
        cfg = self.config
        cfg_ep = cfg.get(f"tc_{service}_endpoint")
        if not cfg_ep and service == "live":
            cfg_ep = cfg.get("tc_endpoint")

        ep = meta_ep or cfg_ep or f"{service}.tencentcloudapi.com"
        return self.tc3_client.clean_endpoint(str(ep), service=service)

    def invoke_operation_result(
        self,
        api_meta: Any,
        payload: dict,
        timeout: int = 15,
        *,
        request_options: Optional[dict] = None,
    ) -> InvocationResult:
        """Execute an API and return canonical InvocationResult."""
        if isinstance(api_meta, OperationSpec):
            op = api_meta
        else:
            op = api_meta_to_operation_spec(api_meta)
        req = request_options_to_canonical_request(op, payload, request_options)
        return self.execute_operation(op, req, timeout=float(timeout))

    def _legacy_config_for(self, service_id: str, protocol_id: str, *, env_id: str | None = None) -> dict:
        """Resolve effective config for Tencent IM/API3 from UnifiedCredentialVault first, else legacy load_config()."""
        if self._custom_config is not None:
            return dict(self._custom_config)
        clean_sid = str(service_id or "im").strip().lower()
        clean_proto = str(protocol_id or "tc_api3").strip().lower()
        ctx = self.execution_context
        scope = ctx.auth_scope if ctx is not None else None
        effective_env_id = str(env_id or "").strip() or None
        if effective_env_id is None and ctx is not None and clean_sid in ctx.service_env_bindings:
            effective_env_id = str(ctx.service_env_bindings.get(clean_sid) or "").strip() or None
        return resolve_legacy_config_for_service(
            clean_sid,
            clean_proto,
            env_id=effective_env_id,
            scope=scope,
            vault=self._get_vault(),
        )

    def invoke_api(
        self,
        api_meta: Any,
        payload: dict,
        timeout: int = 15,
        *,
        request_options: Optional[dict] = None,
    ) -> dict:
        """
        统一调用接口：自动根据 api_meta 的协议类型路由到对应驱动
        """
        if isinstance(api_meta, OperationSpec):
            return self.invoke_operation_result(
                api_meta, payload, timeout=timeout, request_options=request_options
            ).to_legacy_dict()

        proto_id = protocol_id_for_api(api_meta)
        if proto_id not in _LEGACY_CLIENT_PROTOCOLS:
            return self.invoke_operation_result(
                api_meta, payload, timeout=timeout, request_options=request_options
            ).to_legacy_dict()

        ctx = self.execution_context
        cm = ctx.activate() if ctx is not None else nullcontext()
        with cm:
            service_type = getattr(api_meta, "service_type", "im") or "im"

            if is_rest_protocol(service_type):
                # 腾讯云 IM 专有体系 (v4 REST + UserSig)
                eff_cfg = self._legacy_config_for(service_type, "tc_im_v4")
                tim_drv = self.tim_client if self._custom_config is not None else TimClient(eff_cfg)
                return tim_drv.invoke(
                    service_name=api_meta.service_name,
                    command=api_meta.command,
                    payload=payload,
                    timeout=timeout
                )
            else:
                # 腾讯云 API 3.0 体系 (云直播 live / TRTC / VOD 等)
                service = getattr(api_meta, "service_name", "") or service_type
                action = getattr(api_meta, "action", "") or api_meta.command
                version = getattr(api_meta, "version", "") or default_version_for_service(service)
                eff_cfg = self._legacy_config_for(service, "tc_api3")
                tc3_drv = self.tc3_client if self._custom_config is not None else TencentCloudApi3Client(eff_cfg)
                meta_ep = getattr(api_meta, "endpoint", None)
                ep = meta_ep or eff_cfg.get(f"tc_{service}_endpoint") or (eff_cfg.get("tc_endpoint") if service == "live" else "") or f"{service}.tencentcloudapi.com"
                endpoint = tc3_drv.clean_endpoint(str(ep), service=service)
                region = getattr(api_meta, "region", None) or eff_cfg.get("tc_region", DEFAULT_TC_REGION)

                return tc3_drv.invoke(
                    service=service,
                    action=action,
                    version=version,
                    payload=payload,
                    endpoint=endpoint,
                    region=region,
                    timeout=timeout
                )

    def generate_preview(
        self,
        api_meta: Any,
        payload: dict,
        *,
        request_options: Optional[dict] = None,
        redact_secrets: bool | None = None,
    ) -> dict:
        """
        统一预览模式生成器 (返回 cURL、请求头与预览地址)
        """
        if isinstance(api_meta, OperationSpec):
            req = request_options_to_canonical_request(api_meta, payload, request_options)
            redact = (
                True
                if api_meta.protocol_id in {"openapi_http", "custom_http_rpc"}
                else bool(redact_secrets)
            )
            prev = self.preview_operation(api_meta, req, redact_secrets=redact)
            return {
                "service_type": api_meta.ref.service_id,
                "protocol": prev.protocol_id,
                "method": prev.method,
                "preview_url": prev.url,
                "curl_command": prev.curl_command,
                "headers": prev.headers,
                "payload": prev.body_summary if prev.body_summary is not None else payload,
            }

        proto_id = protocol_id_for_api(api_meta)
        if proto_id not in _LEGACY_CLIENT_PROTOCOLS:
            op = api_meta_to_operation_spec(api_meta)
            req = request_options_to_canonical_request(op, payload, request_options)
            redact = (
                True
                if proto_id in {"openapi_http", "custom_http_rpc"}
                else bool(redact_secrets)
            )
            prev = self.preview_operation(op, req, redact_secrets=redact)
            return {
                "service_type": op.ref.service_id,
                "protocol": prev.protocol_id,
                "method": prev.method,
                "preview_url": prev.url,
                "curl_command": prev.curl_command,
                "headers": prev.headers,
                "payload": prev.body_summary if prev.body_summary is not None else payload,
            }

        ctx = self.execution_context
        cm = ctx.activate() if ctx is not None else nullcontext()
        with cm:
            service_type = getattr(api_meta, "service_type", "im") or "im"

            if is_rest_protocol(service_type):
                from urllib.parse import quote
                from .tim_client import clean_tim_domain

                eff_cfg = self._legacy_config_for(service_type, "tc_im_v4")
                tim_drv = self.tim_client if self._custom_config is not None else TimClient(eff_cfg)
                sdkappid = eff_cfg.get("sdkappid", DEFAULT_SDK_APP_ID)
                admin_user = eff_cfg.get("admin_user", DEFAULT_ADMIN_USER)
                domain = clean_tim_domain(eff_cfg.get("domain", DEFAULT_TIM_DOMAIN))
                rand = random.randint(10000000, 99999999)
                usersig = "eJx1j...mock_usersig_for_preview"
                if not redact_secrets:
                    try:
                        usersig = tim_drv.get_usersig()
                    except Exception:
                        pass
                else:
                    usersig = "<redacted>"

                full_cmd = (
                    api_meta.command
                    if api_meta.command.startswith("v4/")
                    else f"v4/{api_meta.service_name}/{api_meta.command}"
                )
                preview_url = (
                    f"https://{domain}/{full_cmd}"
                    f"?sdkappid={sdkappid}&identifier={quote(str(admin_user), safe='')}&usersig={quote(str(usersig), safe='')}&random={rand}&contenttype=json"
                )

                import shlex

                curl_cmd = (
                    f"curl -X POST {shlex.quote(preview_url)} \\\n"
                    f"  -H 'Content-Type: application/json;charset=utf-8' \\\n"
                    f"  -d {shlex.quote(json.dumps(payload, ensure_ascii=False, indent=2))}"
                )

                return {
                    "service_type": service_type,
                    "preview_url": preview_url,
                    "curl_command": curl_cmd,
                    "headers": {"Content-Type": "application/json;charset=utf-8"},
                    "payload": payload
                }
            else:
                service = getattr(api_meta, "service_name", "") or service_type
                action = getattr(api_meta, "action", "") or api_meta.command
                version = getattr(api_meta, "version", "") or default_version_for_service(service)
                eff_cfg = self._legacy_config_for(service, "tc_api3")
                tc3_drv = self.tc3_client if self._custom_config is not None else TencentCloudApi3Client(eff_cfg)
                meta_ep = getattr(api_meta, "endpoint", None)
                ep = meta_ep or eff_cfg.get(f"tc_{service}_endpoint") or (eff_cfg.get("tc_endpoint") if service == "live" else "") or f"{service}.tencentcloudapi.com"
                endpoint = tc3_drv.clean_endpoint(str(ep), service=service)
                region = getattr(api_meta, "region", None) or eff_cfg.get("tc_region", DEFAULT_TC_REGION)

                tc3_prev = tc3_drv.generate_preview(
                    service=service,
                    action=action,
                    version=version,
                    payload=payload,
                    endpoint=endpoint,
                    region=region,
                    redact_secrets=redact_secrets,
                )

                return {
                    "service_type": service_type,
                    "preview_url": tc3_prev["endpoint"],
                    "curl_command": tc3_prev["curl_command"],
                    "headers": tc3_prev["headers"],
                    "payload": payload
                }

    def test_connection(
        self,
        service: str = "im",
        *,
        protocol_id: str | None = None,
        env_id: str | None = None,
    ) -> dict:
        """根据 service 或 protocol_id 动态路由到相应驱动执行连通性测试"""
        service_norm = str(service or "im").strip().lower() or "im"
        resolved_proto = str(protocol_id or "").strip().lower()
        if is_openapi_protocol(service_norm):
            resolved_proto = resolved_proto or "openapi_http"
        elif not resolved_proto:
            try:
                from .registry import registry

                for svc_def in registry.list_services():
                    if str(svc_def.get("id") or "").strip().lower() == service_norm:
                        cand = str(svc_def.get("protocol_id") or svc_def.get("protocol") or "").strip().lower()
                        if cand and cand not in _LEGACY_CLIENT_PROTOCOLS:
                            resolved_proto = cand
                        break
            except Exception:
                pass
        if resolved_proto and resolved_proto not in _LEGACY_CLIENT_PROTOCOLS:
            hc = self.test_protocol_connection(service_norm, resolved_proto, env_id=env_id)
            return {
                "ActionStatus": "OK" if hc.ok else "FAIL",
                "ErrorCode": hc.error_code,
                "ErrorInfo": hc.error_message,
                "HttpStatus": hc.http_status,
                "env_id": hc.env_id,
                "env_name": hc.env_name,
                "endpoint": hc.endpoint,
                "_cost_ms": hc.cost_ms,
                "_protocol": hc.protocol_id,
            }

        ctx = self.execution_context
        cm = ctx.activate() if ctx is not None else nullcontext()
        with cm:
            if service_norm in ("im", "tim"):
                eff_cfg = self._legacy_config_for("im", "tc_im_v4", env_id=env_id)
                tim_drv = self.tim_client if (self._custom_config is not None and not env_id) else TimClient(eff_cfg)
                return tim_drv.test_connection()
            eff_cfg = self._legacy_config_for(service_norm, "tc_api3", env_id=env_id)
            tc3_drv = self.tc3_client if (self._custom_config is not None and not env_id) else TencentCloudApi3Client(eff_cfg)
            return tc3_drv.test_connection(service=service_norm)
