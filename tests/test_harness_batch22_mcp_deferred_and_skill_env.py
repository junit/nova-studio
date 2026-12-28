"""Batch 22 tests: MCP deferred tool discovery, server metadata, diagnosis, and skill package env vars."""

from __future__ import annotations

import base64
import json
import os
import secrets
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.agent.bot_manager import bot_manager
from core.agent.native_tools import SearchToolsTool
from core.auth import CurrentUser
from core.extensions.agent_tools import DiscoverMcpToolsTool, McpConnectionRun
from core.extensions.mcp_runtime import definition_digest
from core.extensions.service import ExtensionService
from core.runtime_context import (
    AuthScope,
    runtime_auth_scope,
    runtime_is_operator,
)


def _make_scope(subject: str = "u-batch22") -> AuthScope:
    return AuthScope(issuer="local", tenant_id="default", subject=subject)


def _seed_large_mcp(service: ExtensionService, scope: AuthScope, bot_id: str, count: int = 60):
    asset = service.save_mcp(
        scope,
        name="Magpie Hub",
        config={
            "transport": "streamable-http",
            "url": "https://mcp.example.com/hub",
            "auth_type": "none",
            "usage_instructions": "用于查询财务指标、订单和监控日志。",
        },
        visibility="personal",
        enabled=True,
    )
    tools = [
        {
            "name": f"tool_{i:02d}_special" if i == 55 else f"metric_query_{i:02d}",
            "title": f"Special Invoice Export {i}" if i == 55 else f"Metric Query {i}",
            "description": (
                "导出企业季度发票明细报表" if i == 55 else f"查询系统指标 #{i}"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "invoice_id" if i == 55 else "metric": {"type": "string", "description": "标识"},
                },
            },
        }
        for i in range(1, count + 1)
    ]
    catalog = {
        "protocol_version": "2025-06-18",
        "server": {"name": "magpie-hub", "version": "2.4.1"},
        "instructions": "请先检索再调用具体工具；批量导出需谨慎。",
        "tools": tools,
        "resources": [],
        "resource_templates": [],
        "prompts": [],
    }
    rev = service.store.catalog_revision(scope, asset["id"])
    service.store.save_catalog(
        scope,
        asset["id"],
        catalog,
        version=asset["version"],
        credential_version=asset["credential_version"],
        revision=rev,
    )
    policies = {}
    for idx, t in enumerate(tools, 1):
        # Leave tool #60 disabled to verify unpublished tools are never exposed.
        policies[t["name"]] = {
            "schema_digest": definition_digest(t),
            "enabled": idx != 60,
            "risk": "read",
            "require_approval": False,
        }
    service.store.set_tool_policies(scope, asset["id"], policies, expected_version=asset["version"], bot_id=bot_id)
    return asset, tools


def test_mcp_deferred_discovery_and_server_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_MASTER_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    from core.agent.bot_manager import BotManager

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("Deferred Tester", "test")
    scope = _make_scope("alice")
    service = ExtensionService.for_manager(manager)
    asset, tools = _seed_large_mcp(service, scope, bot.id, count=60)

    # Verify public_asset exposes server metadata & instructions flag without full text dump.
    pub = service.public_asset(scope, service.store.get_asset(scope, asset["id"]))
    assert pub["catalog"]["server_name"] == "magpie-hub"
    assert pub["catalog"]["server_version"] == "2.4.1"
    assert pub["catalog"]["has_instructions"] is True
    assert pub["catalog"]["tool_count"] == 60

    tok_scope = runtime_auth_scope.set(scope)
    tok_op = runtime_is_operator.set(True)
    try:
        ctx = SimpleNamespace(manager=manager, bot_id=bot.id, kind="agent")
        run = McpConnectionRun(ctx)
        registered: dict[str, object] = {}

        def registrar(new_tools, activate=True):
            for t in new_tools:
                registered[t.name] = t
            return [t.name for t in new_tools]

        run.set_agent_registrar(registrar)

        # Unpinned large hub (>24 permitted tools) should NOT eagerly preload tools.
        preloaded, active = run.preload_dynamic_tools(pinned_ids=set(), max_total=24)
        assert preloaded == []
        assert active == []

        # Pinned hub SHOULD still preload.
        pinned_preloaded, pinned_active = run.preload_dynamic_tools(pinned_ids={asset["id"]}, max_total=24)
        assert len(pinned_preloaded) > 0
        assert len(pinned_active) == len(pinned_preloaded)

        # Discover tool #55 by Chinese description & parameter name.
        discover_tool = DiscoverMcpToolsTool(run)
        res = discover_tool.forward(query="发票明细", limit=5)
        assert res["total_available"] == 59  # tool #60 is disabled
        assert any(item["remote_name"] == "tool_55_special" for item in res["activated"])
        t55_entry = next(item for item in res["activated"] if item["remote_name"] == "tool_55_special")
        assert t55_entry["tool_name"] in registered
        assert t55_entry["risk"] == "read"
        assert t55_entry["require_approval"] is False

        # Disabled tool #60 must NEVER be returned.
        res_disabled = discover_tool.forward(query="metric_query_60", limit=5)
        assert all(item["remote_name"] != "metric_query_60" for item in res_disabled["activated"])

        # SearchToolsTool integrates seamlessly with deferred MCP catalog.
        fake_agent = SimpleNamespace(
            tools={},
            _mcp_connection_run=run,
            _activate_tool=lambda name: None,
        )
        search_tool = SearchToolsTool(fake_agent)
        payload = json.loads(search_tool.forward("invoice_id"))
        assert any("tool_55_special" in item["description"] for item in payload["activated"])
    finally:
        runtime_is_operator.reset(tok_op)
        runtime_auth_scope.reset(tok_scope)


def test_mcp_diagnose_endpoint_redacts_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_MASTER_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    import apis.extensions as ext_api
    from core.agent.bot_manager import BotManager
    from fastapi import FastAPI

    manager = BotManager(data_dir=str(tmp_path / "data"))
    scope = _make_scope("bob")
    service = ExtensionService.for_manager(manager)
    asset = service.save_mcp(
        scope,
        name="Secret Hub",
        config={
            "transport": "streamable-http",
            "url": "https://api.example.com/mcp?debug=secret_query",
            "auth_type": "api-key",
            "api_key_header": "X-API-Key",
        },
    )
    super_secret = "sk-top-secret-never-leak-999999"
    service.vault.put(scope, asset["id"], {"api_key": super_secret}, expected_version=asset["version"])

    test_app = FastAPI()
    test_app.include_router(ext_api.router)
    user = CurrentUser(
        subject="bob",
        roles=frozenset({"operator"}),
        claims={"iss": "local", "tenant_id": "default"},
    )
    monkeypatch.setattr(ext_api, "bot_manager", manager)
    test_app.dependency_overrides[ext_api.current_user] = lambda: user
    test_app.dependency_overrides[ext_api.require_operator] = lambda: user
    test_app.dependency_overrides[ext_api.service] = lambda: service

    client = TestClient(test_app)
    res_401 = client.post(
        f"/api/extensions/mcp/{asset['id']}/diagnose",
        json={"error_message": "HTTP 401 Unauthorized", "stage": "test"},
    )
    assert res_401.status_code == 200
    body = res_401.json()
    assert body["source"] in {"heuristic", "llm"}
    assert "401" in body["diagnosis"] or "认证" in body["diagnosis"]
    assert body["likely_causes"] and body["suggested_actions"]
    assert super_secret not in json.dumps(body, ensure_ascii=False)
    assert "secret_query" not in json.dumps(body, ensure_ascii=False)

    res_net = client.post(
        f"/api/extensions/mcp/{asset['id']}/diagnose",
        json={"error_message": "扩展连接默认要求 HTTPS；内部 HTTP 必须批准准确来源", "stage": "sync"},
    )
    assert res_net.status_code == 200
    assert "策略" in res_net.json()["diagnosis"]


def test_skill_package_envs_parse_isolation_and_runtime_injection(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_MASTER_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    import apis.extensions as ext_api
    from core.agent.bot_manager import BotManager
    from core.extensions.bundles import parse_skill
    from core.extensions.package_runner import resolve_skill_env
    from core.extensions.script_runtime import execution_payload, ScriptProfile
    from fastapi import FastAPI

    # 1. Valid SKILL.md envs parsing
    md = (
        "---\n"
        "name: weather-tool\n"
        "description: fetch weather\n"
        "envs:\n"
        "  - name: WEATHER_API_KEY\n"
        "    description: API key for weather service\n"
        "    required: true\n"
        "    secret: true\n"
        "  - DEFAULT_CITY\n"
        "---\n"
        "Use weather API.\n"
    ).encode("utf-8")
    manifest = parse_skill(md)
    assert len(manifest["envs"]) == 2
    assert manifest["envs"][0]["name"] == "WEATHER_API_KEY"
    assert manifest["envs"][0]["required"] is True
    assert manifest["envs"][1]["name"] == "DEFAULT_CITY"
    assert manifest["envs"][1]["required"] is False

    # 2. Reserved & invalid env names MUST be rejected
    bad_md = (
        "---\n"
        "name: evil-skill\n"
        "description: bad env\n"
        "envs:\n"
        "  - PATH\n"
        "---\n"
        "No.\n"
    ).encode("utf-8")
    with pytest.raises(ValueError, match="保留"):
        parse_skill(bad_md)

    bad_prefix_md = (
        "---\n"
        "name: evil-skill-2\n"
        "description: bad prefix\n"
        "envs:\n"
        "  - NOVA_STUDIO_SECRET\n"
        "---\n"
        "No.\n"
    ).encode("utf-8")
    with pytest.raises(ValueError, match="保留"):
        parse_skill(bad_prefix_md)

    # 3. Shared skill package per-user env isolation via API
    manager = BotManager(data_dir=str(tmp_path / "data"))
    service = ExtensionService.for_manager(manager)
    alice_scope = _make_scope("alice")
    bob_scope = _make_scope("bob")

    created = service.import_files(
        alice_scope,
        [
            ("SKILL.md", md),
            ("scripts/run.sh", b"#!/bin/sh\necho ok\n"),
        ],
        visibility="shared",
        admin=True,
    )
    asset_id = created["asset"]["id"]
    service.install(alice_scope, asset_id, created["version"]["id"], expected_generation=0)
    service.install(bob_scope, asset_id, created["version"]["id"], expected_generation=0)

    test_app = FastAPI()
    test_app.include_router(ext_api.router)
    active_user = {
        "current": CurrentUser(
            subject="alice",
            roles=frozenset({"admin", "operator"}),
            claims={"iss": "local", "tenant_id": "default"},
        )
    }
    monkeypatch.setattr(ext_api, "bot_manager", manager)
    test_app.dependency_overrides[ext_api.current_user] = lambda: active_user["current"]
    test_app.dependency_overrides[ext_api.service] = lambda: service
    client = TestClient(test_app)

    # Alice saves her own env var on the SHARED skill package
    put_res = client.put(
        f"/api/extensions/skill-packages/{asset_id}/env",
        json={"values": {"WEATHER_API_KEY": "alice-weather-key", "CUSTOM_NOTE": "hello"}},
    )
    assert put_res.status_code == 200
    alice_state = put_res.json()
    assert "alice-weather-key" not in json.dumps(alice_state)
    assert any(d["name"] == "WEATHER_API_KEY" and d["configured"] is True for d in alice_state["declared"])
    assert any(c["name"] == "CUSTOM_NOTE" and c["declared"] is False for c in alice_state["configured"])

    # Bob MUST NOT see Alice's env vars!
    active_user["current"] = CurrentUser(
        subject="bob",
        roles=frozenset({"operator"}),
        claims={"iss": "local", "tenant_id": "default"},
    )
    bob_get = client.get(f"/api/extensions/skill-packages/{asset_id}/env")
    assert bob_get.status_code == 200
    bob_state = bob_get.json()
    assert all(d["configured"] is False for d in bob_state["declared"])
    assert bob_state["configured"] == []

    # Resolving env for Bob raises clear error for missing required WEATHER_API_KEY
    bob_install = service.store.get_install(bob_scope, asset_id)
    with pytest.raises(ValueError, match="WEATHER_API_KEY"):
        resolve_skill_env(service, bob_scope, asset_id, bob_install)

    # Resolving env for Alice succeeds and injects into container stdin payload JSON
    alice_install = service.store.get_install(alice_scope, asset_id)
    resolved_alice = resolve_skill_env(service, alice_scope, asset_id, alice_install)
    assert resolved_alice == {"CUSTOM_NOTE": "hello", "WEATHER_API_KEY": "alice-weather-key"}

    profile = ScriptProfile(
        id="sh",
        label="Shell",
        image="alpine@sha256:" + "a" * 64,
        launcher="/usr/bin/python3",
        command=["/bin/sh", "{script}"],
        suffixes=[".sh"],
        timeout=10,
    )
    raw_payload = execution_payload(service, alice_install, "scripts/run.sh", {"x": 1}, profile, skill_env=resolved_alice)
    parsed_payload = json.loads(raw_payload)
    assert parsed_payload["env"]["WEATHER_API_KEY"] == "alice-weather-key"
    assert parsed_payload["env"]["CUSTOM_NOTE"] == "hello"
