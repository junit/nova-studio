"""Tests for Phase ⑤ interactive PTY terminal, single-use tickets, /work sync, and UI APIs."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pty
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_lifecycle, agent_sandbox_terminal
from core.agent.agent_workspace import AgentWorkspaceService
from core.agent.bot_manager import BotManager
from core.agent.sandbox.gateway import GatewaySessionRegistry, create_sandbox_gateway_app
from core.agent.sandbox.protocol import SandboxConfig, pack_frame
from core.agent.sandbox.pty_manager import (
    MAX_SCROLLBACK_BYTES,
    SandboxPtyManager,
    SpawnedPtyHandle,
    clamp_terminal_size,
)
from core.agent.sandbox.session_pool import PersistentSandboxPool
from core.agent.sandbox.terminal_tickets import SandboxTerminalTicketStore
from core.agent.sandbox.work_sync import (
    apply_container_files_to_host_workspace,
    auto_sync_standard_areas_from_container,
    collect_host_workspace_payloads,
    compute_changed_container_paths,
    compute_unsynced_work_files,
    map_container_rel_path_to_workspace,
)
from core.agent.loop_hooks import LoopHookContext
from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotHook, WorkspaceSnapshotStore
from core.auth import CurrentUser, current_user
from core.persistence import SqliteAuditStore, open_database


class _FakeProc:
    def __init__(self, *, exit_code: int | None = None) -> None:
        self.returncode: int | None = exit_code
        self.signals: list[int] = []
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _make_fake_pty_spawner(resize_log: list[tuple[str, int, int]] | None = None):
    pairs: list[tuple[int, int, _FakeProc]] = []

    def _spawner(
        docker_bin: str,
        container_name: str,
        *,
        rows: int = 24,
        cols: int = 80,
        env: dict[str, str] | None = None,
    ) -> SpawnedPtyHandle:
        del docker_bin, env
        master_fd, slave_fd = pty.openpty()
        proc = _FakeProc()
        pairs.append((master_fd, slave_fd, proc))

        def _on_resize(r: int, c: int) -> None:
            if resize_log is not None:
                resize_log.append((container_name, r, c))

        def _on_close() -> None:
            try:
                os.close(slave_fd)
            except OSError:
                pass

        return SpawnedPtyHandle(master_fd=master_fd, proc=proc, on_resize=_on_resize, on_close=_on_close)

    return _spawner, pairs


def _recv_pty_bytes_containing(ws: Any, needle: bytes, max_frames: int = 8) -> bytes:
    buf = bytearray()
    for _ in range(max_frames):
        msg = ws.receive()
        if msg.get("bytes") is not None:
            buf.extend(msg["bytes"])
            if needle in buf:
                return bytes(buf)
    raise AssertionError(f"Expected PTY bytes containing {needle!r}, got {bytes(buf)!r}")


def _recv_pty_json(ws: Any, max_frames: int = 8) -> dict[str, Any]:
    for _ in range(max_frames):
        msg = ws.receive()
        if msg.get("text") is not None:
            return json.loads(str(msg["text"]))
    raise AssertionError("Expected JSON text frame from PTY websocket")


class _FakeExecutor:
    def __init__(self, container_name: str) -> None:
        self.container_name = container_name
        self.docker_bin = "docker"
        self.docker_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self.closed = False

    def is_reusable(self) -> bool:
        return not self.closed

    def _is_backend_alive(self) -> bool:
        return not self.closed

    def ensure_started(self) -> str:
        return self.container_name

    def close(self) -> None:
        self.closed = True


def _make_bot_manager(tmp_path: Path) -> BotManager:
    db_path = str(tmp_path / "studio.db")
    mgr = BotManager(data_dir=str(tmp_path), database_url=db_path)
    mgr.create_bot(bot_id="pty-test-bot", name="PTY Test Bot", base_prompt="hi")
    return mgr


def test_clamp_and_pty_manager_lifecycle_scrollback_and_eviction() -> None:
    assert clamp_terminal_size(1, 3) == (5, 20)
    assert clamp_terminal_size(500, 999) == (200, 400)

    resizes: list[tuple[str, int, int]] = []
    spawner, pairs = _make_fake_pty_spawner(resizes)
    now = [100.0]
    mgr = SandboxPtyManager(
        max_sessions=2,
        idle_ttl_seconds=30.0,
        scrollback_limit=2048,
        spawner=spawner,
        clock=lambda: now[0],
    )
    try:
        s1, reattached = mgr.ensure_session("k1", "c1", rows=30, cols=100)
        assert not reattached
        assert s1.rows == 30 and s1.cols == 100

        # Write more than scrollback_limit via slave end and verify tail preserved.
        _, slave_fd1, _ = pairs[0]
        payload = b"A" * 1800 + b"TAIL_MARKER"
        os.write(slave_fd1, payload)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            loop = asyncio.new_event_loop()
            try:
                snap, q = s1.subscribe(loop)
                s1.unsubscribe(q)
            finally:
                loop.close()
            if b"TAIL_MARKER" in snap:
                break
            time.sleep(0.02)
        assert b"TAIL_MARKER" in snap
        assert len(snap) <= 2048

        # Reattach existing live session with matching container triggers resize.
        s1_again, reattached2 = mgr.ensure_session("k1", "c1", rows=40, cols=120)
        assert reattached2
        assert s1_again is s1
        assert ("c1", 40, 120) in resizes

        # Fill capacity and ensure idle eviction works when adding k3.
        mgr.ensure_session("k2", "c2")
        mgr.ensure_session("k3", "c3")
        assert mgr.stats()["total"] == 2
        assert mgr.get_session("k1") is None
        assert mgr.get_session("k2") is not None
        assert mgr.get_session("k3") is not None

        # Close prefix cleans matching keys.
        assert mgr.close_prefix("k2:") == 1
        assert mgr.stats()["total"] == 1
        assert MAX_SCROLLBACK_BYTES == 64 * 1024
    finally:
        mgr.close_all()


def test_terminal_ticket_single_use_hash_and_expiry(tmp_path: Path) -> None:
    db_path = str(tmp_path / "tickets.db")
    store = SandboxTerminalTicketStore(db_path)

    raw_ticket, exp = store.issue_ticket(
        bot_id="bot-a",
        sandbox_key="bot-a:u1",
        subject="u1",
        issuer="iss",
        tenant_id="t1",
        ttl_seconds=60.0,
        now=1000.0,
    )
    assert exp == 1060.0

    # Verify DB stores only sha256 hash, never plaintext ticket.
    conn = open_database(db_path)
    try:
        rows = conn.execute("SELECT ticket_hash FROM sandbox_terminal_tickets").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["ticket_hash"] != raw_ticket

    # Wrong bot rejected.
    assert store.consume_ticket(raw_ticket, bot_id="bot-b", now=1010.0) is None
    # Valid consume succeeds once.
    consumed = store.consume_ticket(raw_ticket, bot_id="bot-a", now=1010.0)
    assert consumed is not None
    assert consumed["sandbox_key"] == "bot-a:u1"
    assert consumed["subject"] == "u1"
    # Replay rejected.
    assert store.consume_ticket(raw_ticket, bot_id="bot-a", now=1011.0) is None

    # Expired ticket rejected.
    expired_ticket, _ = store.issue_ticket(
        bot_id="bot-a",
        sandbox_key="bot-a:u1",
        subject="u1",
        ttl_seconds=5.0,
        now=2000.0,
    )
    assert store.consume_ticket(expired_ticket, bot_id="bot-a", now=2010.0) is None


def test_work_sync_mapping_incremental_snapshot_and_rewind(tmp_path: Path) -> None:
    assert map_container_rel_path_to_workspace("scripts/run.py") == "scripts/run.py"
    assert map_container_rel_path_to_workspace("outputs/report.csv") == "outputs/report.csv"
    assert map_container_rel_path_to_workspace("notes/memo.md") == "notes/memo.md"
    assert map_container_rel_path_to_workspace("drafts/a.txt") == "drafts/a.txt"
    assert map_container_rel_path_to_workspace("demo.py") == "drafts/demo.py"
    assert map_container_rel_path_to_workspace("inputs/secret.csv") is None
    assert map_container_rel_path_to_workspace("../escape.py") is None
    assert map_container_rel_path_to_workspace(".hidden/x") is None
    assert map_container_rel_path_to_workspace("/etc/passwd") is None

    db_path = str(tmp_path / "ws.db")
    work_tree = str(tmp_path / "workspace")
    git_dir = str(tmp_path / "shadow.git")
    ws_svc = AgentWorkspaceService(
        work_tree,
        db_path=db_path,
        bot_id="bot-1",
        owner_subject="u1",
    )
    snap_store = WorkspaceSnapshotStore(db_path)

    # First sync writes two files and captures a snapshot.
    first_files = [
        {"rel_path": "scripts/hello.py", "content_b64": base64.b64encode(b"print('v1')\n").decode()},
        {"rel_path": "top.txt", "content_b64": base64.b64encode(b"hello top\n").decode()},
        {"rel_path": "inputs/blocked.txt", "content_b64": base64.b64encode(b"no").decode()},
    ]
    res1 = apply_container_files_to_host_workspace(
        ws_svc,
        snap_store,
        bot_id="bot-1",
        work_tree=work_tree,
        git_dir=git_dir,
        files=first_files,
        owner_subject="u1",
    )
    assert set(res1["synced_files"]) == {"scripts/hello.py", "drafts/top.txt"}
    assert "inputs/blocked.txt" in res1["skipped"]
    assert res1["unchanged_count"] == 0
    snap1_id = res1["snapshot_id"]
    if ShadowGitRepo.is_available():
        assert snap1_id

    # Repeating identical files produces 0 writes and 2 unchanged.
    res2 = apply_container_files_to_host_workspace(
        ws_svc,
        snap_store,
        bot_id="bot-1",
        work_tree=work_tree,
        git_dir=git_dir,
        files=first_files[:2],
        owner_subject="u1",
    )
    assert res2["synced_files"] == []
    assert res2["unchanged_count"] == 2
    assert res2["snapshot_id"] is None

    # Update file, verify collect_host_workspace_payloads returns new content, then revert to snap1.
    res3 = apply_container_files_to_host_workspace(
        ws_svc,
        snap_store,
        bot_id="bot-1",
        work_tree=work_tree,
        git_dir=git_dir,
        files=[{"rel_path": "scripts/hello.py", "content_b64": base64.b64encode(b"print('v2')\n").decode()}],
        owner_subject="u1",
    )
    assert res3["synced_files"] == ["scripts/hello.py"]
    payloads, _skipped = collect_host_workspace_payloads(ws_svc)
    by_rel = {p["rel_path"]: base64.b64decode(p["content_b64"]) for p in payloads}
    assert by_rel["scripts/hello.py"] == b"print('v2')\n"
    if ShadowGitRepo.is_available() and snap1_id:
        snap_store.revert_to_snapshot(snap1_id, work_tree, git_dir, bot_id="bot-1", owner_subject="u1")
        assert (Path(work_tree) / "scripts" / "hello.py").read_bytes() == b"print('v1')\n"


def test_session_pool_and_gateway_registry_pty_pin_protection() -> None:
    now = [0.0]
    pool = PersistentSandboxPool(idle_ttl_seconds=10.0, max_sessions=1, clock=lambda: now[0])
    ex = _FakeExecutor("c-pinned")
    cname, created, _ = pool.ensure_container("s1", fingerprint="fp", factory=lambda: ex)
    assert cname == "c-pinned" and created
    assert pool.pin_pty("s1")
    now[0] = 999.0
    assert pool.prune_idle() == 0
    assert not ex.closed
    pool.unpin_pty("s1")
    now[0] += 20.0
    assert pool.prune_idle() == 1
    assert ex.closed

    async def _run_gw_reg() -> None:
        reg = GatewaySessionRegistry(idle_ttl_seconds=0.05)
        disposed: list[str] = []

        async def _disposer(name: str, _proc: Any) -> None:
            disposed.append(name)

        fake_proc = _FakeProc()
        await reg.register_attached("k1", "c1", fake_proc, b"{}", _disposer, attached=False)  # type: ignore[arg-type]
        assert await reg.pin_pty("k1") is not None
        await asyncio.sleep(0.08)
        assert await reg.prune_idle() == 0
        assert await reg.evict_one_idle() is False
        assert not disposed
        await reg.unpin_pty("k1")
        assert await reg.evict_one_idle() is True
        assert disposed == ["c1"]

    asyncio.run(_run_gw_reg())


def test_host_terminal_routes_ws_reattach_readonly_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _make_bot_manager(tmp_path)
    bot_id = "pty-test-bot"
    user = CurrentUser(subject="alice", roles=frozenset({"admin"}))

    resizes: list[tuple[str, int, int]] = []
    spawner, pairs = _make_fake_pty_spawner(resizes)
    local_pty_mgr = SandboxPtyManager(max_sessions=4, idle_ttl_seconds=60.0, spawner=spawner)
    local_pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=4)
    fake_cfg = SandboxConfig(backend="docker", image="nova-studio-sandbox:latest")

    class _FakeEngine:
        def get_sandbox_session_key(self, bid: str, user_id: str | None = None, **_kw: Any) -> str:
            return f"{bid}:{user_id or 'alice'}"

        def clear_sandbox(self, bid: str, user_id: str | None = None) -> None:
            key = f"{bid}:{user_id or 'alice'}"
            local_pty_mgr.close_session(key)
            local_pool.close_session(key)

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _FakeEngine())
    monkeypatch.setattr(agent_sandbox_terminal, "sandbox_pty_manager", local_pty_mgr)
    monkeypatch.setattr(agent_sandbox_terminal, "persistent_sandbox_pool", local_pool)
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *_a, **_kw: fake_cfg)
    monkeypatch.setattr(
        agent_sandbox_terminal,
        "create_sandbox_executor",
        lambda config=None: _FakeExecutor("fake-docker-c1"),
    )

    app = FastAPI()
    app.dependency_overrides[current_user] = lambda: user
    app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")
    app.include_router(agent_lifecycle.router, prefix="/api/agent")

    try:
        with TestClient(app) as client:
            # 1. Issue ticket & verify status
            t_resp = client.post(f"/api/agent/bots/{bot_id}/sandbox/terminal/ticket", json={"sync_workspace": False})
            assert t_resp.status_code == 200
            ticket = t_resp.json()["ticket"]

            # 2. Connect WS, send resize + ping, verify ready & pong
            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={ticket}&rows=24&cols=80"
            ) as ws:
                ready = json.loads(ws.receive_text())
                assert ready["type"] == "ready"
                assert ready["reattached"] is False
                assert ready["container_name"] == "fake-docker-c1"

                # Write via PTY slave end and confirm binary delivery
                _, slave_fd, _ = pairs[0]
                os.write(slave_fd, b"HELLO_PTY\r\n")
                out = _recv_pty_bytes_containing(ws, b"HELLO_PTY")
                assert b"HELLO_PTY" in out

                ws.send_text(json.dumps({"type": "resize", "rows": 42, "cols": 132}))
                ws.send_text(json.dumps({"type": "ping"}))
                pong = _recv_pty_json(ws)
                assert pong["type"] == "pong"
                assert ("fake-docker-c1", 42, 132) in resizes

            # 3. Replaying used ticket is rejected with 1008
            with pytest.raises(Exception):
                with client.websocket_connect(
                    f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={ticket}"
                ):
                    pass

            # 4. New ticket reattaches and replays scrollback
            t_resp2 = client.post(f"/api/agent/bots/{bot_id}/sandbox/terminal/ticket", json={"sync_workspace": False})
            ticket2 = t_resp2.json()["ticket"]
            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={ticket2}"
            ) as ws2:
                ready2 = json.loads(ws2.receive_text())
                assert ready2["reattached"] is True
                replay = ws2.receive_bytes()
                assert b"HELLO_PTY" in replay

            # 5. Read-only workspace/pull rejected with 403
            pull_ro = client.post(f"/api/agent/bots/{bot_id}/sandbox/workspace/pull", json={"read_only": True})
            assert pull_ro.status_code == 403

            # 6. Reset destroys container & PTY
            r_resp = client.post(f"/api/agent/bots/{bot_id}/sandbox/terminal/reset")
            assert r_resp.status_code == 200
            assert local_pty_mgr.stats()["total"] == 0
            assert local_pool.stats()["total"] == 0

            # 7. Existing memory tombstones API stays intact
            tomb = client.get(f"/api/agent/bots/{bot_id}/memory/tombstones")
            assert tomb.status_code == 200
            assert tomb.json()["tombstones"] == []

        audit_actions = {
            row["action"]
            for row in SqliteAuditStore(mgr.metadata_store.path).list_recent(limit=20)
        }
        assert "agent.sandbox.terminal_open" in audit_actions
        assert "agent.sandbox.terminal_reset" in audit_actions
    finally:
        local_pty_mgr.close_all()
        local_pool.close_all()


def test_gateway_terminal_ensure_ws_auth_and_healthz(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del tmp_path
    resizes: list[tuple[str, int, int]] = []
    pty_spawner, pairs = _make_fake_pty_spawner(resizes)
    disposed: list[str] = []
    captured_pull_paths: list[Any] = []

    from core.agent.sandbox import gateway as gw_mod

    monkeypatch.setattr(gw_mod.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(
        gw_mod,
        "pull_files_from_container",
        lambda _bin, _cname, *, only_paths=None, env=None, timeout=30.0: (
            captured_pull_paths.append(only_paths) or {"ok": True, "files": [], "skipped": []}
        ),
    )

    class _FakeSubProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdin = None
            self.stdout = None

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def _spawner():
        return "gw-c1", _FakeSubProc(), pack_frame({"kind": "ready"})[4:]

    async def _disposer(name: str, _proc: Any) -> None:
        disposed.append(name)

    app = create_sandbox_gateway_app(
        auth_token="gw-secret",
        config=SandboxConfig(backend="docker", image="nova-studio-sandbox:latest"),
        bind_host="127.0.0.1",
        max_sessions=4,
        session_idle_ttl_seconds=60.0,
        container_spawner=_spawner,
        container_disposer=_disposer,
        pty_spawner=pty_spawner,
    )

    with TestClient(app) as client:
        # Unauthorized ensure -> 401
        assert client.post("/v1/sandbox/terminal/ensure", json={"session_key": "s1"}).status_code == 401

        auth_hdr = {"Authorization": "Bearer gw-secret"}
        ens = client.post("/v1/sandbox/terminal/ensure", json={"session_key": "s1"}, headers=auth_hdr)
        assert ens.status_code == 200
        assert ens.json()["container_name"] == "gw-c1"
        assert ens.json()["created"] is True

        # Unauthorized WS rejected
        with pytest.raises(Exception):
            with client.websocket_connect("/v1/sandbox/terminal?session_key=s1"):
                pass

        with client.websocket_connect(
            "/v1/sandbox/terminal?session_key=s1&rows=28&cols=96",
            headers=auth_hdr,
        ) as ws:
            ready = json.loads(ws.receive_text())
            assert ready["type"] == "ready"
            assert ready["container_name"] == "gw-c1"
            _, slave_fd, _ = pairs[0]
            os.write(slave_fd, b"GW_PTY_OK\r\n")
            assert b"GW_PTY_OK" in _recv_pty_bytes_containing(ws, b"GW_PTY_OK")
            ws.send_text(json.dumps({"type": "resize", "rows": 50, "cols": 140}))
            ws.send_text(json.dumps({"type": "ping"}))
            assert _recv_pty_json(ws)["type"] == "pong"
            assert ("gw-c1", 50, 140) in resizes

            hz = client.get("/healthz").json()
            assert hz["pty_sessions"]["total"] == 1
            assert hz["pty_sessions"]["attached"] == 1

        # Selective /work/pull parses JSON paths and handles empty body cleanly.
        p1 = client.post(
            "/v1/sandbox/sessions/s1/work/pull",
            json={"paths": ["scripts/pty_check.py"]},
            headers=auth_hdr,
        )
        assert p1.status_code == 200
        p2 = client.post("/v1/sandbox/sessions/s1/work/pull", headers=auth_hdr)
        assert p2.status_code == 200
        p_bad = client.post(
            "/v1/sandbox/sessions/s1/work/pull",
            json={"paths": "not-a-list"},
            headers=auth_hdr,
        )
        assert p_bad.status_code == 400
        assert captured_pull_paths == [["scripts/pty_check.py"], None]

        # Deleting session cleans both PTY and container
        d = client.delete("/v1/sandbox/sessions/s1", headers=auth_hdr)
        assert d.status_code == 200
        assert d.json()["deleted"] is True
        assert "gw-c1" in disposed

        # Manifest endpoint requires auth and returns 404 after session removal
        assert client.get("/v1/sandbox/sessions/s1/work/manifest").status_code == 401
        assert client.get("/v1/sandbox/sessions/s1/work/manifest", headers=auth_hdr).status_code == 404


def test_compute_unsynced_work_files_and_host_status_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    mgr = _make_bot_manager(tmp_path)
    bot_id = "pty-test-bot"
    user = CurrentUser(subject="alice", roles=frozenset({"admin"}))
    work_tree = mgr.get_workspace_dir(bot_id, user_id="alice")
    ws_svc = AgentWorkspaceService(
        work_tree,
        db_path=mgr.metadata_store.path,
        bot_id=bot_id,
        owner_subject="alice",
    )
    v1_bytes = b"print('same')\n"
    ws_svc.write_file("scripts/same.py", v1_bytes)
    same_sha = hashlib.sha256(v1_bytes).hexdigest()
    new_sha = hashlib.sha256(b"print('new')\n").hexdigest()

    unsynced = compute_unsynced_work_files(
        ws_svc,
        [
            {"rel_path": "scripts/same.py", "size_bytes": len(v1_bytes), "sha256": same_sha},
            {"rel_path": "top_new.py", "size_bytes": 13, "sha256": new_sha},
            {"rel_path": "inputs/ignored.txt", "size_bytes": 1, "sha256": "abc"},
        ],
    )
    assert unsynced == ["drafts/top_new.py"]

    local_pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=4)
    fake_cfg = SandboxConfig(backend="docker", image="nova-studio-sandbox:latest")

    class _FakeEngine:
        def get_sandbox_session_key(self, bid: str, user_id: str | None = None, **_kw: Any) -> str:
            return f"{bid}:{user_id or 'alice'}"

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _FakeEngine())
    monkeypatch.setattr(agent_sandbox_terminal, "persistent_sandbox_pool", local_pool)
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *_a, **_kw: fake_cfg)

    app = FastAPI()
    app.dependency_overrides[current_user] = lambda: user
    app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")

    try:
        with TestClient(app) as client:
            # Inactive container never boots a container and reports empty classified status.
            resp_idle = client.get(f"/api/agent/bots/{bot_id}/sandbox/workspace/status")
            assert resp_idle.status_code == 200
            assert resp_idle.json() == {
                "success": True,
                "container_active": False,
                "unsynced_count": 0,
                "unsynced_files": [],
                "auto_sync_files": [],
                "manual_only_files": [],
                "host_only_count": 0,
                "host_only_files": [],
            }

            # Add a host-only standard file and an inputs/ file (inputs/ must never show as host_only).
            ws_svc.write_file("notes/host_only.md", b"only on host\n")
            ws_svc.write_file("inputs/source.csv", b"a,b\n1,2\n", allow_inputs=True)

            # Active container returns classified diffs (auto_sync, manual_only, host_only).
            local_pool.ensure_container(
                f"{bot_id}:alice",
                fingerprint="fp",
                factory=lambda: _FakeExecutor("fake-docker-status"),
            )
            monkeypatch.setattr(
                agent_sandbox_terminal,
                "list_container_work_manifest",
                lambda *_a, **_kw: {
                    "ok": True,
                    "files": [
                        {"rel_path": "scripts/same.py", "size_bytes": len(v1_bytes), "sha256": same_sha},
                        {"rel_path": "outputs/report.csv", "size_bytes": 10, "sha256": new_sha},
                        {"rel_path": "root_scratch.txt", "size_bytes": 7, "sha256": new_sha},
                    ],
                    "skipped": [],
                },
            )
            resp_active = client.get(f"/api/agent/bots/{bot_id}/sandbox/workspace/status")
            assert resp_active.status_code == 200
            body = resp_active.json()
            assert body["container_active"] is True
            assert body["unsynced_count"] == 2
            assert body["unsynced_files"] == ["drafts/root_scratch.txt", "outputs/report.csv"]
            assert body["auto_sync_files"] == ["outputs/report.csv"]
            assert body["manual_only_files"] == ["root_scratch.txt"]
            assert body["host_only_count"] == 1
            assert body["host_only_files"] == ["notes/host_only.md"]
    finally:
        local_pool.close_all()


def test_read_only_pty_enforced_server_side_local_remote_and_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import select

    mgr = _make_bot_manager(tmp_path)
    bot_id = "pty-test-bot"
    user = CurrentUser(subject="alice", roles=frozenset({"admin"}))

    spawner, pairs = _make_fake_pty_spawner()
    local_pty_mgr = SandboxPtyManager(max_sessions=4, idle_ttl_seconds=60.0, spawner=spawner)
    local_pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=4)
    fake_cfg = SandboxConfig(backend="docker", image="nova-studio-sandbox:latest")

    class _FakeEngine:
        def get_sandbox_session_key(self, bid: str, user_id: str | None = None, **_kw: Any) -> str:
            return f"{bid}:{user_id or 'alice'}"

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _FakeEngine())
    monkeypatch.setattr(agent_sandbox_terminal, "sandbox_pty_manager", local_pty_mgr)
    monkeypatch.setattr(agent_sandbox_terminal, "persistent_sandbox_pool", local_pool)
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *_a, **_kw: fake_cfg)
    monkeypatch.setattr(
        agent_sandbox_terminal,
        "create_sandbox_executor",
        lambda config=None: _FakeExecutor("fake-docker-ro"),
    )

    host_app = FastAPI()
    host_app.dependency_overrides[current_user] = lambda: user
    host_app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")

    try:
        with TestClient(host_app) as client:
            t_resp = client.post(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ticket",
                json={"sync_workspace": False, "read_only": True},
            )
            assert t_resp.status_code == 200
            ticket = t_resp.json()["ticket"]

            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={ticket}"
            ) as ws:
                ready = json.loads(ws.receive_text())
                assert ready["type"] == "ready"
                assert ready["read_only"] is True

                ws.send_bytes(b"echo PWNED\n")
                err1 = json.loads(ws.receive_text())
                assert err1["type"] == "error" and err1["code"] == "read_only"

                ws.send_text(json.dumps({"type": "input", "data": "rm -rf /\n"}))
                err2 = json.loads(ws.receive_text())
                assert err2["type"] == "error" and err2["code"] == "read_only"

                # resize and ping stay allowed on a read-only observer terminal
                ws.send_text(json.dumps({"type": "resize", "rows": 32, "cols": 100}))
                ws.send_text(json.dumps({"type": "ping"}))
                assert json.loads(ws.receive_text())["type"] == "pong"

                # Confirm zero bytes reached the PTY slave fd.
                _, slave_fd, _ = pairs[0]
                rlist, _, _ = select.select([slave_fd], [], [], 0.1)
                assert rlist == []

            # Remote proxy mode also enforces read_only at the host proxy layer without forwarding input.
            forwarded: list[Any] = []
            seen_urls: list[str] = []

            class _FakeUpstream:
                def __init__(self, url: str) -> None:
                    seen_urls.append(url)
                    self._sent = False

                async def __aenter__(self) -> "_FakeUpstream":
                    return self

                async def __aexit__(self, *_exc: Any) -> None:
                    return None

                async def send(self, data: Any) -> None:
                    forwarded.append(data)

                def __aiter__(self) -> "_FakeUpstream":
                    return self

                async def __anext__(self) -> str:
                    await asyncio.sleep(0.5)
                    raise StopAsyncIteration

            monkeypatch.setattr(
                agent_sandbox_terminal,
                "_resolve_sandbox_cfg",
                lambda *_a, **_kw: SandboxConfig(
                    backend="remote",
                    image="nova-studio-sandbox:latest",
                    remote_url="ws://127.0.0.1:9999/v1/sandbox/sessions",
                ),
            )
            monkeypatch.setattr(
                agent_sandbox_terminal,
                "_remote_ws_connect",
                lambda url, **_kw: _FakeUpstream(url),
            )
            ticket_remote, _ = agent_sandbox_terminal.SandboxTerminalTicketStore(
                mgr.metadata_store.path
            ).issue_ticket(
                bot_id=bot_id,
                sandbox_key=f"{bot_id}:alice",
                subject="alice",
                read_only=True,
            )
            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={ticket_remote}"
            ) as ws_r:
                ws_r.send_bytes(b"echo NO\n")
                r_err = json.loads(ws_r.receive_text())
                assert r_err["type"] == "error" and r_err["code"] == "read_only"
                ws_r.send_text(json.dumps({"type": "ping"}))
            assert forwarded == [json.dumps({"type": "ping"})]
            assert any("read_only=1" in u for u in seen_urls)
    finally:
        local_pty_mgr.close_all()
        local_pool.close_all()

    # Gateway direct WS ?read_only=1 enforces read-only as well.
    gw_spawner, gw_pairs = _make_fake_pty_spawner()

    class _FakeSubProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdin = None
            self.stdout = None

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def _c_spawner():
        return "gw-ro", _FakeSubProc(), pack_frame({"kind": "ready"})[4:]

    async def _c_disposer(_name: str, _proc: Any) -> None:
        return None

    gw_app = create_sandbox_gateway_app(
        auth_token="gw-secret",
        config=SandboxConfig(backend="docker", image="nova-studio-sandbox:latest"),
        bind_host="127.0.0.1",
        container_spawner=_c_spawner,
        container_disposer=_c_disposer,
        pty_spawner=gw_spawner,
    )
    with TestClient(gw_app) as gw_client:
        with gw_client.websocket_connect(
            "/v1/sandbox/terminal?session_key=ro1&read_only=1",
            headers={"Authorization": "Bearer gw-secret"},
        ) as gw_ws:
            gw_ready = json.loads(gw_ws.receive_text())
            assert gw_ready["read_only"] is True
            gw_ws.send_bytes(b"ls\n")
            gw_err = json.loads(gw_ws.receive_text())
            assert gw_err["code"] == "read_only"
            gw_ws.send_text(json.dumps({"type": "ping"}))
            assert json.loads(gw_ws.receive_text())["type"] == "pong"
            _, gw_slave, _ = gw_pairs[0]
            rlist, _, _ = select.select([gw_slave], [], [], 0.1)
            assert rlist == []


def test_non_operator_forced_read_only_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = _make_bot_manager(tmp_path)
    mgr.create_bot(bot_id="pty-public-bot", name="PTY Public Bot", base_prompt="hi", visibility="public")
    bot_id = "pty-public-bot"
    viewer = CurrentUser(subject="bob", roles=frozenset())

    spawner, _pairs = _make_fake_pty_spawner()
    local_pty_mgr = SandboxPtyManager(max_sessions=4, idle_ttl_seconds=60.0, spawner=spawner)
    local_pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=4)
    fake_cfg = SandboxConfig(backend="docker", image="nova-studio-sandbox:latest")

    class _FakeEngine:
        def get_sandbox_session_key(self, bid: str, user_id: str | None = None, **_kw: Any) -> str:
            return f"{bid}:{user_id or 'bob'}"

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _FakeEngine())
    monkeypatch.setattr(agent_sandbox_terminal, "sandbox_pty_manager", local_pty_mgr)
    monkeypatch.setattr(agent_sandbox_terminal, "persistent_sandbox_pool", local_pool)
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *_a, **_kw: fake_cfg)
    monkeypatch.setattr(
        agent_sandbox_terminal,
        "create_sandbox_executor",
        lambda config=None: _FakeExecutor("fake-docker-viewer"),
    )

    pushed: list[Any] = []
    monkeypatch.setattr(
        agent_sandbox_terminal,
        "push_files_to_container",
        lambda *_a, **_kw: (pushed.append(True) or {"ok": True, "pushed_count": 0, "pushed": [], "pruned": [], "skipped": []}),
    )

    app = FastAPI()
    app.dependency_overrides[current_user] = lambda: viewer
    app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")

    try:
        with TestClient(app) as client:
            st = client.get(f"/api/agent/bots/{bot_id}/sandbox/terminal/status")
            assert st.status_code == 200
            assert st.json()["forced_read_only"] is True

            # Even if client sends read_only=false, server forces read_only=true and skips push.
            t_resp = client.post(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ticket",
                json={"sync_workspace": True, "read_only": False},
            )
            assert t_resp.status_code == 200
            t_body = t_resp.json()
            assert t_body["read_only"] is True
            assert t_body["forced_read_only"] is True
            assert pushed == []

            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={t_body['ticket']}"
            ) as ws:
                ready = json.loads(ws.receive_text())
                assert ready["read_only"] is True
                ws.send_bytes(b"echo BYPASS\n")
                err = json.loads(ws.receive_text())
                assert err["code"] == "read_only"

            assert client.post(f"/api/agent/bots/{bot_id}/sandbox/terminal/reset").status_code == 403
            assert client.post(f"/api/agent/bots/{bot_id}/sandbox/workspace/push", json={}).status_code == 403
            assert (
                client.post(
                    f"/api/agent/bots/{bot_id}/sandbox/workspace/pull",
                    json={"read_only": False},
                ).status_code
                == 403
            )
    finally:
        local_pty_mgr.close_all()
        local_pool.close_all()


def test_manifest_first_auto_sync_and_passive_eviction_callbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    db_path = str(tmp_path / "auto.db")
    work_tree = str(tmp_path / "workspace")
    git_dir = str(tmp_path / "shadow.git")
    ws_svc = AgentWorkspaceService(work_tree, db_path=db_path, bot_id="bot-auto", owner_subject="u1")
    snap_store = WorkspaceSnapshotStore(db_path)

    same_bytes = b"print('same')\n"
    ws_svc.write_file("scripts/same.py", same_bytes)
    same_sha = hashlib.sha256(same_bytes).hexdigest()
    scratch_sha = hashlib.sha256(b"tmp scratch").hexdigest()
    new_bytes = b"x,y\n1,2\n"
    new_sha = hashlib.sha256(new_bytes).hexdigest()

    # Auto-sync rejects top-level scratch files and returns empty list when only unchanged/scratch exist.
    assert map_container_rel_path_to_workspace("scratch.tmp.txt", include_top_level=False) is None
    assert map_container_rel_path_to_workspace("scripts/a.py", include_top_level=False) == "scripts/a.py"
    changed_none = compute_changed_container_paths(
        ws_svc,
        [
            {"rel_path": "scripts/same.py", "size_bytes": len(same_bytes), "sha256": same_sha},
            {"rel_path": "root_scratch.txt", "size_bytes": 11, "sha256": scratch_sha},
        ],
        include_top_level=False,
    )
    assert changed_none == []

    pull_calls: list[list[str]] = []
    res_skip = auto_sync_standard_areas_from_container(
        ws_svc,
        snap_store,
        bot_id="bot-auto",
        work_tree=work_tree,
        git_dir=git_dir,
        fetch_manifest_fn=lambda: {
            "files": [
                {"rel_path": "scripts/same.py", "size_bytes": len(same_bytes), "sha256": same_sha},
                {"rel_path": "root_scratch.txt", "size_bytes": 11, "sha256": scratch_sha},
            ],
            "skipped": [],
        },
        pull_paths_fn=lambda paths: (pull_calls.append(list(paths)) or {"files": [], "skipped": []}),
        owner_subject="u1",
    )
    assert pull_calls == []
    assert res_skip["synced_files"] == []

    # When a standard area file differs, only that path is requested from pull_paths_fn.
    res_sync = auto_sync_standard_areas_from_container(
        ws_svc,
        snap_store,
        bot_id="bot-auto",
        work_tree=work_tree,
        git_dir=git_dir,
        fetch_manifest_fn=lambda: {
            "files": [
                {"rel_path": "scripts/same.py", "size_bytes": len(same_bytes), "sha256": same_sha},
                {"rel_path": "root_scratch.txt", "size_bytes": 11, "sha256": scratch_sha},
                {"rel_path": "outputs/data.csv", "size_bytes": len(new_bytes), "sha256": new_sha},
            ],
            "skipped": [],
        },
        pull_paths_fn=lambda paths: (
            pull_calls.append(list(paths))
            or {
                "files": [
                    {
                        "rel_path": "outputs/data.csv",
                        "content_b64": base64.b64encode(new_bytes).decode("ascii"),
                    },
                    {
                        "rel_path": "root_scratch.txt",
                        "content_b64": base64.b64encode(b"tmp scratch").decode("ascii"),
                    },
                ],
                "skipped": [],
            }
        ),
        owner_subject="u1",
    )
    assert pull_calls == [["outputs/data.csv"]]
    assert res_sync["synced_files"] == ["outputs/data.csv"]
    assert not (Path(work_tree) / "drafts" / "root_scratch.txt").exists()

    # Env flag disables auto-sync cleanly.
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_AUTO_SYNC_WORK", "false")
    res_off = auto_sync_standard_areas_from_container(
        ws_svc,
        snap_store,
        bot_id="bot-auto",
        work_tree=work_tree,
        git_dir=git_dir,
        fetch_manifest_fn=lambda: (_ for _ in ()).throw(AssertionError("should not fetch manifest")),
        pull_paths_fn=lambda _p: (_ for _ in ()).throw(AssertionError("should not pull")),
        owner_subject="u1",
    )
    assert res_off.get("disabled") is True
    monkeypatch.delenv("NOVA_STUDIO_SANDBOX_AUTO_SYNC_WORK", raising=False)

    # Passive eviction callbacks fire on prune_idle, LRU eviction, and close_all,
    # never on active close_session / close_prefix.
    now = [0.0]
    pool = PersistentSandboxPool(idle_ttl_seconds=10.0, max_sessions=2, clock=lambda: now[0])
    evicted: list[str] = []

    pool.ensure_container("s1", fingerprint="fp", factory=lambda: _FakeExecutor("c1"))
    pool.set_on_before_evict("s1", lambda k, _ex: evicted.append(f"evict:{k}"))
    now[0] = 20.0
    assert pool.prune_idle() == 1
    assert evicted == ["evict:s1"]

    evicted.clear()
    pool.ensure_container("a", fingerprint="fp", factory=lambda: _FakeExecutor("ca"))
    pool.set_on_before_evict("a", lambda k, _ex: evicted.append(f"evict:{k}"))
    now[0] += 1.0
    pool.ensure_container("b", fingerprint="fp", factory=lambda: _FakeExecutor("cb"))
    pool.set_on_before_evict("b", lambda k, _ex: evicted.append(f"evict:{k}"))
    now[0] += 1.0
    pool.ensure_container("c", fingerprint="fp", factory=lambda: _FakeExecutor("cc"))
    pool.set_on_before_evict("c", lambda k, _ex: evicted.append(f"evict:{k}"))
    assert evicted == ["evict:a"]

    evicted.clear()
    assert pool.close_session("b") is True
    assert evicted == []

    pool.ensure_container("p:1", fingerprint="fp", factory=lambda: _FakeExecutor("cp1"))
    pool.set_on_before_evict("p:1", lambda k, _ex: evicted.append(f"evict:{k}"))
    assert pool.close_prefix("p:") == 1
    assert evicted == []

    pool.close_all()
    assert evicted == ["evict:c"]


def test_ws_disconnect_auto_sync_and_snapshot_hook_container_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = _make_bot_manager(tmp_path)
    bot_id = "pty-test-bot"
    user = CurrentUser(subject="alice", roles=frozenset({"admin"}))
    spawner, _pairs = _make_fake_pty_spawner()
    local_pty_mgr = SandboxPtyManager(max_sessions=4, idle_ttl_seconds=60.0, spawner=spawner)
    local_pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=4)
    fake_cfg = SandboxConfig(backend="docker", image="nova-studio-sandbox:latest")

    class _FakeEngine:
        def get_sandbox_session_key(self, bid: str, user_id: str | None = None, **_kw: Any) -> str:
            return f"{bid}:{user_id or 'alice'}"

    sync_calls: list[str] = []
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _FakeEngine())
    monkeypatch.setattr(agent_sandbox_terminal, "sandbox_pty_manager", local_pty_mgr)
    monkeypatch.setattr(agent_sandbox_terminal, "persistent_sandbox_pool", local_pool)
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *_a, **_kw: fake_cfg)
    monkeypatch.setattr(
        agent_sandbox_terminal,
        "create_sandbox_executor",
        lambda config=None: _FakeExecutor("fake-docker-sync"),
    )
    monkeypatch.setattr(
        agent_sandbox_terminal,
        "_auto_sync_standard_work_for_scope",
        lambda **kw: (sync_calls.append(str(kw.get("snapshot_kind") or "")) or 0),
    )

    app = FastAPI()
    app.dependency_overrides[current_user] = lambda: user
    app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")

    try:
        with TestClient(app) as client:
            # Read-only PTY disconnect MUST NOT trigger auto-sync.
            t_ro = client.post(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ticket",
                json={"sync_workspace": False, "read_only": True},
            ).json()["ticket"]
            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={t_ro}"
            ) as ws:
                json.loads(ws.receive_text())
            assert sync_calls == []

            # Writable PTY disconnect triggers auto-sync once.
            t_rw = client.post(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ticket",
                json={"sync_workspace": False, "read_only": False},
            ).json()["ticket"]
            with client.websocket_connect(
                f"/api/agent/bots/{bot_id}/sandbox/terminal/ws?ticket={t_rw}"
            ) as ws:
                json.loads(ws.receive_text())
            assert sync_calls == ["sandbox_auto_sync"]
    finally:
        local_pty_mgr.close_all()
        local_pool.close_all()

    # WorkspaceSnapshotHook skips redundant post_step snapshot when container sync returns 0,
    # and snapshots cleanly when container sync writes files.
    work_tree = mgr.get_workspace_dir(bot_id, user_id="alice")
    git_dir = mgr.get_shadow_git_dir(bot_id, user_id="alice")
    Path(work_tree).mkdir(parents=True, exist_ok=True)
    snap_store = WorkspaceSnapshotStore(mgr.metadata_store.path)
    hook_calls = [0]

    def _sync_noop() -> int:
        hook_calls[0] += 1
        return 0

    hook_noop = WorkspaceSnapshotHook(
        snap_store,
        work_tree=work_tree,
        git_dir=git_dir,
        run_id="r-noop",
        bot_id=bot_id,
        owner_subject="alice",
        container_sync_fn=_sync_noop,
    )
    ctx1 = LoopHookContext(step_number=1, task="calc")
    hook_noop.on_before_tool(ctx1, tool_name="run_python", call_id="c1", mutates_state=True)
    hook_noop.on_step_completed(ctx1)
    assert hook_calls[0] == 1
    post_snaps = [
        s
        for s in snap_store.list_snapshots(bot_id, owner_subject="alice")
        if s["kind"] == "post_step"
    ]
    assert post_snaps == []

    def _sync_write() -> int:
        out_file = Path(work_tree) / "outputs" / "hook_out.txt"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("from container\n", encoding="utf-8")
        return 1

    hook_write = WorkspaceSnapshotHook(
        snap_store,
        work_tree=work_tree,
        git_dir=git_dir,
        run_id="r-write",
        bot_id=bot_id,
        owner_subject="alice",
        container_sync_fn=_sync_write,
    )
    ctx2 = LoopHookContext(step_number=2, task="write")
    hook_write.on_before_tool(ctx2, tool_name="run_python", call_id="c2", mutates_state=True)
    hook_write.on_step_completed(ctx2)
    post_snaps2 = [
        s
        for s in snap_store.list_snapshots(bot_id, owner_subject="alice")
        if s["kind"] == "post_step"
    ]
    if ShadowGitRepo.is_available():
        assert len(post_snaps2) == 1
        snap_store.revert_to_snapshot(
            snap_store.list_snapshots(bot_id, owner_subject="alice")[-1]["snapshot_id"],
            work_tree,
            git_dir,
            bot_id=bot_id,
            owner_subject="alice",
        )
        assert not (Path(work_tree) / "outputs" / "hook_out.txt").exists()

    # sandbox_shell without publish_files reports mutates_state=False (e.g., run / poll_bg),
    # yet must still trigger container_sync_fn and skip post_step when 0 files changed.
    shell_noop_calls = [0]
    hook_shell_noop = WorkspaceSnapshotHook(
        snap_store,
        work_tree=work_tree,
        git_dir=git_dir,
        run_id="r-shell-noop",
        bot_id=bot_id,
        owner_subject="alice",
        container_sync_fn=lambda: (shell_noop_calls.__setitem__(0, shell_noop_calls[0] + 1) or 0),
    )
    ctx3 = LoopHookContext(step_number=3, task="bg poll noop")
    hook_shell_noop.on_before_tool(ctx3, tool_name="sandbox_shell", call_id="c3", mutates_state=False)
    hook_shell_noop.on_step_completed(ctx3)
    assert shell_noop_calls[0] == 1
    post_snaps_shell_noop = [
        s
        for s in snap_store.list_snapshots(bot_id, owner_subject="alice")
        if s["kind"] == "post_step" and s["run_id"] == "r-shell-noop"
    ]
    assert post_snaps_shell_noop == []

    def _sync_shell_write() -> int:
        out_file = Path(work_tree) / "scripts" / "from_bg_shell.sh"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("echo ok\n", encoding="utf-8")
        return 1

    hook_shell_write = WorkspaceSnapshotHook(
        snap_store,
        work_tree=work_tree,
        git_dir=git_dir,
        run_id="r-shell-write",
        bot_id=bot_id,
        owner_subject="alice",
        container_sync_fn=_sync_shell_write,
    )
    ctx4 = LoopHookContext(step_number=4, task="bg poll write")
    hook_shell_write.on_before_tool(ctx4, tool_name="sandbox_shell", call_id="c4", mutates_state=False)
    hook_shell_write.on_step_completed(ctx4)
    post_snaps_shell_write = [
        s
        for s in snap_store.list_snapshots(bot_id, owner_subject="alice")
        if s["kind"] == "post_step" and s["run_id"] == "r-shell-write"
    ]
    if ShadowGitRepo.is_available():
        assert len(post_snaps_shell_write) == 1
