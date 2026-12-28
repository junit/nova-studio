"""Zero-Docker, zero-TCP-socket tests for DB-backed sandbox gateway registry & capacity scheduling."""

from __future__ import annotations

import io
import json
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.agent.browser.gateway import create_browser_gateway_app
from core.agent.browser.live_registry import BrowserLiveRegistry
from core.agent.browser.policy import BrowserPolicy
from core.agent.browser.remote_client import (
    RemoteBrowserConfig,
    RemoteBrowserGatewayClient,
    is_remote_browser_enabled,
)
from core.agent.browser.session import BrowserSessionManager, PersistentBrowserSessionPool
from core.agent.sandbox.gateway import create_sandbox_gateway_app
from core.agent.sandbox.gateway_registry import (
    SandboxGatewayRegistryStore,
    is_auto_gateway_url,
    normalize_gateway_urls,
    reset_gateway_registry_schema_cache,
)
from core.agent.sandbox.protocol import SandboxConfig
from core.agent.sandbox.remote_backend import (
    RemoteSandboxExecutor,
    close_remote_sandbox_prefix,
    close_remote_sandbox_session,
    parse_remote_sandbox_urls,
)
from core.agent.sandbox.settings import probe_sandbox_status


def _make_store(tmp_path: Path) -> SandboxGatewayRegistryStore:
    reset_gateway_registry_schema_cache()
    db_file = tmp_path / "gw_registry.sqlite3"
    return SandboxGatewayRegistryStore(str(db_file))


def _make_fake_browser_session_factory(registry: BrowserLiveRegistry, pool: PersistentBrowserSessionPool):
    class _FakeRpc:
        def is_alive(self) -> bool:
            return True

        def call(self, kind: str, payload: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            del kind, payload
            return {"ok": True, "data": {}}

        def close(self, *, force: bool = False) -> None:
            del force

    def _factory(**kw: Any) -> BrowserSessionManager:
        mgr = BrowserSessionManager(
            kw["policy"],
            quarantine_dir=kw["quarantine_dir"],
            container_config=kw["container_config"],
            rpc_client=_FakeRpc(),
            bot_id=kw["bot_id"],
            owner_subject=kw["owner_subject"],
            issuer=kw["issuer"],
            tenant_id=kw["tenant_id"],
            persist_across_turns=True,
            idle_ttl_seconds=kw["idle_ttl_seconds"],
            live_registry=registry,
            session_pool=pool,
            session_id=kw["session_id"],
        )
        return mgr

    return _factory


def test_registry_capacity_sorting_ttl_zero_drift_and_drain(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    now = 1_000_000.0

    assert normalize_gateway_urls("wss://gw1.internal/proxy/v1/sandbox/sessions") == (
        "https://gw1.internal/proxy",
        "wss://gw1.internal/proxy/v1/sandbox/sessions",
    )
    assert is_auto_gateway_url("auto") is True
    assert parse_remote_sandbox_urls("auto") == ()

    # Register gw1 (2/16), gw2 (0/16), gw_full (4/4), gw_browser_only (0/4 browser), gw_stale (expired)
    store.heartbeat_node(
        gateway_id="gw1",
        advertise_url="http://gw1:8765",
        capabilities=("code", "browser"),
        code_active=2,
        code_max=16,
        browser_active=3,
        browser_max=4,
        now=now,
    )
    store.heartbeat_node(
        gateway_id="gw2",
        advertise_url="http://gw2:8765",
        capabilities=("code", "browser"),
        code_active=0,
        code_max=16,
        browser_active=1,
        browser_max=4,
        now=now,
    )
    store.heartbeat_node(
        gateway_id="gw_full",
        advertise_url="http://gwfull:8765",
        capabilities=("code",),
        code_active=4,
        code_max=4,
        now=now,
    )
    store.heartbeat_node(
        gateway_id="gw_browser_only",
        advertise_url="http://gwbr:8765",
        capabilities=("browser",),
        browser_active=0,
        browser_max=4,
        now=now,
    )
    store.heartbeat_node(
        gateway_id="gw_stale",
        advertise_url="http://gwstale:8765",
        capabilities=("code", "browser"),
        now=now - 120.0,
    )

    code_nodes = store.list_live_nodes(kind="code", now=now)
    assert [n["gateway_id"] for n in code_nodes] == ["gw2", "gw1", "gw_full"]
    assert code_nodes[0]["free_slots"] == 16

    browser_nodes = store.list_live_nodes(kind="browser", now=now)
    assert [n["gateway_id"] for n in browser_nodes] == ["gw_browser_only", "gw2", "gw1"]

    # Bind existing session s1 -> gw1; adding an empty gw3 must NOT move s1 (0 drift!)
    store.bind_route("code", "bot1:alice", gateway_id="gw1", base_url="http://gw1:8765", now=now)
    store.heartbeat_node(
        gateway_id="gw3",
        advertise_url="http://gw3:8765",
        capabilities=("code",),
        code_active=0,
        code_max=32,
        now=time.time(),
    )
    # Refresh gw1/gw2 for wall-clock resolve_code_candidates check
    store.heartbeat_node(gateway_id="gw1", advertise_url="http://gw1:8765", code_active=2, code_max=16)
    store.heartbeat_node(gateway_id="gw2", advertise_url="http://gw2:8765", code_active=1, code_max=16)
    store.bind_route("code", "bot1:alice", gateway_id="gw1", base_url="http://gw1:8765")

    c_s1 = store.resolve_code_candidates("bot1:alice")
    assert c_s1[0]["gateway_id"] == "gw1"
    assert c_s1[0]["from_route"] is True

    c_s2 = store.resolve_code_candidates("bot2:bob")
    assert c_s2[0]["gateway_id"] == "gw3"  # most free slots & lowest load ratio

    # Drain gw1: existing route s1 stays pinned to gw1, new sessions skip gw1
    assert store.set_node_status("gw1", "draining") is True
    assert store.resolve_code_candidates("bot1:alice")[0]["gateway_id"] == "gw1"
    assert store.resolve_code_candidates("bot1:alice")[0]["status"] == "draining"
    assert all(n["gateway_id"] != "gw1" for n in store.resolve_code_candidates("bot3:carol"))

    # Reactivate gw1
    assert store.set_node_status("gw1", "active") is True
    assert any(n["gateway_id"] == "gw1" for n in store.resolve_code_candidates("bot3:carol"))

    # Prune expired routes only & LIKE escaping on prefix delete
    store.bind_route("code", "exp:1", gateway_id="gw2", base_url="http://gw2:8765", ttl_seconds=10.0, now=time.time() - 50.0)
    store.bind_route("code", "bot_1:u1", gateway_id="gw2", base_url="http://gw2:8765")
    store.bind_route("code", "botX1:u2", gateway_id="gw2", base_url="http://gw2:8765")
    assert store.prune_expired_routes() == 1
    assert store.delete_routes_by_prefix("code", "bot_1:") == 1
    assert store.get_route("code", "botX1:u2") is not None

    # Deregister gw1 drops node and its routes
    assert store.deregister_node("gw1") is True
    assert store.get_route("code", "bot1:alice") is None


def test_anti_flip_flop_failover_and_delete_fanout_with_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    store.heartbeat_node(gateway_id="gw1", advertise_url="http://gw1:8765", code_active=1, code_max=16)
    store.heartbeat_node(gateway_id="gw2", advertise_url="http://gw2:8765", code_active=0, code_max=16)
    store.bind_route("code", "botA:alice", gateway_id="gw1", base_url="http://gw1:8765")

    attempted: list[str] = []
    fake_ws = SimpleNamespace(close=lambda: None)
    gw1_down = {"down": True}

    def _fake_ws_connect(url: str, **_kwargs: Any):
        attempted.append(url)
        if gw1_down["down"] and "gw1:8765" in url:
            raise ConnectionRefusedError("gw1 transient outage")
        return nullcontext(fake_ws)

    monkeypatch.setattr("core.agent.sandbox.remote_backend.ws_connect", _fake_ws_connect)
    cfg = SandboxConfig(backend="remote", remote_url="auto", remote_token="tok")

    # First reconnect tries gw1 (routed), fails over to gw2, and rebinds route to gw2
    ex1 = RemoteSandboxExecutor(
        config=cfg,
        session_key="botA:alice",
        persistent_session=True,
        registry_store=store,
    )
    ex1._start_backend()
    assert "gw1:8765" in attempted[0]
    assert "gw2:8765" in attempted[1]
    assert ex1._connected_gateway_id == "gw2"
    ex1.close()

    # Even after gw1 recovers, botA:alice stays pinned to gw2 (no flip-flop!)
    gw1_down["down"] = False
    attempted.clear()
    ex2 = RemoteSandboxExecutor(
        config=cfg,
        session_key="botA:alice",
        persistent_session=True,
        registry_store=store,
    )
    ex2._start_backend()
    assert attempted == ["ws://gw2:8765/v1/sandbox/sessions?session_key=botA%3Aalice&persistent=1"]
    ex2.close()

    # Drain gw1 and verify DELETE & prefix DELETE fan out to both live + draining nodes and clear DB routes
    store.set_node_status("gw1", "draining")
    store.bind_route("code", "botA:bob", gateway_id="gw1", base_url="http://gw1:8765")
    seen_deletes: list[str] = []

    class _FakeDeleteClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def delete(self, url: str, headers: dict[str, str] | None = None):
            del headers
            seen_deletes.append(url)
            body = {"deleted": True, "deleted_count": 1}
            return SimpleNamespace(content=b'{"deleted": true}', json=lambda b=body: b)

    monkeypatch.setattr("core.agent.sandbox.remote_backend.httpx2.Client", _FakeDeleteClient)
    assert close_remote_sandbox_session(cfg, "botA:alice", registry_store=store) is True
    assert store.get_route("code", "botA:alice") is None
    assert any("gw1:8765" in u for u in seen_deletes)
    assert any("gw2:8765" in u for u in seen_deletes)

    seen_deletes.clear()
    assert close_remote_sandbox_prefix(cfg, "botA:", registry_store=store) == 2
    assert store.get_route("code", "botA:bob") is None
    assert len(seen_deletes) == 2


def test_gateway_app_auto_register_drain_activate_and_deregister(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    app = create_sandbox_gateway_app(
        auth_token="secret-tok",
        advertise_url="http://10.0.0.12:8765",
        gateway_id="gw-pod-12",
        registry_db_path=store.db_path,
        capabilities=("code", "browser"),
        heartbeat_interval_seconds=0.1,
        container_spawner=lambda: None,  # type: ignore[arg-type,return-value]
        container_disposer=lambda *_a: None,  # type: ignore[arg-type,return-value]
    )

    with TestClient(app) as client:
        nodes = store.list_live_nodes()
        assert len(nodes) == 1
        assert nodes[0]["gateway_id"] == "gw-pod-12"
        assert nodes[0]["base_url"] == "http://10.0.0.12:8765"
        assert nodes[0]["status"] == "active"

        hz = client.get("/healthz").json()
        assert hz["status"] == "ok"
        assert hz["gateway_id"] == "gw-pod-12"
        assert hz["gateway_status"] == "active"
        assert hz["capabilities"] == ["code", "browser"]

        # Drain & activate enforce Bearer auth
        assert client.post("/v1/gateway/drain").status_code == 401
        assert client.post("/v1/gateway/activate").status_code == 401

        r_drain = client.post("/v1/gateway/drain", headers={"Authorization": "Bearer secret-tok"})
        assert r_drain.status_code == 200
        assert r_drain.json()["status"] == "draining"
        assert store.list_live_nodes(include_draining=False) == []
        assert store.list_live_nodes(include_draining=True)[0]["status"] == "draining"
        assert client.get("/healthz").json()["gateway_status"] == "draining"

        r_act = client.post("/v1/gateway/activate", headers={"Authorization": "Bearer secret-tok"})
        assert r_act.status_code == 200
        assert r_act.json()["status"] == "active"
        assert len(store.list_live_nodes(include_draining=False)) == 1

    # Clean shutdown deregisters gateway from DB
    assert store.list_live_nodes(include_draining=True) == []


def test_browser_dynamic_discovery_opt_out_and_probe_registry_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    gw1_url, gw2_url = "http://bgw1:8765", "http://bgw2:8765"
    reg1, reg2 = BrowserLiveRegistry(), BrowserLiveRegistry()
    pool1 = PersistentBrowserSessionPool(live_registry=reg1)
    pool2 = PersistentBrowserSessionPool(live_registry=reg2)
    gw1_app = create_browser_gateway_app(
        auth_token="tok",
        pool=pool1,
        live_registry=reg1,
        session_factory=_make_fake_browser_session_factory(reg1, pool1),
    )
    gw2_app = create_browser_gateway_app(
        auth_token="tok",
        pool=pool2,
        live_registry=reg2,
        session_factory=_make_fake_browser_session_factory(reg2, pool2),
    )
    borrowed = {gw1_url: TestClient(gw1_app, base_url=gw1_url), gw2_url: TestClient(gw2_app, base_url=gw2_url)}

    class _Borrowed:
        def __init__(self, inner: TestClient) -> None:
            self._inner = inner

        def __enter__(self) -> TestClient:
            return self._inner

        def __exit__(self, *_a: Any) -> bool:
            return False

    store.heartbeat_node(
        gateway_id="bgw1",
        advertise_url=gw1_url,
        capabilities=("code", "browser"),
        code_active=0,
        code_max=16,
        browser_active=3,
        browser_max=4,
    )
    store.heartbeat_node(
        gateway_id="bgw2",
        advertise_url=gw2_url,
        capabilities=("code", "browser"),
        code_active=0,
        code_max=16,
        browser_active=0,
        browser_max=4,
    )

    # Zero-URL auto-enable when backend=remote + browser nodes registered; "local" opts out
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "remote")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_REMOTE_URL", "auto")
    monkeypatch.delenv("NOVA_STUDIO_BROWSER_REMOTE_URL", raising=False)
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_GATEWAY_REGISTRY", "true")
    monkeypatch.setattr("core.agent.sandbox.gateway_registry.database_path", lambda _p=None: store.db_path)
    assert is_remote_browser_enabled(registry_store=store) is True

    monkeypatch.setenv("NOVA_STUDIO_BROWSER_REMOTE_URL", "local")
    assert is_remote_browser_enabled(registry_store=store) is False
    monkeypatch.delenv("NOVA_STUDIO_BROWSER_REMOTE_URL", raising=False)

    client = RemoteBrowserGatewayClient(
        config=RemoteBrowserConfig(remote_url="", remote_token="tok"),
        http_client_factory=lambda url: _Borrowed(borrowed[url]),  # type: ignore[arg-type,return-value]
        registry_store=store,
    )
    try:
        # Least-loaded bgw2 is chosen automatically (0/4 vs 3/4)
        chosen_url, acq = client.acquire_session(
            bot_id="bot_dyn",
            owner_subject="alice",
            issuer="",
            tenant_id="",
            policy=BrowserPolicy(mode="all_public"),
        )
        sid = acq["session_id"]
        assert chosen_url == gw2_url
        assert store.get_route_by_session_id("browser", sid)["gateway_id"] == "bgw2"

        # Even after draining bgw2, status & websockify still resolve to bgw2 via DB route
        store.set_node_status("bgw2", "draining")
        ws_url, _hdrs = client.build_websockify_ws_url(sid, bot_id="bot_dyn", ticket="tk")
        assert ws_url.startswith("ws://bgw2:8765/")

        # probe_sandbox_status reports discovery_mode == "registry" for both code and browser
        class _FakeHealthClient:
            def __init__(self, **_kw: Any) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a: Any) -> bool:
                return False

            def get(self, url: str):
                gw_id = "bgw1" if "bgw1" in url else "bgw2"
                gw_st = "draining" if gw_id == "bgw2" else "active"
                return SimpleNamespace(
                    json=lambda: {
                        "status": "ok",
                        "gateway_id": gw_id,
                        "gateway_status": gw_st,
                        "image": "img:latest",
                        "runtime": "runsc",
                        "warm_pool_size": 1,
                        "warm_pool_ready": 1,
                        "preimport": [],
                        "persistent_sessions": {"total": 0, "attached": 0, "idle": 0},
                    }
                )

        monkeypatch.setattr("core.agent.sandbox.settings.httpx2.Client", _FakeHealthClient)
        monkeypatch.setattr(
            "core.agent.browser.remote_client.RemoteBrowserGatewayClient",
            lambda *a, **kw: client,
        )
        probe = probe_sandbox_status(None, run_smoke_test=False)
        assert probe["health"]["discovery_mode"] == "registry"
        assert probe["health"]["status"] == "healthy"
        assert probe["health"]["gateway_count"] == 2
        assert probe["deployment"]["discovery_mode"] == "registry"
        assert probe["browser_sandbox"]["backend"] == "remote"
        assert probe["browser_sandbox"]["discovery_mode"] == "registry"
        assert probe["browser_sandbox"]["gateway_count"] == 2
    finally:
        pool1.close_all()
        pool2.close_all()


def test_registry_hashes_nul_containing_route_keys_for_postgres(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.heartbeat_node(
        gateway_id="gw-nul",
        advertise_url="http://gw-nul:8765",
        capabilities=("code", "browser"),
    )
    raw_scope = "\0\0alice\0bot_1"
    bound = store.bind_route(
        "browser",
        raw_scope,
        gateway_id="gw-nul",
        base_url="http://gw-nul:8765",
        session_id="bsess_1",
    )
    assert "\x00" not in bound["session_key"]
    assert bound["session_key"].startswith("sha256:")
    fetched = store.get_route("browser", raw_scope)
    assert fetched is not None
    assert fetched["gateway_id"] == "gw-nul"
    assert fetched["session_key"] == bound["session_key"]
    assert store.delete_route("browser", raw_scope) is True
    assert store.get_route("browser", raw_scope) is None
