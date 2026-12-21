"""Unified configuration API router (/api/config/*) across ALL service protocols."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from core.auth import CurrentUser, require_admin, require_operator
from core.cloud_client import UniversalCloudClient
from core.openapi_store import OpenApiServiceStore
from core.persistence import SqliteAuditStore, database_path
from core.protocols import UnifiedCredentialVault
from core.protocols.catalogs import ProtocolCatalogStore
from core.protocols.models import ExecutionContext
from core.registry import registry

router = APIRouter(prefix="/api/config", tags=["unified-config"])

_BUILTIN_PROTOCOLS = frozenset({"tc_im_v4", "tc_api3"})
_OPENAPI_LEGACY_AUTH_SCHEMES = frozenset({"none", "bearer", "api_key", "basic", "headers"})


def _write_audit(
    user: CurrentUser,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    outcome: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        SqliteAuditStore(database_path()).append(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            actor_subject=user.subject,
            issuer=user.auth_scope.issuer,
            tenant_id=user.auth_scope.tenant_id,
            metadata=metadata or {},
        )
    except Exception:
        pass


def _resolve_service_record(service_id: str, user: CurrentUser) -> dict[str, Any]:
    clean_sid = str(service_id or "").strip().lower()
    services = registry.list_services()
    hit = next((s for s in services if str(s.get("id") or "").strip().lower() == clean_sid), None)
    if hit is None:
        raise HTTPException(status_code=404, detail=f"未找到服务 '{service_id}'")
    return hit


def _normalize_env_item(raw: dict[str, Any]) -> dict[str, Any]:
    raw_extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
    safe_extra = dict(raw_extra)
    raw_push_key = safe_extra.pop("live_push_key", None)
    raw_play_key = safe_extra.pop("live_play_key", None)
    has_push_key = bool(raw_push_key) or bool(raw.get("has_live_push_key")) or bool(safe_extra.get("has_live_push_key"))
    has_play_key = bool(raw_play_key) or bool(raw.get("has_live_play_key")) or bool(safe_extra.get("has_live_play_key"))
    safe_extra["has_live_push_key"] = has_push_key
    safe_extra["has_live_play_key"] = has_play_key
    return {
        "env_id": str(raw.get("env_id") or raw.get("id") or "default"),
        "name": str(raw.get("name") or "默认环境"),
        "tag": str(raw.get("tag") or "PROD"),
        "visibility": str(safe_extra.get("visibility") or raw.get("visibility") or "tenant"),
        "remark": str(safe_extra.get("remark") or raw.get("remark") or ""),
        "endpoint": str(raw.get("endpoint") or raw.get("base_url") or ""),
        "region": str(raw.get("region") or ""),
        "provider_profile_id": str(raw.get("provider_profile_id") or ""),
        "auth_scheme": str(raw.get("auth_scheme") or raw.get("auth_type") or "none").lower(),
        "auth_config": raw.get("auth_config") if isinstance(raw.get("auth_config"), dict) else {},
        "has_credentials": bool(raw.get("has_credentials")),
        "extra": safe_extra,
        "is_active": bool(raw.get("is_active")),
    }


def _build_uniform_service(
    svc: dict[str, Any],
    *,
    vault: UnifiedCredentialVault,
    user: CurrentUser,
    oa_store: OpenApiServiceStore,
    cat_store: ProtocolCatalogStore,
    include_endpoints: bool = False,
) -> dict[str, Any]:
    sid = str(svc.get("id") or "").strip().lower()
    proto_id = str(svc.get("protocol_id") or svc.get("protocol") or "tc_api3").strip().lower()
    is_builtin = bool(svc.get("is_builtin")) or proto_id in _BUILTIN_PROTOCOLS

    if proto_id == "openapi_http":
        existing_vault = vault.list_service_environments(sid, scope=user.auth_scope, include_secrets=False)
        if not existing_vault:
            try:
                vault.sync_openapi_service_environments(sid, scope=user.auth_scope)
            except Exception:
                pass

    vault_envs = vault.list_service_environments(sid, scope=user.auth_scope, include_secrets=False)
    envs = [_normalize_env_item(e) for e in vault_envs]
    if not envs:
        # Synthesize single default entry from registry summary if no vault env yet
        envs = [
            _normalize_env_item(
                {
                    "env_id": svc.get("active_env_id") or "default",
                    "name": svc.get("active_env_name") or "默认环境",
                    "tag": svc.get("active_env_tag") or ("DEV" if is_builtin else "PROD"),
                    "endpoint": svc.get("base_url") or "",
                    "auth_scheme": "tc_im_usersig" if proto_id == "tc_im_v4" else ("tc3_hmac_sha256" if proto_id == "tc_api3" else "none"),
                    "is_active": True,
                }
            )
        ]

    active_env = next((e for e in envs if e["is_active"]), envs[0])

    spec_url = str(svc.get("doc_url") or "")
    business_group = str(svc.get("business_group") or "")
    tags = svc.get("tags") if isinstance(svc.get("tags"), list) else []
    summary_fields = svc.get("summary_fields") if isinstance(svc.get("summary_fields"), list) else []
    api_count = int(svc.get("api_count") or 0)
    high_risk_count = 0

    raw_endpoints: list[dict[str, Any]] = []
    if proto_id == "openapi_http":
        oa_detail = oa_store.get_service(sid, scope=user.auth_scope, include_catalog=include_endpoints)
        if oa_detail:
            spec_url = str(oa_detail.get("spec_url") or spec_url)
            business_group = str(oa_detail.get("business_group") or business_group)
            if isinstance(oa_detail.get("tags"), list):
                tags = oa_detail["tags"]
            api_count = int(oa_detail.get("api_count") or api_count)
            high_risk_count = int(oa_detail.get("high_risk_count") or 0)
            if include_endpoints:
                raw_endpoints = list(oa_detail.get("catalog") or [])
    elif not is_builtin:
        cat_detail = cat_store.get_service(sid, scope=user.auth_scope, include_catalog=include_endpoints)
        if cat_detail:
            spec_url = str(cat_detail.get("doc_url") or spec_url)
            business_group = str(cat_detail.get("business_group") or business_group)
            if isinstance(cat_detail.get("tags"), list):
                tags = cat_detail["tags"]
            if isinstance(cat_detail.get("summary_fields"), list):
                summary_fields = cat_detail["summary_fields"]
            api_count = int(cat_detail.get("api_count") or api_count)
            high_risk_count = int(cat_detail.get("high_risk_count") or 0)
            if include_endpoints:
                raw_endpoints = list(cat_detail.get("catalog") or [])
    elif include_endpoints:
        raw_endpoints = list(registry.list_apis(service_type=sid))

    # Overlay unified UI metadata (supports built-in & OpenAPI summary_fields)
    ui_meta = vault.get_service_ui_metadata(sid, scope=user.auth_scope)
    if not business_group and ui_meta.get("business_group"):
        business_group = ui_meta["business_group"]
    if not tags and ui_meta.get("tags"):
        tags = ui_meta["tags"]
    if not summary_fields and ui_meta.get("summary_fields"):
        summary_fields = ui_meta["summary_fields"]

    out: dict[str, Any] = {
        "service_id": sid,
        "name": str(svc.get("name") or sid.upper()),
        "short_name": str(svc.get("short_name") or svc.get("name") or sid.upper()),
        "description": str(svc.get("description") or ""),
        "protocol_id": proto_id,
        "provider": str(svc.get("provider") or ("tencent_cloud" if is_builtin else "")),
        "is_builtin": is_builtin,
        "business_group": business_group,
        "tags": tags,
        "summary_fields": summary_fields,
        "spec_url": spec_url,
        "supports_sync": proto_id == "openapi_http" and bool(spec_url),
        "supports_custom_endpoints": proto_id == "custom_http_rpc",
        "supports_risk_override": proto_id in {"openapi_http", "custom_http_rpc", "aliyun_acs3"},
        "api_count": api_count,
        "high_risk_count": high_risk_count,
        "active_env_id": active_env["env_id"],
        "active_env_name": active_env["name"],
        "active_env_tag": active_env["tag"],
        "base_url": active_env["endpoint"] or str(svc.get("base_url") or ""),
        "capabilities": svc.get("capabilities") if isinstance(svc.get("capabilities"), dict) else {},
        "environments": envs,
    }

    if include_endpoints:
        endpoints: list[dict[str, Any]] = []
        for item in raw_endpoints:
            if not isinstance(item, dict):
                continue
            is_destr = bool(item.get("is_destructive") or item.get("is_high_risk"))
            access_level = str(item.get("access_level") or ("high_risk" if is_destr else "write" if str(item.get("http_method") or "POST").upper() in {"POST", "PUT", "PATCH", "DELETE"} else "read")).lower()
            if access_level not in {"read", "write", "high_risk"}:
                access_level = "high_risk" if is_destr else "write"
            fields = item.get("fields")
            endpoints.append(
                {
                    "api_id": str(item.get("api_id") or item.get("action") or item.get("command") or ""),
                    "name": str(item.get("name") or item.get("action") or item.get("command") or ""),
                    "command": str(item.get("command") or item.get("path_template") or item.get("action") or ""),
                    "action": str(item.get("action") or ""),
                    "http_method": str(item.get("http_method") or "POST").upper(),
                    "path_template": str(item.get("path_template") or item.get("command") or "/"),
                    "category": str(item.get("category") or "默认分组"),
                    "access_level": access_level,
                    "is_destructive": access_level == "high_risk" or is_destr,
                    "field_count": len(fields) if isinstance(fields, list) else int(item.get("field_count") or 0),
                }
            )
        out["endpoints"] = endpoints
        if not high_risk_count:
            out["high_risk_count"] = sum(1 for e in endpoints if e["access_level"] == "high_risk")
    return out


class UnifiedServicePatchRequest(BaseModel):
    name: str | None = None
    business_group: str | None = None
    tags: list[str] | None = None
    summary_fields: list[list[str]] | None = None


class UnifiedEnvSaveRequest(BaseModel):
    env_id: str = ""
    name: str = ""
    tag: str = "PROD"
    visibility: str = "tenant"
    remark: str = ""
    endpoint: str = ""
    region: str = ""
    provider_profile_id: str = ""
    auth_scheme: str = "none"
    auth_config: dict[str, Any] = Field(default_factory=dict)
    auth_secrets: dict[str, Any] | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
    clone_from_env_id: str | None = None
    activate: bool = False


class UnifiedRiskPatchRequest(BaseModel):
    api_id: str
    access_level: str


class UnifiedRiskBatchPatchRequest(BaseModel):
    api_ids: list[str]
    access_level: str


class UnifiedTestRequest(BaseModel):
    env_id: str | None = None


@router.get("/services")
def list_unified_services(user: CurrentUser = Depends(require_operator)):
    vault = UnifiedCredentialVault()
    vault.ensure_legacy_migrated(user.auth_scope)
    oa_store = OpenApiServiceStore()
    cat_store = ProtocolCatalogStore()
    services = registry.list_services()
    data = [
        _build_uniform_service(
            svc,
            vault=vault,
            user=user,
            oa_store=oa_store,
            cat_store=cat_store,
            include_endpoints=False,
        )
        for svc in services
    ]
    return {"status": "success", "data": data}


@router.get("/services/{service_id}")
def get_unified_service(service_id: str, user: CurrentUser = Depends(require_operator)):
    vault = UnifiedCredentialVault()
    vault.ensure_legacy_migrated(user.auth_scope)
    svc = _resolve_service_record(service_id, user)
    data = _build_uniform_service(
        svc,
        vault=vault,
        user=user,
        oa_store=OpenApiServiceStore(),
        cat_store=ProtocolCatalogStore(),
        include_endpoints=True,
    )
    return {"status": "success", "data": data}


@router.patch("/services/{service_id}")
def patch_unified_service(
    service_id: str,
    req: UnifiedServicePatchRequest,
    user: CurrentUser = Depends(require_admin),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    is_builtin = bool(svc.get("is_builtin")) or proto_id in _BUILTIN_PROTOCOLS
    vault = UnifiedCredentialVault()

    if proto_id == "openapi_http":
        OpenApiServiceStore().update_service_metadata(
            sid,
            business_group=req.business_group,
            tags=req.tags,
            scope=user.auth_scope,
        )
        if req.summary_fields is not None:
            vault.upsert_service_ui_metadata(
                sid,
                business_group=req.business_group,
                tags=req.tags,
                summary_fields=req.summary_fields,
                scope=user.auth_scope,
            )
    elif not is_builtin:
        ProtocolCatalogStore().update_service_metadata(
            sid,
            name=req.name,
            business_group=req.business_group,
            tags=req.tags,
            summary_fields=req.summary_fields,
            scope=user.auth_scope,
        )
    else:
        vault.upsert_service_ui_metadata(
            sid,
            business_group=req.business_group,
            tags=req.tags,
            summary_fields=req.summary_fields,
            scope=user.auth_scope,
        )

    _write_audit(user, action="config.service.patch", resource_type="service", resource_id=sid)
    refreshed = _resolve_service_record(sid, user)
    return {
        "status": "success",
        "data": _build_uniform_service(
            refreshed,
            vault=vault,
            user=user,
            oa_store=OpenApiServiceStore(),
            cat_store=ProtocolCatalogStore(),
            include_endpoints=True,
        ),
    }


@router.delete("/services/{service_id}")
def delete_unified_service(service_id: str, user: CurrentUser = Depends(require_admin)):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    if bool(svc.get("is_builtin")) or proto_id in _BUILTIN_PROTOCOLS:
        raise HTTPException(status_code=400, detail="内置云服务不支持删除")

    if proto_id == "openapi_http":
        OpenApiServiceStore().delete_service(sid, scope=user.auth_scope)
    else:
        ProtocolCatalogStore().delete_service(sid, scope=user.auth_scope)

    vault = UnifiedCredentialVault()
    for env in vault.list_service_environments(sid, scope=user.auth_scope, include_secrets=False):
        try:
            vault.delete_service_environment(sid, str(env["env_id"]), scope=user.auth_scope)
        except Exception:
            pass
    _write_audit(user, action="config.service.delete", resource_type="service", resource_id=sid)
    return {"status": "success", "deleted": sid}


@router.post("/services/{service_id}/environments")
def save_unified_service_environment(
    service_id: str,
    req: UnifiedEnvSaveRequest,
    user: CurrentUser = Depends(require_admin),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    vault = UnifiedCredentialVault()
    vault.ensure_legacy_migrated(user.auth_scope)

    clean_eid = str(req.env_id or "").strip() or f"{(req.tag or 'env').strip().lower()}_{int(time.time() * 1000) % 1000000:x}"
    explicit_auth_scheme = str(req.auth_scheme or "").strip().lower()
    auth_scheme = explicit_auth_scheme or "none"
    auth_config = dict(req.auth_config or {})
    auth_secrets: dict[str, Any] | None = dict(req.auth_secrets) if req.auth_secrets is not None else None
    endpoint = str(req.endpoint or "").strip()
    region = str(req.region or "").strip()
    provider_profile_id = str(req.provider_profile_id or "").strip()
    extra = dict(req.extra or {})
    extra["visibility"] = str(req.visibility or "tenant").strip().lower()
    extra["remark"] = str(req.remark or "").strip()

    # Keep Live anti-leech keys encrypted inside auth_secrets, never in plaintext extra
    incoming_live_keys: dict[str, str] = {}
    for _lk in ("live_push_key", "live_play_key"):
        _val = extra.pop(_lk, None)
        if isinstance(_val, str) and _val.strip() and "*" not in _val and "•" not in _val:
            incoming_live_keys[_lk] = _val.strip()
    extra.pop("has_live_push_key", None)
    extra.pop("has_live_play_key", None)

    # Optional clone from existing env: only inherit non-secret routing/gateway extras by default;
    # only inherit auth fields when caller left BOTH auth_scheme and provider_profile_id empty.
    if req.clone_from_env_id:
        src = vault.get_service_environment(sid, env_id=req.clone_from_env_id, scope=user.auth_scope, include_secrets=True)
        if src:
            if not explicit_auth_scheme and not provider_profile_id:
                if not auth_config and isinstance(src.get("auth_config"), dict):
                    auth_config = dict(src["auth_config"])
                if src.get("auth_scheme"):
                    auth_scheme = str(src["auth_scheme"])
                if src.get("provider_profile_id"):
                    provider_profile_id = str(src["provider_profile_id"])
                if auth_secrets is None and isinstance(src.get("auth_secrets"), dict):
                    auth_secrets = dict(src["auth_secrets"])
            if isinstance(src.get("extra"), dict):
                merged_extra: dict[str, Any] = {}
                for ek, ev in src["extra"].items():
                    if ek in ("live_push_key", "live_play_key", "has_live_push_key", "has_live_play_key", "visibility", "remark"):
                        continue
                    merged_extra[ek] = ev
                merged_extra.update(extra)
                extra = merged_extra

    # When editing an existing env, preserve stored secrets (including legacy extra live keys)
    # if user omitted or masked them.
    existing_env = vault.get_service_environment(sid, env_id=clean_eid, scope=user.auth_scope, include_secrets=True)
    if existing_env is not None:
        merged_sec = dict(existing_env.get("auth_secrets") or {})
        existing_extra = existing_env.get("extra") if isinstance(existing_env.get("extra"), dict) else {}
        for _lk in ("live_push_key", "live_play_key"):
            if _lk not in merged_sec and isinstance(existing_extra.get(_lk), str) and existing_extra[_lk].strip():
                merged_sec[_lk] = existing_extra[_lk].strip()
        if auth_secrets is not None:
            from core.protocols.vault import is_masked_secret_placeholder

            for k, v in auth_secrets.items():
                if v is None:
                    continue
                if isinstance(v, str) and (not v.strip() or is_masked_secret_placeholder(v)):
                    continue
                merged_sec[k] = v
        merged_sec.update(incoming_live_keys)
        auth_secrets = merged_sec or None
    elif incoming_live_keys:
        auth_secrets = {**(auth_secrets or {}), **incoming_live_keys}

    if auth_secrets:
        if auth_secrets.get("live_push_key"):
            extra["has_live_push_key"] = True
        if auth_secrets.get("live_play_key"):
            extra["has_live_play_key"] = True

    try:
        saved = vault.upsert_service_environment(
            service_id=sid,
            env_id=clean_eid,
            protocol_id=proto_id,
            name=req.name.strip() or req.tag.strip() or clean_eid,
            tag=req.tag.strip() or "PROD",
            provider_profile_id=provider_profile_id,
            endpoint=endpoint,
            region=region,
            auth_scheme=auth_scheme,
            auth_config=auth_config,
            auth_secrets=auth_secrets,
            extra=extra,
            activate=bool(req.activate),
            scope=user.auth_scope,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Mirror OpenAPI store when auth scheme is supported by legacy store (keeps legacy routes consistent)
    if proto_id == "openapi_http" and auth_scheme in _OPENAPI_LEGACY_AUTH_SCHEMES and endpoint:
        try:
            OpenApiServiceStore().upsert_environment(
                sid,
                env_id=clean_eid,
                name=saved["name"],
                tag=saved["tag"],
                base_url=endpoint,
                auth_type=auth_scheme,
                auth_config=auth_config,
                auth_secrets=auth_secrets,
                activate=bool(req.activate),
                scope=user.auth_scope,
            )
        except Exception:
            pass

    _write_audit(
        user,
        action="config.service_env.save",
        resource_type="service",
        resource_id=sid,
        metadata={"env_id": clean_eid, "tag": saved["tag"], "activate": bool(req.activate)},
    )
    return {"status": "success", "data": _normalize_env_item(saved)}


@router.post("/services/{service_id}/environments/{env_id}/activate")
def activate_unified_service_environment(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    vault = UnifiedCredentialVault()
    vault.ensure_legacy_migrated(user.auth_scope)
    if proto_id == "openapi_http":
        existing_vault = vault.list_service_environments(sid, scope=user.auth_scope, include_secrets=False)
        if not existing_vault:
            vault.sync_openapi_service_environments(sid, scope=user.auth_scope)
    try:
        saved = vault.activate_service_environment(sid, env_id, scope=user.auth_scope)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if proto_id == "openapi_http":
        try:
            OpenApiServiceStore().switch_environment(sid, env_id, scope=user.auth_scope)
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning(
                "Failed to sync OpenAPI active env for %s -> %s: %s", sid, env_id, type(exc).__name__
            )

    _write_audit(
        user,
        action="config.service_env.activate",
        resource_type="service",
        resource_id=sid,
        metadata={"env_id": env_id},
    )
    return {"status": "success", "data": _normalize_env_item(saved)}


@router.delete("/services/{service_id}/environments/{env_id}")
def delete_unified_service_environment(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_admin),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    vault = UnifiedCredentialVault()
    envs = vault.list_service_environments(sid, scope=user.auth_scope, include_secrets=False)
    if len(envs) <= 1:
        raise HTTPException(status_code=400, detail="至少保留一个运行环境，无法删除最后一个环境")
    deleted = vault.delete_service_environment(sid, env_id, scope=user.auth_scope)
    if proto_id == "openapi_http":
        try:
            OpenApiServiceStore().delete_environment(sid, env_id, scope=user.auth_scope)
        except Exception:
            pass
    if not deleted:
        raise HTTPException(status_code=404, detail=f"未找到环境 '{env_id}'")
    _write_audit(
        user,
        action="config.service_env.delete",
        resource_type="service",
        resource_id=sid,
        metadata={"env_id": env_id},
    )
    return {"status": "success", "deleted": env_id}


@router.post("/services/{service_id}/test")
def test_unified_service(
    service_id: str,
    req: UnifiedTestRequest | None = None,
    user: CurrentUser = Depends(require_operator),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    env_id = (req.env_id if req else None) or None

    t0 = time.monotonic()
    ctx = ExecutionContext(
        auth_scope=user.auth_scope,
        actor_subject=user.subject,
        is_operator=user.is_operator,
        is_admin=user.is_admin,
    )
    client = UniversalCloudClient(execution_context=ctx)
    try:
        res = client.test_connection(sid, protocol_id=proto_id, env_id=env_id)
    except Exception as exc:
        cost_ms = int((time.monotonic() - t0) * 1000)
        return {
            "status": "error",
            "is_ok": False,
            "http_status": 0,
            "cost_ms": cost_ms,
            "message": str(exc),
            "response": {"ActionStatus": "FAIL", "ErrorInfo": str(exc)},
        }

    ok = res.get("ActionStatus") == "OK"
    cost_ms = int(res.get("_cost_ms") if res.get("_cost_ms") is not None else (time.monotonic() - t0) * 1000)
    return {
        "status": "success" if ok else "error",
        "is_ok": ok,
        "http_status": int(res.get("HttpStatus") or (200 if ok else 0)),
        "cost_ms": cost_ms,
        "env_id": res.get("env_id") or env_id,
        "env_name": res.get("env_name") or "",
        "message": str(res.get("ErrorInfo") or ("连通正常，鉴权通过" if ok else "连接检查未通过")),
        "response": res,
    }


@router.patch("/services/{service_id}/risk")
def patch_unified_endpoint_risk(
    service_id: str,
    req: UnifiedRiskPatchRequest,
    user: CurrentUser = Depends(require_admin),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    try:
        if proto_id == "openapi_http":
            OpenApiServiceStore().update_risk_override(sid, req.api_id, req.access_level, scope=user.auth_scope)  # type: ignore[arg-type]
        elif not bool(svc.get("is_builtin")):
            ProtocolCatalogStore().update_endpoint_risk(sid, req.api_id, req.access_level, scope=user.auth_scope)
        else:
            raise HTTPException(status_code=400, detail="内置腾讯云接口风险策略由安全风控中心统一管控")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    refreshed = _resolve_service_record(sid, user)
    return {
        "status": "success",
        "data": _build_uniform_service(
            refreshed,
            vault=UnifiedCredentialVault(),
            user=user,
            oa_store=OpenApiServiceStore(),
            cat_store=ProtocolCatalogStore(),
            include_endpoints=True,
        ),
    }


@router.patch("/services/{service_id}/risk/batch")
def batch_patch_unified_endpoint_risk(
    service_id: str,
    req: UnifiedRiskBatchPatchRequest,
    user: CurrentUser = Depends(require_admin),
):
    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    proto_id = str(svc.get("protocol_id") or "").lower()
    try:
        if proto_id == "openapi_http":
            OpenApiServiceStore().update_risk_overrides_batch(sid, req.api_ids, req.access_level, scope=user.auth_scope)  # type: ignore[arg-type]
        elif not bool(svc.get("is_builtin")):
            ProtocolCatalogStore().batch_update_endpoint_risk(sid, req.api_ids, req.access_level, scope=user.auth_scope)
        else:
            raise HTTPException(status_code=400, detail="内置腾讯云接口风险策略由安全风控中心统一管控")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    refreshed = _resolve_service_record(sid, user)
    return {
        "status": "success",
        "data": _build_uniform_service(
            refreshed,
            vault=UnifiedCredentialVault(),
            user=user,
            oa_store=OpenApiServiceStore(),
            cat_store=ProtocolCatalogStore(),
            include_endpoints=True,
        ),
    }


@router.post("/services/{service_id}/sync")
def sync_unified_service_spec(
    service_id: str,
    user: CurrentUser = Depends(require_admin),
):
    from apis.openapi_routes import OpenApiSyncRequest, sync_openapi_service

    svc = _resolve_service_record(service_id, user)
    sid = str(svc["id"]).lower()
    if str(svc.get("protocol_id") or "").lower() != "openapi_http":
        raise HTTPException(status_code=400, detail="当前服务类型不支持 OpenAPI 文档增量同步")
    return sync_openapi_service(sid, OpenApiSyncRequest(), user=user)


@router.post("/services/{service_id}/endpoints/append")
def append_unified_service_endpoints(
    service_id: str,
    payload: dict[str, Any],
    user: CurrentUser = Depends(require_admin),
):
    from apis.protocol_routes import AppendEndpointsRequest, append_service_endpoints

    req = AppendEndpointsRequest(**(payload or {}))
    return append_service_endpoints(service_id, req, user=user)


@router.get("/services/{service_id}/envs/{env_id}/token-cache")
def get_env_token_cache_status(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_operator),
):
    from core.protocols.tokens import default_token_cache

    _resolve_service_record(service_id, user)
    clean_sid = str(service_id or "").strip().lower()
    clean_eid = str(env_id or "").strip()
    ctx = ExecutionContext(auth_scope=user.auth_scope)
    entries = default_token_cache.inspect(f"{clean_sid}:{clean_eid}", ctx=ctx)
    return {
        "service_id": clean_sid,
        "env_id": clean_eid,
        "cached": bool(entries),
        "entries": entries,
    }


@router.post("/services/{service_id}/envs/{env_id}/token-cache/clear")
def clear_env_token_cache(
    service_id: str,
    env_id: str,
    user: CurrentUser = Depends(require_operator),
):
    from core.protocols.tokens import default_token_cache

    _resolve_service_record(service_id, user)
    clean_sid = str(service_id or "").strip().lower()
    clean_eid = str(env_id or "").strip()
    ctx = ExecutionContext(auth_scope=user.auth_scope)
    cleared = default_token_cache.invalidate(f"{clean_sid}:{clean_eid}", ctx=ctx)
    _write_audit(
        user,
        action="env_token_cache_cleared",
        resource_type="service_env",
        resource_id=f"{clean_sid}:{clean_eid}",
        metadata={"cleared": cleared},
    )
    return {
        "service_id": clean_sid,
        "env_id": clean_eid,
        "cleared": cleared,
    }
