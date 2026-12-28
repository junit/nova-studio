"""Zero-Docker, zero-TCP-socket tests for multi-instance remote browser gateway & noVNC routing."""

from __future__ import annotations

import asyncio
import base64
import struct
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_browser_live, agent_dependencies
from apis.agent_dependencies import require_bot_access
from core.agent.bot_manager import BotManager
from core.agent.browser.gateway import create_browser_gateway_app
from core.agent.browser.live_registry import BrowserLiveRegistry, LiveBrowserSession
from core.agent.browser.policy import BrowserAccessError, BrowserPolicy
from core.agent.browser.remote_client import (
    RemoteBrowserConfig,
    RemoteBrowserGatewayClient,
    RemoteBrowserSessionProxy,
    browser_gateway_shard_tag,
    parse_remote_browser_urls,
    select_browser_gateway_for_session,
    select_browser_gateway_urls,
)
from core.agent.browser.session import BrowserSessionManager, PersistentBrowserSessionPool
from core.agent.browser.tools import build_browser_tools
from core.agent.sandbox.gateway import create_sandbox_gateway_app
from core.agent.sandbox.settings import probe_sandbox_status
from core.auth import CurrentUser, current_user

_ONE_PX_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)


class _FakeBrowserRpc:
    """In-memory fake browser RPC backend emulating Playwright + noVNC upstream."""

    def __init__(self, *, vnc_host: str = "127.0.0.1", vnc_port: int = 36090) -> None:
        self.vnc_host = vnc_host
        self.vnc_port = vnc_port
        self.current_url = ""
        self.current_title = ""
        self.closed = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def is_alive(self) -> bool:
        return not self.closed

    def resolve_novnc_endpoint(self) -> tuple[str, int]:
        return (self.vnc_host, self.vnc_port)

    def call(self, kind: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        del timeout
        data = dict(payload or {})
        self.calls.append((kind, data))
        if kind == "open":
            self.current_url = str(data.get("url") or "https://example.com/")
            self.current_title = "Example Domain"
            return {"ok": True, "data": {"url": self.current_url, "title": self.current_title, "status": 200}}
        if kind == "snapshot":
            return {
                "ok": True,
                "data": {
                    "url": self.current_url,
                    "title": self.current_title,
                    "content": "Hello [e1] Submit",
                    "refs": [{"ref": "e1", "role": "button", "text": "Submit"}],
                },
            }
        if kind == "inspect_element":
            return {
                "ok": True,
                "data": {"url": self.current_url, "role": "button", "text": "Submit"},
            }
        if kind == "screenshot":
            return {
                "ok": True,
                "data": {
                    "url": self.current_url,
                    "title": self.current_title,
                    "content_b64": base64.b64encode(_ONE_PX_PNG).decode("ascii"),
                },
            }
        if kind == "download":
            return {
                "ok": True,
                "data": {
                    "filename": "report.txt",
                    "source_url": self.current_url,
                    "content_b64": base64.b64encode(b"quarterly report data").decode("ascii"),
                },
            }
        if kind == "click":
            return {"ok": True, "data": {"url": self.current_url, "title": self.current_title, "clicked": data.get("ref")}}
        if kind == "restart_browser":
            return {"ok": True, "data": {"restarted": True}}
        if kind == "close":
            self.closed = True
            return {"ok": True, "data": {}}
        return {"ok": True, "data": {}}

    def close(self, *, force: bool = False) -> None:
        del force
        self.closed = True


class _FakeEgressProxy:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self._entries = entries

    def snapshot_audit_log(self) -> list[dict[str, Any]]:
        return list(self._entries)

    def stop(self) -> None:
        return None


def _make_fake_session_factory(
    *,
    registry: BrowserLiveRegistry,
    pool: PersistentBrowserSessionPool,
    audit_entries: list[dict[str, Any]] | None = None,
):
    def _factory(
        *,
        policy: BrowserPolicy,
        quarantine_dir: str,
        container_config: Any,
        allow_proxy_fake_ip: bool,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
        persist_across_turns: bool,
        idle_ttl_seconds: float,
        live_registry: BrowserLiveRegistry,
        session_pool: PersistentBrowserSessionPool,
        session_id: str | None,
    ) -> BrowserSessionManager:
        rpc = _FakeBrowserRpc()
        mgr = BrowserSessionManager(
            policy,
            quarantine_dir=quarantine_dir,
            container_config=container_config,
            rpc_client=rpc,
            allow_proxy_fake_ip=allow_proxy_fake_ip,
            bot_id=bot_id,
            owner_subject=owner_subject,
            issuer=issuer,
            tenant_id=tenant_id,
            persist_across_turns=persist_across_turns,
            idle_ttl_seconds=idle_ttl_seconds,
            live_registry=live_registry,
            session_pool=session_pool,
            session_id=session_id,
        )
        mgr._owns_rpc = True
        mgr._proxy = _FakeEgressProxy(audit_entries if audit_entries is not None else [])  # type: ignore[assignment]
        orig_ensure = mgr._ensure_started

        def _fake_ensure():
            res = orig_ensure()
            if mgr.container_config.enable_live_desktop and not mgr.live_desktop_ready:
                host, port = rpc.resolve_novnc_endpoint()
                live_registry.register(
                    LiveBrowserSession(
                        session_id=mgr.session_id,
                        bot_id=mgr.bot_id,
                        run_id=mgr.run_id,
                        owner_subject=mgr.owner_subject,
                        issuer=mgr.issuer,
                        tenant_id=mgr.tenant_id,
                        upstream_host=host,
                        upstream_port=port,
                        vnc_password=mgr._vnc_password,
                    )
                )
                mgr.live_desktop_ready = True
            return res

        mgr._ensure_started = _fake_ensure  # type: ignore[method-assign]
        return mgr

    return _factory


def _make_fake_novnc_http_factory():
    class _FakeResp:
        def __init__(self, body: bytes, status_code: int = 200) -> None:
            self._body = body
            self.status_code = status_code

        def iter_bytes(self):
            yield self._body

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    class _FakeClient:
        def stream(self, method: str, url: str):
            del method
            if url.endswith(".html"):
                return _FakeResp(b"<html><body>noVNC</body></html>")
            if url.endswith(".js"):
                return _FakeResp(b"export const ok = true;")
            return _FakeResp(b"not found", status_code=404)

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    return lambda: _FakeClient()


def _make_fake_novnc_ws_connector(received_frames: list[bytes]):
    class _FakeUpstreamWs:
        def __init__(self) -> None:
            self._sent_once = False

        async def send(self, data: bytes | str) -> None:
            received_frames.append(data.encode("utf-8") if isinstance(data, str) else bytes(data))

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            if not self._sent_once:
                self._sent_once = True
                return b"RFB 003.008\n"
            await asyncio.sleep(10.0)
            raise StopAsyncIteration

    @asynccontextmanager
    async def _connect(_url: str):
        yield _FakeUpstreamWs()

    return _connect


def _make_asgi_http_factory(apps: dict[str, FastAPI]):
    clients = {url: TestClient(app, base_url=url) for url, app in apps.items()}

    class _BorrowedClient:
        def __init__(self, inner: TestClient) -> None:
            self._inner = inner

        def __enter__(self) -> TestClient:
            return self._inner

        def __exit__(self, *_args: Any) -> bool:
            return False

    def _factory(base_url: str) -> Any:
        return _BorrowedClient(clients[base_url])

    return _factory


def _make_pod_app(active_user: list[CurrentUser]) -> FastAPI:
    app = FastAPI()
    app.include_router(agent_browser_live.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: active_user[0]
    app.dependency_overrides[require_bot_access] = lambda: None
    return app


def test_multinode_remote_browser_live_takeover_novnc_and_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.agent.capabilities import update_capability_policy, load_capability_snapshot

    gw_url = "http://browser-gw:8765"
    gw_token = "gw-secret-token"
    registry = BrowserLiveRegistry()
    pool = PersistentBrowserSessionPool(live_registry=registry)
    received_rfb: list[bytes] = []
    audit_entries = [{"host": "example.com", "port": 443, "allowed": True, "reason": "ok"}]
    gw_app = create_browser_gateway_app(
        auth_token=gw_token,
        pool=pool,
        live_registry=registry,
        session_factory=_make_fake_session_factory(
            registry=registry,
            pool=pool,
            audit_entries=audit_entries,
        ),
        novnc_http_client_factory=_make_fake_novnc_http_factory(),
        novnc_ws_connector=_make_fake_novnc_ws_connector(received_rfb),
    )
    gw_client = TestClient(gw_app)

    # Gateway rejects missing/wrong Bearer token on HTTP and WS
    assert gw_client.get("/v1/browser/sessions/status", params={"bot_id": "bot_live"}).status_code == 401
    assert (
        gw_client.get(
            "/v1/browser/sessions/status",
            params={"bot_id": "bot_live"},
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 401
    )
    with pytest.raises(Exception):
        with gw_client.websocket_connect("/v1/browser/sessions/bsess_x/websockify?bot_id=bot_live&ticket=bad"):
            pass

    # Configure Pod A & Pod B sharing the same BotManager config but zero local browser state
    mgr = BotManager(data_dir=str(tmp_path / "bots"))
    bot = mgr.create_bot(name="Live Bot", bot_id="bot_live", owner_id="alice")
    snap = load_capability_snapshot(mgr)
    update_capability_policy(
        mgr,
        [],
        expected_version=snap.version,
        catalog_version=snap.catalog_version,
        enabled_ids=["browser"],
        browser={"mode": "all_public", "allow_interactions": True, "allow_downloads": True},
    )
    captured_audits: list[dict[str, Any]] = []
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: captured_audits.append(kw))
    monkeypatch.setenv("NOVA_STUDIO_BROWSER_REMOTE_URL", gw_url)
    monkeypatch.setenv("NOVA_STUDIO_BROWSER_REMOTE_TOKEN", gw_token)

    remote_client = RemoteBrowserGatewayClient(
        config=RemoteBrowserConfig(remote_url=gw_url, remote_token=gw_token),
        http_client_factory=_make_asgi_http_factory({gw_url: gw_app}),
    )
    monkeypatch.setattr(agent_browser_live, "_get_remote_browser_client", lambda: remote_client)

    # Zero-socket bridge from Pod B's websocket handler into the gateway ASGI websocket route
    @asynccontextmanager
    async def _in_memory_ws_connect(url: str, additional_headers: dict[str, str] | None = None, **_kwargs: Any):
        parsed = urlsplit(url)
        path_with_qs = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        with gw_client.websocket_connect(path_with_qs, headers=additional_headers or {}) as gw_ws:
            class _Bridge:
                async def send(self, data: bytes | str) -> None:
                    if isinstance(data, bytes):
                        gw_ws.send_bytes(data)
                    else:
                        gw_ws.send_text(data)

                def __aiter__(self):
                    return self

                async def __anext__(self) -> bytes:
                    msg = await asyncio.to_thread(gw_ws.receive_bytes)
                    return msg

            yield _Bridge()

    monkeypatch.setattr(agent_browser_live, "_remote_ws_connect", _in_memory_ws_connect)

    user_a = [CurrentUser(subject="alice", roles=frozenset({"operator"}))]
    user_b = [CurrentUser(subject="alice", roles=frozenset({"operator"}))]
    pod_a = TestClient(_make_pod_app(user_a))
    pod_b = TestClient(_make_pod_app(user_b))

    try:
        # 1. Pod A starts live desktop
        r_start = pod_a.post(
            f"/api/agent/bots/{bot.id}/browser/live/start",
            json={"url": "https://example.com/", "takeover": False},
        )
        assert r_start.status_code == 200
        start_body = r_start.json()
        assert start_body["active"] is True
        sid = start_body["session_id"]
        assert sid.startswith(f"bsess_{browser_gateway_shard_tag(gw_url)}_")
        assert start_body["takeover_active"] is False

        # 2. Pod B sees active session, issues ticket, proxies noVNC assets with CSP & cookie
        r_status = pod_b.get(f"/api/agent/bots/{bot.id}/browser/live")
        assert r_status.status_code == 200
        assert r_status.json()["active"] is True
        assert r_status.json()["session_id"] == sid

        r_ticket = pod_b.post(f"/api/agent/bots/{bot.id}/browser/live/{sid}/ticket")
        assert r_ticket.status_code == 200
        ticket = r_ticket.json()["ticket"]
        assert "vnc_lite.html" in r_ticket.json()["viewer_url"]

        r_html = pod_b.get(
            f"/api/agent/bots/{bot.id}/browser/live/{sid}/novnc/vnc_lite.html?ticket={ticket}"
        )
        assert r_html.status_code == 200
        assert b"noVNC" in r_html.content
        assert "Content-Security-Policy" in r_html.headers
        assert r_html.headers.get("x-content-type-options") == "nosniff"
        assert "nova_browser_live_ticket=" in (r_html.headers.get("set-cookie") or "")

        r_js = pod_b.get(f"/api/agent/bots/{bot.id}/browser/live/{sid}/novnc/app.js")
        assert r_js.status_code == 200
        assert r_js.headers.get("access-control-allow-origin") == "*"

        # Invalid ticket rejected
        assert (
            pod_b.get(f"/api/agent/bots/{bot.id}/browser/live/{sid}/novnc/vnc_lite.html?ticket=bad").status_code
            == 401
        )

        # 3. Gateway RFB framer blocks mouse/key events while takeover=False, allows when takeover=True
        rfb_handshake = b"RFB 003.008\n" + bytes([1, 1])
        key_event = struct.pack("!BBxxI", 4, 1, 0x41)
        with gw_client.websocket_connect(
            f"/v1/browser/sessions/{sid}/websockify?bot_id={bot.id}&ticket={ticket}",
            headers={"Authorization": f"Bearer {gw_token}"},
        ) as ws_ro:
            assert ws_ro.receive_bytes() == b"RFB 003.008\n"
            ws_ro.send_bytes(rfb_handshake + key_event)
            # Send a FramebufferUpdateRequest after key_event so we can confirm the stream flushed
            fb_req = struct.pack("!BBHHHH", 3, 0, 0, 0, 10, 10)
            ws_ro.send_bytes(fb_req)
            import time

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and fb_req not in received_rfb:
                time.sleep(0.02)
        assert key_event not in received_rfb
        assert fb_req in received_rfb

        # Pod B enables takeover -> key_event passes through Pod B -> gateway -> upstream
        r_tk = pod_b.post(
            f"/api/agent/bots/{bot.id}/browser/live/{sid}/takeover",
            json={"active": True},
        )
        assert r_tk.status_code == 200
        assert r_tk.json()["takeover_active"] is True

        received_rfb.clear()
        with pod_b.websocket_connect(
            f"/api/agent/bots/{bot.id}/browser/live/{sid}/websockify?ticket={ticket}"
        ) as ws_rw:
            assert ws_rw.receive_bytes() == b"RFB 003.008\n"
            ws_rw.send_bytes(rfb_handshake + key_event)
            import time

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and key_event not in received_rfb:
                time.sleep(0.02)
        assert key_event in received_rfb

        # 4. Restart Chromium window from Pod B
        r_restart = pod_b.post(f"/api/agent/bots/{bot.id}/browser/live/{sid}/restart")
        assert r_restart.status_code == 200
        assert r_restart.json()["success"] is True

        # 5. Bob on Pod B cannot view, ticket, takeover, restart, or close Alice's session
        user_b[0] = CurrentUser(subject="bob", roles=frozenset({"operator"}))
        assert pod_b.get(f"/api/agent/bots/{bot.id}/browser/live").json()["active"] is False
        assert pod_b.post(f"/api/agent/bots/{bot.id}/browser/live/{sid}/ticket").status_code == 404
        assert (
            pod_b.post(f"/api/agent/bots/{bot.id}/browser/live/{sid}/takeover", json={"active": False}).status_code
            == 404
        )
        assert pod_b.post(f"/api/agent/bots/{bot.id}/browser/live/{sid}/restart").status_code == 404
        assert pod_b.delete(f"/api/agent/bots/{bot.id}/browser/live/{sid}").json()["closed"] is False

        # 6. Alice closes session from Pod A
        r_close = pod_a.delete(f"/api/agent/bots/{bot.id}/browser/live/{sid}")
        assert r_close.status_code == 200
        assert r_close.json()["closed"] is True
        assert pod_a.get(f"/api/agent/bots/{bot.id}/browser/live").json()["active"] is False
    finally:
        pool.close_all()


def test_multinode_remote_browser_agent_tools_and_local_artifacts(tmp_path: Path) -> None:
    gw_url = "http://browser-gw:8765"
    registry = BrowserLiveRegistry()
    pool = PersistentBrowserSessionPool(live_registry=registry)
    audit_entries = [{"host": "example.com", "port": 443, "allowed": True, "reason": "allowlist"}]
    gw_app = create_browser_gateway_app(
        auth_token="tok",
        pool=pool,
        live_registry=registry,
        session_factory=_make_fake_session_factory(
            registry=registry,
            pool=pool,
            audit_entries=audit_entries,
        ),
    )
    client = RemoteBrowserGatewayClient(
        config=RemoteBrowserConfig(remote_url=gw_url, remote_token="tok"),
        http_client_factory=_make_asgi_http_factory({gw_url: gw_app}),
    )
    policy = BrowserPolicy(mode="all_public", allow_interactions=True, allow_downloads=True)

    saved_files: list[tuple[str, bytes]] = []
    pod_b_files = SimpleNamespace(
        save_file=lambda name, data, publish=True: (
            saved_files.append((name, data)),
            {"name": name, "saved_name": f"g_{name}", "size": len(data)},
        )[1]
    )
    pod_b_audit: list[dict[str, Any]] = []

    proxy_a = RemoteBrowserSessionProxy(
        policy,
        quarantine_dir=str(tmp_path / "pod_a_q"),
        bot_id="bot_tools",
        owner_subject="alice",
        client=client,
    )
    proxy_b = RemoteBrowserSessionProxy(
        policy,
        quarantine_dir=str(tmp_path / "pod_b_q"),
        generated_files=pod_b_files,
        audit_sink=lambda delta: pod_b_audit.extend(delta),
        bot_id="bot_tools",
        owner_subject="alice",
        client=client,
    )

    try:
        # Pod A opens URL and detaches turn (session remains alive on gateway)
        tools_a = {t.name: t for t in build_browser_tools(proxy_a)}
        res_open = tools_a["browser_open"].forward("https://example.com/")
        assert res_open["url"] == "https://example.com/"
        sid_a = proxy_a.session_id
        proxy_a.detach_turn()
        assert pool.stats()["active_sessions"] == 1

        # Pod B reattaches to same persistent session, captures screenshot & download locally
        audit_entries.append({"host": "example.com", "port": 443, "allowed": True, "reason": "snapshot"})
        res_snap = proxy_b.snapshot()
        assert proxy_b.session_id == sid_a
        assert "Example Domain" in res_snap["title"]
        assert "EXTERNAL UNTRUSTED" in res_snap["content"] or "untrusted" in res_snap["content"].lower()
        assert len(pod_b_audit) == 1
        assert pod_b_audit[0]["reason"] == "snapshot"
        assert len(proxy_a.audit_log()) == 1

        shot = proxy_b.screenshot()
        assert shot["size"] == len(_ONE_PX_PNG)
        assert len(saved_files) == 1
        assert saved_files[0][1] == _ONE_PX_PNG

        dl = proxy_b.download("e1")
        assert dl["filename"] == "report.txt"
        assert Path(dl["quarantined_path"]).read_bytes() == b"quarterly report data"

        # Disallowed URL fails closed locally without hitting gateway
        with pytest.raises(BrowserAccessError):
            proxy_b.open_url("http://127.0.0.1/admin")
    finally:
        pool.close_all()


def test_multi_gateway_browser_sharding_fanout_health_and_sandbox_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = "wss://gw1.example.com/proxy/v1/sandbox/sessions, https://gw2.example.com/v1/browser, https://gw1.example.com/proxy"
    parsed = parse_remote_browser_urls(raw)
    assert parsed == ("https://gw1.example.com/proxy", "https://gw2.example.com")

    reg1, reg2 = BrowserLiveRegistry(), BrowserLiveRegistry()
    pool1 = PersistentBrowserSessionPool(live_registry=reg1)
    pool2 = PersistentBrowserSessionPool(live_registry=reg2)
    gw1_url, gw2_url = "http://bgw1:8765", "http://bgw2:8765"
    gw1_app = create_browser_gateway_app(
        auth_token="tok",
        pool=pool1,
        live_registry=reg1,
        session_factory=_make_fake_session_factory(registry=reg1, pool=pool1),
    )
    gw2_app = create_browser_gateway_app(
        auth_token="tok",
        pool=pool2,
        live_registry=reg2,
        session_factory=_make_fake_session_factory(registry=reg2, pool=pool2),
    )
    raw_pair = f"{gw1_url},{gw2_url}"
    client = RemoteBrowserGatewayClient(
        config=RemoteBrowserConfig(remote_url=raw_pair, remote_token="tok"),
        http_client_factory=_make_asgi_http_factory({gw1_url: gw1_app, gw2_url: gw2_app}),
    )

    try:
        # Deterministic HRW routing & O(1) shard_tag lookup
        expected = select_browser_gateway_urls(raw_pair, scope_key="\0\0alice\0bot_s1")[0]
        chosen_url, acq = client.acquire_session(
            bot_id="bot_s1",
            owner_subject="alice",
            issuer="",
            tenant_id="",
            policy=BrowserPolicy(mode="all_public"),
            start_live_desktop=True,
        )
        sid = acq["session_id"]
        assert chosen_url == expected
        assert select_browser_gateway_for_session(raw_pair, sid)[0] == expected
        ws_url, ws_hdrs = client.build_websockify_ws_url(sid, bot_id="bot_s1", ticket="tk1")
        assert ws_url.startswith(expected.replace("http://", "ws://"))
        assert parse_qs(urlsplit(ws_url).query) == {"bot_id": ["bot_s1"], "ticket": ["tk1"]}
        assert ws_hdrs == {"Authorization": "Bearer tok"}

        # Create a session on the other gateway directly to test close_for_bot / close_all fan-out
        other_url = gw2_url if expected == gw1_url else gw1_url
        other_client = RemoteBrowserGatewayClient(
            config=RemoteBrowserConfig(remote_url=other_url, remote_token="tok"),
            http_client_factory=_make_asgi_http_factory({gw1_url: gw1_app, gw2_url: gw2_app}),
        )
        other_client.acquire_session(
            bot_id="bot_s1",
            owner_subject="bob",
            issuer="",
            tenant_id="",
            policy=BrowserPolicy(mode="all_public"),
        )
        health = client.probe_health()
        assert health["status"] == "healthy"
        assert health["gateway_count"] == 2
        assert health["healthy_gateway_count"] == 2
        assert health["active_sessions"] == 2

        # probe_sandbox_status reports remote browser aggregation without touching local docker
        monkeypatch.setenv("NOVA_STUDIO_BROWSER_REMOTE_URL", raw_pair)
        monkeypatch.setattr(
            "core.agent.browser.remote_client.RemoteBrowserGatewayClient",
            lambda *a, **kw: client,
        )
        probe = probe_sandbox_status(None, run_smoke_test=False)
        bs = probe["browser_sandbox"]
        assert bs["backend"] == "remote"
        assert bs["gateway_reachable"] is True
        assert bs["gateway_count"] == 2
        assert bs["healthy_gateway_count"] == 2
        assert bs["active_sessions"] == 2

        # close_for_bot fans out across both gateways
        assert client.close_for_bot("bot_s1") == 2
        assert client.probe_health()["active_sessions"] == 0

        # close_all fans out across both gateways
        client.acquire_session(bot_id="b1", owner_subject="u1", issuer="", tenant_id="", policy=BrowserPolicy(mode="all_public"))
        other_client.acquire_session(bot_id="b2", owner_subject="u2", issuer="", tenant_id="", policy=BrowserPolicy(mode="all_public"))
        assert client.close_all() == 2
        assert client.probe_health()["active_sessions"] == 0
    finally:
        pool1.close_all()
        pool2.close_all()

    # Verify create_sandbox_gateway_app mounts /v1/browser/healthz and reports browser_active_sessions
    sb_app = create_sandbox_gateway_app(auth_token=None, container_spawner=lambda: None, container_disposer=lambda *_: None)
    with TestClient(sb_app) as sb_client:
        hz = sb_client.get("/healthz")
        assert hz.status_code == 200
        assert "browser_active_sessions" in hz.json()
        bhz = sb_client.get("/v1/browser/healthz")
        assert bhz.status_code == 200
        assert bhz.json()["status"] == "ok"
