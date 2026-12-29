"""Tests for Phase 1 local Chrome/Edge MV3 extension backend (store, reverse WS hub, tools, governance, multi-node)."""

from __future__ import annotations

import base64
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_local_browser
from core.agent.bot_manager import BotManager
from core.agent.browser.local_hub import (
    CLUSTER_TOKEN_HEADER,
    LocalBrowserHub,
    WS_AUTH_SUBPROTOCOL_PREFIX,
    WS_SUBPROTOCOL,
    local_browser_hub,
)
from core.agent.browser.local_session import LocalExtensionBrowserSession
from core.agent.browser.local_store import LocalBrowserStore, hash_secret, reset_local_browser_schema_cache
from core.agent.browser.policy import BrowserAccessError, BrowserPolicy, validate_local_browser_url
from core.agent.browser.tools import build_browser_tools
from core.agent.capabilities import (
    CAPABILITY_CATALOG,
    CapabilityContext,
    build_capability_tools,
    load_capability_snapshot,
    resolve_effective_browser_backend,
    update_capability_policy,
)
from core.api_keys import required_scope_for_request
from core.auth import AuthenticationMiddleware, CurrentUser, current_user
from core.runtime_context import (
    AuthScope,
    browser_backend_scope,
    runtime_auth_scope,
    runtime_user_id,
)


def _enter_scope(subject: str = "alice", issuer: str = "https://idp.test", tenant_id: str = "t1"):
    t_scope = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id))
    t_user = runtime_user_id.set(subject)
    return t_scope, t_user


def _exit_scope(tokens):
    t_scope, t_user = tokens
    runtime_user_id.reset(t_user)
    runtime_auth_scope.reset(t_scope)


def _build_test_app(
    manager: BotManager,
    user: CurrentUser,
    *,
    with_auth_middleware: bool = False,
) -> FastAPI:
    app = FastAPI()
    if with_auth_middleware:
        app.add_middleware(AuthenticationMiddleware)
    app.include_router(agent_local_browser.router, prefix="/api/agent")
    agent_dependencies.bot_manager = manager
    app.dependency_overrides[current_user] = lambda: user
    return app


def _reset_hub(hub: LocalBrowserHub) -> None:
    with hub._lock:
        hub._conns_by_device.clear()
        hub._device_by_owner.clear()
        hub._tasks.clear()


def test_validate_local_browser_url_allows_lan_and_blocks_dangerous_schemes():
    policy = BrowserPolicy(
        mode="allowlist",
        allowed_domains=("only.example.com",),
        denied_domains=("blocked.corp.com", "*.secret.corp"),
    )

    # Allows public, localhost, LAN IPs, internal domains, custom ports, IPv6
    assert validate_local_browser_url("https://example.com/a?x=1#top", policy) == (
        "https://example.com/a?x=1#top",
        "example.com",
        443,
    )
    assert validate_local_browser_url("http://localhost:3000/dashboard", policy, is_navigation=False) == (
        "http://localhost:3000/dashboard",
        "localhost",
        3000,
    )
    assert validate_local_browser_url("http://192.168.1.10:8080/admin", policy)[1:] == ("192.168.1.10", 8080)
    assert validate_local_browser_url("https://oa.corp.local:8443/", policy)[1:] == ("oa.corp.local", 8443)
    assert validate_local_browser_url("http://[::1]:5173/test", policy) == (
        "http://[::1]:5173/test",
        "::1",
        5173,
    )

    # Blocks dangerous schemes
    for bad in (
        "chrome://settings",
        "edge://extensions",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "blob:https://example.com/123",
        "about:blank",
        "chrome-extension://abcdef/popup.html",
        "https://user:pass@example.com/",
    ):
        with pytest.raises(BrowserAccessError):
            validate_local_browser_url(bad, policy)

    # Honors admin denied_domains (exact domains, wildcard subdomains, and IP literals if present)
    with pytest.raises(BrowserAccessError, match="拒绝黑名单"):
        validate_local_browser_url("https://blocked.corp.com/secret", policy)
    with pytest.raises(BrowserAccessError, match="拒绝黑名单"):
        validate_local_browser_url("https://sub.secret.corp/api", policy)
    with pytest.raises(BrowserAccessError, match="拒绝黑名单"):
        validate_local_browser_url("http://10.9.9.9:8080/", SimpleNamespace(denied_domains=("10.9.9.9",)))


def test_local_browser_store_pairing_single_use_hash_only_revocation_and_prefs(tmp_path: Path):
    reset_local_browser_schema_cache()
    db_file = str(tmp_path / "lb.db")
    store = LocalBrowserStore(db_file)

    # Expired code rejected
    expired = store.create_pairing_code(issuer="iss", tenant_id="t1", owner_subject="u1", ttl_seconds=60)
    import sqlite3

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE local_browser_pairings SET expires_at = ? WHERE code_hash = ?",
            (time.time() - 10, hash_secret(expired["pairing_code"])),
        )
        conn.commit()
    assert store.exchange_pairing_code(expired["pairing_code"]) is None

    # Valid pairing code single-use atomic exchange
    issued = store.create_pairing_code(issuer="iss", tenant_id="t1", owner_subject="u1", label="Office Mac")
    first = store.exchange_pairing_code(issued["pairing_code"], extension_version="0.1.0", browser_name="Chrome")
    assert first is not None
    assert first["device_id"].startswith("lbdev_")
    assert first["device_token"].startswith("nbl_")
    assert store.exchange_pairing_code(issued["pairing_code"]) is None  # Replay blocked

    # Only hash is stored in DB
    with sqlite3.connect(db_file) as conn:
        row = conn.execute("SELECT token_hash FROM local_browser_devices WHERE device_id = ?", (first["device_id"],)).fetchone()
        assert row is not None
        assert row[0] == hash_secret(first["device_token"])
        assert row[0] != first["device_token"]

    # Lease online & expiry check
    assert store.set_device_online(first["device_id"], node_id="node-a", node_url="http://node-a:8000", lease_ttl_seconds=5.0)
    active = store.get_active_device(issuer="iss", tenant_id="t1", owner_subject="u1")
    assert active is not None and active["connected"] is True
    assert "token_hash" not in active
    with sqlite3.connect(db_file) as conn:
        conn.execute("UPDATE local_browser_devices SET lease_expires_at = ? WHERE device_id = ?", (time.time() - 1, first["device_id"]))
        conn.commit()
    active_exp = store.get_active_device(issuer="iss", tenant_id="t1", owner_subject="u1")
    assert active_exp is not None and active_exp["connected"] is False

    # New pairing auto-revokes old device
    issued2 = store.create_pairing_code(issuer="iss", tenant_id="t1", owner_subject="u1", label="Home PC")
    second = store.exchange_pairing_code(issued2["pairing_code"])
    assert second is not None
    assert [d["device_id"] for d in second["revoked_devices"]] == [first["device_id"]]
    assert store.authenticate_device_token(first["device_token"]) is None
    assert store.authenticate_device_token(second["device_token"]) is not None

    # Preference roundtrip
    assert store.get_preference(issuer="iss", tenant_id="t1", owner_subject="u1") == "auto"
    assert store.set_preference(issuer="iss", tenant_id="t1", owner_subject="u1", preferred_backend="sandbox") == "sandbox"
    assert store.get_preference(issuer="iss", tenant_id="t1", owner_subject="u1") == "sandbox"
    with pytest.raises(ValueError):
        store.set_preference(issuer="iss", tenant_id="t1", owner_subject="u1", preferred_backend="invalid")


def test_reverse_ws_end_to_end_tools_pause_preview_and_revoke(tmp_path: Path, monkeypatch):
    reset_local_browser_schema_cache()
    _reset_hub(local_browser_hub)
    tokens = _enter_scope()
    prev_mgr = agent_dependencies.bot_manager
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        bot = mgr.create_bot(bot_id="local_browser_bot", name="LocalBrowserBot", description="test", base_prompt="sys", owner_id="alice")
        user = CurrentUser(subject="alice", roles=frozenset({"operator"}), claims={"iss": "https://idp.test", "tid": "t1"})
        app = _build_test_app(mgr, user)
        fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nshot").decode("ascii")
        fake_jpg = base64.b64encode(b"\xff\xd8\xff\xe0preview").decode("ascii")
        seen_methods: list[str] = []

        with TestClient(app) as client:
            pair_resp = client.post("/api/agent/me/local-browser/pair", json={"label": "MacBook Chrome"})
            assert pair_resp.status_code == 200
            pair_code = pair_resp.json()["pairing_code"]

            ex_resp = client.post(
                "/api/agent/local-browser/pair/exchange",
                json={"pairing_code": pair_code, "extension_version": "0.1.0", "browser_name": "Chrome 135"},
            )
            assert ex_resp.status_code == 200
            dev_token = ex_resp.json()["device_token"]

            stop_ext = threading.Event()
            ws_exc: list[BaseException] = []

            with client.websocket_connect(
                "/api/agent/local-browser/ws",
                subprotocols=[WS_SUBPROTOCOL, f"{WS_AUTH_SUBPROTOCOL_PREFIX}{dev_token}"],
            ) as ws:
                ws.send_json({"type": "hello", "extension_version": "0.1.0", "browser_name": "Chrome 135"})
                ack = ws.receive_json()
                assert ack["type"] == "hello_ack"

                ws.send_json({"type": "ping", "ts": 123})
                pong = ws.receive_json()
                assert pong["type"] == "pong"

                status = client.get("/api/agent/me/local-browser").json()
                assert status["paired"] is True
                assert status["connected"] is True

                def _extension_responder():
                    try:
                        while not stop_ext.is_set():
                            msg = ws.receive_json()
                            if msg.get("type") != "rpc_request":
                                continue
                            method = msg["method"]
                            params = msg.get("params") or {}
                            seen_methods.append(method)
                            if method == "open":
                                data = {"url": params["url"], "title": "内网后台", "status": 200}
                            elif method == "snapshot":
                                data = {
                                    "url": "http://192.168.1.5:8080/home",
                                    "title": "内网后台",
                                    "content": "列表页内容",
                                    "refs": [{"ref": "e1", "role": "button", "text": "删除订单"}],
                                }
                            elif method == "inspect_element":
                                data = {"url": "http://192.168.1.5:8080/home", "ref": params["ref"], "role": "button", "text": "删除订单"}
                            elif method == "scroll":
                                data = {"url": "http://192.168.1.5:8080/home", "direction": params["direction"], "amount": params["amount"], "scroll_y": params["amount"]}
                            elif method == "press":
                                data = {"url": "http://192.168.1.5:8080/home", "pressed": params["key"]}
                            elif method == "click":
                                data = {"url": "http://192.168.1.5:8080/home", "clicked": params["ref"]}
                            elif method == "screenshot":
                                if params.get("preview"):
                                    data = {"url": "http://192.168.1.5:8080/home", "title": "内网后台", "content_b64": fake_jpg, "format": "jpeg"}
                                else:
                                    data = {"url": "http://192.168.1.5:8080/home", "title": "内网后台", "content_b64": fake_png, "format": "png"}
                            elif method == "console_logs":
                                data = {"url": "http://192.168.1.5:8080/home", "entries": []}
                            elif method == "network_logs":
                                data = {"url": "http://192.168.1.5:8080/home", "entries": []}
                            elif method == "focus":
                                data = {"focused": True}
                            elif method == "close_task":
                                data = {"closed": True}
                            else:
                                data = {}
                            ws.send_json({"type": "rpc_response", "req_id": msg["req_id"], "ok": True, "data": data})
                    except Exception as exc:
                        if not stop_ext.is_set():
                            ws_exc.append(exc)

                responder = threading.Thread(target=_extension_responder, daemon=True)
                responder.start()

                saved_files: list[str] = []
                fake_gen = MagicMock()
                fake_gen.save_file.side_effect = lambda name, content, publish=True: (
                    saved_files.append(name) or {"name": name, "saved_name": name, "size": len(content)}
                )
                session = LocalExtensionBrowserSession(
                    BrowserPolicy(mode="all_public", allow_interactions=True, require_approval_for_writes=True),
                    bot_id=bot.id,
                    owner_subject="alice",
                    issuer="https://idp.test",
                    tenant_id="t1",
                    generated_files=fake_gen,
                    db_path=mgr.database_path,
                )
                approvals: list[dict] = []
                tools = {
                    t.name: t
                    for t in build_browser_tools(
                        session,
                        approval_requester=lambda req: (approvals.append(req) or {"approved": True}),
                    )
                }
                assert tools["browser_open"].forward("http://192.168.1.5:8080/home")["status"] == 200
                snap = tools["browser_snapshot"].forward()
                assert "<untrusted_webpage_data>" in snap["content"]
                assert tools["browser_scroll"].forward(direction="down", amount=500)["ok"] is True
                assert tools["browser_press"].forward("Enter")["ok"] is True
                assert tools["browser_click"].forward("e1")["ok"] is True
                assert any(a["risk_level"] == "high_risk" and a["screenshot_file"].endswith(".png") for a in approvals)
                shot = tools["browser_screenshot"].forward()
                assert shot["size"] > 0 and len(saved_files) >= 1
                assert tools["browser_console"].forward()["ok"] is True
                assert tools["browser_network"].forward()["ok"] is True

                # Preview caching (second call within 0.8s hits cache without extra RPC)
                shots_before = seen_methods.count("screenshot")
                p1 = client.post(f"/api/agent/bots/{bot.id}/local-browser/action", json={"action": "preview"}).json()
                p2 = client.post(f"/api/agent/bots/{bot.id}/local-browser/action", json={"action": "preview"}).json()
                assert p1["image_base64"] == fake_jpg and p2["image_base64"] == fake_jpg
                assert seen_methods.count("screenshot") == shots_before + 1

                # Focus works
                assert client.post(f"/api/agent/bots/{bot.id}/local-browser/action", json={"action": "focus"}).json()["focused"] is True

                # Pause blocks worker thread until resume wakes it
                assert client.post(f"/api/agent/bots/{bot.id}/local-browser/action", json={"action": "pause"}).json()["paused"] is True
                finished = threading.Event()
                t = threading.Thread(target=lambda: (tools["browser_scroll"].forward("up", 100), finished.set()), daemon=True)
                t.start()
                assert not finished.wait(timeout=0.35)
                assert client.post(f"/api/agent/bots/{bot.id}/local-browser/action", json={"action": "resume"}).json()["paused"] is False
                assert finished.wait(timeout=3.0)

                # Local download is disabled via policy and session raises explicit message
                dl_res = tools["browser_download"].forward("e1")
                assert dl_res["ok"] is False
                with pytest.raises(BrowserAccessError, match="本机浏览器模式"):
                    session.download("e1")

                assert tools["browser_close"].forward()["closed"] is True
                stop_ext.set()

                # Revoking closes device and blocks reconnect
                rev = client.post("/api/agent/me/local-browser/revoke").json()
                assert rev["paired"] is False
                assert rev["connected"] is False
                responder.join(timeout=2.0)

            with pytest.raises(Exception):
                with client.websocket_connect(
                    "/api/agent/local-browser/ws",
                    subprotocols=[WS_SUBPROTOCOL, f"{WS_AUTH_SUBPROTOCOL_PREFIX}{dev_token}"],
                ):
                    pass
    finally:
        agent_dependencies.bot_manager = prev_mgr
        _reset_hub(local_browser_hub)
        _exit_scope(tokens)


def test_independent_activation_automation_isolation_and_scopes(tmp_path: Path):
    reset_local_browser_schema_cache()
    _reset_hub(local_browser_hub)
    tokens = _enter_scope("bob")
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        bot = mgr.create_bot(bot_id="auto_bot", name="AutoBot", description="d", base_prompt="p", owner_id="bob")
        store = LocalBrowserStore(mgr.database_path)
        issued = store.create_pairing_code(issuer="https://idp.test", tenant_id="t1", owner_subject="bob")
        ex = store.exchange_pairing_code(issued["pairing_code"])
        assert ex is not None
        store.set_device_online(ex["device_id"], node_id="peer-node", node_url="http://peer:8000", lease_ttl_seconds=60.0)

        # Global Docker browser is NOT enabled, yet local extension activates independently
        snap = load_capability_snapshot(mgr, CAPABILITY_CATALOG)
        assert not snap.enabled("browser", "agent")
        assert resolve_effective_browser_backend(snap, kind="agent", manager=mgr) == "local"
        built = build_capability_tools(CapabilityContext(bot_id=bot.id, manager=mgr, tim_client=None, snapshot=snap))
        assert any(t.name == "browser_open" for t in built)

        # Automation runs pass browser_backend="sandbox" -> NEVER picks local extension
        with browser_backend_scope("sandbox"):
            assert resolve_effective_browser_backend(snap, kind="agent", manager=mgr) == "none"

        # Admin kill-switch ("browser" in disabled_ids) blocks local extension too
        snap_killed = update_capability_policy(
            mgr,
            ["browser"],
            expected_version=snap.version,
            catalog_version=CAPABILITY_CATALOG.version,
        )
        assert resolve_effective_browser_backend(snap_killed, kind="agent", manager=mgr) == "none"

        # API key scopes map local-browser endpoints to "chat"
        assert required_scope_for_request("GET", "/api/agent/me/local-browser") == "chat"
        assert required_scope_for_request("POST", "/api/agent/me/local-browser/pair") == "chat"
        assert required_scope_for_request("GET", "/api/agent/bots/bot_1/local-browser/status") == "chat"
        assert required_scope_for_request("POST", "/api/agent/bots/bot_1/local-browser/action") == "chat"
    finally:
        _reset_hub(local_browser_hub)
        _exit_scope(tokens)


def test_auth_middleware_exempts_pair_exchange_and_internal_forward(tmp_path: Path):
    reset_local_browser_schema_cache()
    _reset_hub(local_browser_hub)
    tokens = _enter_scope("carol")
    prev_mgr = agent_dependencies.bot_manager
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        user = CurrentUser(subject="carol", roles=frozenset({"operator"}), claims={"iss": "https://idp.test", "tid": "t1"})
        app = _build_test_app(mgr, user, with_auth_middleware=True)
        with TestClient(app) as client:
            # Passes through middleware to route-level validation (401 invalid code, not 403/missing bearer from middleware)
            r_ex = client.post("/api/agent/local-browser/pair/exchange", json={"pairing_code": "nbp_nonexistent"})
            assert r_ex.status_code == 401
            assert "配对码" in r_ex.json()["detail"]

            r_fwd = client.post("/api/agent/local-browser/_internal/forward", json={"op": "disconnect", "device_id": "x"})
            assert r_fwd.status_code == 403
            assert "集群" in r_fwd.json()["detail"]
    finally:
        agent_dependencies.bot_manager = prev_mgr
        _reset_hub(local_browser_hub)
        _exit_scope(tokens)


def test_multi_node_forwarding_and_cluster_secret_check(tmp_path: Path):
    reset_local_browser_schema_cache()
    db_file = str(tmp_path / "cluster.db")
    store = LocalBrowserStore(db_file)
    issued = store.create_pairing_code(issuer="iss", tenant_id="t1", owner_subject="u1")
    ex = store.exchange_pairing_code(issued["pairing_code"])
    assert ex is not None
    store.set_device_online(ex["device_id"], node_id="node-a", node_url="http://node-a:8000", lease_ttl_seconds=60.0)

    hub_a = LocalBrowserHub(node_id="node-a", internal_url="http://node-a:8000", cluster_secret="secret-123")
    hub_b = LocalBrowserHub(node_id="node-b", internal_url="http://node-b:8000", cluster_secret="secret-123")

    assert hub_a.verify_cluster_token({CLUSTER_TOKEN_HEADER: "secret-123"}) is True
    assert hub_a.verify_cluster_token({CLUSTER_TOKEN_HEADER: "wrong"}) is False
    assert hub_a.verify_cluster_token({}) is False

    seen_requests: list[tuple[str, dict]] = []

    def _mock_transport(request: httpx2.Request) -> httpx2.Response:
        import json

        assert request.headers.get(CLUSTER_TOKEN_HEADER) == "secret-123"
        payload = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), payload))
        if payload["op"] == "rpc":
            return httpx2.Response(200, json={"ok": True, "data": {"url": "http://localhost:3000", "title": "Forwarded"}})
        if payload["op"] == "status":
            return httpx2.Response(200, json={"ok": True, "data": {"connected": True, "backend": "local", "url": "http://localhost:3000"}})
        if payload["op"] == "control":
            return httpx2.Response(200, json={"ok": True, "data": {"paused": True}})
        if payload["op"] == "disconnect":
            return httpx2.Response(200, json={"ok": True, "disconnected": True})
        return httpx2.Response(400, json={"detail": "bad op"})

    hub_b._http_client = httpx2.Client(transport=httpx2.MockTransport(_mock_transport))
    rpc_res = hub_b.call_rpc_sync(
        issuer="iss",
        tenant_id="t1",
        owner_subject="u1",
        bot_id="bot1",
        method="open",
        params={"url": "http://localhost:3000"},
        db_path=db_file,
    )
    assert rpc_res["title"] == "Forwarded"
    st_res = hub_b.get_task_status(issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot1", db_path=db_file)
    assert st_res["connected"] is True
    ctl_res = hub_b.control_task(issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot1", action="pause", db_path=db_file)
    assert ctl_res["paused"] is True
    hub_b.disconnect_devices([{"device_id": ex["device_id"], "node_id": "node-a", "node_url": "http://node-a:8000"}])
    assert [req[1]["op"] for req in seen_requests] == ["rpc", "status", "control", "disconnect"]


def test_extension_zip_download_and_manifest_integrity(tmp_path: Path):
    import io
    import json
    import zipfile

    reset_local_browser_schema_cache()
    _reset_hub(local_browser_hub)
    tokens = _enter_scope("dave")
    prev_mgr = agent_dependencies.bot_manager
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        user = CurrentUser(subject="dave", roles=frozenset({"operator"}), claims={"iss": "https://idp.test", "tid": "t1"})
        app = _build_test_app(mgr, user)
        with TestClient(app) as client:
            st = client.get("/api/agent/me/local-browser")
            assert st.status_code == 200
            assert st.json()["extension_package_available"] is True

            zr = client.get("/api/agent/me/local-browser/extension.zip")
            assert zr.status_code == 200
            assert zr.headers["content-type"] == "application/zip"
            assert zr.headers.get("cache-control") == "no-store"

            with zipfile.ZipFile(io.BytesIO(zr.content), "r") as zf:
                names = set(zf.namelist())
                required = {
                    "nova-browser-bridge/manifest.json",
                    "nova-browser-bridge/background.js",
                    "nova-browser-bridge/popup.html",
                    "nova-browser-bridge/popup.css",
                    "nova-browser-bridge/popup.js",
                    "nova-browser-bridge/lib/protocol.js",
                    "nova-browser-bridge/lib/dom-scripts.js",
                    "nova-browser-bridge/lib/cdp-engine.js",
                    "nova-browser-bridge/lib/ws-client.js",
                    "nova-browser-bridge/icons/icon16.png",
                    "nova-browser-bridge/icons/icon48.png",
                    "nova-browser-bridge/icons/icon128.png",
                }
                assert required <= names
                assert not any("/tests/" in name for name in names)
                manifest = json.loads(zf.read("nova-browser-bridge/manifest.json").decode("utf-8"))
                assert manifest["manifest_version"] == 3
                assert manifest["version"] == "0.3.0"
                assert "debugger" in manifest["permissions"]
                popup_html = zf.read("nova-browser-bridge/popup.html").decode("utf-8")
                assert "onclick=" not in popup_html.lower()
                assert "<script>" not in popup_html.lower()
    finally:
        agent_dependencies.bot_manager = prev_mgr
        _reset_hub(local_browser_hub)
        _exit_scope(tokens)


def test_v2_tab_borrow_hitl_and_hover_select_navigate_over_reverse_ws(tmp_path: Path):
    reset_local_browser_schema_cache()
    _reset_hub(local_browser_hub)
    tokens = _enter_scope()
    prev_mgr = agent_dependencies.bot_manager
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        bot = mgr.create_bot(
            bot_id="local_v2_bot",
            name="LocalV2Bot",
            description="test v2",
            base_prompt="sys",
            owner_id="alice",
        )
        user = CurrentUser(
            subject="alice",
            roles=frozenset({"operator"}),
            claims={"iss": "https://idp.test", "tid": "t1"},
        )
        app = _build_test_app(mgr, user)
        seen_rpcs: list[tuple[str, dict]] = []

        with TestClient(app) as client:
            pair_code = client.post("/api/agent/me/local-browser/pair", json={"label": "Mac V2"}).json()["pairing_code"]
            dev_token = client.post(
                "/api/agent/local-browser/pair/exchange",
                json={"pairing_code": pair_code, "extension_version": "0.2.0", "browser_name": "Chrome 135"},
            ).json()["device_token"]

            stop_ext = threading.Event()
            with client.websocket_connect(
                "/api/agent/local-browser/ws",
                subprotocols=[WS_SUBPROTOCOL, f"{WS_AUTH_SUBPROTOCOL_PREFIX}{dev_token}"],
            ) as ws:
                ws.send_json({"type": "hello", "extension_version": "0.2.0", "browser_name": "Chrome 135"})
                assert ws.receive_json()["type"] == "hello_ack"

                def _responder():
                    while not stop_ext.is_set():
                        try:
                            msg = ws.receive_json()
                        except Exception:
                            break
                        if msg.get("type") != "rpc_request":
                            continue
                        method = msg["method"]
                        params = dict(msg.get("params") or {})
                        seen_rpcs.append((method, params))
                        if method == "tab_list":
                            data = {
                                "active_tab_id": 10,
                                "tabs": [
                                    {"tab_id": 42, "url": "https://oa.corp.local/orders", "title": "真实工单页", "owned": False, "borrowed": False, "borrowable": True},
                                    {"tab_id": 43, "url": "chrome://settings", "title": "设置", "owned": False, "borrowed": False, "borrowable": False},
                                    {"tab_id": 44, "url": "https://blocked.corp.com/admin", "title": "受限域", "owned": False, "borrowed": False, "borrowable": True},
                                ],
                            }
                        elif method == "tab_borrow":
                            data = {"tab_id": params["tab_id"], "url": "https://oa.corp.local/orders", "title": "真实工单页", "borrowed": True, "owned": False}
                        elif method == "tab_return":
                            data = {"returned": True, "has_active_tab": False, "returned_count": 1}
                        elif method == "hover":
                            data = {"url": "https://oa.corp.local/orders", "hovered": params["ref"]}
                        elif method == "inspect_element":
                            data = {"url": "https://oa.corp.local/orders", "ref": params["ref"], "role": "select", "text": "环境"}
                        elif method == "select":
                            data = {"url": "https://oa.corp.local/orders", "ref": params["ref"], "selected": params["values"]}
                        elif method == "screenshot":
                            data = {"url": "https://oa.corp.local/orders", "content_b64": base64.b64encode(b"PNG").decode("ascii"), "format": "png"}
                        elif method == "navigate_history":
                            data = {"url": "https://oa.corp.local/orders", "action": params["action"]}
                        else:
                            data = {"ok": True}
                        ws.send_json({"type": "rpc_response", "req_id": msg["req_id"], "ok": True, "data": data})

                t = threading.Thread(target=_responder, daemon=True)
                t.start()

                policy = BrowserPolicy(
                    mode="all_public",
                    allow_interactions=True,
                    require_approval_for_writes=True,
                    denied_domains=("blocked.corp.com",),
                )
                session = LocalExtensionBrowserSession(
                    policy,
                    bot_id=bot.id,
                    owner_subject="alice",
                    issuer="https://idp.test",
                    tenant_id="t1",
                    db_path=mgr.database_path,
                )
                approvals: list[dict] = []
                tools_reject = {
                    tl.name: tl
                    for tl in build_browser_tools(
                        session,
                        approval_requester=lambda req: (approvals.append(req) or {"approved": False}),
                    )
                }
                tools_approve = {
                    tl.name: tl
                    for tl in build_browser_tools(
                        session,
                        approval_requester=lambda req: (approvals.append(req) or {"approved": True}),
                    )
                }

                # Dangerous scheme & denied domain MUST be rejected BEFORE calling approval_requester
                r_chrome = tools_approve["browser_tabs"].forward(action="borrow", tab_id=43, reason="test")
                assert r_chrome["ok"] is False and r_chrome["blocked"] is True
                r_denied = tools_approve["browser_tabs"].forward(action="borrow", tab_id=44, reason="test")
                assert r_denied["ok"] is False and r_denied["blocked"] is True
                assert approvals == []

                # Reject borrow -> RPC tab_borrow NOT invoked
                r_rej = tools_reject["browser_tabs"].forward(action="borrow", tab_id=42, reason="查看工单")
                assert r_rej["ok"] is False and r_rej["blocked"] is True
                assert approvals[-1]["kind"] == "browser_tab_borrow"
                assert approvals[-1]["api_path"] == "browser:tab_borrow"
                assert approvals[-1]["payload"]["url"] == "https://oa.corp.local/orders"
                assert approvals[-1]["payload"]["title"] == "真实工单页"
                assert not any(m == "tab_borrow" for m, _ in seen_rpcs)

                # Approve borrow -> status reflects borrowed=True, borrowed_tab_id=42
                r_ok = tools_approve["browser_tabs"].forward(action="borrow", tab_id=42, reason="查看工单")
                assert r_ok["ok"] is True and r_ok["borrowed"] is True
                st = client.get(f"/api/agent/bots/{bot.id}/local-browser/status").json()
                assert st["borrowed"] is True
                assert st["borrowed_tab_id"] == 42

                # V2 interaction tools over reverse WS
                assert tools_approve["browser_hover"].forward(ref="e1")["hovered"] == "e1"
                assert tools_approve["browser_select"].forward(ref="e2", values=["prod"])["selected"] == ["prod"]
                assert tools_approve["browser_navigate"].forward(action="back")["action"] == "back"

                # return_tab HTTP control action clears borrowed status
                ret_st = client.post(
                    f"/api/agent/bots/{bot.id}/local-browser/action",
                    json={"action": "return_tab"},
                ).json()
                assert ret_st["borrowed"] is False
                assert ret_st["borrowed_tab_id"] is None
                assert ret_st["active"] is False

                stop_ext.set()
                t.join(timeout=2.0)
    finally:
        agent_dependencies.bot_manager = prev_mgr
        _reset_hub(local_browser_hub)
        _exit_scope(tokens)


def test_stale_single_node_lease_not_false_online_and_reconnect_grace_wait(tmp_path: Path):
    import asyncio

    reset_local_browser_schema_cache()
    db_file = str(tmp_path / "stale_lease.db")
    store = LocalBrowserStore(db_file)
    issued = store.create_pairing_code(issuer="iss", tenant_id="t1", owner_subject="u1")
    ex = store.exchange_pairing_code(issued["pairing_code"])
    assert ex is not None
    dev_id = ex["device_id"]

    # Simulate dead single-node process leaving connected=1 with empty node_url
    store.set_device_online(dev_id, node_id="dead-node", node_url="", lease_ttl_seconds=45.0)
    hub = LocalBrowserHub(node_id="new-node", internal_url="")
    assert hub.is_owner_connected(issuer="iss", tenant_id="t1", owner_subject="u1", db_path=db_file) is False

    # Reap stale unadvertised lease on startup
    cleaned = store.mark_stale_devices_offline(node_id="new-node", include_unadvertised=True)
    assert cleaned == 1
    active = store.get_active_device(issuer="iss", tenant_id="t1", owner_subject="u1")
    assert active is not None and active["connected"] is False

    # Recently-seen device gets reconnect grace wait and succeeds transparently when WS returns
    store.set_device_online(dev_id, node_id="new-node", node_url="", lease_ttl_seconds=45.0)
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        class _FakeWs:
            def __init__(self):
                self.conn = None

            async def send_json(self, payload):
                if payload.get("type") == "rpc_request":
                    await self.conn.handle_message(
                        {"type": "rpc_response", "req_id": payload["req_id"], "ok": True, "data": {"ok": True, "echo": payload["method"]}}
                    )

            async def close(self, code=1000, reason=""):
                return None

        fake_ws = _FakeWs()

        def _reconnect_later():
            time.sleep(0.25)
            conn = hub.register_connection(
                device_id=dev_id,
                issuer="iss",
                tenant_id="t1",
                owner_subject="u1",
                websocket=fake_ws,
                loop=loop,
                db_path=db_file,
            )
            fake_ws.conn = conn

        threading.Thread(target=_reconnect_later, daemon=True).start()
        res = hub.call_rpc_sync(
            issuer="iss",
            tenant_id="t1",
            owner_subject="u1",
            bot_id="bot1",
            method="snapshot",
            db_path=db_file,
            reconnect_wait_seconds=2.0,
        )
        assert res["echo"] == "snapshot"

        # close_all clears live connections and marks device offline in DB
        hub.close_all(db_path=db_file)
        assert hub.is_owner_connected(issuer="iss", tenant_id="t1", owner_subject="u1", db_path=db_file) is False
        after_close = store.get_active_device(issuer="iss", tenant_id="t1", owner_subject="u1")
        assert after_close is not None and after_close["connected"] is False

        # Never-paired owner fails immediately without waiting
        t0 = time.monotonic()
        with pytest.raises(BrowserAccessError, match="未连接或已离线"):
            hub.call_rpc_sync(
                issuer="iss",
                tenant_id="t1",
                owner_subject="nobody",
                bot_id="bot1",
                method="snapshot",
                db_path=db_file,
                reconnect_wait_seconds=2.0,
            )
        assert (time.monotonic() - t0) < 0.5
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2.0)
        loop.close()


def test_persistent_pause_survives_hub_restart_and_version_drift_flag(tmp_path):
    from apis.agent_local_browser import _build_status_payload
    from core.agent.browser.local_hub import LocalBrowserHub, RECOMMENDED_EXTENSION_VERSION, is_extension_version_outdated
    from core.agent.browser.local_store import LocalBrowserStore
    from core.auth import CurrentUser

    db_file = str(tmp_path / "pause_persist.sqlite3")
    store = LocalBrowserStore(db_file)

    hub_1 = LocalBrowserHub(node_id="n1", internal_url="", cluster_secret="")
    st_paused = hub_1.control_task(
        issuer="iss",
        tenant_id="t1",
        owner_subject="u1",
        bot_id="bot_p1",
        action="pause",
        db_path=db_file,
    )
    assert st_paused["paused"] is True
    assert store.is_task_paused(issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot_p1") is True
    assert store.list_paused_bots(issuer="iss", tenant_id="t1", owner_subject="u1") == ["bot_p1"]

    # Simulate server restart with a brand new hub instance.
    hub_2 = LocalBrowserHub(node_id="n2", internal_url="", cluster_secret="")
    st_after_restart = hub_2.get_task_status(
        issuer="iss",
        tenant_id="t1",
        owner_subject="u1",
        bot_id="bot_p1",
        db_path=db_file,
    )
    assert st_after_restart["paused"] is True

    # Resuming clears DB pause flag.
    st_resumed = hub_2.control_task(
        issuer="iss",
        tenant_id="t1",
        owner_subject="u1",
        bot_id="bot_p1",
        action="resume",
        db_path=db_file,
    )
    assert st_resumed["paused"] is False
    assert store.is_task_paused(issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot_p1") is False

    # Stopping also clears DB pause flag.
    hub_2.control_task(
        issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot_p1", action="pause", db_path=db_file
    )
    assert store.is_task_paused(issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot_p1") is True
    hub_2.control_task(
        issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot_p1", action="stop", db_path=db_file
    )
    assert store.is_task_paused(issuer="iss", tenant_id="t1", owner_subject="u1", bot_id="bot_p1") is False

    # Extension version drift detection.
    assert is_extension_version_outdated("0.1.0", "0.2.0") is True
    assert is_extension_version_outdated("", "0.2.0") is True
    assert is_extension_version_outdated("0.2.0", "0.2.0") is False
    assert is_extension_version_outdated("0.3.0", "0.2.0") is False

    issued = store.create_pairing_code(issuer="iss", tenant_id="t1", owner_subject="u1", label="OldMac")
    store.exchange_pairing_code(
        issued["pairing_code"], label="OldMac", extension_version="0.1.0", browser_name="Chrome"
    )
    user = CurrentUser(
        subject="u1",
        roles=frozenset({"operator"}),
        claims={"iss": "iss", "tid": "t1"},
    )
    payload_old = _build_status_payload(user, db_path=db_file)
    assert payload_old["recommended_extension_version"] == RECOMMENDED_EXTENSION_VERSION
    assert payload_old["update_available"] is True

    dev = store.get_active_device(issuer="iss", tenant_id="t1", owner_subject="u1")
    assert dev is not None
    store.set_device_online(
        dev["device_id"], node_id="n2", node_url="", lease_ttl_seconds=45.0, extension_version=RECOMMENDED_EXTENSION_VERSION, browser_name="Chrome"
    )
    payload_new = _build_status_payload(user, db_path=db_file)
    assert payload_new["update_available"] is False
