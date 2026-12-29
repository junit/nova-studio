"""Tests for Route B interactive noVNC browser desktop registry, proxy routes, and Module 2 runtime_profile."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis.agent_browser_live import router as live_router
from core.agent.browser.live_registry import BrowserLiveRegistry, LiveBrowserSession, browser_live_registry
from core.auth import CurrentUser, current_user


def test_live_registry_isolation_tickets_and_takeover_wait() -> None:
    reg = BrowserLiveRegistry()
    sess = LiveBrowserSession(
        session_id="bsess_test1",
        bot_id="bot_a",
        run_id="run_1",
        owner_subject="alice",
        issuer="iss",
        tenant_id="t1",
        upstream_host="127.0.0.1",
        upstream_port=36080,
        vnc_password="pw1234",
    )
    reg.register(sess)

    # Owner isolation
    assert reg.get_for_owner("bsess_test1", bot_id="bot_a", owner_subject="alice", issuer="iss", tenant_id="t1") is sess
    assert reg.get_for_owner("bsess_test1", bot_id="bot_a", owner_subject="bob", issuer="iss", tenant_id="t1") is None
    assert reg.get_for_owner("bsess_test1", bot_id="bot_other", owner_subject="alice", issuer="iss", tenant_id="t1") is None

    # Ticket validation
    ticket = reg.issue_ticket("bsess_test1", bot_id="bot_a", owner_subject="alice", issuer="iss", tenant_id="t1")
    assert ticket is not None
    assert reg.validate_ticket(ticket, session_id="bsess_test1", bot_id="bot_a") is sess
    assert reg.validate_ticket(ticket, session_id="bsess_test1", bot_id="bot_other") is None
    assert reg.validate_ticket("wrong", session_id="bsess_test1", bot_id="bot_a") is None

    # Takeover pause/resume
    reg.set_takeover("bsess_test1", True, bot_id="bot_a", owner_subject="alice", issuer="iss", tenant_id="t1")
    resumed_at: list[float] = []

    def _waiter() -> None:
        reg.wait_if_taken_over("bsess_test1", timeout=5.0)
        resumed_at.append(time.monotonic())

    start = time.monotonic()
    t = threading.Thread(target=_waiter, daemon=True)
    t.start()
    time.sleep(0.15)
    assert not resumed_at
    reg.set_takeover("bsess_test1", False, bot_id="bot_a", owner_subject="alice", issuer="iss", tenant_id="t1")
    t.join(timeout=2.0)
    assert len(resumed_at) == 1
    assert (resumed_at[0] - start) >= 0.12

    # Unregister clears waiting threads and invalidates tickets
    reg.set_takeover("bsess_test1", True, bot_id="bot_a", owner_subject="alice", issuer="iss", tenant_id="t1")
    reg.unregister("bsess_test1")
    assert reg.validate_ticket(ticket, session_id="bsess_test1", bot_id="bot_a") is None


def test_live_browser_http_routes_and_auth_isolation() -> None:
    from apis.agent_dependencies import require_bot_access

    app = FastAPI()
    app.include_router(live_router, prefix="/api/agent")
    active_user = [CurrentUser(subject="alice", roles=frozenset({"operator"}))]
    app.dependency_overrides[current_user] = lambda: active_user[0]
    app.dependency_overrides[require_bot_access] = lambda: None

    sess = LiveBrowserSession(
        session_id="bsess_http1",
        bot_id="bot_live",
        run_id="run_x",
        owner_subject="alice",
        issuer="",
        tenant_id="",
        upstream_host="127.0.0.1",
        upstream_port=36081,
        vnc_password="abc",
        current_url="https://example.com/",
        current_title="Example Domain",
    )
    browser_live_registry.register(sess)
    client = TestClient(app)
    try:
        # Alice sees active session
        r1 = client.get("/api/agent/bots/bot_live/browser/live")
        assert r1.status_code == 200
        assert r1.json()["active"] is True
        assert r1.json()["session_id"] == "bsess_http1"

        # Alice issues ticket & toggles takeover
        r2 = client.post("/api/agent/bots/bot_live/browser/live/bsess_http1/ticket")
        assert r2.status_code == 200
        body = r2.json()
        assert "vnc_lite.html" in body["viewer_url"]
        assert body["ticket"] in body["viewer_url"]

        r3 = client.post(
            "/api/agent/bots/bot_live/browser/live/bsess_http1/takeover",
            json={"active": True},
        )
        assert r3.status_code == 200
        assert r3.json()["takeover_active"] is True

        # Bob cannot see or control Alice's live session
        active_user[0] = CurrentUser(subject="bob", roles=frozenset({"operator"}))
        r_bob = client.get("/api/agent/bots/bot_live/browser/live")
        assert r_bob.status_code == 200
        assert r_bob.json()["active"] is False

        r_bob_tk = client.post("/api/agent/bots/bot_live/browser/live/bsess_http1/ticket")
        assert r_bob_tk.status_code == 404

        # Invalid ticket rejected on noVNC asset proxy
        r_bad = client.get("/api/agent/bots/bot_live/browser/live/bsess_http1/novnc/vnc_lite.html?ticket=bad")
        assert r_bad.status_code == 401
    finally:
        browser_live_registry.unregister("bsess_http1")


def test_bot_detail_exposes_network_and_browser_runtime_profile(tmp_path: Path, monkeypatch) -> None:
    from apis import agent_bot_routes, agent_dependencies
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import load_capability_snapshot, update_capability_policy
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    t_u = runtime_user_id.set("admin")
    t_s = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="admin"))
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        bot = mgr.create_bot(name="Profile Bot", bot_id="bot_prof")
        snap = load_capability_snapshot(mgr)
        update_capability_policy(
            mgr,
            [],
            expected_version=snap.version,
            catalog_version=snap.catalog_version,
            enabled_ids=["browser", "web_fetch"],
            web_fetch={"mode": "all_public"},
            browser={"mode": "all_public", "allow_interactions": True, "allow_downloads": True},
        )
        monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)

        app = FastAPI()
        app.include_router(agent_bot_routes.router, prefix="/api/agent")
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            subject="admin",
            roles=frozenset({"admin"}),
        )
        client = TestClient(app)
        resp = client.get(f"/api/agent/bots/{bot.id}")
        assert resp.status_code == 200
        rp = resp.json()["bot"]["runtime_profile"]
        assert rp["browser_enabled"] is True
        assert rp["browser_mode"] == "all_public"
        assert rp["browser_allow_interactions"] is True
        assert rp["browser_allow_downloads"] is True
        assert rp["web_fetch_enabled"] is True
        assert "browser_live_desktop" in rp
        assert "web_search_enabled" in rp
        assert "sandbox_shell_enabled" in rp
    finally:
        runtime_auth_scope.reset(t_s)
        runtime_user_id.reset(t_u)


def test_dynamic_display_mode_get_uploads_dir_inspect_image_and_rpm(tmp_path: Path, monkeypatch) -> None:
    import base64
    from unittest.mock import MagicMock
    from core.agent.bot_manager import BotManager
    from core.agent.browser.policy import BrowserPolicy
    from core.agent.browser.session import BrowserSessionManager
    from core.agent.sandbox.settings import effective_browser_container_config, save_sandbox_runtime_settings
    from core.agent.vision_bridge import InspectImageTool
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    # 1. BrowserPolicy uses mature-product guardrails and strips legacy requests_per_minute
    default_policy = BrowserPolicy()
    assert default_policy.max_concurrent_connections == 64
    assert default_policy.per_host_requests_per_minute == 180
    assert default_policy.max_egress_mb == 200
    legacy_policy = BrowserPolicy.model_validate({"mode": "all_public", "requests_per_minute": 30})
    assert legacy_policy.max_concurrent_connections == 64
    assert legacy_policy.per_host_requests_per_minute == 180
    assert legacy_policy.max_egress_mb == 200

    t_u = runtime_user_id.set("admin")
    t_s = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="admin"))
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        bot = mgr.create_bot(name="Dyn Bot", bot_id="bot_dyn")

        # 2. Dynamic browser display mode toggling via app_settings
        save_sandbox_runtime_settings(
            mgr.settings_store,
            code_timeout_seconds=30,
            skill_timeout_seconds=25,
            timezone="Asia/Shanghai",
            browser_display_mode="headless",
        )
        cfg_h, rt_h = effective_browser_container_config(mgr.settings_store)
        assert rt_h.browser_display_mode == "headless"
        assert cfg_h.enable_live_desktop is False

        save_sandbox_runtime_settings(
            mgr.settings_store,
            code_timeout_seconds=30,
            skill_timeout_seconds=25,
            timezone="Asia/Shanghai",
            browser_display_mode="desktop",
        )
        cfg_d, rt_d = effective_browser_container_config(mgr.settings_store)
        assert rt_d.browser_display_mode == "desktop"
        assert cfg_d.enable_live_desktop is True

        # 3. BotManager.get_uploads_dir exists & matches _uploads_dir
        uploads_dir = mgr.get_uploads_dir(bot.id)
        assert uploads_dir == mgr._uploads_dir(bot.id)
        Path(uploads_dir).mkdir(parents=True, exist_ok=True)

        # Create real 1x1 PNG saved with generated prefix name
        one_px_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
        )
        saved_name = "g_deadbeef1234_browser_shot_demo.png"
        (Path(uploads_dir) / saved_name).write_bytes(one_px_png)
        monkeypatch.setattr(
            mgr,
            "list_bot_files",
            lambda _bid: [
                {
                    "name": "browser_shot_demo.png",
                    "filename": "browser_shot_demo.png",
                    "saved_name": saved_name,
                    "category": "image",
                }
            ],
        )

        # 4. InspectImageTool resolves display filename -> saved_name
        with patch("core.agent.vision_bridge.describe_images_with_vlm", return_value=("A white pixel", None)):
            tool = InspectImageTool(bot.id, mgr)
            res = tool.forward("browser_shot_demo.png", "What is in this image?")
            assert res["ok"] is True
            assert res["analysis"] == "A white pixel"

        # 5. BrowserSessionManager.screenshot exposes saved_name
        fake_gen = MagicMock()
        fake_gen.save_file.return_value = {
            "name": "browser_shot_demo.png",
            "saved_name": saved_name,
            "size": len(one_px_png),
        }
        fake_rpc = MagicMock()
        fake_rpc.call.return_value = {
            "ok": True,
            "data": {
                "url": "https://example.com/",
                "title": "Example",
                "content_b64": base64.b64encode(one_px_png).decode("ascii"),
            },
        }
        sess = BrowserSessionManager(
            BrowserPolicy(mode="all_public"),
            quarantine_dir=str(tmp_path / "q"),
            generated_files=fake_gen,
            rpc_client=fake_rpc,
        )
        shot = sess.screenshot()
        assert shot["filename"] == "browser_shot_demo.png"
        assert shot["saved_name"] == saved_name
        sess.close()
    finally:
        runtime_auth_scope.reset(t_s)
        runtime_user_id.reset(t_u)


def test_persistent_browser_sessions_warm_pool_setting_and_workspace_tools(tmp_path: Path, monkeypatch) -> None:
    import base64
    from unittest.mock import MagicMock
    from core.agent.bot_manager import BotManager
    from core.agent.browser.policy import BrowserPolicy
    from core.agent.browser.session import BrowserSessionManager, PersistentBrowserSessionPool
    from core.agent.sandbox.container_runtime import BrowserContainerConfig
    from core.agent.sandbox.settings import effective_browser_container_config, save_sandbox_runtime_settings
    from core.agent.tool_workspace import GrepFilesTool, ReadFileLinesTool, SandboxShellTool
    from core.agent.tools import _register_tool_deps
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    # 1. Persistent session reuse & detach_turn keeps session alive
    pool = PersistentBrowserSessionPool()
    pol = BrowserPolicy(mode="all_public")
    cfg_a = BrowserContainerConfig(enable_live_desktop=True)
    cfg_b = BrowserContainerConfig(enable_live_desktop=False)
    created: list[BrowserSessionManager] = []

    def _make(cfg: BrowserContainerConfig, p: BrowserPolicy) -> BrowserSessionManager:
        fake_rpc = MagicMock()
        s = BrowserSessionManager(
            p,
            quarantine_dir=str(tmp_path / f"q_{len(created)}"),
            container_config=cfg,
            rpc_client=fake_rpc,
            bot_id="bot_persist",
            owner_subject="alice",
            issuer="",
            tenant_id="",
            persist_across_turns=True,
        )
        created.append(s)
        return s

    key = ("", "", "alice", "bot_persist")
    s1 = pool.acquire_or_create(key, policy=pol, container_config=cfg_a, factory=lambda: _make(cfg_a, pol))
    s1.detach_turn()
    assert not s1._closed
    s2 = pool.acquire_or_create(key, policy=pol, container_config=cfg_a, factory=lambda: _make(cfg_a, pol))
    assert s2 is s1
    # Config change replaces old session cleanly
    s3 = pool.acquire_or_create(key, policy=pol, container_config=cfg_b, factory=lambda: _make(cfg_b, pol))
    assert s3 is not s1
    assert s1._closed is True
    assert pool.close_by_session_id(s3.session_id, bot_id="bot_persist", owner_subject="alice", issuer="", tenant_id="") is True
    assert s3._closed is True

    # 2. Dynamic browser_warm_pool_size override
    t_u = runtime_user_id.set("admin")
    t_s = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="admin"))
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        bot = mgr.create_bot(name="Shell Bot", bot_id="bot_ws")
        save_sandbox_runtime_settings(
            mgr.settings_store,
            code_timeout_seconds=30,
            skill_timeout_seconds=25,
            timezone="Asia/Shanghai",
            browser_display_mode="auto",
            browser_warm_pool_size=2,
        )
        eff_cfg, rt = effective_browser_container_config(mgr.settings_store)
        assert rt.browser_warm_pool_size == 2
        assert eff_cfg.warm_pool_size == 2

        # 3. grep_files & read_file_lines resolve display name -> saved_name
        uploads_dir = Path(mgr.get_uploads_dir(bot.id))
        uploads_dir.mkdir(parents=True, exist_ok=True)
        disk_name = "g_abc123_report.log"
        (uploads_dir / disk_name).write_text("line1 info\nline2 ERROR boom\nline3 ok\n", encoding="utf-8")
        monkeypatch.setattr(
            mgr,
            "list_bot_files",
            lambda _bid: [
                {
                    "name": "report.log",
                    "original_name": "report.log",
                    "saved_name": disk_name,
                }
            ],
        )
        grep_res = GrepFilesTool(bot.id, mgr).forward("ERROR", filename="report.log")
        assert grep_res["total_matches"] == 1
        assert grep_res["matches"][0]["file"] == "report.log"

        read_res = ReadFileLinesTool(bot.id, mgr).forward("report.log", 2, 2)
        assert "ERROR boom" in read_res["content"]
        assert read_res["filename"] == "report.log"
        assert read_res["saved_name"] == disk_name

        # 4. sandbox_shell exports publish_files back to generated_files
        fake_exec = MagicMock()
        out_bytes = b'{"ok":true}'
        fake_exec.execute_shell.return_value = {
            "ok": True,
            "exit_code": 0,
            "output": "done",
            "work_files": ["out.json"],
            "exported_files": [
                {
                    "name": "out.json",
                    "rel_path": "out.json",
                    "content_b64": base64.b64encode(out_bytes).decode("ascii"),
                    "size": len(out_bytes),
                }
            ],
        }
        fake_gen = MagicMock()
        fake_gen.save_file.return_value = {"name": "out.json", "saved_name": "g_out.json", "published": True}
        sh = SandboxShellTool(bot.id, mgr, executor_getter=lambda: fake_exec)
        _register_tool_deps(sh, generated_files=fake_gen)
        sh_res = sh.forward("echo ok > out.json", sync_files=["report.log"], publish_files=["out.json"])
        assert sh_res["ok"] is True
        assert sh_res["published_files"][0]["saved_name"] == "g_out.json"
        fake_gen.save_file.assert_called_once_with("out.json", out_bytes, publish=True)
        passed_kwargs = fake_exec.execute_shell.call_args.kwargs
        assert passed_kwargs["export_files"] == ["out.json"]
        assert passed_kwargs["sync_files"][0]["name"] == "report.log"
    finally:
        runtime_auth_scope.reset(t_s)
        runtime_user_id.reset(t_u)


def test_audit_fixes_ttl_shell_wiring_page_quota_and_close_all(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import pytest

    import apis.agent_browser_live as live_api
    import apis.agent_runtime_routes as runtime_api
    from apis.agent_dependencies import require_bot_access
    from core.agent.browser.live_registry import LiveBrowserSession, browser_live_registry
    from core.agent.browser.policy import BrowserPolicy
    from core.agent.browser.session import BrowserSessionManager, persistent_browser_sessions
    from core.agent.capabilities import _sandbox_shell_tools
    from core.agent.native_agent import _CORE_TOOL_NAMES
    from core.agent.sandbox.settings import (
        resolve_effective_browser_idle_ttl,
        save_sandbox_runtime_settings,
    )
    from core.agent.tool_runtime import _get_tool_dep
    from core.auth import CurrentUser, current_user, require_admin

    # 1. _sandbox_shell_tools wires generated_files & core tools promoted
    fake_files = object()
    ctx = SimpleNamespace(bot_id="bot_x", manager=MagicMock(), files=fake_files)
    shell_tools = _sandbox_shell_tools(ctx)
    assert len(shell_tools) == 1
    assert _get_tool_dep(shell_tools[0], "generated_files") is fake_files
    for name in ("grep_files", "read_file_lines", "sandbox_shell", "inspect_image"):
        assert name in _CORE_TOOL_NAMES

    # 2. detach_turn resets per-turn _pages_opened quota
    sess = BrowserSessionManager(
        BrowserPolicy(mode="all_public", max_pages_per_session=2),
        quarantine_dir=str(tmp_path / "q_quota"),
        rpc_client=MagicMock(),
        bot_id="bot_quota",
        owner_subject="alice",
        issuer="",
        tenant_id="",
        persist_across_turns=True,
        idle_ttl_seconds=300,
    )
    sess._pages_opened = 2
    sess.detach_turn()
    assert sess._pages_opened == 0
    assert not sess._closed
    sess.close()

    # 3. browser_idle_ttl_seconds validation & resolution
    class _MemStore:
        def __init__(self) -> None:
            self.data: dict = {}

        def get(self, key: str):
            return self.data.get(key)

        def set(self, key: str, value):
            self.data[key] = value

    store = _MemStore()
    rt_zero = save_sandbox_runtime_settings(
        store, code_timeout_seconds=30, skill_timeout_seconds=25, browser_idle_ttl_seconds=0
    )
    assert resolve_effective_browser_idle_ttl(rt_zero) == 0
    rt_custom = save_sandbox_runtime_settings(
        store, code_timeout_seconds=30, skill_timeout_seconds=25, browser_idle_ttl_seconds=1200
    )
    assert resolve_effective_browser_idle_ttl(rt_custom) == 1200
    rt_env = save_sandbox_runtime_settings(
        store, code_timeout_seconds=30, skill_timeout_seconds=25, browser_idle_ttl_seconds=-1
    )
    assert 60 <= resolve_effective_browser_idle_ttl(rt_env) <= 1800
    with pytest.raises(ValueError):
        save_sandbox_runtime_settings(
            store, code_timeout_seconds=30, skill_timeout_seconds=25, browser_idle_ttl_seconds=30
        )
    with pytest.raises(ValueError):
        save_sandbox_runtime_settings(
            store, code_timeout_seconds=30, skill_timeout_seconds=25, browser_idle_ttl_seconds=True  # type: ignore[arg-type]
        )

    # 4. Passive GET /browser/live does NOT touch idle TTL; ticket/takeover DO touch
    touched: list[str] = []
    monkeypatch.setattr(persistent_browser_sessions, "touch_by_session_id", lambda sid: touched.append(sid))
    live_sess = LiveBrowserSession(
        session_id="bsess_touch_test",
        bot_id="bot_touch",
        run_id="",
        owner_subject="alice",
        issuer="",
        tenant_id="",
        upstream_host="127.0.0.1",
        upstream_port=16080,
        vnc_password="pw",
    )
    browser_live_registry.register(live_sess)
    app = FastAPI()
    app.include_router(live_api.router, prefix="/api/agent")
    app.include_router(runtime_api.router, prefix="/api/agent")
    admin_user = CurrentUser(subject="alice", roles=frozenset({"admin"}))
    app.dependency_overrides[current_user] = lambda: admin_user
    app.dependency_overrides[require_admin] = lambda: admin_user
    app.dependency_overrides[require_bot_access] = lambda: None

    try:
        client = TestClient(app)
        r_status = client.get("/api/agent/bots/bot_touch/browser/live")
        assert r_status.status_code == 200
        assert r_status.json()["active"] is True
        assert touched == []

        r_ticket = client.post("/api/agent/bots/bot_touch/browser/live/bsess_touch_test/ticket")
        assert r_ticket.status_code == 200
        assert touched == ["bsess_touch_test"]

        r_takeover = client.post(
            "/api/agent/bots/bot_touch/browser/live/bsess_touch_test/takeover",
            json={"active": True},
        )
        assert r_takeover.status_code == 200
        assert touched == ["bsess_touch_test", "bsess_touch_test"]

        # 5. Admin close-all endpoint
        monkeypatch.setattr(runtime_api.agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)
        monkeypatch.setattr(
            runtime_api,
            "probe_sandbox_status",
            lambda *a, **kw: {"browser_sandbox": {"active_sessions": 0}},
        )
        close_calls: list[dict] = []
        monkeypatch.setattr(
            persistent_browser_sessions,
            "close_all",
            lambda **kw: (close_calls.append(kw) or 2),
        )
        r_close_all = client.post("/api/agent/sandbox/browser/close-all")
        assert r_close_all.status_code == 200
        assert r_close_all.json()["closed"] == 2
        assert r_close_all.json()["status"]["browser_sandbox"]["active_sessions"] == 0
        assert close_calls == [{"issuer": "", "tenant_id": ""}]
    finally:
        browser_live_registry.unregister("bsess_touch_test")


def test_takeover_deadlock_cancel_zombie_cleanup_and_approval_saved_name(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    import time
    from unittest.mock import MagicMock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import apis.agent_browser_live as live_api
    from apis.agent_dependencies import require_bot_access
    from core.agent.browser.live_registry import LiveBrowserSession, browser_live_registry
    from core.agent.browser.policy import BrowserAccessError, BrowserPolicy
    from core.agent.browser.session import BrowserSessionManager, persistent_browser_sessions
    from core.agent.browser.tools import _check_browser_approval
    from core.auth import CurrentUser, current_user
    from core.runtime_context import runtime_capability_cancelled

    # 1. worker.py must NOT register context.route("**/*") and must disable QUIC
    worker_src = (Path(__file__).resolve().parents[1] / "core" / "agent" / "browser" / "worker.py").read_text(
        encoding="utf-8"
    )
    assert 'self._context.route("**/*"' not in worker_src
    assert '"--disable-quic"' in worker_src
    assert '"--disable-component-update"' in worker_src
    assert 'self._context.on("page"' in worker_src

    # 2. _call exits wait_if_taken_over immediately when cancelled, and close() does not deadlock
    fake_rpc = MagicMock()
    fake_rpc.is_alive.return_value = True
    sess = BrowserSessionManager(
        BrowserPolicy(mode="all_public"),
        quarantine_dir=str(tmp_path / "q_cancel"),
        rpc_client=fake_rpc,
        bot_id="bot_cancel",
        owner_subject="alice",
        issuer="",
        tenant_id="",
        persist_across_turns=True,
        idle_ttl_seconds=300,
    )
    sess.live_desktop_ready = True
    browser_live_registry.register(
        LiveBrowserSession(
            session_id=sess.session_id,
            bot_id="bot_cancel",
            run_id="run_1",
            owner_subject="alice",
            issuer="",
            tenant_id="",
            upstream_host="127.0.0.1",
            upstream_port=16081,
            vnc_password="pw",
            takeover_active=True,
        )
    )
    cancelled = threading.Event()
    tok = runtime_capability_cancelled.set(cancelled.is_set)
    try:
        def _cancel_soon() -> None:
            time.sleep(0.15)
            cancelled.set()

        threading.Thread(target=_cancel_soon, daemon=True).start()
        t0 = time.monotonic()
        try:
            sess._call("open", {"url": "https://example.com/"})
            raise AssertionError("expected BrowserAccessError on cancellation")
        except BrowserAccessError as exc:
            assert "取消" in str(exc) or "关闭" in str(exc)
        assert (time.monotonic() - t0) < 2.0
    finally:
        runtime_capability_cancelled.reset(tok)

    # close() unregisters immediately even while takeover is active and _lock is held
    sess._lock.acquire()
    try:
        sess.close()
    finally:
        sess._lock.release()
    assert browser_live_registry.get(sess.session_id) is None
    assert sess._closed is True

    # 3. GET /browser/live auto-unregisters dead container instead of returning zombie session
    dead_rpc = MagicMock()
    dead_rpc.is_alive.return_value = False
    dead_sess = BrowserSessionManager(
        BrowserPolicy(mode="all_public"),
        quarantine_dir=str(tmp_path / "q_dead"),
        rpc_client=dead_rpc,
        bot_id="bot_dead",
        owner_subject="alice",
        issuer="",
        tenant_id="",
        persist_across_turns=True,
        idle_ttl_seconds=300,
    )
    key = ("", "", "alice", "bot_dead")
    persistent_browser_sessions.acquire_or_create(
        key,
        policy=dead_sess.policy,
        container_config=dead_sess.container_config,
        factory=lambda: dead_sess,
    )
    browser_live_registry.register(
        LiveBrowserSession(
            session_id=dead_sess.session_id,
            bot_id="bot_dead",
            run_id="",
            owner_subject="alice",
            issuer="",
            tenant_id="",
            upstream_host="127.0.0.1",
            upstream_port=16082,
            vnc_password="pw",
        )
    )
    app = FastAPI()
    app.include_router(live_api.router, prefix="/api/agent")
    user = CurrentUser(subject="alice", roles=frozenset({"operator"}))
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[require_bot_access] = lambda: None
    client = TestClient(app)
    r_dead = client.get("/api/agent/bots/bot_dead/browser/live")
    assert r_dead.status_code == 200
    assert r_dead.json()["active"] is False
    assert browser_live_registry.get(dead_sess.session_id) is None

    # 4. _check_browser_approval uses saved_name so ConsentGateCard image does not 404
    captured: dict = {}
    mock_sess = MagicMock()
    mock_sess.policy.require_approval_for_writes = True
    mock_sess.screenshot.return_value = {
        "filename": "browser_shot_abc.png",
        "saved_name": "g_uuid_browser_shot_abc.png",
    }

    def _approve(req: dict) -> str:
        captured.update(req)
        return "approve"

    from core.agent.browser.tools import BrowserClickTool

    tool = BrowserClickTool(mock_sess, approval_requester=_approve)
    denied = _check_browser_approval(
        tool,
        action="click",
        session=mock_sess,
        ref="e1",
        target_info={"text": "提交", "role": "button", "url": "https://example.com/"},
    )
    assert denied is None
    assert captured["screenshot_file"] == "g_uuid_browser_shot_abc.png"
    assert captured["payload"]["screenshot_file"] == "g_uuid_browser_shot_abc.png"


def test_batch2_rfb_framer_origin_novnc_headers_and_ref_validation() -> None:
    import struct
    from unittest.mock import MagicMock
    from apis.agent_browser_live import MAX_RFB_CUT_TEXT_BYTES, _RfbClientFramer, _is_ws_origin_allowed, router as live_router
    from core.agent.browser.worker import _validate_ref
    from core.agent.browser.tools import BrowserDownloadTool, build_browser_tools
    from core.agent.sandbox.gateway import create_sandbox_gateway_app
    import pytest

    # 1. RFB framer: split/coalesced read-only filtering + takeover allow + fail-closed unknown opcode
    framer = _RfbClientFramer()
    frames, bad, saw = framer.feed(b"RFB 003.", allow_input=False)
    assert frames == [] and not bad and not saw
    # Complete version + None auth (0x01) + ClientInit (0x01) + FramebufferUpdateRequest (type 3, 10B)
    # + KeyEvent (type 4, 8B) + PointerEvent (type 5, 6B) + ClientCutText (type 6, 8+3B)
    fb_req = b"\x03" + b"\x00" * 9
    key_ev = b"\x04\x01\x00\x00\x00\x00\x00A"
    ptr_ev = b"\x05\x01\x00\x10\x00\x20"
    cut_ev = b"\x06\x00\x00\x00" + struct.pack("!I", 3) + b"abc"
    combined = b"008\n" + b"\x01" + b"\x01" + fb_req + key_ev + ptr_ev + cut_ev
    frames, bad, saw = framer.feed(combined, allow_input=False)
    assert not bad and not saw
    assert frames == [b"RFB 003.008\n", b"\x01", b"\x01", fb_req]
    # Takeover allows KeyEvent/PointerEvent/ClientCutText
    frames, bad, saw = framer.feed(key_ev + ptr_ev + cut_ev, allow_input=True)
    assert not bad and saw
    assert frames == [key_ev, ptr_ev, cut_ev]
    # Extended Clipboard (TigerVNC / noVNC) uses negative signed int32 length (-8 -> 8B payload)
    ext_cut_ev = bytes.fromhex("06000000fffffff81f00000100000000")
    frames, bad, saw = framer.feed(ext_cut_ev, allow_input=True)
    assert not bad and saw
    assert frames == [ext_cut_ev]
    frames, bad, saw = framer.feed(ext_cut_ev + fb_req, allow_input=False)
    assert not bad and not saw
    assert frames == [fb_req]
    # Oversized negative Extended Clipboard length still fails closed
    oversized_ext_cut = b"\x06\x00\x00\x00" + struct.pack("!i", -(MAX_RFB_CUT_TEXT_BYTES + 1))
    frames, bad, saw = framer.feed(oversized_ext_cut, allow_input=True)
    assert bad is True
    # Unknown opcode fails closed while read-only
    frames, bad, saw = framer.feed(b"\x99\x00", allow_input=False)
    assert bad is True

    # 2. WebSocket Origin validation
    ws_null = MagicMock()
    ws_null.headers = {"origin": "null", "host": "localhost:8000"}
    ws_null.url.scheme = "ws"
    ws_null.url.netloc = "localhost:8000"
    assert _is_ws_origin_allowed(ws_null, has_query_ticket=False) is False
    assert _is_ws_origin_allowed(ws_null, has_query_ticket=True) is True
    ws_evil = MagicMock()
    ws_evil.headers = {"origin": "https://evil.example", "host": "localhost:8000"}
    ws_evil.url.scheme = "ws"
    ws_evil.url.netloc = "localhost:8000"
    assert _is_ws_origin_allowed(ws_evil, has_query_ticket=True) is False

    # 3. noVNC asset extension allowlist & strict headers
    app = FastAPI()
    app.include_router(live_router, prefix="/api/agent")
    sess = LiveBrowserSession(
        session_id="bsess_hdr1",
        bot_id="bot_hdr",
        run_id="r",
        owner_subject="alice",
        issuer="",
        tenant_id="",
        upstream_host="127.0.0.1",
        upstream_port=36099,
        vnc_password="pw",
    )
    browser_live_registry.register(sess)
    try:
        tk = browser_live_registry.issue_ticket(
            "bsess_hdr1", bot_id="bot_hdr", owner_subject="alice", issuer="", tenant_id=""
        )
        assert tk
        # Ticket eviction cap <= 8
        for _ in range(12):
            browser_live_registry.issue_ticket(
                "bsess_hdr1", bot_id="bot_hdr", owner_subject="alice", issuer="", tenant_id=""
            )
        assert len([v for v in browser_live_registry._tickets.values() if v.session_id == "bsess_hdr1"]) <= 8
        client = TestClient(app)
        assert client.get(f"/api/agent/bots/bot_hdr/browser/live/bsess_hdr1/novnc/secret.exe?ticket={tk}").status_code == 403
        # HTML without ticket rejected
        assert client.get("/api/agent/bots/bot_hdr/browser/live/bsess_hdr1/novnc/vnc_lite.html").status_code == 401
        # Non-HTML static JS returns CORS + CORP headers for opaque-origin sandboxed iframe ES module imports
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.iter_bytes.return_value = [b"export default class RFB {}"]
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_resp
        fake_cm.__exit__.return_value = False
        fake_client = MagicMock()
        fake_client.stream.return_value = fake_cm
        fake_client_cm = MagicMock()
        fake_client_cm.__enter__.return_value = fake_client
        fake_client_cm.__exit__.return_value = False
        tk2 = browser_live_registry.issue_ticket(
            "bsess_hdr1", bot_id="bot_hdr", owner_subject="alice", issuer="", tenant_id=""
        )
        assert tk2
        with patch("apis.agent_browser_live.httpx2.Client", return_value=fake_client_cm):
            js_res = client.get(f"/api/agent/bots/bot_hdr/browser/live/bsess_hdr1/novnc/core/rfb.js?ticket={tk2}")
            assert js_res.status_code == 200
            assert js_res.headers.get("access-control-allow-origin") == "*"
            assert js_res.headers.get("cross-origin-resource-policy") == "cross-origin"
            html_res = client.get(f"/api/agent/bots/bot_hdr/browser/live/bsess_hdr1/novnc/vnc_lite.html?ticket={tk2}")
            assert html_res.status_code == 200
            assert "access-control-allow-origin" not in html_res.headers
        # Real vnc_lite.html rewriting hides legacy chrome and removes dark letterboxing,
        # while leaving .js assets completely untouched.
        sample_html = (
            b"<html><head><title>noVNC</title></head><body>"
            b"<div id='top_bar'><div id='sendCtrlAltDelButton'></div></div>"
            b"<div id='screen'></div>"
            b"<script>rfb.scaleViewport = readQueryVariable('scale', false);</script>"
            b"</body></html>"
        )
        html_resp = MagicMock()
        html_resp.status_code = 200
        html_resp.iter_bytes.return_value = [sample_html]
        html_cm = MagicMock()
        html_cm.__enter__.return_value = html_resp
        html_cm.__exit__.return_value = False
        html_client = MagicMock()
        html_client.stream.return_value = html_cm
        html_client_cm = MagicMock()
        html_client_cm.__enter__.return_value = html_client
        html_client_cm.__exit__.return_value = False
        with patch("apis.agent_browser_live.httpx2.Client", return_value=html_client_cm):
            rewritten = client.get(
                f"/api/agent/bots/bot_hdr/browser/live/bsess_hdr1/novnc/vnc_lite.html?ticket={tk2}"
            )
            assert rewritten.status_code == 200
            body_text = rewritten.text
            assert "<title>noVNC</title>" in body_text
            assert "#top_bar, #sendCtrlAltDelButton { display: none !important; }" in body_text
            assert "rfb.background = 'transparent';" in body_text
            assert "readQueryVariable('scale', true) !== 'false'" in body_text
            raw_js = client.get(
                f"/api/agent/bots/bot_hdr/browser/live/bsess_hdr1/novnc/core/unchanged.js?ticket={tk2}"
            )
            assert raw_js.status_code == 200
            assert raw_js.content == sample_html
    finally:
        browser_live_registry.unregister("bsess_hdr1")

    # 4. _validate_ref rejects CSS selector injection
    assert _validate_ref("e12") == "e12"
    for bad_ref in ('e1"][id="x', "e1;alert(1)", "12", ""):
        with pytest.raises(ValueError):
            _validate_ref(bad_ref)

    # 5. BrowserDownloadTool enforces allow_interactions and approval_requester
    mock_sess = MagicMock()
    mock_sess.policy.allow_downloads = True
    mock_sess.policy.allow_interactions = False
    dl_tool = BrowserDownloadTool(mock_sess, approval_requester=lambda _r: "approve")
    assert dl_tool.forward("e1")["ok"] is False

    mock_sess.policy.allow_interactions = True
    mock_sess.policy.require_approval_for_writes = True
    mock_sess.inspect_element.return_value = {"text": "下载报告", "role": "link", "url": "https://example.com/r"}
    mock_sess.screenshot.return_value = {"filename": "s.png", "saved_name": "s.png"}
    denied_dl = BrowserDownloadTool(mock_sess, approval_requester=lambda _r: "reject").forward("e1")
    assert denied_dl["ok"] is False and denied_dl["blocked"] is True
    mock_sess.download.assert_not_called()

    built = build_browser_tools(mock_sess, approval_requester=lambda _r: "approve")
    dl_built = next(t for t in built if t.name == "browser_download")
    assert dl_built is not None

    # 6. Sandbox gateway fails closed when bound to non-loopback host without auth token
    with pytest.raises(RuntimeError):
        create_sandbox_gateway_app(auth_token=None, bind_host="0.0.0.0")
    gw_app = create_sandbox_gateway_app(auth_token="secret", bind_host="0.0.0.0", max_sessions=4)
    gw_client = TestClient(gw_app)
    hz = gw_client.get("/healthz")
    assert hz.status_code == 200
    assert hz.json()["max_sessions"] == 4


def test_standalone_browser_live_start_route(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import MagicMock
    from apis import agent_dependencies
    from apis.agent_dependencies import require_bot_access
    from core.agent.bot_manager import BotManager
    from core.agent.browser.session import BrowserSessionManager, persistent_browser_sessions
    from core.agent.capabilities import load_capability_snapshot, update_capability_policy
    from core.agent.sandbox.settings import save_sandbox_runtime_settings
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    t_u = runtime_user_id.set("alice")
    t_s = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="alice"))
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots_manual"))
        bot = mgr.create_bot(name="Standalone Bot", bot_id="bot_standalone")
        monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
        monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

        app = FastAPI()
        app.include_router(live_router, prefix="/api/agent")
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            subject="alice",
            roles=frozenset({"admin"}),
        )
        app.dependency_overrides[require_bot_access] = lambda: None
        client = TestClient(app)

        # 1. Browser capability disabled -> 400
        r_disabled = client.post(f"/api/agent/bots/{bot.id}/browser/live/start", json={"takeover": True})
        assert r_disabled.status_code == 400
        assert "尚未启用" in r_disabled.json()["detail"]

        # Enable browser capability
        snap = load_capability_snapshot(mgr)
        update_capability_policy(
            mgr,
            [],
            expected_version=snap.version,
            catalog_version=snap.catalog_version,
            enabled_ids=["browser"],
            browser={"mode": "all_public", "allow_interactions": True},
        )

        # 2. Headless display mode -> 400
        save_sandbox_runtime_settings(
            mgr.settings_store,
            code_timeout_seconds=30,
            skill_timeout_seconds=25,
            timezone="Asia/Shanghai",
            browser_display_mode="headless",
        )
        r_headless = client.post(f"/api/agent/bots/{bot.id}/browser/live/start", json={"takeover": True})
        assert r_headless.status_code == 400
        assert "无头模式" in r_headless.json()["detail"]

        # 3. Desktop display mode -> starts session and enables takeover
        save_sandbox_runtime_settings(
            mgr.settings_store,
            code_timeout_seconds=30,
            skill_timeout_seconds=25,
            timezone="Asia/Shanghai",
            browser_display_mode="desktop",
        )

        def _fake_start_live(self: BrowserSessionManager, *, initial_url: str = "") -> dict:
            self.live_desktop_ready = True
            browser_live_registry.register(
                LiveBrowserSession(
                    session_id=self.session_id,
                    bot_id=self.bot_id,
                    run_id="",
                    owner_subject=self.owner_subject,
                    issuer=self.issuer,
                    tenant_id=self.tenant_id,
                    upstream_host="127.0.0.1",
                    upstream_port=36123,
                    vnc_password="pw",
                    current_url=initial_url,
                )
            )
            return {"url": initial_url, "title": "", "live_session_id": self.session_id}

        with patch.object(BrowserSessionManager, "start_live_desktop", _fake_start_live):
            r_ok = client.post(
                f"/api/agent/bots/{bot.id}/browser/live/start",
                json={"url": "https://example.com/", "takeover": True},
            )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["active"] is True
        assert body["takeover_active"] is True
        assert body["url"] == "https://example.com/"
        assert body["session_id"].startswith("bsess_")
        persistent_browser_sessions.close_for_bot(bot.id, owner_subject="alice", issuer="", tenant_id="")
    finally:
        runtime_auth_scope.reset(t_s)
        runtime_user_id.reset(t_u)


def test_worker_auto_recovery_and_restart_route(tmp_path: Path) -> None:
    from unittest.mock import MagicMock
    from apis import agent_dependencies
    from core.agent.bot_manager import BotManager
    from core.agent.browser.session import BrowserSessionManager, persistent_browser_sessions
    from core.agent.browser.worker import _BrowserWorkerSession
    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    # 1. Worker auto-reopens page if all tabs closed
    ws = _BrowserWorkerSession()
    ws._live_desktop_ready = True
    ws._pw = MagicMock()
    mock_browser = MagicMock()
    mock_browser.is_connected.return_value = True
    mock_ctx = MagicMock()
    mock_ctx.pages = []
    mock_page = MagicMock()
    mock_ctx.new_page.return_value = mock_page
    ws._browser = mock_browser
    ws._context = mock_ctx
    assert ws.ensure_desktop_window_alive() is True
    mock_ctx.new_page.assert_called_once()
    assert ws._page is mock_page

    # 2. Worker relaunches browser if Chromium exited/disconnected
    mock_browser.is_connected.return_value = False
    relaunch_called = []
    with patch.object(ws, "_launch_browser_window", side_effect=lambda: relaunch_called.append(True)):
        assert ws.ensure_desktop_window_alive() is True
    assert relaunch_called == [True]

    # 3. Worker restart_browser closes only browser objects and relaunches without stopping Xvfb
    ws._browser = mock_browser
    ws._context = mock_ctx
    ws._page = mock_page
    stop_desktop_called = []
    relaunch_called.clear()
    with (
        patch.object(ws, "_launch_browser_window", side_effect=lambda: relaunch_called.append(True)),
        patch.object(ws, "_stop_live_desktop", side_effect=lambda: stop_desktop_called.append(True)),
    ):
        res = ws.restart_browser()
    assert res["restarted"] is True
    assert relaunch_called == [True]
    assert stop_desktop_called == []

    # 4. HTTP POST /browser/live/{session_id}/restart
    mgr = BotManager(data_dir=str(tmp_path))
    user = CurrentUser("alice", frozenset({"admin"}))
    t_u = runtime_user_id.set("alice")
    t_s = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="alice"))
    try:
        bot = mgr.create_bot("restart_bot", name="Restart Bot")
        app = FastAPI()
        app.include_router(live_router, prefix="/api/agent")
        app.dependency_overrides[current_user] = lambda: user
        client = TestClient(app)

        sess = LiveBrowserSession(
            session_id="bsess_restart1",
            bot_id=bot.id,
            run_id="",
            owner_subject="alice",
            issuer="",
            tenant_id="",
            upstream_host="127.0.0.1",
            upstream_port=36124,
            vnc_password="pw",
        )
        browser_live_registry.register(sess)
        with (
            patch.object(agent_dependencies, "bot_manager", mgr),
            patch.object(persistent_browser_sessions, "is_session_alive", return_value=True),
            patch.object(
                persistent_browser_sessions,
                "restart_by_session_id",
                return_value={"restarted": True, "live_desktop_ready": True},
            ) as mock_restart,
        ):
            r = client.post(f"/api/agent/bots/{bot.id}/browser/live/bsess_restart1/restart")
        assert r.status_code == 200
        assert r.json()["success"] is True
        assert r.json()["restarted"] is True
        mock_restart.assert_called_once()
        browser_live_registry.unregister("bsess_restart1")
    finally:
        runtime_auth_scope.reset(t_s)
        runtime_user_id.reset(t_u)
