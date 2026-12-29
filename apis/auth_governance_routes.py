"""REST routes for scoped API key lifecycle and tenant API rate-limit governance."""

from __future__ import annotations

import logging
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from core.agent.tenant_governance import (
    DEFAULT_MODEL_PRICING_USD_PER_1M,
    get_tenant_live_quota_usage,
    get_tenant_usage_analytics,
    load_tenant_quota_policy,
    save_tenant_quota_policy,
)
from core.api_keys import (
    API_KEY_SCOPE_CATALOG,
    ApiKeyError,
    ApiKeyPermissionError,
    ApiKeyStore,
)
from core.auth import CurrentUser, current_user, require_admin
from core.persistence import SqliteAuditStore
from core.persistence_platform import format_audit_events_csv, format_audit_events_jsonl
from core.rate_limit import load_effective_rate_limit_policy, save_rate_limit_policy

router = APIRouter(prefix="/api/auth", tags=["auth-governance"])
logger = logging.getLogger("tim.auth_governance_routes")


class CreateApiKeyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=120)
    scopes: list[str] = Field(..., min_length=1, max_length=32)
    roles: Optional[list[str]] = Field(default=None, max_length=16)
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=3650)
    rate_limit_rpm: int = Field(default=0, ge=0, le=60_000)


class RateLimitPolicyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    user_rpm: int = Field(..., ge=1, le=60_000)
    write_rpm: int = Field(..., ge=1, le=60_000)
    tenant_rpm: int = Field(..., ge=1, le=300_000)


class TenantQuotaPolicyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    force_read_only: bool = False
    max_concurrent_runs: int = Field(default=0, ge=0, le=500)
    max_concurrent_sandboxes: int = Field(default=0, ge=0, le=200)
    daily_token_limit: int = Field(default=0, ge=0, le=10_000_000_000)
    monthly_token_limit: int = Field(default=0, ge=0, le=100_000_000_000)
    daily_cost_limit_usd: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    monthly_cost_limit_usd: float = Field(default=0.0, ge=0.0, le=10_000_000.0)
    model_pricing: Optional[dict[str, dict[str, Any]]] = None


def _write_audit(
    user: CurrentUser,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    metadata: dict,
) -> None:
    try:
        SqliteAuditStore().append(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome="SUCCESS",
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            metadata=metadata,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to write auth governance audit event %s: %s", action, exc)


@router.get("/api-keys/scopes")
def list_api_key_scopes(_user: CurrentUser = Depends(current_user)):
    return {
        "scopes": [{"id": key, **meta} for key, meta in API_KEY_SCOPE_CATALOG.items()],
    }


@router.get("/api-keys")
def list_api_keys(
    all_tenant: bool = Query(default=False),
    include_revoked: bool = Query(default=False),
    user: CurrentUser = Depends(current_user),
):
    owner_filter = None if (user.is_admin and all_tenant) else user.subject
    keys = ApiKeyStore().list_keys(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
        include_revoked=include_revoked,
    )
    return {"keys": keys}


@router.post("/api-keys")
def create_api_key(
    payload: CreateApiKeyPayload,
    user: CurrentUser = Depends(current_user),
):
    try:
        created = ApiKeyStore().create_key(
            name=payload.name,
            scopes=payload.scopes,
            creator_subject=user.subject,
            creator_roles=user.roles,
            creator_scopes=user.scopes,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            roles=payload.roles,
            expires_in_days=payload.expires_in_days,
            rate_limit_rpm=payload.rate_limit_rpm,
        )
    except ApiKeyPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ApiKeyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    key_meta = created["key"]
    _write_audit(
        user,
        action="auth.api_key.create",
        resource_type="api_key",
        resource_id=key_meta["key_id"],
        metadata={
            "name": key_meta["name"],
            "key_prefix": key_meta["key_prefix"],
            "scopes": key_meta["scopes"],
            "roles": key_meta["roles"],
            "rate_limit_rpm": key_meta["rate_limit_rpm"],
            "expires_at": key_meta["expires_at"],
        },
    )
    return {"success": True, **created}


@router.delete("/api-keys/{key_id}")
def revoke_api_key(
    key_id: str,
    user: CurrentUser = Depends(current_user),
):
    try:
        revoked = ApiKeyStore().revoke_key(
            key_id,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            actor_subject=user.subject,
            is_admin=user.is_admin,
        )
    except ApiKeyPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if revoked is None:
        raise HTTPException(status_code=404, detail="未找到指定的 API Key")

    _write_audit(
        user,
        action="auth.api_key.revoke",
        resource_type="api_key",
        resource_id=revoked["key_id"],
        metadata={"name": revoked["name"], "key_prefix": revoked["key_prefix"]},
    )
    return {"success": True, "key": revoked}


@router.get("/rate-limit")
def get_rate_limit_policy(user: CurrentUser = Depends(require_admin)):
    policy = load_effective_rate_limit_policy(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {"policy": asdict(policy)}


@router.put("/rate-limit")
def update_rate_limit_policy(
    payload: RateLimitPolicyPayload,
    user: CurrentUser = Depends(require_admin),
):
    try:
        policy = save_rate_limit_policy(
            payload.model_dump(),
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    _write_audit(
        user,
        action="auth.rate_limit.update",
        resource_type="rate_limit_policy",
        resource_id="default",
        metadata=asdict(policy),
    )
    return {"success": True, "policy": asdict(policy)}


@router.get("/tenant-quota")
def get_tenant_quota(user: CurrentUser = Depends(require_admin)):
    policy = load_tenant_quota_policy(
        issuer=user.issuer, tenant_id=user.tenant_id, use_cache=False
    )
    live = get_tenant_live_quota_usage(issuer=user.issuer, tenant_id=user.tenant_id)
    return {
        "policy": policy.to_dict(),
        "live": live,
        "default_pricing": DEFAULT_MODEL_PRICING_USD_PER_1M,
    }


@router.put("/tenant-quota")
def update_tenant_quota(
    payload: TenantQuotaPolicyPayload,
    user: CurrentUser = Depends(require_admin),
):
    try:
        raw = payload.model_dump()
        if raw.get("model_pricing") is None:
            existing = load_tenant_quota_policy(
                issuer=user.issuer, tenant_id=user.tenant_id, use_cache=False
            )
            raw["model_pricing"] = existing.model_pricing
        policy = save_tenant_quota_policy(
            raw,
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    _write_audit(
        user,
        action="auth.tenant_quota.update",
        resource_type="tenant_quota_policy",
        resource_id="default",
        metadata={
            "enabled": policy.enabled,
            "force_read_only": policy.force_read_only,
            "max_concurrent_runs": policy.max_concurrent_runs,
            "max_concurrent_sandboxes": policy.max_concurrent_sandboxes,
            "daily_token_limit": policy.daily_token_limit,
            "monthly_token_limit": policy.monthly_token_limit,
            "daily_cost_limit_usd": policy.daily_cost_limit_usd,
            "monthly_cost_limit_usd": policy.monthly_cost_limit_usd,
            "custom_pricing_count": len(policy.model_pricing),
        },
    )
    live = get_tenant_live_quota_usage(issuer=user.issuer, tenant_id=user.tenant_id)
    return {
        "success": True,
        "policy": policy.to_dict(),
        "live": live,
    }


@router.get("/usage-analytics")
def get_usage_analytics(
    days: int = Query(default=14, ge=1, le=90),
    user: CurrentUser = Depends(require_admin),
):
    return get_tenant_usage_analytics(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        days=days,
    )


def _resolve_audit_since_ts(since_ts: Optional[float], days: Optional[int]) -> Optional[float]:
    if since_ts is not None:
        return since_ts
    if days is not None:
        return time.time() - (int(days) * 86400.0)
    return None


@router.get("/audit-events")
def query_tenant_audit_events(
    actor_subject: Optional[str] = Query(default=None, max_length=256),
    action: Optional[str] = Query(default=None, max_length=128),
    action_prefix: Optional[str] = Query(default=None, max_length=128),
    resource_type: Optional[str] = Query(default=None, max_length=128),
    outcome: Optional[str] = Query(default=None, max_length=64),
    search: Optional[str] = Query(default=None, max_length=256),
    days: Optional[int] = Query(default=None, ge=1, le=365),
    since_ts: Optional[float] = Query(default=None, ge=0),
    until_ts: Optional[float] = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = Depends(require_admin),
):
    eff_since = _resolve_audit_since_ts(since_ts, days)
    result = SqliteAuditStore().query_events(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        actor_subject=actor_subject,
        action=action,
        action_prefix=action_prefix,
        resource_type=resource_type,
        outcome=outcome,
        search=search,
        since_ts=eff_since,
        until_ts=until_ts,
        limit=limit,
        offset=offset,
        max_limit=500,
        include_facets=True,
    )
    return {"success": True, **result}


@router.get("/audit-events/export")
def export_tenant_audit_events(
    format: Literal["csv", "jsonl"] = Query(default="jsonl"),
    actor_subject: Optional[str] = Query(default=None, max_length=256),
    action: Optional[str] = Query(default=None, max_length=128),
    action_prefix: Optional[str] = Query(default=None, max_length=128),
    resource_type: Optional[str] = Query(default=None, max_length=128),
    outcome: Optional[str] = Query(default=None, max_length=64),
    search: Optional[str] = Query(default=None, max_length=256),
    days: Optional[int] = Query(default=None, ge=1, le=365),
    since_ts: Optional[float] = Query(default=None, ge=0),
    until_ts: Optional[float] = Query(default=None, ge=0),
    limit: int = Query(default=2000, ge=1, le=5000),
    user: CurrentUser = Depends(require_admin),
):
    eff_since = _resolve_audit_since_ts(since_ts, days)
    result = SqliteAuditStore().query_events(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        actor_subject=actor_subject,
        action=action,
        action_prefix=action_prefix,
        resource_type=resource_type,
        outcome=outcome,
        search=search,
        since_ts=eff_since,
        until_ts=until_ts,
        limit=limit,
        offset=0,
        max_limit=5000,
        include_facets=False,
    )
    events = result["events"]
    total = int(result["total"])

    _write_audit(
        user,
        action="auth.audit_events.export",
        resource_type="audit_events",
        resource_id=format,
        metadata={
            "format": format,
            "exported_count": len(events),
            "total_matches": total,
            "filters": {
                k: v
                for k, v in (
                    ("actor_subject", actor_subject),
                    ("action", action),
                    ("action_prefix", action_prefix),
                    ("resource_type", resource_type),
                    ("outcome", outcome),
                    ("search", search),
                    ("days", days),
                    ("since_ts", since_ts),
                    ("until_ts", until_ts),
                )
                if v is not None and v != ""
            },
        },
    )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "csv":
        payload = format_audit_events_csv(events)
        media_type = "text/csv; charset=utf-8"
        filename = f"nova-audit-{stamp}.csv"
    else:
        payload = format_audit_events_jsonl(events)
        media_type = "application/x-ndjson; charset=utf-8"
        filename = f"nova-audit-{stamp}.jsonl"

    return Response(
        content=payload.encode("utf-8"),
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Audit-Export-Count": str(len(events)),
            "X-Audit-Total-Matches": str(total),
            "Cache-Control": "no-store",
        },
    )
