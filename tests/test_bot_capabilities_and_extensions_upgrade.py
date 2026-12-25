"""Tests for web_fetch rename, BotCapabilities scoping, dynamic MCP tools, skill:// staging, and @mention pinning."""

from __future__ import annotations

import json
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apis.agent_schemas import ChatPayload, UpdateBotPayload
from core.agent.bot_manager import BotManager
from core.agent.capabilities import (
    CAPABILITY_CATALOG,
    CapabilityContext,
    _scope_capability_snapshot_for_bot,
    load_capability_snapshot,
    update_capability_policy,
)
from core.agent.engine import AgentEngine
from core.agent.models import BotCapabilities, BotConfig
from core.agent.native_agent import NativeToolCallingAgent, tool_to_openai_schema
from core.agent.tools import ReadFileTool, _register_tool_deps
from core.agent.web_access import WebFetchTool
from core.extensions.agent_tools import (
    DynamicMcpTool,
    McpConnectionRun,
    SkillPackageRun,
    _clean_mcp_input_schema,
    mcp_registered_tool_name,
)
from core.extensions.config import McpConfig
from core.extensions.service import ExtensionService
from contextlib import contextmanager

from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator, runtime_user_id


@contextmanager
def _auth_scope(issuer: str = "", tenant_id: str = "", subject: str = "local"):
    scope = AuthScope(issuer, tenant_id, subject)
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set(subject)
    t3 = runtime_is_operator.set(True)
    try:
        yield scope
    finally:
        runtime_is_operator.reset(t3)
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


def _make_manager(tmp_path: Path) -> BotManager:
    return BotManager(data_dir=str(tmp_path / "agent_data"))


def _make_skill_zip(name: str = "demo-skill", body: str = "Demo instructions.", extra_files: dict[str, bytes] | None = None) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        skill_md = f"---\nname: {name}\ndescription: Demo skill description\n---\n\n{body}\n"
        zf.writestr("SKILL.md", skill_md.encode("utf-8"))
        for rel, data in (extra_files or {}).items():
            zf.writestr(rel, data)
    return buf.getvalue()


def test_web_fetch_canonical_name():
    assert WebFetchTool.name == "web_fetch"
    web_def = next(d for d in CAPABILITY_CATALOG.definitions() if d.id == "web_fetch")
    assert web_def.tool_names == ("web_fetch",)
    assert web_def.exports == ("web_fetch",)


def test_bot_capabilities_scoping_never_escalates_global(tmp_path: Path):
    manager = _make_manager(tmp_path)
    with _auth_scope(issuer="", tenant_id="", subject="local"):
        snap = load_capability_snapshot(manager)
        # web_search & browser are globally disabled by default.
        assert not snap.enabled("web_search", "agent")
        assert not snap.enabled("browser", "agent")
        assert snap.enabled("cloud", "agent")

        # Trying to force global-off capabilities to True MUST NOT enable them.
        bot = BotConfig(
            id="bot_a",
            name="Tester",
            service_scope="all",
            capabilities=BotCapabilities(web_search=True, browser=True, cloud=False),
        )
        scoped = _scope_capability_snapshot_for_bot(snap, bot)
        assert not scoped.enabled("web_search", "agent")
        assert not scoped.enabled("browser", "agent")
        assert not scoped.enabled("cloud", "agent")

        # Enable web_search globally; lightweight bot can explicitly opt in to it.
        snap_on = update_capability_policy(
            manager,
            disabled_ids=sorted(snap.disabled_ids),
            enabled_ids=sorted(set(snap.enabled_ids) | {"web_search"}),
            expected_version=snap.version,
            catalog_version=snap.catalog_version,
        )
        lite_bot = BotConfig(
            id="bot_lite",
            name="Lite",
            service_scope="none",
            capabilities=BotCapabilities(web_search=True, memory=False),
        )
        lite_scoped = _scope_capability_snapshot_for_bot(snap_on, lite_bot)
        assert lite_scoped.enabled("web_search", "agent")
        assert not lite_scoped.enabled("cloud", "agent")
        assert not lite_scoped.enabled("memory", "agent")


def test_update_bot_payload_persists_capabilities_and_overrides(tmp_path: Path, monkeypatch):
    from apis import agent_bot_routes, agent_dependencies
    from core.auth import CurrentUser, current_user

    manager = _make_manager(tmp_path)
    engine = AgentEngine(manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "agent_engine", engine)

    bot = manager.create_bot(
        bot_id="custom_cfg_bot",
        name="Config Bot",
        avatar="🤖",
        description="desc",
        base_prompt="hello",
        service_scope="all",
    )

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(agent_bot_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="local",
        roles=frozenset({"admin", "operator"}),
        claims={"mode": "disabled"},
    )
    client = TestClient(app)

    res = client.put(
        f"/api/agent/bots/{bot.id}",
        json={
            "max_steps": 18,
            "context_budget": 24000,
            "max_context_turns": 12,
            "capabilities": {"cloud": False, "default_read_only": True},
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()["bot"]
    assert body["max_steps"] == 18
    assert body["context_budget"] == 24000
    assert body["max_context_turns"] == 12
    assert body["capabilities"]["cloud"] is False
    assert body["capabilities"]["default_read_only"] is True
    assert body["runtime_profile"]["cloud_enabled"] is False
    assert body["runtime_profile"]["default_read_only"] is True
    assert isinstance(body["global_capabilities"], dict)
    assert body["global_capabilities"]["cloud"] is True

    # Reset model override and numeric overrides.
    res2 = client.put(
        f"/api/agent/bots/{bot.id}",
        json={"max_steps": None, "clear_model_override": True},
    )
    assert res2.status_code == 200
    assert res2.json()["bot"]["max_steps"] is None
    assert res2.json()["bot"]["model_override"] is None


def test_mcp_usage_instructions_and_dynamic_tool_schema():
    cfg = McpConfig(
        transport="streamable-http",
        url="https://example.com/mcp",
        description="demo",
        usage_instructions="Always call list_tenants first.",
    )
    assert cfg.usage_instructions == "Always call list_tenants first."

    tool_name = mcp_registered_tool_name("conn_123", "My Orders API", "get-order-detail")
    assert tool_name.startswith("mcp_")
    assert len(tool_name) <= 64
    assert tool_name == mcp_registered_tool_name("conn_123", "My Orders API", "get-order-detail")

    raw_schema = _clean_mcp_input_schema(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "订单 ID"},
                "filters": {
                    "type": "object",
                    "properties": {"status": {"type": "string", "enum": ["open", "closed"]}},
                },
                "ids": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["order_id", "nonexistent_field"],
        }
    )
    assert "$schema" not in raw_schema
    assert raw_schema["required"] == ["order_id"]
    assert raw_schema["properties"]["filters"]["properties"]["status"]["enum"] == ["open", "closed"]

    calls = []

    class DummyRun:
        def use(self, action, ext_id, resource, arguments):
            calls.append((action, ext_id, resource, arguments))
            return {"ok": True, "args": arguments}

    dyn = DynamicMcpTool(
        DummyRun(),  # type: ignore[arg-type]
        "conn_123",
        "Orders",
        {
            "name": "query_orders",
            "description": "Query orders",
            "inputSchema": raw_schema,
        },
    )
    schema = tool_to_openai_schema(dyn)
    assert schema["function"]["name"] == dyn.name
    assert schema["function"]["parameters"]["required"] == ["order_id"]
    assert schema["function"]["parameters"]["properties"]["ids"]["items"]["type"] == "integer"

    res = dyn.forward(order_id="ORD-1")
    assert res["ok"] is True
    assert calls == [("call-tool", "conn_123", "query_orders", {"order_id": "ORD-1"})]

    agent = NativeToolCallingAgent(tools=[], model=object(), instructions="sys")
    added = agent.register_dynamic_tools([dyn], activate=True)
    assert added == [dyn.name]
    assert any(s["function"]["name"] == dyn.name for s in agent._build_tool_schemas())


def test_skill_uri_read_and_workspace_staging(tmp_path: Path):
    manager = _make_manager(tmp_path)
    with _auth_scope(issuer="", tenant_id="", subject="local"):
        scope = runtime_auth_scope.get()
        bot = manager.create_bot(
            bot_id="skill_bot",
            name="Skill Bot",
            avatar="🤖",
            description="d",
            base_prompt="p",
            service_scope="all",
        )
        svc = ExtensionService.for_manager(manager)
        uploaded = svc.import_skill_package(
            scope,
            _make_skill_zip(
                name="ops-playbook",
                body="Follow step 1 then step 2.",
                extra_files={"assets/guide.txt": b"extra asset data"},
            ),
        )
        asset_id = uploaded["asset"]["id"]
        version_id = uploaded["version"]["id"]
        svc.store.install_version(scope, asset_id, version_id, expected_generation=0)
        svc.store.add_binding(scope, bot.id, asset_id)

        work_dir = tmp_path / "work"
        work_dir.mkdir()

        class _FakeFiles:
            def __init__(self, d: str):
                self.work_dir = d

        ctx = CapabilityContext(bot_id=bot.id, manager=manager, tim_client=None, files=_FakeFiles(str(work_dir)))
        run = SkillPackageRun(ctx)
        try:
            # Read via skill://<name>/SKILL.md through ReadFileTool
            rf = ReadFileTool(bot.id, manager)
            _register_tool_deps(rf, skill_package_run=run)
            text = rf.forward("skill://ops-playbook/SKILL.md")
            assert "Follow step 1" in text

            # Verify automatic staging into .skills/<slug>/<digest12>/
            staged_files = list((work_dir / ".skills").rglob("guide.txt"))
            assert len(staged_files) == 1
            assert staged_files[0].read_bytes() == b"extra asset data"

            # Path traversal rejected
            err = rf.forward("skill://ops-playbook/../secret.txt")
            assert "失败" in err
        finally:
            run.close()


def test_chat_payload_pinned_ids_and_engine_usage_injection(tmp_path: Path):
    payload = ChatPayload(
        message="check orders",
        pinned_mcp_ids=["mcp_1", "mcp_1", "", "bad\nid"],
        pinned_skill_ids=["skill_1", "skill_1"],
    )
    assert payload.pinned_mcp_ids == ["mcp_1"]
    assert payload.pinned_skill_ids == ["skill_1"]

    manager = _make_manager(tmp_path)
    engine = AgentEngine(manager)
    with _auth_scope(issuer="", tenant_id="", subject="local"):
        scope = runtime_auth_scope.get()
        bot = manager.create_bot(
            bot_id="mcp_prompt_bot",
            name="MCP Bot",
            avatar="🤖",
            description="d",
            base_prompt="p",
            service_scope="all",
        )
        svc = ExtensionService.for_manager(manager)
        saved = svc.save_mcp(
            scope,
            name="Orders MCP",
            config={
                "transport": "streamable-http",
                "url": "https://orders.example.com/mcp",
                "description": "Order lookup service",
                "usage_instructions": "Convert cents to yuan before replying.",
            },
        )
        svc.store.add_binding(scope, bot.id, saved["id"])
        summary = engine._extension_prompt_summary(bot, "local")
        assert "Orders MCP" in summary
        assert "Convert cents to yuan before replying." in summary
        assert "mcp_*" in summary


def test_legacy_schema_v5_web_read_auto_upgrades_to_web_fetch():
    from core.agent.capabilities import parse_capability_policy

    legacy = {
        "schema_version": 5,
        "disabled_ids": [],
        "enabled_ids": ["web_read", "browser"],
        "web_read": {"mode": "all_public", "allowed_domains": [], "denied_domains": []},
        "extension_network": {"mode": "all_public"},
        "browser": {"mode": "all_public", "allowed_domains": [], "denied_domains": []},
    }
    disabled, enabled, web_fetch_policy, _ext, _browser = parse_capability_policy(legacy)
    assert "web_fetch" in enabled
    assert "web_read" not in enabled
    assert web_fetch_policy.mode == "all_public"
    assert not disabled


def test_update_bot_payload_rejects_invalid_max_steps():
    with pytest.raises(Exception):
        UpdateBotPayload(max_steps=9999)


def test_mcp_generate_usage_and_credential_keys(tmp_path: Path):
    import asyncio
    from apis.extensions import CredentialsPayload, credentials, generate_mcp_usage_instructions
    from core.auth import CurrentUser
    from core.extensions.secrets import SecretVault

    manager = _make_manager(tmp_path)
    user = CurrentUser(subject="local", roles=frozenset({"admin", "operator"}))
    with _auth_scope(issuer="", tenant_id="", subject="local"):
        scope = runtime_auth_scope.get()
        svc = ExtensionService.for_manager(manager)
        svc.vault = SecretVault(svc.store, key=b"\x01" * 32)

        # 1. Credential keys match backend contract for bearer, api-key, headers, oauth.
        for name, cfg, payload_vals in [
            ("BearerSvc", {"transport": "streamable-http", "url": "https://b.example.com/mcp", "auth_type": "bearer"}, {"token": "tok_123"}),
            ("ApiKeySvc", {"transport": "streamable-http", "url": "https://k.example.com/mcp", "auth_type": "api-key", "api_key_header": "X-Custom-Key"}, {"api_key": "key_123"}),
            ("HeaderSvc", {"transport": "streamable-http", "url": "https://h.example.com/mcp", "auth_type": "headers", "secret_header_names": ["X-Tenant"]}, {"header.X-Tenant": "t_123"}),
            ("OAuthSvc", {"transport": "streamable-http", "url": "https://o.example.com/mcp", "auth_type": "oauth", "client_id": "cid"}, {"client_secret": "sec_123"}),
        ]:
            asset = svc.save_mcp(scope, name=name, config=cfg)
            updated = credentials(
                asset["id"],
                CredentialsPayload(values=payload_vals, expected_version=asset["version"]),
                user=user,
                extensions=svc,
            )
            for field in payload_vals:
                assert updated["credentials"][field]["configured"] is True

        # 2. generate-usage fails cleanly when catalog is empty.
        demo = svc.save_mcp(
            scope,
            name="DemoOrders",
            config={"transport": "streamable-http", "url": "https://d.example.com/mcp"},
        )
        with pytest.raises(Exception):
            asyncio.run(generate_mcp_usage_instructions(demo["id"], user=user, extensions=svc))

        # 3. generate-usage returns heuristic summary when catalog has tools.
        svc.store.save_catalog(
            scope,
            demo["id"],
            {
                "protocol_version": "2025-03-26",
                "tools": [
                    {
                        "name": "list_orders",
                        "description": "查询订单列表",
                        "inputSchema": {"type": "object", "properties": {"status": {"type": "string"}}},
                    }
                ],
                "resources": [],
                "prompts": [],
            },
            version=demo["version"],
            credential_version=int(demo.get("credential_version") or 0),
        )
        res = asyncio.run(generate_mcp_usage_instructions(demo["id"], user=user, extensions=svc))
        assert res["source"] in {"heuristic", "llm"}
        assert "list_orders" in res["usage_instructions"]
        assert "DemoOrders" in res["usage_instructions"]
