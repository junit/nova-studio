"""REST routes for protocol capabilities, unified Vault environments, migration, and probes."""

from __future__ import annotations

from contextlib import suppress
import json
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from core.auth import CurrentUser, require_admin, require_operator
from core.cloud_client import UniversalCloudClient
from core.env_vault import EnvVaultPermissionError
from core.openapi_importer import build_openapi_catalog, fetch_openapi_spec, slugify_service_id, validate_base_url
from core.openapi_store import OpenApiServiceStore
from core.persistence import SqliteAuditStore
from core.protocols import (
    ExecutionContext,
    UnifiedCredentialVault,
    protocol_registry,
    test_auth_configuration,
    test_provider_profile,
)
from core.protocols.catalogs import (
    ALIYUN_PRODUCT_PRESETS,
    ProtocolCatalogStore,
    SERVICE_PRESET_TEMPLATES,
    build_custom_rpc_catalog,
    detect_and_convert_to_openapi_spec,
    fetch_aliyun_metadata,
    parse_aliyun_metadata_catalog,
)

router = APIRouter(prefix="/api/protocols", tags=["protocols"])


def _record_audit(
    user: CurrentUser,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    outcome: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    with suppress(Exception):
        SqliteAuditStore().append(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            metadata=metadata or {},
        )


class ProviderProfileUpsertRequest(BaseModel):
    profile_id: str = Field(..., min_length=1, max_length=64)
    provider: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=1, max_length=64)
    auth_scheme: str = Field(..., min_length=1, max_length=32)
    tag: str = Field(default="PROD", max_length=12)
    visibility: Literal["tenant", "personal"] = "tenant"
    region: str = ""
    endpoint: str = ""
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
    activate: bool = False
    clone_from_env_id: str = ""


class ServiceEnvUpsertRequest(BaseModel):
    env_id: str = Field(..., min_length=1, max_length=64)
    protocol_id: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=1, max_length=64)
    tag: str = Field(default="PROD", max_length=12)
    provider_profile_id: str = ""
    endpoint: str = ""
    region: str = ""
    auth_scheme: str = ""
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
    activate: bool = False
    clone_from_env_id: str = ""


class ProtocolTestRequest(BaseModel):
    protocol_id: str = Field(..., min_length=1, max_length=32)
    env_id: str | None = None


class AliyunProductImportRequest(BaseModel):
    product: str = Field(..., min_length=1, max_length=32)
    version: str = Field(default="", max_length=32)
    service_id: str = Field(default="", max_length=32)
    name: str = Field(default="", max_length=64)
    endpoint: str = Field(default="", max_length=256)
    meta_content: str = ""


class UniversalImportPreviewRequest(BaseModel):
    spec_url: str = ""
    raw_content: str = ""
    service_id: str = ""
    name: str = ""
    base_url: str = ""


class UniversalImportServiceRequest(BaseModel):
    spec_url: str = ""
    raw_content: str = ""
    service_id: str = ""
    name: str = ""
    short_name: str = ""
    description: str = ""
    base_url: str = ""
    business_group: str = ""
    tags: list[str] = Field(default_factory=list)
    auth_type: str = "none"
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] | None = None
    provider_profile_id: str = ""
    default_params: dict[str, Any] = Field(default_factory=dict)
    env_id: str = "default"
    env_name: str = "默认环境"
    env_tag: str = "PROD"


class CustomServiceEndpointInput(BaseModel):
    operation_id: str = ""
    action: str = ""
    name: str = ""
    description: str = ""
    category: str = "自定义接口"
    http_method: str = "POST"
    path_template: str = "/"
    version: str = ""
    is_destructive: bool | None = None
    access_level: str = ""
    fields: list[dict[str, Any]] = Field(default_factory=list)
    sample_payload: dict[str, Any] = Field(default_factory=dict)
    summary_fields: list[list[str]] = Field(default_factory=list)


class CustomServiceCreateRequest(BaseModel):
    service_id: str = ""
    name: str = Field(..., min_length=1, max_length=64)
    short_name: str = ""
    description: str = ""
    base_url: str = Field(..., min_length=1, max_length=512)
    rpc_profile: dict[str, Any] = Field(default_factory=dict)
    summary_fields: list[list[str]] = Field(default_factory=list)
    provider_profile_id: str = ""
    auth_scheme: str = "none"
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] | None = None
    default_params: dict[str, Any] = Field(default_factory=dict)
    env_id: str = "default"
    env_name: str = "默认环境"
    env_tag: str = "PROD"
    endpoints: list[CustomServiceEndpointInput] = Field(default_factory=list)


class AuthTestTokenRequest(BaseModel):
    auth_scheme: str = Field(..., min_length=1, max_length=64)
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] = Field(default_factory=dict)
    endpoint: str = ""
    provider: str = ""
    region: str = ""
    service_id: str = ""
    env_id: str = ""
    provider_profile_id: str = ""


class AppendEndpointsRequest(BaseModel):
    raw_content: str = ""
    endpoints: list[CustomServiceEndpointInput] = Field(default_factory=list)


@router.get("/capabilities")
def list_protocol_capabilities():
    """Return declarative ProtocolCapabilities descriptors for all registered protocol drivers."""
    return {"status": "success", "data": protocol_registry.list_capabilities()}


@router.get("/environments")
def list_unified_environments(user: CurrentUser = Depends(require_operator)):
    """List tenant-scoped provider profiles and service environments (no secrets)."""
    data = UnifiedCredentialVault().list_all_environments(scope=user.auth_scope)
    return {"status": "success", "data": data}


@router.post("/provider-profiles")
def upsert_provider_profile(
    req: ProviderProfileUpsertRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Create or update a Tier 1 provider-shared credential profile."""
    vault = UnifiedCredentialVault()
    eff_auth_config = dict(req.auth_config or {})
    eff_auth_secrets = req.auth_secrets
    eff_extra = dict(req.extra or {})
    eff_region = req.region
    eff_endpoint = req.endpoint
    clone_src_id = str(req.clone_from_env_id or "").strip()
    try:
        if clone_src_id:
            src_prof = vault.get_provider_profile(
                clone_src_id, scope=user.auth_scope, include_secrets=True
            )
            if src_prof is not None:
                eff_auth_config = {**(src_prof.get("auth_config") or {}), **eff_auth_config}
                merged_clone_sec = dict(src_prof.get("auth_secrets") or {})
                if eff_auth_secrets:
                    for k, v in eff_auth_secrets.items():
                        if v is not None and (not isinstance(v, str) or v.strip()):
                            merged_clone_sec[k] = v
                eff_auth_secrets = merged_clone_sec or None
                eff_extra = {**(src_prof.get("extra") or {}), **eff_extra}
                eff_region = eff_region or str(src_prof.get("region") or "")
                eff_endpoint = eff_endpoint or str(src_prof.get("endpoint") or "")
        saved = vault.upsert_provider_profile(
            profile_id=req.profile_id,
            provider=req.provider,
            name=req.name,
            auth_scheme=req.auth_scheme,
            tag=req.tag,
            visibility=req.visibility,
            region=eff_region,
            endpoint=eff_endpoint,
            auth_config=eff_auth_config,
            auth_secrets=eff_auth_secrets,
            extra=eff_extra,
            activate=req.activate,
            scope=user.auth_scope,
        )
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _record_audit(
        user,
        action="protocol.provider_profile.upsert",
        resource_type="provider_profile",
        resource_id=saved["profile_id"],
        metadata={"provider": saved["provider"], "activate": req.activate},
    )
    return {"status": "success", "data": saved}


@router.post("/provider-profiles/{profile_id}/activate")
def activate_provider_profile(
    profile_id: str,
    user: CurrentUser = Depends(require_admin),
):
    try:
        saved = UnifiedCredentialVault().activate_provider_profile(
            profile_id, scope=user.auth_scope
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    _record_audit(
        user,
        action="protocol.provider_profile.activate",
        resource_type="provider_profile",
        resource_id=profile_id,
        metadata={"provider": saved.get("provider", "")},
    )
    return {"status": "success", "data": saved}


@router.delete("/provider-profiles/{profile_id}")
def delete_provider_profile(
    profile_id: str,
    user: CurrentUser = Depends(require_admin),
):
    try:
        deleted = UnifiedCredentialVault().delete_provider_profile(
            profile_id, scope=user.auth_scope
        )
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"凭据档案 '{profile_id}' 不存在")

    _record_audit(
        user,
        action="protocol.provider_profile.delete",
        resource_type="provider_profile",
        resource_id=profile_id,
    )
    return {"status": "success", "deleted": True}


@router.post("/provider-profiles/{profile_id}/test")
def test_provider_profile_route(
    profile_id: str,
    user: CurrentUser = Depends(require_operator),
):
    """Verify a Tier-1 cloud provider credential profile using live STS/token probe."""
    profile = UnifiedCredentialVault().get_provider_profile(
        profile_id,
        scope=user.auth_scope,
        include_secrets=True,
    )
    if profile is None:
        raise HTTPException(status_code=404, detail=f"凭据档案 '{profile_id}' 不存在")

    ctx = ExecutionContext(auth_scope=user.auth_scope, actor_subject=user.subject)
    res = test_provider_profile(profile, ctx=ctx)
    _record_audit(
        user,
        action="protocol.provider_profile.test",
        resource_type="provider_profile",
        resource_id=profile_id,
        outcome="SUCCESS" if res.get("ok") else "FAILED",
        metadata={
            "provider": res.get("provider"),
            "cost_ms": res.get("cost_ms"),
            "error_code": res.get("error_code"),
        },
    )
    return {"status": "success" if res.get("ok") else "fail", "is_ok": bool(res.get("ok")), "data": res}


@router.post("/services/{service_id}/environments")
def upsert_service_environment(
    service_id: str,
    req: ServiceEnvUpsertRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Create or update a Tier 2 service-level environment (standalone, cloned, or inheriting Tier 1)."""
    try:
        vault = UnifiedCredentialVault()
        provider_profile_id = req.provider_profile_id
        auth_scheme = req.auth_scheme
        auth_config = dict(req.auth_config or {})
        auth_secrets = req.auth_secrets
        extra = dict(req.extra or {})

        clone_sid = req.clone_from_env_id.strip()
        if clone_sid:
            src_env = vault.get_service_environment(
                service_id, env_id=clone_sid, scope=user.auth_scope, include_secrets=True
            )
            if src_env is not None:
                if not provider_profile_id.strip():
                    provider_profile_id = str(src_env.get("provider_profile_id") or "")
                if not auth_scheme.strip():
                    auth_scheme = str(src_env.get("auth_scheme") or "none")
                if not auth_config:
                    auth_config = dict(src_env.get("auth_config") or {})
                merged_extra = dict(src_env.get("extra") or {})
                merged_extra.update(extra)
                extra = merged_extra
                if auth_secrets is None and auth_scheme.strip().lower() == str(src_env.get("auth_scheme") or "").strip().lower():
                    src_sec = src_env.get("auth_secrets")
                    if isinstance(src_sec, dict) and src_sec:
                        auth_secrets = dict(src_sec)

        saved = vault.upsert_service_environment(
            service_id=service_id,
            env_id=req.env_id,
            protocol_id=req.protocol_id,
            name=req.name,
            tag=req.tag,
            provider_profile_id=provider_profile_id,
            endpoint=req.endpoint,
            region=req.region,
            auth_scheme=auth_scheme,
            auth_config=auth_config,
            auth_secrets=auth_secrets,
            extra=extra,
            activate=req.activate,
            scope=user.auth_scope,
        )
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _record_audit(
        user,
        action="protocol.service_env.upsert",
        resource_type="service_environment",
        resource_id=f"{service_id}:{saved['env_id']}",
        metadata={"protocol_id": saved["protocol_id"], "activate": req.activate},
    )
    return {"status": "success", "data": saved}


@router.post("/services/{service_id}/environments/{env_id}/activate")
def activate_service_environment(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    try:
        saved = UnifiedCredentialVault().activate_service_environment(
            service_id, env_id, scope=user.auth_scope
        )
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    _record_audit(
        user,
        action="protocol.service_env.activate",
        resource_type="service_environment",
        resource_id=f"{service_id}:{env_id}",
    )
    return {"status": "success", "data": saved}


@router.delete("/services/{service_id}/environments/{env_id}")
def delete_service_environment(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    try:
        deleted = UnifiedCredentialVault().delete_service_environment(
            service_id, env_id, scope=user.auth_scope
        )
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(
            status_code=404, detail=f"服务 '{service_id}' 下不存在环境 '{env_id}'"
        )

    _record_audit(
        user,
        action="protocol.service_env.delete",
        resource_type="service_environment",
        resource_id=f"{service_id}:{env_id}",
    )
    return {"status": "success", "deleted": True}


@router.post("/vault/migrate")
def migrate_legacy_vault_records(user: CurrentUser = Depends(require_admin)):
    """Idempotently migrate legacy cloud_environments and openapi_services into unified Vault."""
    counts = UnifiedCredentialVault().migrate_legacy_stores(scope=user.auth_scope)
    _record_audit(
        user,
        action="protocol.vault.migrate",
        resource_type="vault",
        resource_id=user.tenant_id or "local",
        metadata=counts,
    )
    return {"status": "success", "data": counts}


@router.post("/services/{service_id}/test")
def test_protocol_service_connection(
    service_id: str,
    req: ProtocolTestRequest,
    user: CurrentUser = Depends(require_operator),
):
    """Test connectivity and credentials for any registered protocol."""
    try:
        res = UniversalCloudClient().test_connection(
            service_id,
            protocol_id=req.protocol_id,
            env_id=req.env_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    is_ok = res.get("ActionStatus") == "OK"
    return {
        "status": "success" if is_ok else "fail",
        "is_ok": is_ok,
        "cost_ms": res.get("_cost_ms", 0),
        "service": service_id,
        "protocol_id": res.get("_protocol") or req.protocol_id,
        "response": res,
    }


@router.get("/catalog-services")
def list_protocol_catalog_services(user: CurrentUser = Depends(require_operator)):
    """List tenant-scoped dynamically imported cloud/protocol catalog services."""
    services = ProtocolCatalogStore().list_services(scope=user.auth_scope, include_catalog=False)
    return {"status": "success", "data": services}


@router.post("/aliyun/products/import")
def import_aliyun_product_catalog(
    req: AliyunProductImportRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Import an Alibaba Cloud product catalog from official metadata URL or offline JSON."""
    raw_text = str(req.meta_content or "").strip()
    try:
        if raw_text:
            meta_doc = json.loads(raw_text)
        else:
            if not req.version.strip():
                raise ValueError("在线拉取阿里云元数据时必须指定版本号 version (如 2014-05-26)")
            meta_doc = fetch_aliyun_metadata(
                req.product.strip(),
                req.version.strip(),
                ctx=ExecutionContext(auth_scope=user.auth_scope, actor_subject=user.subject),
            )

        built = parse_aliyun_metadata_catalog(
            meta_doc,
            product=req.product.strip(),
            version=req.version.strip(),
            service_id=req.service_id.strip(),
            service_name=req.name.strip(),
            endpoint=req.endpoint.strip(),
        )
        saved = ProtocolCatalogStore().upsert_service(
            service_id=built["service_id"],
            protocol_id="aliyun_acs3",
            provider="alibaba_cloud",
            product=built["product"],
            name=built["name"],
            short_name=built["short_name"],
            description=built["description"],
            default_version=built["version"],
            endpoint=built["endpoint"],
            doc_url=built["doc_url"],
            spec_hash=built["spec_hash"],
            catalog=built["endpoints"],
            high_risk_count=built["high_risk_count"],
            scope=user.auth_scope,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"导入阿里云产品失败: {exc}") from exc

    _record_audit(
        user,
        action="protocol.aliyun_product.import",
        resource_type="protocol_catalog_service",
        resource_id=saved["service_id"],
        metadata={"product": saved["product"], "api_count": saved["api_count"]},
    )
    return {"status": "success", "data": saved}


@router.delete("/catalog-services/{service_id}")
def delete_protocol_catalog_service(
    service_id: str,
    user: CurrentUser = Depends(require_admin),
):
    deleted = ProtocolCatalogStore().delete_service(service_id, scope=user.auth_scope)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"云服务目录 '{service_id}' 不存在")

    vault = UnifiedCredentialVault()
    for env_item in vault.list_service_environments(
        service_id=service_id, scope=user.auth_scope, include_secrets=False
    ):
        with suppress(Exception):
            vault.delete_service_environment(
                service_id, str(env_item["env_id"]), scope=user.auth_scope
            )

    _record_audit(
        user,
        action="protocol.catalog_service.delete",
        resource_type="protocol_catalog_service",
        resource_id=service_id,
    )
    return {"status": "success", "deleted": True}


@router.get("/aliyun/presets")
def list_aliyun_product_presets(_user: CurrentUser = Depends(require_operator)):
    """Return curated Alibaba Cloud product catalog presets for one-click onboarding."""
    return {"status": "success", "data": ALIYUN_PRODUCT_PRESETS}


@router.get("/service-presets")
def list_service_preset_templates(_user: CurrentUser = Depends(require_operator)):
    """List out-of-the-box SaaS (WeCom/Feishu/DingTalk) and Multi-Cloud (AWS/GCP/Azure) presets."""
    return {"status": "success", "data": SERVICE_PRESET_TEMPLATES}


def _origin_key(url: str) -> tuple[str, str] | None:
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ("invalid", raw)
    scheme = (parsed.scheme or "").lower()
    netloc = (parsed.netloc or "").lower()
    if not scheme or not netloc:
        return ("relative", raw)
    return (scheme, netloc)


def _assert_no_origin_override_with_stored_secrets(
    *,
    persisted_config: dict[str, Any],
    persisted_endpoint: str,
    persisted_scheme: str = "",
    caller_config: dict[str, Any],
    caller_endpoint: str,
    caller_scheme: str = "",
    caller_secrets: dict[str, str],
) -> None:
    """Prevent reusing stored secrets against caller-overridden target origins/tenants/schemes."""
    if caller_scheme and persisted_scheme and caller_scheme.strip().lower() != persisted_scheme.strip().lower():
        raise HTTPException(
            status_code=400,
            detail="切换鉴权方式时请重新提供鉴权密钥，禁止复用已保存凭据",
        )
    for url_key in ("token_url", "token_uri"):
        new_val = str(caller_config.get(url_key) or "").strip()
        old_val = str(persisted_config.get(url_key) or "").strip()
        if new_val and (not old_val or _origin_key(new_val) != _origin_key(old_val)):
            raise HTTPException(
                status_code=400,
                detail="修改目标地址时请重新提供鉴权密钥，禁止复用已保存凭据",
            )
    new_ep = str(caller_endpoint or "").strip()
    old_ep = str(persisted_endpoint or "").strip()
    if new_ep and (not old_ep or _origin_key(new_ep) != _origin_key(old_ep)):
        raise HTTPException(
            status_code=400,
            detail="修改目标地址时请重新提供鉴权密钥，禁止复用已保存凭据",
        )
    new_tenant = str(caller_config.get("tenant_id") or "").strip()
    old_tenant = str(persisted_config.get("tenant_id") or "").strip()
    if new_tenant and (not old_tenant or new_tenant != old_tenant):
        raise HTTPException(
            status_code=400,
            detail="修改 tenant_id 时请重新提供鉴权密钥，禁止复用已保存凭据",
        )


@router.post("/auth/test-token")
def test_auth_configuration_route(
    req: AuthTestTokenRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Test endpoint login, OAuth2 exchange, HMAC template, or static auth config immediately."""
    caller_config = dict(req.auth_config or {})
    caller_secrets = {
        str(k): str(v)
        for k, v in (req.auth_secrets or {}).items()
        if str(k).strip() and v is not None and str(v) != ""
    }
    caller_endpoint = str(req.endpoint or "").strip()
    merged_config = dict(caller_config)
    merged_secrets = dict(caller_secrets)
    endpoint = caller_endpoint
    provider = str(req.provider or "").strip()
    region = str(req.region or "").strip()

    vault = UnifiedCredentialVault()
    clean_sid = str(req.service_id or "").strip().lower()
    clean_eid = str(req.env_id or "").strip()
    clean_pid = str(req.provider_profile_id or "").strip()

    try:
        if clean_pid:
            prof = vault.get_provider_profile(clean_pid, scope=user.auth_scope, include_secrets=True)
            if prof is not None:
                _assert_no_origin_override_with_stored_secrets(
                    persisted_config=prof.get("auth_config") or {},
                    persisted_endpoint=str(prof.get("endpoint") or ""),
                    persisted_scheme=str(prof.get("auth_scheme") or ""),
                    caller_config=caller_config,
                    caller_endpoint=caller_endpoint,
                    caller_scheme=str(req.auth_scheme or ""),
                    caller_secrets=caller_secrets,
                )
                merged_config = {**(prof.get("auth_config") or {}), **merged_config}
                merged_secrets = {**(prof.get("auth_secrets") or {}), **merged_secrets}
                endpoint = endpoint or str(prof.get("endpoint") or "")
                provider = provider or str(prof.get("provider") or "")
                region = region or str(prof.get("region") or "")

        if clean_sid:
            env = vault.get_service_environment(
                clean_sid,
                env_id=clean_eid or None,
                scope=user.auth_scope,
                include_secrets=True,
            )
            if env is not None:
                _assert_no_origin_override_with_stored_secrets(
                    persisted_config=env.get("auth_config") or {},
                    persisted_endpoint=str(env.get("endpoint") or ""),
                    persisted_scheme=str(env.get("auth_scheme") or ""),
                    caller_config=caller_config,
                    caller_endpoint=caller_endpoint,
                    caller_scheme=str(req.auth_scheme or ""),
                    caller_secrets=caller_secrets,
                )
                merged_config = {**(env.get("auth_config") or {}), **merged_config}
                merged_secrets = {**(env.get("auth_secrets") or {}), **merged_secrets}
                endpoint = endpoint or str(env.get("endpoint") or "")
                region = region or str(env.get("region") or "")
                bound_pid = str(env.get("provider_profile_id") or "").strip()
                if bound_pid and not clean_pid:
                    prof = vault.get_provider_profile(bound_pid, scope=user.auth_scope, include_secrets=True)
                    if prof is not None:
                        _assert_no_origin_override_with_stored_secrets(
                            persisted_config=prof.get("auth_config") or {},
                            persisted_endpoint=str(prof.get("endpoint") or ""),
                            persisted_scheme=str(prof.get("auth_scheme") or ""),
                            caller_config=caller_config,
                            caller_endpoint=caller_endpoint,
                            caller_scheme=str(req.auth_scheme or ""),
                            caller_secrets=caller_secrets,
                        )
                        merged_config = {**(prof.get("auth_config") or {}), **merged_config}
                        merged_secrets = {**(prof.get("auth_secrets") or {}), **merged_secrets}
                        provider = provider or str(prof.get("provider") or "")
    except EnvVaultPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    ctx = ExecutionContext(auth_scope=user.auth_scope, actor_subject=user.subject)
    res = test_auth_configuration(
        auth_scheme=req.auth_scheme,
        auth_config=merged_config,
        auth_secrets=merged_secrets,
        endpoint=endpoint,
        provider=provider,
        region=region,
        ctx=ctx,
    )
    _record_audit(
        user,
        action="protocol.auth.test_token",
        resource_type="auth_config",
        resource_id=clean_sid or clean_pid or req.auth_scheme,
        outcome="SUCCESS" if res.get("ok") else "FAILED",
        metadata={"auth_scheme": res.get("auth_scheme"), "cost_ms": res.get("cost_ms")},
    )
    return {
        "status": "success" if res.get("ok") else "fail",
        "is_ok": bool(res.get("ok")),
        "data": res,
    }


@router.post("/import/preview")
def preview_universal_api_import(
    req: UniversalImportPreviewRequest,
    user: CurrentUser = Depends(require_operator),
):
    """Auto-detect OpenAPI 3.x / Swagger 2.0 / Postman v2.x / cURL and preview parsed endpoints."""
    try:
        raw_text = str(req.raw_content or "").strip()
        clean_spec_url = str(req.spec_url or "").strip()
        if clean_spec_url and not clean_spec_url.lower().startswith(("http://", "https://")):
            raise ValueError("spec_url 仅支持 http:// 或 https:// 协议")
        if not raw_text and clean_spec_url:
            raw_text = fetch_openapi_spec(clean_spec_url, scope=user.auth_scope)
        detected = detect_and_convert_to_openapi_spec(
            raw_text,
            default_base_url=req.base_url.strip(),
            default_title=req.name.strip(),
        )
        candidate_sid = (req.service_id.strip() or detected["suggested_name"] or "imported_api")
        clean_sid = slugify_service_id(candidate_sid)
        built = build_openapi_catalog(
            detected["openapi_doc"],
            service_id=clean_sid,
            service_name=req.name.strip(),
            base_url=req.base_url.strip(),
            spec_url=clean_spec_url,
            allow_missing_base_url=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"识别导入内容失败: {exc}") from exc

    stats = built.get("stats") or {}
    endpoints_preview = [
        {
            "api_id": ep.get("api_id"),
            "command": ep.get("command"),
            "name": ep.get("name"),
            "http_method": ep.get("http_method"),
            "path_template": ep.get("path_template"),
            "access_level": ep.get("access_level"),
            "category": ep.get("category"),
        }
        for ep in (built.get("endpoints") or [])[:100]
    ]
    raw_suggested_auth = detected.get("suggested_auth") or {}
    suggested_auth_preview = (
        {
            "auth_type": str(raw_suggested_auth.get("auth_type") or "none"),
            "auth_config": dict(raw_suggested_auth.get("auth_config") or {}),
            "has_secret": bool(raw_suggested_auth.get("auth_secrets")),
        }
        if raw_suggested_auth
        else {}
    )
    return {
        "status": "success",
        "data": {
            "detected_format": detected["detected_format"],
            "base_url": built.get("base_url") or "",
            "base_url_required": not bool(built.get("base_url")),
            "suggested_service_id": built.get("service_id"),
            "suggested_name": built.get("name"),
            "suggested_auth": suggested_auth_preview,
            "api_count": stats.get("api_count", len(built.get("endpoints") or [])),
            "high_risk_count": stats.get("high_risk_count", 0),
            "endpoints": endpoints_preview,
        },
    }


@router.post("/import/services")
def import_universal_api_service(
    req: UniversalImportServiceRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Auto-detect OpenAPI 3.x / Swagger 2.0 / Postman v2.x / cURL and persist as an API service."""
    try:
        raw_text = str(req.raw_content or "").strip()
        clean_spec_url = str(req.spec_url or "").strip()
        if clean_spec_url and not clean_spec_url.lower().startswith(("http://", "https://")):
            raise ValueError("spec_url 仅支持 http:// 或 https:// 协议")
        if not raw_text and clean_spec_url:
            raw_text = fetch_openapi_spec(clean_spec_url, scope=user.auth_scope)
        detected = detect_and_convert_to_openapi_spec(
            raw_text,
            default_base_url=req.base_url.strip(),
            default_title=req.name.strip(),
        )
        candidate_sid = req.service_id.strip() or detected["suggested_name"] or "imported_api"
        clean_sid = slugify_service_id(candidate_sid)
        built = build_openapi_catalog(
            detected["openapi_doc"],
            service_id=clean_sid,
            service_name=req.name.strip(),
            base_url=req.base_url.strip(),
            spec_url=clean_spec_url,
            allow_missing_base_url=True,
        )
        clean_base = validate_base_url(built.get("base_url") or req.base_url.strip())
        suggested_auth = detected.get("suggested_auth") or {}
        resolved_auth_type = (
            req.auth_type.strip().lower()
            if req.auth_type and req.auth_type.strip().lower() != "none"
            else str(suggested_auth.get("auth_type") or "none").lower()
        )
        resolved_auth_cfg = req.auth_config or dict(suggested_auth.get("auth_config") or {})
        resolved_auth_sec = req.auth_secrets if req.auth_secrets is not None else dict(suggested_auth.get("auth_secrets") or {})
        legacy_oa_auth = {"none", "bearer", "api_key", "basic", "headers"}
        store_auth_type = resolved_auth_type if resolved_auth_type in legacy_oa_auth else "none"

        oa_store = OpenApiServiceStore()
        existed_before = (
            oa_store.get_service(
                built["service_id"], scope=user.auth_scope, include_secrets=False, include_catalog=False
            )
            is not None
        )
        saved = oa_store.upsert_service(
            scope=user.auth_scope,
            service_id=built["service_id"],
            name=built["name"],
            short_name=req.short_name.strip() or built["short_name"],
            description=req.description.strip() or built["description"],
            base_url=clean_base,
            spec_url=clean_spec_url,
            auth_type=store_auth_type,
            auth_config=resolved_auth_cfg if store_auth_type != "none" else {},
            auth_secrets=resolved_auth_sec if store_auth_type != "none" else {},
            spec_hash=built["spec_hash"],
            catalog=built["endpoints"],
            business_group=req.business_group.strip(),
            tags=req.tags,
            env_id=req.env_id.strip() or "default",
            env_name=req.env_name.strip() or "默认环境",
            env_tag=req.env_tag.strip() or "PROD",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"导入服务失败: {exc}") from exc

    try:
        clean_provider_pid = req.provider_profile_id.strip()
        extra_payload = {"default_params": dict(req.default_params)} if req.default_params else {}
        if resolved_auth_type not in legacy_oa_auth or clean_provider_pid or extra_payload:
            UnifiedCredentialVault().upsert_service_environment(
                service_id=saved["service_id"],
                env_id=req.env_id.strip() or "default",
                protocol_id="openapi_http",
                name=req.env_name.strip() or "默认环境",
                tag=req.env_tag.strip() or "PROD",
                provider_profile_id=clean_provider_pid,
                endpoint=clean_base,
                auth_scheme=resolved_auth_type,
                auth_config=resolved_auth_cfg,
                auth_secrets=resolved_auth_sec,
                extra=extra_payload,
                activate=True,
                scope=user.auth_scope,
            )
        else:
            UnifiedCredentialVault().sync_openapi_service_environments(
                saved["service_id"], scope=user.auth_scope
            )
    except Exception as exc:
        if not existed_before:
            with suppress(Exception):
                oa_store.delete_service(saved["service_id"], scope=user.auth_scope)
        raise HTTPException(status_code=500, detail=f"写入统一凭据库失败: {exc}") from exc
    stats = built.get("stats") or {}
    _record_audit(
        user,
        action="protocol.universal_import",
        resource_type="openapi_service",
        resource_id=saved["service_id"],
        metadata={
            "detected_format": detected["detected_format"],
            "api_count": stats.get("api_count", len(built.get("endpoints") or [])),
        },
    )
    return {"status": "success", "detected_format": detected["detected_format"], "data": saved}


@router.post("/custom/services")
def upsert_custom_http_rpc_service(
    req: CustomServiceCreateRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Create or update a declarative custom HTTP / RPC service with zero Python code."""
    try:
        built = build_custom_rpc_catalog(
            service_id=req.service_id.strip() or req.name.strip(),
            name=req.name.strip(),
            short_name=req.short_name.strip(),
            description=req.description.strip(),
            base_url=req.base_url.strip(),
            rpc_profile=req.rpc_profile,
            endpoints=[ep.model_dump() for ep in req.endpoints],
            summary_fields=req.summary_fields,
        )
        saved_catalog = ProtocolCatalogStore().upsert_service(
            service_id=built["service_id"],
            protocol_id="custom_http_rpc",
            provider="custom",
            product=built["service_id"],
            name=built["name"],
            short_name=built["short_name"],
            description=built["description"],
            default_version=str(built["rpc_profile"].get("version") or ""),
            endpoint=built["base_url"],
            doc_url="",
            spec_hash=built["spec_hash"],
            catalog=built["endpoints"],
            high_risk_count=built["high_risk_count"],
            scope=user.auth_scope,
        )
        extra_payload: dict[str, Any] = {}
        if built["rpc_profile"]:
            extra_payload["rpc_profile"] = built["rpc_profile"]
        if built.get("summary_fields"):
            extra_payload["summary_fields"] = built["summary_fields"]
        if req.default_params:
            extra_payload["default_params"] = dict(req.default_params)

        saved_env = UnifiedCredentialVault().upsert_service_environment(
            service_id=built["service_id"],
            env_id=req.env_id.strip() or "default",
            protocol_id="custom_http_rpc",
            name=req.env_name.strip() or "默认环境",
            tag=req.env_tag.strip() or "PROD",
            provider_profile_id=req.provider_profile_id.strip(),
            endpoint=built["base_url"],
            auth_scheme=req.auth_scheme.strip().lower() or "none",
            auth_config=req.auth_config,
            auth_secrets=req.auth_secrets,
            extra=extra_payload,
            activate=True,
            scope=user.auth_scope,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"创建自定义服务失败: {exc}") from exc

    _record_audit(
        user,
        action="protocol.custom_service.upsert",
        resource_type="protocol_catalog_service",
        resource_id=built["service_id"],
        metadata={"api_count": saved_catalog["api_count"], "auth_scheme": saved_env["auth_scheme"]},
    )
    return {
        "status": "success",
        "data": {**saved_catalog, "environment": saved_env},
    }


def _openapi_ep_to_custom_ep(ep: dict[str, Any]) -> dict[str, Any]:
    locs = ep.get("param_locations") if isinstance(ep.get("param_locations"), dict) else {}
    fields = []
    for f in ep.get("fields") or []:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("name") or "").strip()
        if not fname:
            continue
        item = dict(f)
        item["location"] = str(locs.get(fname) or f.get("location") or "body")
        fields.append(item)
    return {
        "operation_id": str(ep.get("command") or ep.get("api_id") or "").strip(),
        "action": str(ep.get("action") or ep.get("raw_command") or ep.get("command") or "").strip(),
        "name": str(ep.get("name") or ep.get("command") or "").strip(),
        "description": str(ep.get("description") or "").strip(),
        "category": str(ep.get("category") or "自定义接口").strip() or "自定义接口",
        "http_method": str(ep.get("http_method") or "POST").upper(),
        "path_template": str(ep.get("path_template") or "/").strip() or "/",
        "version": str(ep.get("version") or "").strip(),
        "is_destructive": bool(ep.get("is_destructive")),
        "access_level": str(ep.get("access_level") or ""),
        "fields": fields,
        "sample_payload": dict(ep.get("sample_payload") or {}) if isinstance(ep.get("sample_payload"), dict) else {},
        "summary_fields": list(ep.get("summary_fields") or []) if isinstance(ep.get("summary_fields"), list) else [],
    }


def _custom_ep_to_openapi_ep(service_id: str, ep: CustomServiceEndpointInput, base_url: str) -> dict[str, Any]:
    clean_sid = slugify_service_id(service_id)
    built = build_custom_rpc_catalog(
        service_id=clean_sid,
        name=clean_sid,
        base_url=base_url or "https://api.example.com",
        endpoints=[ep.model_dump()],
    )["endpoints"][0]
    built["protocol"] = "openapi"
    built["protocol_id"] = "openapi_http"
    built["request_body_mode"] = "none" if built["http_method"] in {"GET", "HEAD", "OPTIONS"} else "json"
    built["request_content_type"] = "" if built["request_body_mode"] == "none" else "application/json"
    return built


@router.get("/custom/services/{service_id}")
def get_custom_http_rpc_service(
    service_id: str,
    user: CurrentUser = Depends(require_operator),
):
    """Fetch full custom HTTP/RPC service catalog, environments, and rpc_profile for editing."""
    clean_sid = str(service_id or "").strip().lower()
    svc = ProtocolCatalogStore().get_service(clean_sid, scope=user.auth_scope, include_catalog=True)
    if svc is None:
        raise HTTPException(status_code=404, detail=f"自定义服务 '{service_id}' 不存在")
    envs = UnifiedCredentialVault().list_service_environments(
        clean_sid, scope=user.auth_scope, include_secrets=False
    )
    active_env = next((e for e in envs if e.get("is_active")), envs[0] if envs else None)
    rpc_profile: dict[str, Any] = {}
    default_params: dict[str, Any] = {}
    summary_fields: list[list[str]] = []
    if active_env and isinstance(active_env.get("extra"), dict):
        if isinstance(active_env["extra"].get("rpc_profile"), dict):
            rpc_profile = dict(active_env["extra"]["rpc_profile"])
        if isinstance(active_env["extra"].get("default_params"), dict):
            default_params = dict(active_env["extra"]["default_params"])
        if isinstance(active_env["extra"].get("summary_fields"), list):
            summary_fields = list(active_env["extra"]["summary_fields"])
    if not rpc_profile:
        for ep in svc.get("catalog") or []:
            if isinstance(ep, dict) and isinstance(ep.get("rpc_profile"), dict) and ep["rpc_profile"]:
                rpc_profile = dict(ep["rpc_profile"])
                break
    if not summary_fields:
        for ep in svc.get("catalog") or []:
            if isinstance(ep, dict) and isinstance(ep.get("summary_fields"), list) and ep["summary_fields"]:
                summary_fields = list(ep["summary_fields"])
                break
    return {
        "status": "success",
        "data": {
            **svc,
            "environments": envs,
            "active_environment": active_env,
            "rpc_profile": rpc_profile,
            "default_params": default_params,
            "summary_fields": summary_fields,
        },
    }


@router.post("/services/{service_id}/endpoints/append")
def append_service_endpoints(
    service_id: str,
    req: AppendEndpointsRequest,
    user: CurrentUser = Depends(require_admin),
):
    """Append endpoints (from cURL / Postman / Swagger / OpenAPI or manual form) to any existing service."""
    clean_sid = str(service_id or "").strip().lower()
    raw_text = str(req.raw_content or "").strip()
    if not raw_text and not req.endpoints:
        raise HTTPException(status_code=400, detail="请粘贴 cURL/文档内容或填写至少 1 个接口")

    cat_svc = ProtocolCatalogStore().get_service(clean_sid, scope=user.auth_scope, include_catalog=True)
    if cat_svc is not None:
        try:
            envs = UnifiedCredentialVault().list_service_environments(
                clean_sid, scope=user.auth_scope, include_secrets=False
            )
            active_env = next((e for e in envs if e.get("is_active")), envs[0] if envs else None)
            rpc_profile: dict[str, Any] = {}
            if active_env and isinstance(active_env.get("extra"), dict) and isinstance(active_env["extra"].get("rpc_profile"), dict):
                rpc_profile = dict(active_env["extra"]["rpc_profile"])
            if not rpc_profile:
                for ep in cat_svc.get("catalog") or []:
                    if isinstance(ep, dict) and isinstance(ep.get("rpc_profile"), dict):
                        rpc_profile = dict(ep["rpc_profile"])
                        break

            incoming: list[dict[str, Any]] = []
            if raw_text:
                detected = detect_and_convert_to_openapi_spec(
                    raw_text, default_base_url=str(cat_svc.get("endpoint") or "https://api.example.com")
                )
                built_oa = build_openapi_catalog(
                    detected["openapi_doc"],
                    service_id=clean_sid,
                    service_name=str(cat_svc.get("name") or clean_sid),
                    base_url=str(cat_svc.get("endpoint") or ""),
                    allow_missing_base_url=True,
                )
                incoming.extend(_openapi_ep_to_custom_ep(ep) for ep in (built_oa.get("endpoints") or []))
            if req.endpoints:
                incoming.extend(ep.model_dump() for ep in req.endpoints)
            if not incoming:
                raise ValueError("未能从输入中解析出有效接口")

            merged_raw: dict[str, dict[str, Any]] = {}
            order: list[str] = []
            for existing in cat_svc.get("catalog") or []:
                if not isinstance(existing, dict):
                    continue
                conv = _openapi_ep_to_custom_ep(existing)
                key = str(existing.get("api_id") or f"{clean_sid}_{conv['operation_id']}")
                merged_raw[key] = conv
                order.append(key)
            for item in incoming:
                preview_single = build_custom_rpc_catalog(
                    service_id=clean_sid,
                    name=str(cat_svc.get("name") or clean_sid),
                    base_url=str(cat_svc.get("endpoint") or "https://api.example.com"),
                    rpc_profile=rpc_profile,
                    endpoints=[item],
                )
                aid = str(preview_single["endpoints"][0]["api_id"])
                if aid not in merged_raw:
                    order.append(aid)
                merged_raw[aid] = item

            summary_fields: list[Any] = []
            if active_env and isinstance(active_env.get("extra"), dict) and isinstance(active_env["extra"].get("summary_fields"), list):
                summary_fields = list(active_env["extra"]["summary_fields"])
            rebuilt = build_custom_rpc_catalog(
                service_id=clean_sid,
                name=str(cat_svc.get("name") or clean_sid),
                short_name=str(cat_svc.get("short_name") or ""),
                description=str(cat_svc.get("description") or ""),
                base_url=str(cat_svc.get("endpoint") or "https://api.example.com"),
                rpc_profile=rpc_profile,
                summary_fields=summary_fields,
                endpoints=[merged_raw[k] for k in order],
            )
            saved = ProtocolCatalogStore().upsert_service(
                service_id=clean_sid,
                protocol_id=str(cat_svc.get("protocol_id") or "custom_http_rpc"),
                provider=str(cat_svc.get("provider") or "custom"),
                product=str(cat_svc.get("product") or clean_sid),
                name=rebuilt["name"],
                short_name=rebuilt["short_name"],
                description=rebuilt["description"],
                default_version=str(rpc_profile.get("version") or cat_svc.get("default_version") or ""),
                endpoint=rebuilt["base_url"],
                doc_url=str(cat_svc.get("doc_url") or ""),
                spec_hash=rebuilt["spec_hash"],
                catalog=rebuilt["endpoints"],
                high_risk_count=rebuilt["high_risk_count"],
                scope=user.auth_scope,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _record_audit(
            user,
            action="protocol.endpoints.append",
            resource_type="protocol_catalog_service",
            resource_id=clean_sid,
            metadata={"added_or_updated": len(incoming), "total": saved["api_count"]},
        )
        return {"status": "success", "added_or_updated": len(incoming), "data": saved}

    oa_svc = OpenApiServiceStore().get_service(clean_sid, scope=user.auth_scope, include_catalog=False)
    if oa_svc is not None:
        try:
            incoming_oa: list[dict[str, Any]] = []
            if raw_text:
                detected = detect_and_convert_to_openapi_spec(
                    raw_text, default_base_url=str(oa_svc.get("base_url") or "https://api.example.com")
                )
                built_oa = build_openapi_catalog(
                    detected["openapi_doc"],
                    service_id=clean_sid,
                    service_name=str(oa_svc.get("name") or clean_sid),
                    base_url=str(oa_svc.get("base_url") or ""),
                    allow_missing_base_url=True,
                )
                incoming_oa.extend(built_oa.get("endpoints") or [])
            if req.endpoints:
                base_u = str(oa_svc.get("base_url") or "https://api.example.com")
                incoming_oa.extend(_custom_ep_to_openapi_ep(clean_sid, ep, base_u) for ep in req.endpoints)
            if not incoming_oa:
                raise ValueError("未能从输入中解析出有效接口")
            saved_oa = OpenApiServiceStore().append_endpoints(
                clean_sid, incoming_oa, scope=user.auth_scope
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _record_audit(
            user,
            action="protocol.endpoints.append",
            resource_type="openapi_service",
            resource_id=clean_sid,
            metadata={"added_or_updated": len(incoming_oa), "total": saved_oa["api_count"]},
        )
        return {"status": "success", "added_or_updated": len(incoming_oa), "data": saved_oa}

    raise HTTPException(status_code=404, detail=f"服务 '{service_id}' 不存在")
