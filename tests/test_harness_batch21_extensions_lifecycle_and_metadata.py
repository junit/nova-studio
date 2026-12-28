"""Batch 21: MCP metadata update preserving catalog freshness & bindings Cache-Control."""

from __future__ import annotations

import pytest

from core.auth import AuthScope
from core.extensions.mcp_runtime import definition_digest
from core.extensions.service import ExtensionService
from core.extensions.store import ExtensionConflict, ExtensionPermissionError
from tests.test_extensions_api import client as api_client

client = api_client


def _create_mcp_with_catalog(service: ExtensionService, scope: AuthScope, *, name="demo-mcp", visibility="personal", admin=False):
    asset = service.save_mcp(
        scope,
        name=name,
        visibility=visibility,
        admin=admin,
        config={
            "transport": "streamable-http",
            "url": "https://example.org/mcp",
            "mode": "auto",
            "auth_type": "none",
            "description": "initial",
            "usage_instructions": "",
        },
    )
    tool = {
        "name": "ping",
        "description": "Ping tool",
        "inputSchema": {"type": "object", "properties": {}},
    }
    if visibility == "personal":
        service.store.save_catalog(
            scope,
            asset["id"],
            {"protocol_version": "2025-06-18", "server": {"name": "demo"}, "tools": [tool], "resources": [], "resource_templates": [], "prompts": []},
            version=asset["version"],
            credential_version=asset["credential_version"],
        )
    return asset, tool


def test_patch_metadata_preserves_fresh_catalog_and_allows_setup(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset, tool = _create_mcp_with_catalog(service, scope)

    assert service.store.get_catalog(scope, asset["id"])["stale"] is False

    # Updating usage_instructions via PATCH /metadata keeps catalog fresh!
    res = http.patch(
        f"/api/extensions/mcp/{asset['id']}/metadata",
        json={"expected_version": asset["version"], "usage_instructions": "先调 ping 再查数据"},
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert updated["version"] == asset["version"] + 1
    assert updated["config"]["usage_instructions"] == "先调 ping 再查数据"
    assert updated["catalog"]["stale"] is False
    assert updated["catalog"]["tool_count"] == 1

    # Toggling enabled OFF then ON via PATCH /metadata also preserves catalog freshness!
    off_res = http.patch(
        f"/api/extensions/mcp/{asset['id']}/metadata",
        json={"expected_version": updated["version"], "enabled": False},
    )
    assert off_res.status_code == 200, off_res.text
    off_asset = off_res.json()
    assert off_asset["enabled"] is False
    # While disabled, get_catalog reports stale=True as a safety fence.
    assert off_asset["catalog"]["stale"] is True

    on_res = http.patch(
        f"/api/extensions/mcp/{asset['id']}/metadata",
        json={"expected_version": off_asset["version"], "enabled": True},
    )
    assert on_res.status_code == 200, on_res.text
    on_asset = on_res.json()
    assert on_asset["enabled"] is True
    # Re-enabling preserves catalog freshness without forcing re-sync!
    assert on_asset["catalog"]["stale"] is False

    # Atomic PUT /setup succeeds immediately without re-syncing!
    setup_res = http.put(
        f"/api/extensions/mcp/{asset['id']}/setup",
        json={
            "expected_version": on_asset["version"],
            "tools": {
                "ping": {
                    "schema_digest": definition_digest(tool),
                    "enabled": True,
                    "require_approval": False,
                    "risk": "read",
                }
            },
        },
    )
    assert setup_res.status_code == 200, setup_res.text


def test_patch_metadata_keeps_already_stale_catalog_stale(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset, _tool = _create_mcp_with_catalog(service, scope)

    # Full PUT /mcp/{id} modifying connection target (url) intentionally marks catalog stale.
    changed = service.save_mcp(
        scope,
        asset_id=asset["id"],
        name=asset["name"],
        expected_version=asset["version"],
        config={**asset["config"], "url": "https://example.org/mcp-v2"},
    )
    assert service.store.get_catalog(scope, asset["id"])["stale"] is True

    # PATCH /metadata must NOT revive an already stale catalog!
    res = http.patch(
        f"/api/extensions/mcp/{asset['id']}/metadata",
        json={"expected_version": changed["version"], "usage_instructions": "still stale"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["catalog"]["stale"] is True


def test_patch_metadata_allows_template_cloned_mcp_and_enforces_version_and_owner(client):
    http, actor, _manager, service = client
    owner_scope = actor[0].auth_scope

    # Create shared template as admin, clone as personal connection.
    tpl, _ = _create_mcp_with_catalog(service, owner_scope, name="shared-tpl", visibility="shared", admin=True)
    cloned = service.clone_mcp(owner_scope, tpl["id"], name="my-cloned-mcp")
    assert cloned["config"]["template_id"] == tpl["id"]

    # Updating usage_instructions & enabled on template-cloned MCP works via PATCH /metadata.
    res = http.patch(
        f"/api/extensions/mcp/{cloned['id']}/metadata",
        json={"expected_version": cloned["version"], "usage_instructions": "模板连接的使用说明"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["config"]["usage_instructions"] == "模板连接的使用说明"

    # Stale expected_version returns 409 Conflict.
    stale_res = http.patch(
        f"/api/extensions/mcp/{cloned['id']}/metadata",
        json={"expected_version": cloned["version"], "usage_instructions": "stale write"},
    )
    assert stale_res.status_code == 409

    # Non-owner cannot mutate another user's personal MCP (404/403 scoped isolation).
    bob_scope = AuthScope(owner_scope.issuer, owner_scope.tenant_id, "bob")
    with pytest.raises((ExtensionPermissionError, ExtensionConflict, ValueError)):
        service.update_mcp_metadata(
            bob_scope,
            cloned["id"],
            expected_version=res.json()["version"],
            usage_instructions="hijack",
        )


def test_get_bindings_sets_no_store_cache_control(client):
    http, _actor, _manager, _service = client
    res = http.get("/api/extensions/bots/default_assistant/bindings")
    assert res.status_code == 200, res.text
    assert res.headers.get("cache-control") == "no-store"


def test_put_mcp_non_connection_edits_preserve_fresh_catalog_while_url_or_mode_stales(client):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset, _tool = _create_mcp_with_catalog(service, scope)
    assert service.store.get_catalog(scope, asset["id"])["stale"] is False

    # Updating name, description, usage_instructions, connect_timeout, enabled via PUT keeps catalog fresh!
    res = http.put(
        f"/api/extensions/mcp/{asset['id']}",
        json={
            "name": "renamed-demo",
            "visibility": "personal",
            "enabled": True,
            "expected_version": asset["version"],
            "config": {
                **asset["config"],
                "description": "new description",
                "usage_instructions": "new instructions",
                "connect_timeout": 25.0,
            },
        },
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert updated["version"] == asset["version"] + 1
    assert updated["catalog"]["stale"] is False

    # Changing mode marks catalog stale.
    mode_res = http.put(
        f"/api/extensions/mcp/{asset['id']}",
        json={
            "name": updated["name"],
            "visibility": "personal",
            "enabled": True,
            "expected_version": updated["version"],
            "config": {**updated["config"], "mode": "legacy"},
        },
    )
    assert mode_res.status_code == 200, mode_res.text
    assert mode_res.json()["catalog"]["stale"] is True


def test_post_mcp_test_persists_catalog_by_default_and_respects_sync_false(client, monkeypatch):
    http, actor, _manager, service = client
    scope = actor[0].auth_scope
    asset = service.save_mcp(
        scope,
        name="test-sync-mcp",
        config={"transport": "streamable-http", "url": "https://example.org/mcp", "mode": "auto", "auth_type": "none"},
    )
    assert service.store.get_catalog(scope, asset["id"])["synced_at"] is None

    recorded = []

    async def fake_discover(sc, aid, *, persist=True, **kwargs):
        recorded.append(persist)
        catalog = {
            "protocol_version": "2025-06-18",
            "server": {"name": "demo"},
            "tools": [{"name": "hello", "description": "Hello", "inputSchema": {"type": "object", "properties": {}}}],
            "resources": [],
            "resource_templates": [],
            "prompts": [],
        }
        if persist:
            service.store.save_catalog(sc, aid, catalog, version=asset["version"], credential_version=asset["credential_version"])
        return catalog

    monkeypatch.setattr(service.mcp, "discover", fake_discover)

    dry = http.post(f"/api/extensions/mcp/{asset['id']}/test?sync=false")
    assert dry.status_code == 200, dry.text
    assert dry.json() == {"connected": True, "protocol_version": "2025-06-18", "tool_count": 1, "synced": False}
    assert service.store.get_catalog(scope, asset["id"])["synced_at"] is None

    res = http.post(f"/api/extensions/mcp/{asset['id']}/test")
    assert res.status_code == 200, res.text
    assert res.json() == {"connected": True, "protocol_version": "2025-06-18", "tool_count": 1, "synced": True}
    snap = service.store.get_catalog(scope, asset["id"])
    assert snap["synced_at"] is not None
    assert snap["stale"] is False
    assert recorded == [False, True]
