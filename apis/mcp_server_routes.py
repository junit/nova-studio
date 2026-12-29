"""REST routes for configuring the mounted & standalone TC Cloud MCP Server."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request

from core.auth import CurrentUser, current_user, require_admin
from core.mcp_server.endpoints import (
    McpEndpointConflictError,
    McpEndpointStore,
    PublishedMcpEndpointConfig,
    validate_endpoint_slug,
)
from core.persistence import SqliteAuditStore
from core.mcp_server.policy import (
    CloudMcpPolicy,
    evaluate_api_access,
    load_policy_from_store,
    save_policy_to_store,
    summarize_policy_coverage,
)
from core.registry import registry

router = APIRouter(prefix="/api/mcp-server", tags=["mcp-server"])

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_audit_store = SqliteAuditStore()
_policy_refresh_hook: Callable[..., Any] | None = None


def set_mcp_policy_refresh_hook(hook: Callable[..., Any] | None) -> None:
    """Register callback invoked when persisted MCP policy changes."""
    global _policy_refresh_hook
    _policy_refresh_hook = hook


def build_client_configs(
    policy: CloudMcpPolicy,
    *,
    base_url: str = "http://127.0.0.1:8000",
) -> dict[str, Any]:
    """Generate ready-to-paste client snippets for local agents."""
    args: list[str] = [str(_PROJECT_ROOT / "nova_mcp_server.py"), "--mode", policy.mode]
    if policy.allowed_services:
        args.extend(["--services", ",".join(policy.allowed_services)])
    for pat in policy.allow_apis:
        args.extend(["--allow-api", pat])
    for pat in policy.deny_apis:
        args.extend(["--deny-api", pat])
    if policy.dry_run_only:
        args.append("--dry-run")
    if policy.expose_direct_tools:
        args.append("--expose-direct-tools")
    if not policy.require_high_risk_confirmation:
        args.append("--no-high-risk-confirm")
    if policy.env_id:
        args.extend(["--env-id", policy.env_id])
    if policy.allowed_env_ids:
        args.extend(["--allowed-envs", ",".join(policy.allowed_env_ids)])

    clean_base = base_url.rstrip("/")
    return {
        "stdio": {
            "mcpServers": {
                "tc-cloud": {
                    "command": sys.executable,
                    "args": args,
                    "cwd": str(_PROJECT_ROOT),
                }
            }
        },
        "streamable_http": {
            "mcpServers": {
                "tc-cloud-http": {
                    "type": "streamable-http",
                    "url": f"{clean_base}/mcp",
                }
            }
        },
    }


def _request_base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("/policy")
def get_mcp_server_policy(
    request: Request,
    user: CurrentUser = Depends(current_user),
):
    """Get effective MCP server policy (including env overrides), coverage stats, and client snippets."""
    from core.mcp_server.policy import load_policy

    policy = load_policy(issuer=user.issuer, tenant_id=user.tenant_id)
    coverage = summarize_policy_coverage(policy)
    return {
        "status": "success",
        "policy": policy.model_dump(mode="json"),
        "coverage": coverage,
        "client_configs": (
            build_client_configs(policy, base_url=_request_base_url(request))
            if user.is_admin
            else {}
        ),
    }


def _notify_refresh(issuer: str, tenant_id: str, slug: str = "") -> None:
    if _policy_refresh_hook is None:
        return
    try:
        _policy_refresh_hook(issuer, tenant_id, slug)
    except TypeError:
        try:
            _policy_refresh_hook(issuer, tenant_id)
        except TypeError:
            _policy_refresh_hook()


def build_endpoint_client_configs(
    endpoint: dict[str, Any],
    *,
    base_url: str = "http://127.0.0.1:8000",
) -> dict[str, Any]:
    """Generate client snippets pointing at a published /mcp/{slug} endpoint."""
    slug = str(endpoint.get("slug") or "").strip()
    clean_base = base_url.rstrip("/")
    http_entry: dict[str, Any] = {
        "type": "streamable-http",
        "url": f"{clean_base}/mcp/{slug}",
    }
    if endpoint.get("require_api_key") or (endpoint.get("allowed_api_key_ids") or []):
        http_entry["headers"] = {"X-API-Key": "<YOUR_API_KEY>"}
    policy = CloudMcpPolicy.model_validate(endpoint.get("policy") or {})
    stdio_cfg = build_client_configs(policy, base_url=clean_base)["stdio"]
    return {
        "stdio": stdio_cfg,
        "streamable_http": {
            "mcpServers": {
                f"nova-{slug}": http_entry,
            }
        },
    }


def _endpoint_public_view(
    endpoint: dict[str, Any],
    *,
    base_url: str,
    is_admin: bool,
) -> dict[str, Any]:
    policy = CloudMcpPolicy.model_validate(endpoint.get("policy") or {})
    return {
        **endpoint,
        "coverage": summarize_policy_coverage(policy),
        "client_configs": (
            build_endpoint_client_configs(endpoint, base_url=base_url)
            if is_admin
            else {}
        ),
    }


def _write_mcp_audit(
    user: CurrentUser,
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    metadata: dict[str, Any],
) -> None:
    try:
        _audit_store.append(
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome="SUCCESS",
            metadata=metadata,
        )
    except Exception as exc:
        import logging

        logging.getLogger("tim.mcp_server_routes").warning("Failed to record MCP audit: %s", exc)


@router.put("/policy")
def update_mcp_server_policy(
    payload: CloudMcpPolicy,
    request: Request,
    user: CurrentUser = Depends(require_admin),
):
    """Persist updated MCP server policy and sync mounted MCP direct tools."""
    save_policy_to_store(
        payload,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    _notify_refresh(user.issuer, user.tenant_id, "")

    coverage = summarize_policy_coverage(payload)
    _write_mcp_audit(
        user,
        action="mcp_server.policy.update",
        resource_type="mcp_server_policy",
        resource_id="default",
        metadata={
            "enabled": payload.enabled,
            "mode": payload.mode,
            "allowed_services": payload.allowed_services,
            "allow_count": len(payload.allow_apis),
            "deny_count": len(payload.deny_apis),
            "dry_run_only": payload.dry_run_only,
            "expose_direct_tools": payload.expose_direct_tools,
        },
    )

    return {
        "status": "success",
        "policy": payload.model_dump(mode="json"),
        "coverage": coverage,
        "client_configs": build_client_configs(
            payload, base_url=_request_base_url(request)
        ),
    }


@router.get("/endpoints")
def list_published_mcp_endpoints(
    request: Request,
    user: CurrentUser = Depends(current_user),
):
    base_url = _request_base_url(request)
    rows = McpEndpointStore().list_endpoints(issuer=user.issuer, tenant_id=user.tenant_id)
    return {
        "status": "success",
        "endpoints": [
            _endpoint_public_view(row, base_url=base_url, is_admin=user.is_admin)
            for row in rows
        ],
    }


@router.post("/endpoints")
def create_published_mcp_endpoint(
    payload: PublishedMcpEndpointConfig,
    request: Request,
    user: CurrentUser = Depends(require_admin),
):
    try:
        created = McpEndpointStore().create_endpoint(
            payload,
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except McpEndpointConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _notify_refresh(user.issuer, user.tenant_id, created["slug"])
    _write_mcp_audit(
        user,
        action="mcp_server.endpoint.create",
        resource_type="mcp_server_endpoint",
        resource_id=created["slug"],
        metadata={
            "name": created["name"],
            "enabled": created["enabled"],
            "mode": created["policy"].get("mode"),
            "require_api_key": created["require_api_key"],
            "allowed_api_key_count": len(created["allowed_api_key_ids"]),
            "allowed_subject_count": len(created["allowed_subjects"]),
        },
    )
    return {
        "status": "success",
        "endpoint": _endpoint_public_view(
            created, base_url=_request_base_url(request), is_admin=True
        ),
    }


@router.put("/endpoints/{slug}")
def update_published_mcp_endpoint(
    slug: str,
    payload: PublishedMcpEndpointConfig,
    request: Request,
    user: CurrentUser = Depends(require_admin),
):
    try:
        updated = McpEndpointStore().update_endpoint(
            slug,
            payload,
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="未找到指定的 MCP 端点")
    _notify_refresh(user.issuer, user.tenant_id, updated["slug"])
    _write_mcp_audit(
        user,
        action="mcp_server.endpoint.update",
        resource_type="mcp_server_endpoint",
        resource_id=updated["slug"],
        metadata={
            "name": updated["name"],
            "enabled": updated["enabled"],
            "mode": updated["policy"].get("mode"),
            "require_api_key": updated["require_api_key"],
            "allowed_api_key_count": len(updated["allowed_api_key_ids"]),
            "allowed_subject_count": len(updated["allowed_subjects"]),
            "version": updated["version"],
        },
    )
    return {
        "status": "success",
        "endpoint": _endpoint_public_view(
            updated, base_url=_request_base_url(request), is_admin=True
        ),
    }


@router.delete("/endpoints/{slug}")
def delete_published_mcp_endpoint(
    slug: str,
    user: CurrentUser = Depends(require_admin),
):
    try:
        clean_slug = validate_endpoint_slug(slug)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    deleted = McpEndpointStore().delete_endpoint(
        clean_slug, issuer=user.issuer, tenant_id=user.tenant_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到指定的 MCP 端点")
    _notify_refresh(user.issuer, user.tenant_id, clean_slug)
    _write_mcp_audit(
        user,
        action="mcp_server.endpoint.delete",
        resource_type="mcp_server_endpoint",
        resource_id=clean_slug,
        metadata={"slug": clean_slug},
    )
    return {"status": "success", "deleted": True, "slug": clean_slug}


@router.post("/policy/preview")
def preview_mcp_server_policy(
    payload: CloudMcpPolicy,
    request: Request,
    user: CurrentUser = Depends(current_user),
):
    """Simulate draft MCP policy coverage and return sample allowed/blocked APIs."""
    registry.discover()
    coverage = summarize_policy_coverage(payload)
    allowed_sample: list[dict[str, str]] = []
    blocked_sample: list[dict[str, str]] = []

    ordered = registry.iter_apis()

    for api in ordered:
        aid = str(getattr(api, "api_id", "") or "")
        decision = evaluate_api_access(payload, aid, api, confirm_high_risk=True)
        entry = {
            "api_id": aid,
            "name": str(getattr(api, "name", "") or aid),
            "service": str(getattr(api, "service_type", "im") or "im"),
            "command": str(getattr(api, "command", "") or aid),
            "access_level": decision.access_level,
            "matched_rule": decision.matched_rule,
        }
        if decision.allowed:
            if len(allowed_sample) < 80:
                allowed_sample.append(entry)
        elif len(blocked_sample) < 80:
            blocked_sample.append(entry)

    return {
        "status": "success",
        "coverage": coverage,
        "allowed_sample": allowed_sample,
        "blocked_sample": blocked_sample,
        "client_configs": (
            build_client_configs(payload, base_url=_request_base_url(request))
            if user.is_admin
            else {}
        ),
    }
