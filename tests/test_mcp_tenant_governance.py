from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
import time

import anyio
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from apis import extensions as api
from core.agent.bot_manager import BotManager
from core.agent.permission_policy import (
    EXPLICIT_ACTIONS,
    PermissionRule,
    PermissionRuleset,
    extract_tool_action_and_resources,
    save_permission_policy,
)
from core.api_keys import required_scope_for_request
from core.auth import CurrentUser, current_user, require_operator
from core.extensions.agent_tools import DynamicMcpTool, McpConnectionRun
from core.extensions.bundles import BundleStore
from core.extensions.mcp_runtime import definition_digest
from core.extensions.secrets import SecretVault
from core.extensions.service import ExtensionService
from core.extensions.store import (
    ExtensionConflict,
    ExtensionPermissionError,
    ExtensionStore,
    _sanitize_mcp_url,
)
from core.runtime_context import (
    AuthScope,
    mark_untrusted_web_tainted,
    runtime_auth_scope,
    runtime_is_operator,
    untrusted_web_taint_scope,
)


def _tool_def(name: str, description: str = "desc", read_only: bool = False) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
        },
        "annotations": {"readOnlyHint": read_only},
    }


def _make_fake_client(tools_box: list[dict], calls: list[tuple[str, dict]]):
    class FakeResult:
        def model_dump(self, **_kwargs):
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    class FakeClient:
        def __init__(self):
            self.session = self

        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=list(tools_box), next_cursor=None)

        async def call_tool(self, name: str, arguments: dict, **_kwargs):
            calls.append((name, dict(arguments)))
            return FakeResult()

    return FakeClient()


def _install_fake_connect(monkeypatch, extensions: ExtensionService, tools_box: list[dict], calls: list[tuple[str, dict]]):
    fake_client = _make_fake_client(tools_box, calls)

    @asynccontextmanager
    async def fake_connect(scope, asset_id, **_kwargs):
        asset, cfg = extensions.mcp.asset(scope, asset_id)
        yield fake_client, None, None, asset, cfg

    async def fake_pages(fn, attr):
        res = await fn()
        return list(getattr(res, attr))

    monkeypatch.setattr(extensions.mcp, "connect", fake_connect)
    monkeypatch.setattr(extensions.mcp, "_pages", fake_pages)


def _setup_env(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(api, "bot_manager", manager)
    store = ExtensionStore(manager.metadata_store.path)
    extensions = ExtensionService(
        store,
        BundleStore(tmp_path / "blobs"),
        SecretVault(store, key=b"k" * 32),
    )
    app = FastAPI()
    app.include_router(api.router)
    actor = [
        CurrentUser(
            "alice",
            frozenset({"operator"}),
            {"iss": "https://issuer.test", "tenant_id": "tenant-a"},
        )
    ]
    app.dependency_overrides[current_user] = lambda: actor[0]
    app.dependency_overrides[require_operator] = lambda: actor[0]
    app.dependency_overrides[api.service] = lambda: extensions
    return app, actor, manager, extensions


def _seed_mcp_with_catalog(
    extensions: ExtensionService,
    scope: AuthScope,
    *,
    name: str,
    tools: list[dict],
    visibility: str = "personal",
    url: str = "https://mcp.example.com:8443/v1/mcp?token=topsecret",
    auth_type: str = "none",
    risk: str = "write",
    require_approval: bool = True,
    admin: bool = False,
):
    asset = extensions.save_mcp(
        scope,
        name=name,
        config={"url": url, "transport": "streamable-http", "auth_type": auth_type},
        visibility=visibility,
        admin=admin,
    )
    if visibility == "personal":
        catalog = {
            "protocol_version": "2025-03-26",
            "server": {"name": name, "version": "1.0"},
            "tools": tools,
            "resources": [],
            "resource_templates": [],
            "prompts": [],
        }
        extensions.store.save_catalog(
            scope,
            asset["id"],
            catalog,
            version=asset["version"],
            credential_version=asset["credential_version"],
        )
        policies = {
            t["name"]: {
                "schema_digest": definition_digest(t),
                "enabled": True,
                "require_approval": require_approval,
                "risk": risk,
            }
            for t in tools
        }
        extensions.store.set_tool_policies(scope, asset["id"], policies)
    return asset


def test_schema_digest_pinned_always_approval_lifecycle(tmp_path, monkeypatch):
    _app, actor, _manager, extensions = _setup_env(tmp_path, monkeypatch)
    scope = actor[0].auth_scope
    write_tool = _tool_def("update_item", "Update an item")
    destructive_tool = _tool_def("delete_item", "Delete an item")
    tools_box = [write_tool, destructive_tool]
    calls: list[tuple[str, dict]] = []
    _install_fake_connect(monkeypatch, extensions, tools_box, calls)

    asset = _seed_mcp_with_catalog(
        extensions, scope, name="crm-mcp", tools=tools_box, risk="write", require_approval=True
    )
    extensions.store.set_tool_policy(
        scope,
        asset["id"],
        "delete_item",
        schema_digest=definition_digest(destructive_tool),
        enabled=True,
        require_approval=True,
        risk="destructive",
    )

    prompts: list[dict] = []

    def approve_always(req: dict):
        prompts.append(req)
        return "always"

    # 1. First write call asks with allow_always=True and persists digest-pinned grant.
    res1 = anyio.run(
        lambda: extensions.mcp.call_tool(
            scope,
            asset["id"],
            "update_item",
            {"target": "a"},
            expected_digest=definition_digest(write_tool),
            approval_requester=approve_always,
        )
    )
    assert res1["isError"] is False
    assert len(prompts) == 1
    assert prompts[0]["allow_always"] is True
    assert prompts[0]["schema_digest"] == definition_digest(write_tool)
    assert extensions.store.has_tool_approval_grant(
        scope, asset["id"], "update_item", definition_digest(write_tool)
    )

    # 2. Second write call skips prompt thanks to matching digest grant.
    anyio.run(
        lambda: extensions.mcp.call_tool(
            scope,
            asset["id"],
            "update_item",
            {"target": "b"},
            expected_digest=definition_digest(write_tool),
            approval_requester=approve_always,
        )
    )
    assert len(prompts) == 1
    assert len(calls) == 2

    # 3. Under untrusted web taint, existing grant is ignored and allow_always=False.
    with untrusted_web_taint_scope():
        mark_untrusted_web_tainted()
        anyio.run(
            lambda: extensions.mcp.call_tool(
                scope,
                asset["id"],
                "update_item",
                {"target": "c"},
                expected_digest=definition_digest(write_tool),
                approval_requester=approve_always,
            )
        )
    assert len(prompts) == 2
    assert prompts[1]["allow_always"] is False

    # 4. Destructive tool never offers or persists always-allow.
    anyio.run(
        lambda: extensions.mcp.call_tool(
            scope,
            asset["id"],
            "delete_item",
            {"target": "x"},
            expected_digest=definition_digest(destructive_tool),
            approval_requester=approve_always,
        )
    )
    assert prompts[2]["allow_always"] is False
    assert not extensions.store.has_tool_approval_grant(
        scope, asset["id"], "delete_item", definition_digest(destructive_tool)
    )

    # 5. Remote schema drift invalidates pinned grant automatically.
    changed_tool = _tool_def("update_item", "Update an item WITH NEW SIDE EFFECTS")
    tools_box[0] = changed_tool
    assert not extensions.store.has_tool_approval_grant(
        scope, asset["id"], "update_item", definition_digest(changed_tool)
    )
    with pytest.raises(ExtensionConflict):
        anyio.run(
            lambda: extensions.mcp.call_tool(
                scope,
                asset["id"],
                "update_item",
                {"target": "d"},
                expected_digest=definition_digest(write_tool),
                approval_requester=approve_always,
            )
        )

    # 6. Policy update to disabled/destructive clears existing grant.
    extensions.store.set_tool_policy(
        scope,
        asset["id"],
        "update_item",
        schema_digest=definition_digest(write_tool),
        enabled=True,
        require_approval=True,
        risk="destructive",
    )
    assert extensions.store.list_tool_approval_grants(scope, asset["id"]) == []

    # 7. Delete asset cascades approval grants.
    extensions.store.grant_tool_approval(
        scope, asset["id"], "update_item", schema_digest=definition_digest(write_tool)
    )
    latest = extensions.store.get_asset(scope, asset["id"])
    extensions.store.delete_asset(scope, asset["id"], expected_version=latest["version"])
    with extensions.store.connection() as conn:
        left = conn.execute(
            "SELECT count(*) FROM extension_tool_approval_grants WHERE asset_id=?",
            (asset["id"],),
        ).fetchone()[0]
    assert left == 0


def test_tainted_call_never_persists_new_always_grant(tmp_path, monkeypatch):
    _app, actor, _manager, extensions = _setup_env(tmp_path, monkeypatch)
    scope = actor[0].auth_scope
    tool = _tool_def("write_note", "Write note", read_only=True)
    calls: list[tuple[str, dict]] = []
    _install_fake_connect(monkeypatch, extensions, [tool], calls)
    asset = _seed_mcp_with_catalog(
        extensions, scope, name="notes", tools=[tool], risk="write", require_approval=True
    )

    with untrusted_web_taint_scope():
        mark_untrusted_web_tainted()
        anyio.run(
            lambda: extensions.mcp.call_tool(
                scope,
                asset["id"],
                "write_note",
                {"target": "n1"},
                expected_digest=definition_digest(tool),
                approval_requester=lambda _req: "always",
            )
        )
    assert extensions.store.list_tool_approval_grants(scope, asset["id"]) == []


def test_permission_ruleset_mapping_and_explicit_action():
    assert "mcp:call" in EXPLICIT_ACTIONS
    wildcard_allow = PermissionRuleset([PermissionRule(action="*", resource="*", effect="allow")])
    assert wildcard_allow.evaluate_one("mcp:call", "github:delete_repo", default_effect="ask").effect == "ask"

    assert extract_tool_action_and_resources(
        "use_mcp_connection",
        {"action": "call-tool", "connection_id": "conn1", "resource": "delete_repo"},
    ) == ("mcp:call", ["conn1:delete_repo", "delete_repo"])
    assert extract_tool_action_and_resources(
        "use_mcp_connection",
        {"action": "list-tools", "connection_id": "conn1"},
    ) == ("mcp:read", ["conn1:*"])
    assert extract_tool_action_and_resources("mcp_github_delete_repo_abcd1234", {}) == (
        "mcp:call",
        ["mcp_github_delete_repo_abcd1234"],
    )


def test_tenant_ruleset_overrides_personal_mcp_policy_and_dynamic_tool(tmp_path, monkeypatch):
    _app, actor, manager, extensions = _setup_env(tmp_path, monkeypatch)
    scope = actor[0].auth_scope
    del_tool = _tool_def("delete_repo", "Delete repository", read_only=False)
    read_tool = _tool_def("list_rows", "List rows", read_only=True)
    calls: list[tuple[str, dict]] = []
    _install_fake_connect(monkeypatch, extensions, [del_tool, read_tool], calls)

    asset = _seed_mcp_with_catalog(
        extensions,
        scope,
        name="prod-db",
        tools=[del_tool, read_tool],
        risk="read",
        require_approval=False,
    )
    extensions.store.replace_bindings(scope, "bot-1", [asset["id"]])
    # Pre-seed an always grant to verify tenant specific ask overrides it too.
    extensions.store.grant_tool_approval(
        scope, asset["id"], "list_rows", schema_digest=definition_digest(read_tool)
    )

    save_permission_policy(
        {
            "default_effect": "allow",
            "rules": [
                {"action": "mcp:call", "resource": "*:delete_*", "effect": "deny", "reason": "租户禁止删除操作"},
                {"action": "mcp:call", "resource": "prod-db:*", "effect": "ask", "reason": "生产库需审批"},
            ],
        },
        actor_subject="admin",
        issuer=scope.issuer,
        tenant_id=scope.tenant_id,
        db_path=manager.metadata_store.path,
    )

    prompts: list[dict] = []

    def fake_prompt(req: dict):
        prompts.append(req)
        return "always"

    monkeypatch.setattr(ExtensionService, "for_manager", lambda _mgr: extensions)
    monkeypatch.setattr(
        "core.agent.capabilities.load_capability_snapshot",
        lambda _mgr: SimpleNamespace(enabled=lambda *args: True),
    )
    context = SimpleNamespace(
        manager=manager,
        bot_id="bot-1",
        kind="general",
        approval_requester=fake_prompt,
    )
    s_tok = runtime_auth_scope.set(scope)
    o_tok = runtime_is_operator.set(True)
    try:
        run = McpConnectionRun(context)
        # 1. Tenant deny blocks both use_mcp_connection and DynamicMcpTool.
        with pytest.raises(ExtensionPermissionError, match="租户禁止删除操作"):
            run.use("call-tool", asset["id"], "delete_repo", {"target": "main"})

        dyn = DynamicMcpTool(run, asset["id"], "prod-db", del_tool)
        dyn_res = dyn.forward(target="main")
        assert dyn_res["success"] is False
        assert "租户禁止删除操作" in dyn_res["error"]
        assert calls == []

        # 2. Tenant specific ask forces approval with allow_always=False even for read_only + existing grant.
        ok = run.use("call-tool", asset["id"], "list_rows", {"target": "t1"})
        assert ok["isError"] is False
        assert len(prompts) == 1
        assert prompts[0]["allow_always"] is False
        assert "租户安全策略" in prompts[0]["warning"]
    finally:
        runtime_is_operator.reset(o_tok)
        runtime_auth_scope.reset(s_tok)


def test_admin_tenant_mcp_governance_isolation_fencing_and_grants_api(tmp_path, monkeypatch):
    app, actor, manager, extensions = _setup_env(tmp_path, monkeypatch)
    alice_scope = AuthScope("https://issuer.test", "tenant-a", "alice")
    bob_scope = AuthScope("https://issuer.test", "tenant-a", "bob")
    other_tenant_scope = AuthScope("https://issuer.test", "tenant-b", "eve")

    tool = _tool_def("ping", "Ping")
    alice_asset = _seed_mcp_with_catalog(extensions, alice_scope, name="alice-mcp", tools=[tool])
    bob_asset = _seed_mcp_with_catalog(
        extensions, bob_scope, name="bob-mcp", tools=[tool], auth_type="bearer"
    )
    shared_asset = _seed_mcp_with_catalog(
        extensions, alice_scope, name="shared-mcp", tools=[tool], visibility="shared", admin=True
    )
    eve_asset = _seed_mcp_with_catalog(extensions, other_tenant_scope, name="eve-mcp", tools=[tool])

    # Add secret to bob's asset and open circuit breaker on bob's asset.
    extensions.vault.put(bob_scope, bob_asset["id"], {"token": "super-secret-value"})
    extensions.store.grant_tool_approval(
        alice_scope, alice_asset["id"], "ping", schema_digest=definition_digest(tool)
    )
    with extensions.store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO extension_mcp_health(issuer,tenant_id,owner_subject,asset_id,asset_version,credential_version,failures,opened_until,retry_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                bob_scope.issuer,
                bob_scope.tenant_id,
                bob_scope.subject,
                bob_asset["id"],
                bob_asset["version"],
                bob_asset["credential_version"],
                4,
                time.time() + 120,
                time.time() + 60,
            ),
        )

    # Create an active mcp-input job on bob's asset to verify disable cancels & strips prompt_sealed.
    active_job_id = "job_mcp_input_test_01"
    with extensions.store.connection(write=True) as conn:
        now_ts = time.time()
        conn.execute(
            "INSERT INTO extension_jobs(id,issuer,tenant_id,owner_subject,asset_id,operation,state,payload_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                active_job_id,
                bob_scope.issuer,
                bob_scope.tenant_id,
                bob_scope.subject,
                bob_asset["id"],
                "mcp-input",
                "running",
                '{"prompt_sealed":"secret-prompt","run_id":"r1"}',
                now_ts,
                now_ts,
            ),
        )

    # Verify API key scope mapping and URL sanitizer for legacy rows with userinfo/fragment.
    assert (
        _sanitize_mcp_url("https://user:secret@mcp.example.com:8443/v1/mcp?token=topsecret#frag")
        == "https://mcp.example.com:8443/v1/mcp"
    )
    assert required_scope_for_request("GET", "/api/extensions/admin/mcp") == "admin:system"
    assert required_scope_for_request("POST", f"/api/extensions/admin/mcp/{bob_asset['id']}/disable") == "admin:system"
    assert required_scope_for_request("GET", "/api/extensions/admin/mcp/audit") == "admin:system"
    assert required_scope_for_request("GET", f"/api/extensions/mcp/{alice_asset['id']}/catalog") == "extensions:read"
    assert required_scope_for_request("DELETE", f"/api/extensions/mcp/{alice_asset['id']}/approval-grants/ping") == "extensions:write"

    with TestClient(app) as http:
        # 1. Non-admin gets 403 on all admin routes.
        assert http.get("/api/extensions/admin/mcp").status_code == 403
        assert http.post(f"/api/extensions/admin/mcp/{bob_asset['id']}/disable").status_code == 403
        assert http.get("/api/extensions/admin/mcp/audit").status_code == 403

        # 2. User-level approval grant endpoints work and stay isolated.
        cat = http.get(f"/api/extensions/mcp/{alice_asset['id']}/catalog").json()
        assert cat["catalog"]["tools"][0]["approval_grant"]["schema_digest"] == definition_digest(tool)
        grants = http.get(f"/api/extensions/mcp/{alice_asset['id']}/approval-grants").json()["grants"]
        assert len(grants) == 1 and grants[0]["tool_name"] == "ping"
        actor[0] = CurrentUser("bob", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "tenant-a"})
        assert http.get(f"/api/extensions/mcp/{alice_asset['id']}/approval-grants").status_code == 404
        actor[0] = CurrentUser("alice", frozenset({"operator"}), {"iss": "https://issuer.test", "tenant_id": "tenant-a"})
        assert http.delete(f"/api/extensions/mcp/{alice_asset['id']}/approval-grants/ping").json()["revoked"] == 1
        assert http.get(f"/api/extensions/mcp/{alice_asset['id']}/approval-grants").json()["grants"] == []

        # 3. Prepare an active McpConnectionRun bound to bob_asset before admin disables it.
        monkeypatch.setattr(
            "core.agent.capabilities.load_capability_snapshot",
            lambda _mgr: SimpleNamespace(enabled=lambda *args: True),
        )
        extensions.store.replace_bindings(bob_scope, "bot-bob", [bob_asset["id"]])
        s_tok = runtime_auth_scope.set(bob_scope)
        o_tok = runtime_is_operator.set(True)
        try:
            bob_run = McpConnectionRun(SimpleNamespace(manager=manager, bot_id="bot-bob", kind="general"))
            bob_run.check(bob_asset["id"])  # succeeds before disable
        finally:
            runtime_is_operator.reset(o_tok)
            runtime_auth_scope.reset(s_tok)

        # 4. Promote actor to tenant-a admin.
        actor[0] = CurrentUser(
            "admin-a",
            frozenset({"admin", "operator"}),
            {"iss": "https://issuer.test", "tenant_id": "tenant-a"},
        )
        res = http.get("/api/extensions/admin/mcp")
        assert res.status_code == 200
        assert res.headers["Cache-Control"] == "no-store"
        body = res.json()
        names = {item["name"] for item in body["assets"]}
        assert names == {"alice-mcp", "bob-mcp", "shared-mcp"}
        assert "eve-mcp" not in names
        assert "super-secret-value" not in res.text
        assert "topsecret" not in res.text
        assert "user:secret" not in res.text
        assert body["summary"] == {
            "total": 3,
            "enabled": 3,
            "disabled": 0,
            "shared": 1,
            "personal": 2,
            "circuit_open": 1,
        }
        bob_item = next(item for item in body["assets"] if item["id"] == bob_asset["id"])
        assert bob_item["url"] == "https://mcp.example.com:8443/v1/mcp"
        assert bob_item["health"]["circuit_open"] is True
        assert bob_item["health"]["failures"] == 4
        assert bob_item["binding_count"] == 1

        # 5. Cross-tenant admin disable returns 404.
        assert http.post(f"/api/extensions/admin/mcp/{eve_asset['id']}/disable").status_code == 404

        # 6. Admin disable bumps version, cancels active jobs, strips prompt_sealed, audits with asset_name.
        dis = http.post(
            f"/api/extensions/admin/mcp/{bob_asset['id']}/disable",
            json={"expected_version": bob_item["version"], "reason": "安全排查"},
        )
        assert dis.status_code == 200
        assert dis.json()["asset"]["enabled"] is False
        assert dis.json()["asset"]["version"] == bob_item["version"] + 1

        with extensions.store.connection() as conn:
            job_row = conn.execute(
                "SELECT state,payload_json FROM extension_jobs WHERE id=?",
                (active_job_id,),
            ).fetchone()
        assert job_row["state"] == "cancelled"
        assert "prompt_sealed" not in job_row["payload_json"]

        # In-flight McpConnectionRun is immediately fenced.
        s_tok = runtime_auth_scope.set(bob_scope)
        o_tok = runtime_is_operator.set(True)
        try:
            with pytest.raises((ExtensionPermissionError, ExtensionConflict)):
                bob_run.check(bob_asset["id"])
        finally:
            runtime_is_operator.reset(o_tok)
            runtime_auth_scope.reset(s_tok)

        # Audit contains admin.disable with correct asset_name and actor_subject.
        audit_records = http.get(
            f"/api/extensions/admin/mcp/audit?asset_id={bob_asset['id']}"
        ).json()["records"]
        assert audit_records[0]["action"] == "admin.disable"
        assert audit_records[0]["asset_name"] == "bob-mcp"
        assert audit_records[0]["actor_subject"] == "admin-a"

        # 7. Admin enable restores enabled flag and audits admin.enable.
        en = http.post(
            f"/api/extensions/admin/mcp/{bob_asset['id']}/enable",
            json={"expected_version": dis.json()["asset"]["version"], "reason": "已恢复"},
        )
        assert en.status_code == 200
        assert en.json()["asset"]["enabled"] is True
        audit_records_after = http.get(
            f"/api/extensions/admin/mcp/audit?asset_id={bob_asset['id']}"
        ).json()["records"]
        assert audit_records_after[0]["action"] == "admin.enable"
        assert audit_records_after[0]["asset_name"] == "bob-mcp"

        # 8. Shared asset stays visible in summary & filter works.
        only_shared = http.get("/api/extensions/admin/mcp?visibility=shared").json()["assets"]
        assert [item["id"] for item in only_shared] == [shared_asset["id"]]
