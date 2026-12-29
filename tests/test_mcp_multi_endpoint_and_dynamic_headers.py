"""Tests for Stage 3E: multi-endpoint /mcp/{slug} publishing & dynamic MCP client headers."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import mcp_server_routes
from core.api_keys import required_scope_for_request
from core.auth import CurrentUser, current_user
from core.extensions.config import McpConfig
from core.extensions.mcp_runtime import render_dynamic_headers
from core.mcp_server.endpoints import (
    McpEndpointConflictError,
    McpEndpointStore,
    PublishedMcpEndpointConfig,
    check_endpoint_caller_access,
    reset_mcp_endpoints_schema_cache,
    validate_endpoint_slug,
)
from core.mcp_server.policy import CloudMcpPolicy
from core.runtime_context import (
    AuthScope,
    read_only_mode_scope,
    runtime_delegation_id,
    runtime_root_bot_id,
)


@pytest.fixture(autouse=True)
def _reset_ep_cache():
    reset_mcp_endpoints_schema_cache()
    yield
    reset_mcp_endpoints_schema_cache()


def test_endpoint_slug_validation_and_store_isolation(tmp_path: Path):
    assert validate_endpoint_slug("Ops-Team_1") == "ops-team_1"
    for bad in ("a", "-bad", "policy", "endpoints", "admin", "healthz", "a/b"):
        with pytest.raises(ValueError):
            validate_endpoint_slug(bad)

    db = str(tmp_path / "endpoints.db")
    store = McpEndpointStore(db)
    cfg = PublishedMcpEndpointConfig(
        slug="ops-readonly",
        name="运维只读",
        description="仅开放查询",
        enabled=True,
        policy=CloudMcpPolicy(enabled=True, mode="readonly", allowed_services=["im"]),
        require_api_key=True,
        allowed_api_key_ids=["ak_1"],
        allowed_subjects=["alice"],
    )
    created = store.create_endpoint(cfg, actor_subject="root", issuer="iss-a", tenant_id="t1")
    assert created["version"] == 1
    assert created["url"] == "/mcp/ops-readonly"

    with pytest.raises(McpEndpointConflictError):
        store.create_endpoint(cfg, actor_subject="root", issuer="iss-a", tenant_id="t1")

    # Tenant isolation: same slug allowed in another tenant and invisible across tenants.
    assert store.get_endpoint("ops-readonly", issuer="iss-a", tenant_id="t2") is None
    created_t2 = store.create_endpoint(cfg, actor_subject="root2", issuer="iss-a", tenant_id="t2")
    assert created_t2["slug"] == "ops-readonly"

    updated_cfg = cfg.model_copy(update={"name": "运维只读 v2"})
    updated = store.update_endpoint(
        "ops-readonly", updated_cfg, actor_subject="root", issuer="iss-a", tenant_id="t1"
    )
    assert updated is not None and updated["version"] == 2
    assert updated["name"] == "运维只读 v2"

    assert store.delete_endpoint("ops-readonly", issuer="iss-a", tenant_id="t1") is True
    assert store.get_endpoint("ops-readonly", issuer="iss-a", tenant_id="t1") is None
    assert store.get_endpoint("ops-readonly", issuer="iss-a", tenant_id="t2") is not None


def test_endpoint_access_guards_and_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = str(tmp_path / "ep_routes.db")
    store = McpEndpointStore(db)
    monkeypatch.setattr("apis.mcp_server_routes.McpEndpointStore", lambda: store)
    refreshed: list[tuple[str, str, str]] = []
    mcp_server_routes.set_mcp_policy_refresh_hook(
        lambda iss="", tid="", slug="": refreshed.append((iss, tid, slug))
    )
    try:
        app = FastAPI()
        app.include_router(mcp_server_routes.router)
        active = {
            "user": CurrentUser(
                "root",
                frozenset({"admin", "operator"}),
                claims={"iss": "iss-a", "tenant_id": "t1"},
            )
        }
        app.dependency_overrides[current_user] = lambda: active["user"]

        assert required_scope_for_request("GET", "/api/mcp-server/endpoints") == "admin:system"
        assert required_scope_for_request("POST", "/api/mcp-server/endpoints") == "admin:system"
        assert required_scope_for_request("POST", "/mcp/ops-team") == "mcp:use"

        with TestClient(app) as client:
            r_create = client.post(
                "/api/mcp-server/endpoints",
                json={
                    "slug": "ops-team",
                    "name": "Ops Team",
                    "enabled": True,
                    "policy": {"enabled": True, "mode": "readonly"},
                    "require_api_key": True,
                    "allowed_api_key_ids": ["ak_allowed"],
                    "allowed_subjects": ["alice"],
                },
            )
            assert r_create.status_code == 200
            ep = r_create.json()["endpoint"]
            http_srv = ep["client_configs"]["streamable_http"]["mcpServers"]["nova-ops-team"]
            assert http_srv["url"].endswith("/mcp/ops-team")
            assert http_srv["headers"] == {"X-API-Key": "<YOUR_API_KEY>"}
            assert refreshed[-1] == ("iss-a", "t1", "ops-team")

            # Duplicate -> 409
            assert client.post(
                "/api/mcp-server/endpoints",
                json={"slug": "ops-team", "name": "Dup"},
            ).status_code == 409

            # Access checks
            sess_alice = CurrentUser("alice", frozenset({"operator"}), auth_method="session")
            ak_wrong = CurrentUser("alice", frozenset({"operator"}), auth_method="api_key", api_key_id="ak_other")
            ak_bob = CurrentUser("bob", frozenset({"operator"}), auth_method="api_key", api_key_id="ak_allowed")
            ak_ok = CurrentUser("alice", frozenset({"operator"}), auth_method="api_key", api_key_id="ak_allowed")
            assert check_endpoint_caller_access(ep, sess_alice)[0] is False
            assert check_endpoint_caller_access(ep, ak_wrong)[0] is False
            assert check_endpoint_caller_access(ep, ak_bob)[0] is False
            assert check_endpoint_caller_access(ep, ak_ok) == (True, "")

            # Delete -> 200, second delete -> 404
            assert client.delete("/api/mcp-server/endpoints/ops-team").status_code == 200
            assert client.delete("/api/mcp-server/endpoints/ops-team").status_code == 404
    finally:
        mcp_server_routes.set_mcp_policy_refresh_hook(None)


def test_dynamic_headers_validation_and_runtime_rendering():
    cfg = McpConfig(
        transport="streamable-http",
        url="https://mcp.example.com/mcp",
        auth_type="api-key",
        api_key_header="X-Service-Key",
        dynamic_headers={
            "X-Nova-User": "{{principal.subject}}",
            "X-Nova-Tenant": "t={{principal.tenant_id}}",
            "X-Nova-Issuer": "{{principal.issuer}}",
            "X-Nova-Bot": "{{context.bot_id}}",
            "X-Nova-Del": "{{context.delegation_id}}",
            "X-Nova-Mode": "{{context.run_mode}}",
        },
    )
    bot_tok = runtime_root_bot_id.set("bot_coder")
    del_tok = runtime_delegation_id.set("del_42")
    try:
        with read_only_mode_scope(True):
            rendered = render_dynamic_headers(
                AuthScope(issuer="https://idp.example.com", tenant_id="team-x", subject="alice\r\nInjected: bad"),
                cfg,
            )
    finally:
        runtime_root_bot_id.reset(bot_tok)
        runtime_delegation_id.reset(del_tok)

    assert rendered["X-Nova-User"] == "aliceInjected: bad"
    assert rendered["X-Nova-Tenant"] == "t=team-x"
    assert rendered["X-Nova-Issuer"] == "https://idp.example.com"
    assert rendered["X-Nova-Bot"] == "bot_coder"
    assert rendered["X-Nova-Del"] == "del_42"
    assert rendered["X-Nova-Mode"] == "readonly"

    # Empty variable skips header cleanly.
    cfg_opt = McpConfig(
        transport="streamable-http",
        url="https://mcp.example.com/mcp",
        dynamic_headers={"X-Del": "{{context.delegation_id}}"},
    )
    assert render_dynamic_headers(AuthScope(subject="bob"), cfg_opt) == {}

    # Forbidden header names, unknown placeholders, conflicts, and stdio rejection.
    with pytest.raises(ValueError):
        McpConfig(url="https://mcp.example.com/mcp", dynamic_headers={"Authorization": "Bearer {{principal.subject}}"})
    with pytest.raises(ValueError):
        McpConfig(url="https://mcp.example.com/mcp", dynamic_headers={"X-Leak": "{{env.SECRET}}"})
    with pytest.raises(ValueError):
        McpConfig(
            url="https://mcp.example.com/mcp",
            auth_type="api-key",
            api_key_header="X-API-Key",
            dynamic_headers={"x-api-key": "{{principal.subject}}"},
        )
    with pytest.raises(ValueError):
        McpConfig(
            transport="stdio",
            stdio_template_id="tpl1",
            dynamic_headers={"X-Nova-User": "{{principal.subject}}"},
        )


def test_mounted_mcp_multi_endpoint_asgi_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import asyncio
    import app as app_mod

    db = str(tmp_path / "asgi_ep.db")
    store = McpEndpointStore(db)
    monkeypatch.setattr(app_mod, "McpEndpointStore", lambda: store)

    store.create_endpoint(
        PublishedMcpEndpointConfig(
            slug="team-alpha",
            name="Alpha",
            enabled=True,
            policy=CloudMcpPolicy(enabled=True, mode="readonly"),
            require_api_key=True,
            allowed_api_key_ids=["ak_alpha"],
        ),
        actor_subject="root",
        issuer="",
        tenant_id="",
    )

    async def _call(path: str, *, user: CurrentUser | None):
        status_holder: list[int] = []
        body_holder = bytearray()

        async def _receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            if msg["type"] == "http.response.start":
                status_holder.append(msg["status"])
            elif msg["type"] == "http.response.body":
                body_holder.extend(msg.get("body") or b"")

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "state": {"current_user": user} if user is not None else {},
        }
        await app_mod._mounted_mcp_asgi(scope, _receive, _send)
        return status_holder[0], body_holder.decode("utf-8", errors="replace")

    # Missing slug -> 404
    st_missing, _ = asyncio.run(_call("/does-not-exist", user=CurrentUser("u1", frozenset({"operator"}))))
    assert st_missing == 404

    # Session caller rejected by require_api_key -> 403
    st_sess, b_sess = asyncio.run(_call("/team-alpha", user=CurrentUser("u1", frozenset({"operator"}), auth_method="session")))
    assert st_sess == 403 and "API Key" in b_sess

    # Wrong API key rejected -> 403
    st_bad_ak, _ = asyncio.run(
        _call("/team-alpha", user=CurrentUser("u1", frozenset({"operator"}), auth_method="api_key", api_key_id="ak_wrong"))
    )
    assert st_bad_ak == 403

    # Allowed API key passes guard into the endpoint MCP app (GET without SSE Accept returns 405/406 from MCP app, not 403/404)
    st_ok_ak, _ = asyncio.run(
        _call("/team-alpha", user=CurrentUser("u1", frozenset({"operator"}), auth_method="api_key", api_key_id="ak_alpha"))
    )
    assert st_ok_ak not in {403, 404}
    asyncio.run(app_mod._mounted_mcp_pool.aclose())
