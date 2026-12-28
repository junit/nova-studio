"""REST routes for scoped API key lifecycle and tenant API rate-limit governance."""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from core.api_keys import (
    API_KEY_SCOPE_CATALOG,
    ApiKeyError,
    ApiKeyPermissionError,
    ApiKeyStore,
)
from core.auth import CurrentUser, current_user, require_admin
from core.persistence import SqliteAuditStore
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
