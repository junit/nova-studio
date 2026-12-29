"""Deterministic unit tests for persistent sandbox pool and async background shell."""

from __future__ import annotations

import base64
import queue
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.agent.bot_manager import BotManager
from core.agent.engine import AgentEngine
from core.agent.sandbox import (
    BaseRpcSandboxExecutor,
    PersistentSandboxPool,
    SandboxConfig,
    persistent_sandbox_pool,
    sandbox_config_fingerprint,
)
from core.agent.sandbox.worker import MAX_BG_OUTPUT_BYTES, _SandboxSession
from core.agent.tool_workspace import SandboxShellTool
from core.runtime_context import read_only_mode_scope, untrusted_web_taint_scope


class _InMemoryChannel:
    def send(self, _message: dict[str, Any]) -> None:
        return None


class _FakeRpcExecutor(BaseRpcSandboxExecutor):
    def __init__(self, *, start_alive: bool = False) -> None:
        super().__init__(timeout_seconds=10.0)
        self.alive = start_alive
        self.started = start_alive
        self.closed_calls = 0
        self.sent: list[dict[str, Any]] = []
        self._replies: queue.Queue[dict[str, Any]] = queue.Queue()

    def queue_reply(self, payload: dict[str, Any]) -> None:
        self._replies.put(payload)

    def _start_backend(self) -> None:
        self.started = True
        self.alive = True

    def _is_backend_alive(self) -> bool:
        return self.alive

    def _send_message(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        if message.get("kind") == "init":
            self._replies.put({"kind": "initialized"})

    def _recv_message(self, timeout: float) -> dict[str, Any] | None:
        try:
            return self._replies.get(timeout=min(0.05, max(0.005, timeout)))
        except queue.Empty:
            return None

    def _terminate_backend(self) -> None:
        self.alive = False
        self.closed_calls += 1


def test_worker_background_shell_lifecycle_ring_buffer_and_limits(tmp_path: Path) -> None:
    session = _SandboxSession(_InMemoryChannel())
    session._work_dir = str(tmp_path)

    # 1. Start background job with incremental output + artifact generation
    sync_b64 = base64.b64encode(b"hello-from-sync").decode("ascii")
    started = session.start_bg_shell(
        "echo line1; cat inputs/in.txt > out.txt; echo ''; sleep 0.25; echo line2",
        sync_files=[{"name": "in.txt", "content_b64": sync_b64}],
    )
    assert started["ok"] is True and started["status"] == "running"
    job_id = started["job_id"]

    # Wait for first chunk
    p1 = session.poll_bg_shell(job_id, offset=0, wait_seconds=2.0)
    assert p1["ok"] is True
    assert "line1" in p1["output"]
    off1 = p1["next_offset"]

    # Wait for completion and export generated file
    p2 = session.poll_bg_shell(job_id, offset=off1, wait_seconds=3.0, export_files=["out.txt"])
    assert p2["ok"] is True and p2["status"] == "completed" and p2["exit_code"] == 0
    if "line2" not in p2["output"]:
        # First poll may already have drained everything if execution was quick.
        assert "line2" in p1["output"]
    assert p2.get("exported_files")
    assert base64.b64decode(p2["exported_files"][0]["content_b64"]) == b"hello-from-sync"

    # list_bg_shells reports the finished job
    listed = session.list_bg_shells()
    assert listed["ok"] is True
    assert any(j["job_id"] == job_id and j["status"] == "completed" for j in listed["jobs"])

    # 2. Ring buffer truncation marks truncated=True when offset lags behind dropped_bytes
    big_bytes = MAX_BG_OUTPUT_BYTES + 20_000
    big_job = session.start_bg_shell(f"python3 -c \"print('A' * {big_bytes})\"")
    assert big_job["ok"] is True
    try:
        cursor = 0
        state_poll = session.poll_bg_shell(big_job["job_id"], offset=cursor, wait_seconds=5.0)
        for _ in range(10):
            if state_poll["status"] != "running":
                break
            cursor = state_poll["next_offset"]
            state_poll = session.poll_bg_shell(big_job["job_id"], offset=cursor, wait_seconds=2.0)
        assert state_poll["status"] == "completed", f"unexpected status: {state_poll}"
        big_poll = session.poll_bg_shell(big_job["job_id"], offset=0, wait_seconds=0.0)
        assert big_poll["truncated"] is True
        assert big_poll["next_offset"] >= big_bytes
    finally:
        session.close_all_bg_shells()

    # 3. Concurrency cap (4 running jobs) rejects the 5th, stop_bg_shell terminates process group
    sleepers: list[str] = []
    try:
        for _ in range(4):
            r = session.start_bg_shell("sleep 60")
            assert r["ok"] is True
            sleepers.append(r["job_id"])
        rejected = session.start_bg_shell("sleep 60")
        assert rejected["ok"] is False and "上限" in rejected["error"]

        stopped = session.stop_bg_shell(sleepers[0])
        assert stopped["ok"] is True and stopped["status"] == "killed"
    finally:
        session.close_all_bg_shells()

    final_list = session.list_bg_shells()["jobs"]
    for sid in sleepers:
        entry = next(j for j in final_list if j["job_id"] == sid)
        assert entry["status"] == "killed"


def test_base_rpc_executor_bg_methods_and_pool_detach_lifecycle() -> None:
    ex = _FakeRpcExecutor(start_alive=True)
    ex.tools = {"dummy": lambda: "x"}
    ex.additional_functions = {"helper": lambda: "y"}
    ex._stdout_callback = lambda _t: None
    ex._initialized = True

    ex.queue_reply({"kind": "shell_bg_result", "ok": True, "action": "start_bg", "job_id": "bg_1", "status": "running"})
    assert ex.start_shell_background("sleep 5")["job_id"] == "bg_1"
    assert ex.sent[-1]["kind"] == "shell_bg_start"

    ex.queue_reply({"kind": "shell_bg_result", "ok": True, "action": "poll_bg", "job_id": "bg_1", "output": "ok", "next_offset": 2})
    assert ex.poll_shell_background("bg_1", offset=0, wait_seconds=1.0, export_files=["a.txt"])["next_offset"] == 2
    assert ex.sent[-1]["kind"] == "shell_bg_poll"
    assert ex.sent[-1]["export_files"] == ["a.txt"]

    ex.queue_reply({"kind": "shell_bg_result", "ok": True, "action": "stop_bg", "job_id": "bg_1", "status": "killed"})
    assert ex.stop_shell_background("bg_1")["status"] == "killed"
    assert ex.sent[-1]["kind"] == "shell_bg_stop"

    ex.queue_reply({"kind": "shell_bg_result", "ok": True, "action": "list_bg", "jobs": []})
    assert ex.list_shell_background()["jobs"] == []
    assert ex.sent[-1]["kind"] == "shell_bg_list"

    assert ex.is_reusable() is True
    ex.reconfigure_for_run(max_print_outputs_length=1234, timeout_seconds=99.0)
    assert ex.max_print_outputs_length == 1234 and ex.timeout_seconds == 99.0
    ex.detach_for_pool()
    assert ex.is_reusable() is True
    assert ex.tools == {} and ex.additional_functions == {} and ex._stdout_callback is None
    assert ex._initialized is False


def test_persistent_sandbox_pool_reuse_isolation_concurrency_ttl_and_lru() -> None:
    now = {"t": 100.0}
    created: list[_FakeRpcExecutor] = []

    def _make_alive() -> _FakeRpcExecutor:
        ex = _FakeRpcExecutor(start_alive=True)
        created.append(ex)
        return ex

    pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=2, clock=lambda: now["t"])

    # Acquire & release reuses same alive executor for same session key
    e1, managed1 = pool.acquire("botA:alice", fingerprint="fp1", factory=_make_alive)
    assert managed1 is True
    assert pool.release("botA:alice", e1, keep_alive=True) is True
    e1_again, managed1_again = pool.acquire("botA:alice", fingerprint="fp1", factory=_make_alive)
    assert managed1_again is True and e1_again is e1

    # Concurrent turn on the same session gets a separate ephemeral executor
    e_conc, managed_conc = pool.acquire("botA:alice", fingerprint="fp1", factory=_make_alive)
    assert managed_conc is False and e_conc is not e1
    assert pool.release("botA:alice", e_conc, keep_alive=True) is False
    assert e_conc.alive is False

    # Never-started executor does not stay pooled (doesn't consume slot)
    e_idle_dead, managed_dead = pool.acquire("botDead:alice", fingerprint="fp1", factory=lambda: _FakeRpcExecutor(start_alive=False))
    assert managed_dead is True
    assert pool.release("botDead:alice", e_idle_dead, keep_alive=True) is False
    assert pool.stats()["idle"] == 0

    # Release botA, acquire botB -> LRU max_sessions=2 holds both; acquire botC evicts botA
    assert pool.release("botA:alice", e1, keep_alive=True) is True
    e2, _ = pool.acquire("botB:bob", fingerprint="fp1", factory=_make_alive)
    assert pool.release("botB:bob", e2, keep_alive=True) is True
    e3, _ = pool.acquire("botC:carol", fingerprint="fp1", factory=_make_alive)
    assert e1.alive is False and e2.alive is True and e3.alive is True
    assert pool.release("botC:carol", e3, keep_alive=True) is True

    # Config fingerprint mismatch closes old container and recreates
    e2_new, _ = pool.acquire("botB:bob", fingerprint="fp2", factory=_make_alive)
    assert e2.alive is False and e2_new is not e2
    assert pool.release("botB:bob", e2_new, keep_alive=True) is True

    # TTL expiration prunes idle sessions
    now["t"] += 61.0
    assert pool.prune_idle() == 2
    assert e2_new.alive is False and e3.alive is False

    # close_prefix matches bot_id: prefix
    e4, _ = pool.acquire("botX:u1", fingerprint="fp1", factory=_make_alive)
    pool.release("botX:u1", e4, keep_alive=True)
    e5, _ = pool.acquire("botX:u2", fingerprint="fp1", factory=_make_alive)
    pool.release("botX:u2", e5, keep_alive=True)
    assert pool.close_prefix("botX:") == 2
    assert e4.alive is False and e5.alive is False


def test_engine_clear_sandbox_closes_pooled_session_and_fingerprint_changes(tmp_path: Path) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "pool_eng"))
    bot = mgr.create_bot("pool_bot", "Pool Bot", owner_id="local")
    engine = AgentEngine(mgr)
    key = engine._sandbox_key(bot.id)
    ex = _FakeRpcExecutor(start_alive=True)
    acquired, managed = persistent_sandbox_pool.acquire(key, fingerprint="fp_eng", factory=lambda: ex)
    assert managed is True and acquired is ex
    persistent_sandbox_pool.release(key, ex, keep_alive=True)
    assert ex.alive is True

    engine.clear_sandbox(bot.id)
    assert ex.alive is False

    fp_a = sandbox_config_fingerprint(SandboxConfig(backend="docker", image="img:1"))
    fp_b = sandbox_config_fingerprint(SandboxConfig(backend="docker", image="img:2"))
    assert fp_a != fp_b


def test_sandbox_shell_tool_bg_actions_and_publish_guards() -> None:
    saved_files: list[tuple[str, bytes, bool]] = []
    fake_files = SimpleNamespace(
        save_file=lambda name, raw, publish=True: (
            saved_files.append((name, raw, publish)),
            {"name": name, "saved_name": name},
        )[1]
    )
    fake_exec = SimpleNamespace(
        execute_shell=lambda cmd, **_kw: {"ok": True, "exit_code": 0, "output": f"ran:{cmd}", "work_files": []},
        start_shell_background=lambda cmd, sync_files=None: {"ok": True, "action": "start_bg", "job_id": "bg_t1", "cmd": cmd},
        poll_shell_background=lambda job_id, offset=0, wait_seconds=0.0, export_files=None: {
            "ok": True,
            "action": "poll_bg",
            "job_id": job_id,
            "status": "completed",
            "output": "done",
            "next_offset": 4,
            "exported_files": [
                {"name": "res.txt", "content_b64": base64.b64encode(b"bg-data").decode("ascii")}
            ] if export_files else [],
        },
        stop_shell_background=lambda job_id: {"ok": True, "action": "stop_bg", "job_id": job_id, "status": "killed"},
        list_shell_background=lambda: {"ok": True, "action": "list_bg", "jobs": [{"job_id": "bg_t1"}]},
    )

    tool = SandboxShellTool("b1", SimpleNamespace(), executor_getter=lambda: fake_exec, generated_files=fake_files)

    # Backward-compatible positional run
    assert tool.forward("echo hi")["output"] == "ran:echo hi"
    # BG lifecycle
    assert tool.forward("sleep 10", action="start_bg")["job_id"] == "bg_t1"
    assert tool.forward(action="list_bg")["jobs"] == [{"job_id": "bg_t1"}]
    polled = tool.forward(action="poll_bg", job_id="bg_t1", publish_files=["res.txt"])
    assert polled["published_files"] == [{"name": "res.txt", "saved_name": "res.txt"}]
    assert "exported_files" not in polled
    assert saved_files == [("res.txt", b"bg-data", True)]
    assert tool.forward(action="stop_bg", job_id="bg_t1")["status"] == "killed"

    # Security guards apply to poll_bg(publish_files=...)
    with read_only_mode_scope(True):
        ro = tool.forward(action="poll_bg", job_id="bg_t1", publish_files=["res.txt"])
        assert ro["success"] is False
    from core.runtime_context import mark_untrusted_web_tainted

    with untrusted_web_taint_scope():
        mark_untrusted_web_tainted()
        tainted = tool.forward(action="poll_bg", job_id="bg_t1", publish_files=["res.txt"])
        assert tainted["blocked"] is True and tainted["taint_blocked"] is True

    # Missing session executor rejects bg actions instead of spinning an ephemeral container
    no_exec_tool = SandboxShellTool("b1", SimpleNamespace(), executor_getter=lambda: None, generated_files=fake_files)
    res_missing = no_exec_tool.forward("sleep 5", action="start_bg")
    assert res_missing["ok"] is False and "会话沙箱" in res_missing["error"]


# ---------------------------------------------------------------------------
# Multi-instance stateless remote sandbox gateway tests (zero Docker needed)
# ---------------------------------------------------------------------------


def _make_worker_spawner_and_disposer(tmp_path: Path):
    import asyncio
    import os
    import struct
    import subprocess
    import sys
    from contextlib import suppress

    from core.agent.sandbox.protocol import MAX_IPC_BYTES, unpack_payload

    counter = {"n": 0}
    disposed: list[str] = []
    live_procs: dict[str, asyncio.subprocess.Process] = {}

    async def spawner():
        counter["n"] += 1
        idx = counter["n"]
        name = f"fake-ctr-{idx}"
        work_dir = tmp_path / f"work_{idx}"
        work_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["NOVA_STUDIO_SANDBOX_WORK_DIR"] = str(work_dir)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "core.agent.sandbox.worker",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        header = await asyncio.wait_for(proc.stdout.readexactly(4), timeout=10.0)
        size = struct.unpack("!I", header)[0]
        assert size <= MAX_IPC_BYTES
        ready_payload = await asyncio.wait_for(proc.stdout.readexactly(size), timeout=10.0)
        assert unpack_payload(ready_payload).get("kind") == "ready"
        live_procs[name] = proc
        return name, proc, ready_payload

    async def disposer(name: str, proc: asyncio.subprocess.Process | None) -> None:
        disposed.append(name)
        live_procs.pop(name, None)
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError, Exception):
                proc.kill()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=3.0)

    return spawner, disposer, disposed, live_procs


def _ws_rpc(ws, payload: dict[str, Any]) -> dict[str, Any]:
    from core.agent.executor_transport import decode_message, encode_message
    from core.agent.sandbox.protocol import MAX_IPC_BYTES

    ws.send_bytes(encode_message(payload, MAX_IPC_BYTES))
    return decode_message(ws.receive_bytes(), MAX_IPC_BYTES)


def _ws_init(ws) -> None:
    from core.agent.executor_transport import decode_message
    from core.agent.sandbox.protocol import MAX_IPC_BYTES

    ready = decode_message(ws.receive_bytes(), MAX_IPC_BYTES)
    assert ready.get("kind") == "ready"
    ack = _ws_rpc(ws, {"kind": "init", "tool_names": [], "function_names": []})
    assert ack.get("kind") == "initialized"


def _ws_detach(ws: Any) -> None:
    from contextlib import suppress
    from starlette.websockets import WebSocketDisconnect

    from core.agent.executor_transport import encode_message
    from core.agent.sandbox.protocol import MAX_IPC_BYTES

    ws.send_bytes(encode_message({"kind": "detach"}, MAX_IPC_BYTES))
    with suppress(WebSocketDisconnect):
        while True:
            ws.receive_bytes()


def test_gateway_multi_instance_attach_detach_state_files_bg_shell_and_isolation(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from core.agent.executor_transport import encode_message
    from core.agent.sandbox.gateway import create_sandbox_gateway_app
    from core.agent.sandbox.protocol import MAX_IPC_BYTES

    spawner, disposer, disposed, _live = _make_worker_spawner_and_disposer(tmp_path)
    token = "gw-secret-token"
    headers = {"Authorization": f"Bearer {token}"}
    app = create_sandbox_gateway_app(
        auth_token=token,
        max_sessions=4,
        session_idle_ttl_seconds=60.0,
        container_spawner=spawner,
        container_disposer=disposer,
    )

    with TestClient(app) as client:
        # 1. Pod A starts persistent session, sets Python state, writes /work/note.txt, starts bg job, detaches
        with client.websocket_connect(
            "/v1/sandbox/sessions?session_key=bot1%3Aalice&persistent=1",
            headers=headers,
        ) as ws_a:
            _ws_init(ws_a)
            res = _ws_rpc(ws_a, {"kind": "execute", "code": "counter = 41\ncounter + 1"})
            assert res["kind"] == "result" and res["output"] == 42

            sh = _ws_rpc(ws_a, {"kind": "execute_shell", "command": "printf 'from-pod-a' > note.txt"})
            assert sh["ok"] is True

            bg = _ws_rpc(ws_a, {"kind": "shell_bg_start", "command": "sleep 30"})
            assert bg["ok"] is True
            bg_job_id = bg["job_id"]

            _ws_detach(ws_a)

        health = client.get("/healthz").json()
        assert health["persistent_sessions"] == {"total": 1, "attached": 0, "idle": 1}

        # 2. Pod B reattaches to same session_key -> state, file, and bg job all persist!
        with client.websocket_connect(
            "/v1/sandbox/sessions?session_key=bot1%3Aalice&persistent=1",
            headers=headers,
        ) as ws_b:
            _ws_init(ws_b)
            res_b = _ws_rpc(ws_b, {"kind": "execute", "code": "counter"})
            assert res_b["kind"] == "result" and res_b["output"] == 41

            sh_b = _ws_rpc(ws_b, {"kind": "execute_shell", "command": "cat note.txt"})
            assert sh_b["ok"] is True and sh_b["output"] == "from-pod-a"

            listed = _ws_rpc(ws_b, {"kind": "shell_bg_list"})
            assert any(j["job_id"] == bg_job_id and j["status"] == "running" for j in listed["jobs"])
            stopped = _ws_rpc(ws_b, {"kind": "shell_bg_stop", "job_id": bg_job_id})
            assert stopped["ok"] is True and stopped["status"] == "killed"

            # 3. Concurrent Pod C on same session_key gets an isolated ephemeral worker
            with client.websocket_connect(
                "/v1/sandbox/sessions?session_key=bot1%3Aalice&persistent=1",
                headers=headers,
            ) as ws_c:
                _ws_init(ws_c)
                res_c = _ws_rpc(ws_c, {"kind": "execute", "code": "'counter' in globals()"})
                assert res_c["kind"] == "result" and res_c["output"] is False

            # 4. Different user/bot session is isolated
            with client.websocket_connect(
                "/v1/sandbox/sessions?session_key=bot2%3Abob&persistent=1",
                headers=headers,
            ) as ws_bob:
                _ws_init(ws_bob)
                res_bob = _ws_rpc(ws_bob, {"kind": "execute", "code": "'counter' in globals()"})
                assert res_bob["kind"] == "result" and res_bob["output"] is False
                _ws_detach(ws_bob)

            _ws_detach(ws_b)

        # 5. Auth-protected DELETE endpoints destroy matching remote session(s)
        assert client.delete("/v1/sandbox/sessions/bot1%3Aalice").status_code == 401
        del_one = client.delete("/v1/sandbox/sessions/bot1%3Aalice", headers=headers)
        assert del_one.status_code == 200 and del_one.json()["deleted"] is True

        # Reconnecting after DELETE yields a brand-new clean worker
        with client.websocket_connect(
            "/v1/sandbox/sessions?session_key=bot1%3Aalice&persistent=1",
            headers=headers,
        ) as ws_fresh:
            _ws_init(ws_fresh)
            res_fresh = _ws_rpc(ws_fresh, {"kind": "execute", "code": "'counter' in globals()"})
            assert res_fresh["kind"] == "result" and res_fresh["output"] is False
            _ws_detach(ws_fresh)

        # Unexpected disconnect WITHOUT detach disposes the container instead of parking dirty state
        with client.websocket_connect(
            "/v1/sandbox/sessions?session_key=bot1%3Acrash&persistent=1",
            headers=headers,
        ) as ws_crash:
            _ws_init(ws_crash)
            _ws_rpc(ws_crash, {"kind": "execute", "code": "dirty = 1"})
        assert "bot1:crash" not in client.get("/healthz").text

        del_prefix = client.delete("/v1/sandbox/sessions", params={"prefix": "bot1:"}, headers=headers)
        assert del_prefix.status_code == 200 and del_prefix.json()["deleted_count"] == 1
        assert client.get("/healthz").json()["persistent_sessions"] == {"total": 1, "attached": 0, "idle": 1}
        del_bob = client.delete("/v1/sandbox/sessions/bot2%3Abob", headers=headers)
        assert del_bob.status_code == 200 and del_bob.json()["deleted"] is True
        assert client.get("/healthz").json()["persistent_sessions"] == {"total": 0, "attached": 0, "idle": 0}

    assert len(disposed) >= 5


def test_gateway_persistent_session_idle_ttl_and_lru_eviction(tmp_path: Path) -> None:
    import time

    from fastapi.testclient import TestClient

    from core.agent.executor_transport import encode_message
    from core.agent.sandbox.gateway import create_sandbox_gateway_app
    from core.agent.sandbox.protocol import MAX_IPC_BYTES

    spawner, disposer, disposed, _live = _make_worker_spawner_and_disposer(tmp_path)
    app = create_sandbox_gateway_app(
        auth_token=None,
        max_sessions=2,
        session_idle_ttl_seconds=1.5,
        container_spawner=spawner,
        container_disposer=disposer,
    )

    with TestClient(app) as client:
        for key in ("s1", "s2"):
            with client.websocket_connect(f"/v1/sandbox/sessions?session_key={key}&persistent=1") as ws:
                _ws_init(ws)
                _ws_detach(ws)
        assert client.get("/healthz").json()["persistent_sessions"]["idle"] == 2

        # Opening s3 evicts LRU idle session s1
        with client.websocket_connect("/v1/sandbox/sessions?session_key=s3&persistent=1") as ws:
            _ws_init(ws)
            _ws_detach(ws)
        assert len(disposed) == 1
        assert client.get("/healthz").json()["persistent_sessions"]["total"] == 2

        # Idle TTL reaps remaining sessions
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if client.get("/healthz").json()["persistent_sessions"]["total"] == 0:
                break
            time.sleep(0.05)
        assert client.get("/healthz").json()["persistent_sessions"]["total"] == 0


def test_remote_backend_url_detach_and_engine_remote_clear_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.agent.sandbox.remote_backend import (
        RemoteSandboxExecutor,
        _build_remote_ws_url,
        _derive_remote_http_base,
    )

    assert (
        _build_remote_ws_url(
            "wss://gw.example.com/proxy/v1/sandbox/sessions",
            session_key="bot1:alice",
            persistent_session=True,
        )
        == "wss://gw.example.com/proxy/v1/sandbox/sessions?session_key=bot1%3Aalice&persistent=1"
    )
    assert (
        _derive_remote_http_base("wss://gw.example.com/proxy/v1/sandbox/sessions")
        == "https://gw.example.com/proxy"
    )

    sent_frames: list[dict[str, Any]] = []
    closed = {"ws": False}
    ex = RemoteSandboxExecutor(
        config=SandboxConfig(backend="remote", remote_url="ws://127.0.0.1:9999/v1/sandbox/sessions"),
        session_key="bot1:alice",
        persistent_session=True,
    )
    ex._ws = SimpleNamespace(close=lambda: closed.__setitem__("ws", True))
    ex._send_message = lambda msg: sent_frames.append(msg)  # type: ignore[method-assign]
    assert ex.detach_remote() is True
    assert sent_frames == [{"kind": "detach"}]
    assert closed["ws"] is True and ex._closed is True

    # AgentEngine.clear_sandbox / clear_bot_sandboxes notify remote gateway when backend == "remote"
    calls: list[tuple[str, str]] = []
    remote_cfg = SandboxConfig(
        backend="remote",
        remote_url="ws://127.0.0.1:9999/v1/sandbox/sessions",
        remote_token="tok",
    )
    monkeypatch.setattr("core.agent.sandbox.load_sandbox_config", lambda: remote_cfg)
    monkeypatch.setattr(
        "core.agent.sandbox.close_remote_sandbox_session",
        lambda _cfg, key: (calls.append(("session", key)), True)[1],
    )
    monkeypatch.setattr(
        "core.agent.sandbox.close_remote_sandbox_prefix",
        lambda _cfg, pref: (calls.append(("prefix", pref)), 1)[1],
    )
    mgr = BotManager(data_dir=str(tmp_path / "remote_clear"))
    bot = mgr.create_bot("rem_bot", "Remote Bot", owner_id="local")
    engine = AgentEngine(mgr)
    engine.clear_sandbox(bot.id)
    engine.clear_bot_sandboxes(bot.id)
    assert ("session", engine._sandbox_key(bot.id)) in calls
    assert ("prefix", f"{bot.id}:") in calls


def test_multi_gateway_hrw_sharding_failover_fanout_and_health_aggregation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import json
    from contextlib import nullcontext

    from core.agent.sandbox.remote_backend import (
        RemoteSandboxExecutor,
        close_remote_sandbox_prefix,
        close_remote_sandbox_session,
        parse_remote_sandbox_urls,
        select_remote_gateway_urls,
    )
    from core.agent.sandbox.settings import _derive_gateway_health_url, probe_sandbox_status

    raw = " ws://gw1:8765/v1/sandbox/sessions , ws://gw2:8765/v1/sandbox/sessions, , ws://gw1:8765/v1/sandbox/sessions "
    urls = parse_remote_sandbox_urls(raw)
    assert urls == (
        "ws://gw1:8765/v1/sandbox/sessions",
        "ws://gw2:8765/v1/sandbox/sessions",
    )
    assert (
        _derive_gateway_health_url("wss://gw.example.com/subpath/v1/sandbox/sessions")
        == "https://gw.example.com/subpath/healthz"
    )

    # Deterministic HRW sharding stability when adding a 3rd gateway
    raw_two = "ws://gw1:8765/v1/sandbox/sessions,ws://gw2:8765/v1/sandbox/sessions"
    raw_three = f"{raw_two},ws://gw3:8765/v1/sandbox/sessions"
    keys = [f"bot_{i}:user_{i % 5}" for i in range(120)]
    for k in keys:
        assert select_remote_gateway_urls(raw_two, session_key=k) == select_remote_gateway_urls(raw_two, session_key=k)
    kept = sum(
        1
        for k in keys
        if select_remote_gateway_urls(raw_two, session_key=k)[0]
        == select_remote_gateway_urls(raw_three, session_key=k)[0]
    )
    assert 55 <= kept <= 105

    # Ephemeral sessions preserve all candidates for failover
    eph_order = select_remote_gateway_urls(raw_three, session_key=None)
    assert set(eph_order) == set(parse_remote_sandbox_urls(raw_three))

    # RemoteSandboxExecutor routes persistent session to HRW primary and fails over to secondary
    expected_order = select_remote_gateway_urls(raw_two, session_key="botA:alice")
    attempted_ws: list[str] = []
    fake_ws = SimpleNamespace(close=lambda: None)

    def _fake_ws_connect(url: str, **_kwargs: Any):
        attempted_ws.append(url)
        if len(attempted_ws) == 1:
            raise ConnectionRefusedError("primary down")
        return nullcontext(fake_ws)

    monkeypatch.setattr("core.agent.sandbox.remote_backend.ws_connect", _fake_ws_connect)
    ex = RemoteSandboxExecutor(
        config=SandboxConfig(backend="remote", remote_url=raw_two, remote_token="secret"),
        session_key="botA:alice",
        persistent_session=True,
    )
    ex._start_backend()
    assert len(attempted_ws) == 2
    assert attempted_ws[0].startswith(expected_order[0])
    assert attempted_ws[1].startswith(expected_order[1])
    assert ex._connected_remote_url == expected_order[1]
    ex.close()
    assert ex._connected_remote_url == ""

    # DELETE fan-out across all gateways (tolerating one gateway error)
    seen_deletes: list[tuple[str, str]] = []

    class _FakeDeleteClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

        def delete(self, url: str, headers: dict[str, str] | None = None):
            del headers
            seen_deletes.append(("DELETE", url))
            if "gw1:8765" in url and "prefix=" not in url:
                raise OSError("gw1 unreachable")
            body = {"deleted_count": 2 if "gw1" in url else 3} if "prefix=" in url else {"deleted": True}
            return SimpleNamespace(content=json.dumps(body).encode("utf-8"), json=lambda b=body: b)

    monkeypatch.setattr("core.agent.sandbox.remote_backend.httpx2.Client", _FakeDeleteClient)
    cfg_multi = SandboxConfig(backend="remote", remote_url=raw_two, remote_token="tok")
    assert close_remote_sandbox_session(cfg_multi, "botA:alice") is True
    assert close_remote_sandbox_prefix(cfg_multi, "botA:") == 5
    assert len(seen_deletes) == 4

    # probe_sandbox_status aggregation: healthy / degraded / unavailable
    monkeypatch.setattr("core.agent.sandbox.settings.load_sandbox_config", lambda: cfg_multi)
    monkeypatch.setattr("core.agent.sandbox.settings.validate_docker_runtime_policy", lambda _cfg: None)
    health_state = {"gw1": True, "gw2": True}

    class _FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

        def get(self, url: str):
            if "gw1" in url and health_state["gw1"]:
                return SimpleNamespace(
                    json=lambda: {
                        "status": "ok",
                        "image": "img:1",
                        "runtime": "runsc",
                        "warm_pool_size": 2,
                        "warm_pool_ready": 1,
                        "persistent_sessions": {"total": 3, "attached": 1, "idle": 2},
                        "preimport": ["pandas"],
                    }
                )
            if "gw2" in url and health_state["gw2"]:
                return SimpleNamespace(
                    json=lambda: {
                        "status": "ok",
                        "image": "img:1",
                        "runtime": "runsc",
                        "warm_pool_size": 3,
                        "warm_pool_ready": 2,
                        "persistent_sessions": {"total": 1, "attached": 0, "idle": 1},
                        "preimport": ["pandas"],
                    }
                )
            raise OSError("gateway down")

    monkeypatch.setattr("core.agent.sandbox.settings.httpx2.Client", _FakeClient)
    st_ok = probe_sandbox_status(None, run_smoke_test=False)
    assert st_ok["health"]["status"] == "healthy"
    assert st_ok["health"]["gateway_count"] == 2
    assert st_ok["health"]["healthy_gateway_count"] == 2
    assert st_ok["health"]["gateway_health"]["warm_pool_size"] == 5
    assert st_ok["health"]["gateway_health"]["warm_pool_ready"] == 3
    assert st_ok["deployment"]["remote_urls"] == list(parse_remote_sandbox_urls(raw_two))

    health_state["gw2"] = False
    st_deg = probe_sandbox_status(None, run_smoke_test=False)
    assert st_deg["health"]["status"] == "degraded"
    assert st_deg["health"]["gateway_reachable"] is True
    assert st_deg["health"]["healthy_gateway_count"] == 1

    health_state["gw1"] = False
    st_down = probe_sandbox_status(None, run_smoke_test=False)
    assert st_down["health"]["status"] == "unavailable"
    assert st_down["health"]["gateway_reachable"] is False
    assert st_down["health"]["healthy_gateway_count"] == 0
