"""Tests for Stage 2 Batch 2D: /work/repo snapshots, rewind/fork restore, and Coding Diff API."""

from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from core.agent.sandbox import (
    CodingRepoSnapshotStore,
    SandboxConfig,
    protocol as sb_proto,
    repo_snapshot as sb_rs,
    worker as sb_worker,
)
from core.agent.sandbox.protocol import BaseRpcSandboxExecutor
from core.agent.sandbox.repo_snapshot import (
    _CONTAINER_CODING_DIFF_SCRIPT,
    reset_repo_snapshot_schema_cache,
)


class _PipeRpcExecutor(BaseRpcSandboxExecutor):
    """Minimal BaseRpcSandboxExecutor running standalone worker.py over stdio pipes."""

    def __init__(self, work_dir: Path) -> None:
        super().__init__(timeout_seconds=15.0)
        self._work_dir = str(work_dir)
        self._proc: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()

    def _start_backend(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        stage_dir = Path(self._work_dir).parent / f"opt_nova_snap_{os.getpid()}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_root / "core" / "agent" / "executor_transport.py", stage_dir / "executor_transport.py")
        shutil.copy2(repo_root / "core" / "agent" / "file_capabilities.py", stage_dir / "file_capabilities.py")
        shutil.copy2(repo_root / "core" / "agent" / "sandbox" / "worker.py", stage_dir / "worker.py")
        env = dict(os.environ)
        env["NOVA_STUDIO_SANDBOX_WORK_DIR"] = self._work_dir
        self._proc = subprocess.Popen(
            [sys.executable, "-I", str(stage_dir / "worker.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def _is_backend_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _send_message(self, message: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        frame = sb_proto.pack_frame(message)
        with self._write_lock:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()

    def _recv_exact(self, stream: io.BufferedReader, n: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < n:
            part = stream.read(n - len(chunks))
            if not part:
                return b""
            chunks.extend(part)
        return bytes(chunks)

    def _recv_message(self, timeout: float) -> dict[str, Any] | None:
        del timeout
        assert self._proc is not None and self._proc.stdout is not None
        header = self._recv_exact(self._proc.stdout, 4)
        if len(header) < 4:
            return None
        (length,) = struct.unpack("!I", header)
        payload = self._recv_exact(self._proc.stdout, length)
        if len(payload) < length:
            return None
        return sb_proto.unpack_payload(payload)

    def _terminate_backend(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        with suppress(Exception):
            if proc.stdin:
                proc.stdin.close()
        with suppress(Exception):
            proc.terminate()
        with suppress(Exception):
            proc.wait(timeout=3.0)
        if proc.poll() is None:
            with suppress(Exception):
                proc.kill()
                proc.wait(timeout=2.0)


# ---------------------------------------------------------------------------
# 1. Worker snapshot/restore & chunked download round-trip (preserves .git/)
# ---------------------------------------------------------------------------


def test_worker_repo_snapshot_preserves_git_and_chunked_round_trip(tmp_path: Path):
    work_dir = tmp_path / "work"
    repo_dir = work_dir / "repo"
    repo_dir.mkdir(parents=True)

    # Create a git repo inside /work/repo plus noise dirs that must be excluded
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)
    (repo_dir / "node_modules").mkdir()
    (repo_dir / "node_modules" / "junk.js").write_text("noise\n")
    (repo_dir / "__pycache__").mkdir()
    (repo_dir / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"\x00\x01")

    ex = _PipeRpcExecutor(work_dir)
    try:
        # Inline snapshot
        snap1 = ex.coding_repo_snapshot()
        assert snap1["ok"] is True and snap1["empty"] is False
        assert snap1["size_bytes"] > 0
        sha1 = snap1["sha256"]

        # Deterministic sha256 across repeat calls
        snap2 = ex.coding_repo_snapshot()
        assert snap2["sha256"] == sha1

        # Forced chunked download path
        snap_chunked = ex.coding_repo_snapshot(inline_limit_bytes=1024, chunk_bytes=1024)
        assert snap_chunked["ok"] is True
        assert snap_chunked["sha256"] == sha1
        assert snap_chunked["bundle_bytes"] == snap1["bundle_bytes"]

        # Mutate & delete files, then restore
        (repo_dir / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
        (repo_dir / "extra.txt").write_text("should be removed\n", encoding="utf-8")
        rst = ex.coding_repo_restore(snap_chunked["bundle_bytes"])
        assert rst["ok"] is True
        assert (repo_dir / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert not (repo_dir / "extra.txt").exists()
        # Noise dirs excluded; .git preserved!
        assert not (repo_dir / "node_modules").exists()
        assert not (repo_dir / "__pycache__").exists()
        assert (repo_dir / ".git").is_dir()
        st = ex.coding_fs_diff(action="status")
        assert st["is_git_repo"] is True and st["clean"] is True
    finally:
        ex.close()


# ---------------------------------------------------------------------------
# 2. CodingRepoSnapshotStore persistence, deduplication & pending restore
# ---------------------------------------------------------------------------


def test_repo_snapshot_store_dedup_branch_and_pending_restore(tmp_path: Path):
    reset_repo_snapshot_schema_cache()
    db_path = str(tmp_path / "snaps.db")
    store = CodingRepoSnapshotStore(db_path)

    s1 = store.save_bundle(
        b"bundle-v1",
        sha256="aaa111",
        file_count=2,
        bot_id="b1",
        kind="post_step",
        label="v1",
        owner_subject="alice",
        deduplicate=True,
    )
    assert s1 is not None

    # Deduplicates identical sha256
    s_dup = store.save_bundle(
        b"bundle-v1",
        sha256="aaa111",
        file_count=2,
        bot_id="b1",
        kind="post_step",
        label="v1-dup",
        owner_subject="alice",
        deduplicate=True,
    )
    assert s_dup is None

    time.sleep(0.02)
    cutoff = time.time()
    time.sleep(0.02)

    s2 = store.save_bundle(
        b"bundle-v2",
        sha256="bbb222",
        file_count=3,
        bot_id="b1",
        branch_id="br_feat",
        kind="branch_fork",
        label="v2",
        owner_subject="alice",
        deduplicate=True,
    )
    assert s2 is not None

    assert store.find_latest_before("b1", cutoff, owner_subject="alice")["snapshot_id"] == s1["snapshot_id"]
    assert store.find_latest_for_branch("b1", "br_feat", owner_subject="alice")["snapshot_id"] == s2["snapshot_id"]

    store.set_pending_restore("b1", s1["snapshot_id"], owner_subject="alice")
    assert store.peek_pending_restore("b1", owner_subject="alice") == s1["snapshot_id"]
    consumed = store.consume_pending_restore("b1", owner_subject="alice")
    assert consumed is not None
    assert consumed[0]["snapshot_id"] == s1["snapshot_id"]
    assert consumed[1] == b"bundle-v1"
    assert store.peek_pending_restore("b1", owner_subject="alice") is None


# ---------------------------------------------------------------------------
# 3. End-to-end /rewind & branch fork pending restore
# ---------------------------------------------------------------------------


def test_rewind_and_fork_stage_repo_snapshots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apis import agent_chat_routes, agent_dependencies
    from core.agent.bot_manager import BotManager
    from core.agent.sandbox import persistent_sandbox_pool
    from core.agent.workspace_snapshot import WorkspaceSnapshotStore
    from core.auth import CurrentUser, current_user

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot(bot_id="coder_1", name="Coder", description="coding bot", base_prompt="hi")
    db_path = manager.metadata_store.path
    work_dir = manager.get_workspace_dir(bot.id, user_id="alice")
    git_dir = manager.get_shadow_git_dir(bot.id, user_id="alice")
    os.makedirs(work_dir, exist_ok=True)
    (Path(work_dir) / "notes").mkdir(exist_ok=True)
    (Path(work_dir) / "notes" / "a.md").write_text("v1\n", encoding="utf-8")

    # Seed host shadow-git snapshot + coding repo snapshot BEFORE turn 1
    ws_snap = WorkspaceSnapshotStore(db_path).capture_snapshot(
        work_dir,
        git_dir,
        bot_id=bot.id,
        label="before turn 1",
        kind="pre_mutation",
        owner_subject="alice",
    )
    assert ws_snap is not None
    repo_store = CodingRepoSnapshotStore(db_path)
    repo_v1 = repo_store.save_bundle(
        b"repo-v1-tar",
        sha256="repo111",
        file_count=1,
        bot_id=bot.id,
        kind="post_step",
        label="before turn 1",
        owner_subject="alice",
    )
    assert repo_v1 is not None

    time.sleep(0.05)
    # Seed 1 conversation turn after snapshot
    scope_alice = manager._metadata_scope(bot.id, user_id="alice")
    manager.metadata_store.append_message(
        bot_id=bot.id,
        message={"role": "user", "content": "改代码", "id": "m_u1"},
        **scope_alice,
    )
    manager.metadata_store.append_message(
        bot_id=bot.id,
        message={"role": "assistant", "content": "已改完", "id": "m_a1"},
        **scope_alice,
    )
    m_u1_id = manager.get_history(bot.id, user_id="alice")[0]["id"]

    # Rewind with restore_workspace=True stages pending repo restore
    rw = manager.rewind_history(
        bot.id,
        message_id=m_u1_id,
        restore_workspace=True,
        strict_workspace=True,
        user_id="alice",
    )
    assert rw is not None
    assert rw["workspace_restored"] is True
    assert rw.get("repo_snapshot_restored_id") == repo_v1["snapshot_id"]
    assert repo_store.peek_pending_restore(bot.id, owner_subject="alice") == repo_v1["snapshot_id"]

    # Seed message again and fork via HTTP API with a fake live executor
    manager.metadata_store.append_message(
        bot_id=bot.id,
        message={"role": "user", "content": "新思路"},
        **scope_alice,
    )
    manager.metadata_store.append_message(
        bot_id=bot.id,
        message={"role": "assistant", "content": "完成"},
        **scope_alice,
    )
    m_a2_id = manager.get_history(bot.id, user_id="alice")[-1]["id"]

    class _FakeExec:
        def coding_repo_snapshot(self):
            return {
                "ok": True,
                "empty": False,
                "sha256": "fork222",
                "size_bytes": 12,
                "file_count": 2,
                "bundle_bytes": b"repo-fork-v2",
            }

    monkeypatch.setattr(persistent_sandbox_pool, "get_executor", lambda _k: _FakeExec())
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser("alice", frozenset({"admin"}))
    with TestClient(app) as client:
        resp = client.post(
            f"/api/agent/bots/{bot.id}/branches/fork",
            json={"from_message_id": m_a2_id, "name": "实验分支", "capture_workspace": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["repo_snapshot"] is not None
        branch_id = body["branch"]["branch_id"]
        assert body["repo_snapshot"]["sha256"] == "fork222"
        assert repo_store.find_latest_for_branch(bot.id, branch_id, owner_subject="alice") is not None
        assert repo_store.peek_pending_restore(bot.id, owner_subject="alice") == body["repo_snapshot"]["snapshot_id"]


# ---------------------------------------------------------------------------
# 4. Non-blocking coding diff script, terminal API & gateway route
# ---------------------------------------------------------------------------


def test_coding_diff_script_api_and_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Real subprocess run of _CONTAINER_CODING_DIFF_SCRIPT against a temp /work/repo git repo
    fake_work = tmp_path / "work"
    repo_dir = fake_work / "repo"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True)
    (repo_dir / "main.py").write_text("print('old')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo_dir, check=True)
    (repo_dir / "main.py").write_text("print('new')\n", encoding="utf-8")
    (repo_dir / "added.py").write_text("X = 1\n", encoding="utf-8")

    patched_script = _CONTAINER_CODING_DIFF_SCRIPT.replace(
        'os.path.realpath("/work")',
        repr(os.path.realpath(str(fake_work))),
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", patched_script],
        input=json.dumps({"action": "export_patch", "include_untracked": True}).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    diff_out = json.loads(proc.stdout.decode("utf-8"))
    assert diff_out["ok"] is True
    assert diff_out["is_git_repo"] is True
    assert "main.py" in diff_out["modified"]
    assert "added.py" in diff_out["untracked"]
    assert "-print('old')" in diff_out["patch_text"]
    assert "+print('new')" in diff_out["patch_text"]
    assert "added.py" in diff_out["patch_text"]

    # Terminal HTTP API tests (inactive container, active diff, export-patch 403 for viewer)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apis import agent_dependencies, agent_sandbox_terminal
    from core.agent.bot_manager import BotManager
    from core.agent.sandbox import persistent_sandbox_pool
    from core.auth import CurrentUser, current_user

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot(bot_id="coder_ui", name="CoderUI", description="test", base_prompt="hi")
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *a, **kw: SandboxConfig(backend="docker"))
    monkeypatch.setattr(persistent_sandbox_pool, "get_executor", lambda _k: None)

    app = FastAPI()
    app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")
    active_user = {"user": CurrentUser("op", frozenset({"operator"}))}
    app.dependency_overrides[current_user] = lambda: active_user["user"]
    app.dependency_overrides[agent_dependencies.require_bot_access] = lambda: None

    with TestClient(app) as client:
        r_inactive = client.get(f"/api/agent/bots/{bot.id}/sandbox/coding/diff")
        assert r_inactive.status_code == 200
        assert r_inactive.json()["container_active"] is False

        class _FakeDockerExec:
            container_name = "fake-c1"
            docker_bin = "/usr/local/bin/docker"
            docker_env = {}

        monkeypatch.setattr(persistent_sandbox_pool, "get_executor", lambda _k: _FakeDockerExec())
        monkeypatch.setattr(agent_sandbox_terminal, "inspect_container_coding_diff", lambda *a, **kw: diff_out)

        r_active = client.get(f"/api/agent/bots/{bot.id}/sandbox/coding/diff")
        assert r_active.status_code == 200
        assert r_active.json()["container_active"] is True
        assert "main.py" in r_active.json()["modified"]

        r_exp = client.post(
            f"/api/agent/bots/{bot.id}/sandbox/coding/export-patch",
            json={"patch_name": "fix"},
        )
        assert r_exp.status_code == 200
        assert r_exp.json()["filename"] == "fix.patch"
        assert "+print('new')" in r_exp.json()["patch_text"]

        active_user["user"] = CurrentUser("viewer", frozenset({"viewer"}))
        r_ro = client.post(f"/api/agent/bots/{bot.id}/sandbox/coding/export-patch", json={})
        assert r_ro.status_code == 403

    # Gateway /v1/sandbox/sessions/{session_key}/coding/diff auth & 404 checks
    from core.agent.sandbox import gateway as sb_gateway

    gw_app = sb_gateway.create_sandbox_gateway_app(auth_token="gw-tok", config=SandboxConfig(backend="docker"))
    with TestClient(gw_app) as gw_client:
        assert gw_client.get("/v1/sandbox/sessions/s1/coding/diff").status_code == 401
        assert (
            gw_client.get(
                "/v1/sandbox/sessions/s1/coding/diff",
                headers={"Authorization": "Bearer gw-tok"},
            ).status_code
            == 404
        )


def test_ensure_remote_terminal_session_forwards_explicit_template(monkeypatch):
    from core.agent.sandbox import remote_backend

    captured: dict = {}

    class _FakeResp:
        status_code = 200
        content = b'{"container_name":"c1","created":true}'

        def json(self):
            return {"container_name": "c1", "created": True}

    class _FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _FakeResp()

    monkeypatch.setattr(remote_backend.httpx2, "Client", _FakeClient)
    cfg = SandboxConfig(
        backend="remote",
        remote_url="ws://127.0.0.1:9999/v1/sandbox/sessions",
        remote_token="tok-123",
        template="analytics",
    )
    out = remote_backend.ensure_remote_terminal_session(cfg, "bot_1:alice", template="coding")
    assert out["created"] is True
    assert captured["url"].endswith("/v1/sandbox/terminal/ensure")
    assert captured["json"] == {"session_key": "bot_1:alice", "template": "coding"}
    assert captured["headers"] == {"Authorization": "Bearer tok-123"}


def test_derive_terminal_ws_url_and_work_push_template_forwarding(monkeypatch):
    from core.agent.sandbox import remote_backend

    coding_url = remote_backend._derive_terminal_ws_url(
        "ws://127.0.0.1:9999/v1/sandbox/sessions",
        "bot_1:alice",
        rows=30,
        cols=100,
        read_only=False,
        template="coding",
    )
    assert "template=coding" in coding_url

    analytics_url = remote_backend._derive_terminal_ws_url(
        "ws://127.0.0.1:9999/v1/sandbox/sessions",
        "bot_1:alice",
        template="analytics",
    )
    assert "template=" not in analytics_url

    captured: dict = {}

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"ok": True, "pushed_count": 0}

    class _FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _FakeResp()

    monkeypatch.setattr(remote_backend.httpx2, "Client", _FakeClient)
    cfg = SandboxConfig(
        backend="remote",
        remote_url="ws://127.0.0.1:9999/v1/sandbox/sessions",
        remote_token="tok-push",
        template="coding",
    )
    res = remote_backend.push_remote_sandbox_work(cfg, "bot_1:alice", [], ensure=True)
    assert res["ok"] is True
    assert captured["url"].endswith("/v1/sandbox/sessions/bot_1%3Aalice/work/push")
    assert captured["json"]["template"] == "coding"
    assert captured["headers"] == {"Authorization": "Bearer tok-push"}


def test_gateway_terminal_ws_preserves_existing_coding_container():
    import pty

    from fastapi.testclient import TestClient

    from core.agent.sandbox import gateway as sb_gateway
    from core.agent.sandbox.pty_manager import SpawnedPtyHandle

    spawned: list[str] = []
    disposed: list[str] = []
    pty_containers: list[str] = []

    class _AsyncFakeProc:
        def __init__(self):
            self.returncode = None

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

        async def wait(self):
            self.returncode = 0
            return 0

    class _SyncFakeProc:
        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            del timeout
            self.returncode = 0
            return 0

        def send_signal(self, _sig):
            pass

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

    async def _fake_spawner():
        cname = f"fake-coding-{len(spawned) + 1}"
        spawned.append(cname)
        return cname, _AsyncFakeProc(), b'{"kind":"ready"}'

    async def _fake_disposer(cname, _proc):
        disposed.append(cname)

    def _fake_pty_spawner(docker_bin, container_name, *, rows=24, cols=80, env=None):
        del docker_bin, rows, cols, env
        pty_containers.append(container_name)
        master_fd, slave_fd = pty.openpty()
        proc = _SyncFakeProc()

        def _close():
            try:
                os.close(slave_fd)
            except OSError:
                pass

        return SpawnedPtyHandle(
            master_fd=master_fd,
            proc=proc,
            on_resize=lambda _r, _c: None,
            on_close=_close,
        )

    gw_app = sb_gateway.create_sandbox_gateway_app(
        auth_token="gw-tok",
        config=SandboxConfig(backend="docker", template="analytics"),
        warm_pool_size=0,
        container_spawner=_fake_spawner,
        container_disposer=_fake_disposer,
        pty_spawner=_fake_pty_spawner,
    )
    with TestClient(gw_app) as client:
        ens = client.post(
            "/v1/sandbox/terminal/ensure",
            json={"session_key": "coder_1:alice", "template": "coding"},
            headers={"Authorization": "Bearer gw-tok"},
        )
        assert ens.status_code == 200
        body = ens.json()
        assert body["template"] == "coding"
        assert body["created"] is True
        assert body["container_name"] == "fake-coding-1"

        with client.websocket_connect(
            "/v1/sandbox/terminal?session_key=coder_1:alice&rows=24&cols=80",
            headers={"Authorization": "Bearer gw-tok"},
        ) as ws:
            ready = json.loads(ws.receive_text())
            assert ready["type"] == "ready"
            assert ready["container_name"] == "fake-coding-1"

    assert spawned == ["fake-coding-1"]
    assert pty_containers == ["fake-coding-1"]
    assert disposed == ["fake-coding-1"]
