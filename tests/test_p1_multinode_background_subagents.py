"""Milestone A (P1-5) tests: multi-node PG-safe background subagent coordination.

Covers lease-aware rolling-restart reconciliation, schema migration, cross-node
cancel/steer/wait via db_pubsub, cross-node parent follow_up command delivery,
waiting_delegation checkpoint wake-up on the last subagent completion, parent
final-answer hold guard, and HITL approval passthrough with PermissionRulesetHook.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent import engine as engine_mod
from core.agent.checkpoint_store import (
    ResumeAction,
    StepCheckpointStore,
    reset_checkpoint_schema_cache,
)
from core.agent.collab import background as bg_mod
from core.agent.collab.background import (
    BackgroundSubagentManager,
    BackgroundSubagentStore,
    build_pending_background_subagents_check,
    reset_background_subagent_schema_cache,
)
from core.agent.durable_approvals import SqliteDurableApprovalStore
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.models import BotConfig
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.tool_base import BaseTool
from core.agent.permission_policy import save_permission_policy
from core.agent.run_state_store import AgentRunStateStore, reset_run_state_schema_cache
from core.agent.tools import CheckSubagentTool
from core.auth import CurrentUser, current_user
from core.persistence import open_database
from core.runtime_context import runtime_user_id


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "p1_multinode_bg.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_background_subagent_schema_cache()
    reset_run_state_schema_cache()
    reset_checkpoint_schema_cache()
    return str(db_file)


class _RecordingWriteTool(BaseTool):
    name = "write_note"
    description = "Write a note"
    inputs = {"content": {"type": "string", "description": "text"}}
    output_type = "string"
    concurrent_safe = False
    mutates_state = True

    def __init__(self, on_call: Any = None) -> None:
        super().__init__()
        self.calls: list[str] = []
        self._on_call = on_call

    def forward(self, content: str) -> str:
        if callable(self._on_call):
            self._on_call(content)
        self.calls.append(content)
        return f"wrote:{content}"


def test_reconcile_protects_live_remote_peer_and_migrates_legacy_schema(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE agent_background_subagents (
            job_id TEXT PRIMARY KEY,
            parent_bot_id TEXT NOT NULL,
            parent_run_id TEXT NOT NULL DEFAULT '',
            target_bot_id TEXT NOT NULL,
            role_name TEXT NOT NULL DEFAULT '',
            is_ephemeral INTEGER NOT NULL DEFAULT 0,
            task TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            child_status TEXT NOT NULL DEFAULT '',
            delegation_id TEXT NOT NULL DEFAULT '',
            result_text TEXT NOT NULL DEFAULT '',
            parsed_output_json TEXT NOT NULL DEFAULT '',
            artifacts_json TEXT NOT NULL DEFAULT '[]',
            token_usage_json TEXT NOT NULL DEFAULT '{}',
            error_message TEXT NOT NULL DEFAULT '',
            issuer TEXT NOT NULL DEFAULT '',
            tenant_id TEXT NOT NULL DEFAULT '',
            owner_subject TEXT NOT NULL DEFAULT 'local',
            created_at DOUBLE PRECISION NOT NULL,
            started_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            finished_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            updated_at DOUBLE PRECISION NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()
    reset_background_subagent_schema_cache()

    db_path = str(db_file)
    store = BackgroundSubagentStore(db_path)
    live_job = store.create_job(
        parent_bot_id="lead",
        target_bot_id="worker",
        role_name="活节点任务",
        task="keep alive",
        worker_id="node-A",
        owner_subject="alice",
    )
    store.mark_running(live_job["job_id"], worker_id="node-A")

    dead_job = store.create_job(
        parent_bot_id="lead",
        target_bot_id="worker",
        role_name="失联节点任务",
        task="expired",
        worker_id="node-DEAD",
        owner_subject="alice",
    )
    store.mark_running(dead_job["job_id"], worker_id="node-DEAD")
    own_job = store.create_job(
        parent_bot_id="lead",
        target_bot_id="worker",
        role_name="本节点任务",
        task="skip self",
        worker_id="node-B",
        owner_subject="alice",
    )
    store.mark_running(own_job["job_id"], worker_id="node-B")

    # Age node-DEAD beyond 45s TTL while node-A remains fresh
    old_ts = time.time() - 120.0
    raw = open_database(db_path)
    try:
        raw.execute(
            "UPDATE agent_background_subagents SET heartbeat_at = ?, updated_at = ? WHERE job_id = ?",
            (old_ts, old_ts, dead_job["job_id"]),
        )
        raw.commit()
    finally:
        raw.close()

    reconciled = store.reconcile_orphaned_on_startup(
        current_worker_id="node-B",
        stale_seconds=45.0,
    )
    assert reconciled == 1
    assert store.get_job(live_job["job_id"], owner_subject="alice")["status"] == "running"
    assert store.get_job(own_job["job_id"], owner_subject="alice")["status"] == "running"
    assert store.get_job(dead_job["job_id"], owner_subject="alice")["status"] == "interrupted"

    # Under PG mode, omitting stale_seconds still enforces the 45s TTL guard
    observed_stale: list[float | None] = []
    with monkeypatch.context() as m:
        m.setattr(bg_mod, "is_postgres_url", lambda _p: True)
        m.setattr(
            store,
            "_reconcile_interrupted",
            lambda *, reason, current_worker_id, stale_seconds: (observed_stale.append(stale_seconds), 0)[1],
        )
        assert store.reconcile_orphaned_on_startup(current_worker_id="node-C") == 0
    assert observed_stale == [bg_mod.SUBAGENT_HEARTBEAT_TTL_SECONDS]
    assert store.get_job(live_job["job_id"], owner_subject="alice")["status"] == "running"


def test_cross_node_cancel_terminates_remote_worker_thread(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    mgr_a = BackgroundSubagentManager(worker_id="node-A", heartbeat_interval_seconds=0.1)
    mgr_b = BackgroundSubagentManager(worker_id="node-B", heartbeat_interval_seconds=0.1)

    started = threading.Event()
    terminated = threading.Event()
    finished = threading.Event()

    eng = MagicMock()
    eng.manager = MagicMock()
    eng.manager.get_bot.return_value = SimpleNamespace(name="阻塞研究员")

    def _blocking_exec(**_kw):
        term_ctx = engine_mod._active_child_terminators_var.get()
        assert term_ctx is not None
        with term_ctx[0]:
            term_ctx[1].append(terminated.set)
        started.set()
        try:
            terminated.wait(timeout=5.0)
            if term_ctx[2].is_set():
                raise RuntimeError("协同任务已取消")
            return {"result": "should_not_finish"}
        finally:
            finished.set()

    eng.execute_subtask.side_effect = _blocking_exec
    job = mgr_a.spawn(
        db_path=db_path,
        engine=eng,
        caller_bot_id="lead",
        target_bot_id="researcher",
        task="long task",
        owner_subject="alice",
        notify_on_complete=False,
    )
    assert started.wait(timeout=2.0)

    # Node B does not hold the job in memory; cancel must route via command queue + pubsub
    assert job["job_id"] not in mgr_b._live_jobs
    assert mgr_b.cancel_job(db_path, job["job_id"], owner_subject="alice") is True
    assert terminated.wait(timeout=3.0)
    assert finished.wait(timeout=3.0)
    assert mgr_b.get_job(db_path, job["job_id"], owner_subject="alice")["status"] == "cancelled"


def test_cross_node_steer_wait_tool_and_http_route(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    mgr_a = BackgroundSubagentManager(worker_id="node-A", heartbeat_interval_seconds=0.1)
    mgr_b = BackgroundSubagentManager(worker_id="node-B", heartbeat_interval_seconds=0.1)

    tool_entered = threading.Event()
    allow_tool_exit = threading.Event()
    seen_messages: list[list[dict[str, Any]]] = []

    class _SteerableModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self) -> None:
            self.step = 0

        def generate_native_stream(self, messages, **_kw):
            seen_messages.append(list(messages))
            self.step += 1
            if self.step == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="c1",
                            name="write_note",
                            arguments='{"content":"draft"}',
                        )
                    ],
                    finish_reason="tool_calls",
                )
            else:
                yield NativeStreamDelta(content="已按纠偏指令输出 JSON 表格", finish_reason="stop")

    eng = MagicMock()
    eng.manager = MagicMock()
    eng.manager.get_bot.return_value = SimpleNamespace(name="分析子助手")

    def _run_real_agent(**kwargs):
        steer_drainer = kwargs.get("steer_drainer")
        assert callable(steer_drainer)
        tool = _RecordingWriteTool(
            on_call=lambda _c: (tool_entered.set(), allow_tool_exit.wait(timeout=5.0))
        )
        agent = NativeToolCallingAgent(
            tools=[tool],
            model=_SteerableModel(),
            max_steps=4,
            stream_outputs=True,
            steer_drainer=steer_drainer,
        )
        ans = agent.run("初始任务")
        return {
            "child_status": "completed",
            "result": str(ans),
            "parsed_output": {"steered": True},
        }

    eng.execute_subtask.side_effect = _run_real_agent
    job = mgr_a.spawn(
        db_path=db_path,
        engine=eng,
        caller_bot_id="lead",
        target_bot_id="analyst",
        task="初始任务",
        owner_subject="alice",
        notify_on_complete=False,
    )
    jid = job["job_id"]
    assert tool_entered.wait(timeout=2.0)

    # Node B steers and also tests HTTP steer route + CheckSubagentTool steer
    bot_mgr = MagicMock()
    bot_mgr.metadata_store = SimpleNamespace(path=db_path)
    bot_mgr.get_bot.return_value = BotConfig(
        id="lead", name="主助手", base_prompt="sys", owner_id="alice", visibility="private"
    )
    bot_mgr.bot_scope_matches.return_value = True
    import core.agent.collab as collab_pkg

    monkeypatch.setattr(agent_dependencies, "bot_manager", bot_mgr)
    monkeypatch.setattr(bg_mod, "background_subagent_manager", mgr_b)
    monkeypatch.setattr(collab_pkg, "background_subagent_manager", mgr_b)

    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(subject="alice", roles=(), claims={})
    client = TestClient(app)

    assert client.post("/api/agent/bots/lead/subagents/missing/steer", json={"message": "hi"}).status_code == 404
    assert client.post("/api/agent/bots/other_bot/subagents/" + jid + "/steer", json={"message": "hi"}).status_code == 404
    steer_resp = client.post(
        f"/api/agent/bots/lead/subagents/{jid}/steer",
        json={"message": "改用 JSON 表格总结"},
    )
    assert steer_resp.status_code == 200 and steer_resp.json()["steered"] is True

    check_tool = CheckSubagentTool("lead", bot_mgr)
    tok = runtime_user_id.set("alice")
    try:
        tool_steer = json.loads(
            check_tool.forward(action="steer", job_id=jid, message="补充统计 P99")
        )
        assert tool_steer["ok"] is True and tool_steer["steered"] is True
    finally:
        runtime_user_id.reset(tok)

    # Give node-A watcher a brief window to claim the cross-node steer commands before tool finishes
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        live = mgr_a._live_jobs.get(jid)
        if live is not None and len(live.steer_queue) >= 2:
            break
        time.sleep(0.02)
    allow_tool_exit.set()

    # Node B waits across nodes via CHANNEL_SUBAGENT_EVENTS
    waited = mgr_b.wait_for_job(db_path, jid, timeout_seconds=5.0, owner_subject="alice")
    assert waited is not None and waited["status"] == "completed"
    assert waited["parsed_output"] == {"steered": True}
    assert len(seen_messages) >= 2
    step2_blob = json.dumps(seen_messages[1], ensure_ascii=False)
    assert "改用 JSON 表格总结" in step2_blob
    assert "补充统计 P99" in step2_blob

    # Terminal job rejects new steer with 409
    assert client.post(f"/api/agent/bots/lead/subagents/{jid}/steer", json={"message": "too late"}).status_code == 409


def test_cross_node_parent_notify_and_waiting_delegation_checkpoint_wake(tmp_path: Path, monkeypatch) -> None:
    from core.agent.auto_resume_scheduler import auto_resume_scheduler

    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        auto_resume_scheduler,
        "schedule_for_checkpoint",
        lambda _db, ckpt, **_kw: (scheduled.append(dict(ckpt)), True)[1],
    )
    db_path = _make_db(tmp_path)
    run_store = AgentRunStateStore(db_path)
    parent_rid = "run_parent_node_b"
    run_store.register_run(
        run_id=parent_rid,
        bot_id="lead",
        run_key="lead:alice",
        issuer="",
        tenant_id="",
        user_id="alice",
        worker_id="node-B",
        user_message="汇总两个后台子任务",
        snapshot={"status": "running"},
        start_time=time.time(),
    )

    ckpt_store = StepCheckpointStore(db_path)
    ckpt_store.save_checkpoint(
        run_id=parent_rid,
        bot_id="lead",
        step_number=2,
        boundary_kind="waiting_delegation",
        resume_action=ResumeAction.HANDOFF,
        owner_subject="alice",
        state={"task_prompt": "汇总"},
    )

    mgr_a = BackgroundSubagentManager(worker_id="node-A", heartbeat_interval_seconds=0.1)
    remote_rm = MagicMock()
    remote_rm.get_active_run.return_value = None
    remote_rm.follow_up_run = None

    gate1 = threading.Event()
    gate2 = threading.Event()
    eng = MagicMock()
    eng.manager = MagicMock()
    eng.manager.get_bot.return_value = SimpleNamespace(name="数据子助手")

    def _exec_by_task(**kwargs):
        if kwargs["task"] == "t1":
            gate1.wait(timeout=5.0)
            return {"result": "R1"}
        gate2.wait(timeout=5.0)
        return {"result": "R2"}

    eng.execute_subtask.side_effect = _exec_by_task

    j1 = mgr_a.spawn(
        db_path=db_path,
        engine=eng,
        caller_bot_id="lead",
        target_bot_id="worker",
        task="t1",
        owner_subject="alice",
        parent_run_id=parent_rid,
        run_manager=remote_rm,
    )
    j2 = mgr_a.spawn(
        db_path=db_path,
        engine=eng,
        caller_bot_id="lead",
        target_bot_id="worker",
        task="t2",
        owner_subject="alice",
        parent_run_id=parent_rid,
        run_manager=remote_rm,
    )

    # First subagent finishes -> parent follow_up enqueued, checkpoint stays HANDOFF
    gate1.set()
    assert mgr_a.wait_for_job(db_path, j1["job_id"], timeout_seconds=5.0, owner_subject="alice")["status"] == "completed"
    mid_ckpt = ckpt_store.get_latest(parent_rid, owner_subject="alice")
    assert mid_ckpt is not None and mid_ckpt["resume_action"] == ResumeAction.HANDOFF

    # Second (last) subagent finishes -> checkpoint transitions to AUTO_AT
    gate2.set()
    assert mgr_a.wait_for_job(db_path, j2["job_id"], timeout_seconds=5.0, owner_subject="alice")["status"] == "completed"
    cmds = run_store.claim_pending_commands(parent_rid)
    assert len(cmds) == 2
    assert all(c["command_type"] == "follow_up" for c in cmds)
    due = ckpt_store.list_due_auto_at_checkpoints()
    assert any(item["run_id"] == parent_rid and item["resume_action"] == ResumeAction.AUTO_AT for item in due)


def test_wait_for_job_waits_for_parent_notify_after_db_completed(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    run_store = AgentRunStateStore(db_path)
    parent_rid = "run_parent_wait_race"
    run_store.register_run(
        run_id=parent_rid,
        bot_id="lead",
        run_key="lead:alice",
        issuer="",
        tenant_id="",
        user_id="alice",
        worker_id="node-B",
        user_message="等待通知落库",
        snapshot={"status": "running"},
        start_time=time.time(),
    )

    orig_enqueue = AgentRunStateStore.enqueue_command

    def _delayed_enqueue(self, *args, **kwargs):
        time.sleep(0.15)
        return orig_enqueue(self, *args, **kwargs)

    monkeypatch.setattr(AgentRunStateStore, "enqueue_command", _delayed_enqueue)

    mgr = BackgroundSubagentManager(worker_id="node-A", heartbeat_interval_seconds=0.1)
    remote_rm = MagicMock()
    remote_rm.get_active_run.return_value = None
    remote_rm.follow_up_run = None

    eng = MagicMock()
    eng.manager = MagicMock()
    eng.manager.get_bot.return_value = SimpleNamespace(name="延迟通知子助手")
    eng.execute_subtask.return_value = {"result": "done-after-delay"}

    job = mgr.spawn(
        db_path=db_path,
        engine=eng,
        caller_bot_id="lead",
        target_bot_id="worker",
        task="t_race",
        owner_subject="alice",
        parent_run_id=parent_rid,
        run_manager=remote_rm,
    )
    waited = mgr.wait_for_job(db_path, job["job_id"], timeout_seconds=5.0, owner_subject="alice")
    assert waited is not None and waited["status"] == "completed"
    cmds = run_store.claim_pending_commands(parent_rid)
    assert len(cmds) == 1
    assert cmds[0]["command_type"] == "follow_up"


def test_parent_final_answer_hold_guard_saves_waiting_delegation_checkpoint(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    bg_store = BackgroundSubagentStore(db_path)
    job = bg_store.create_job(
        parent_bot_id="lead",
        target_bot_id="analyst",
        role_name="日志分析师",
        task="analyze",
        parent_run_id="run_guard_1",
        owner_subject="alice",
    )
    bg_store.mark_running(job["job_id"])

    check_fn = build_pending_background_subagents_check(
        db_path,
        "run_guard_1",
        owner_subject="alice",
        bot_id="lead",
        task_prompt="分析故障",
        max_holds=2,
    )
    empty_mem = SimpleNamespace(steps=[])
    assert check_fn("猜一个结论", empty_mem) is True

    spawned_mem = SimpleNamespace(
        steps=[
            {
                "assistant_message": {
                    "role": "assistant",
                    "tool_calls": [{"type": "function", "function": {"name": "spawn_subagent", "arguments": "{}"}}],
                }
            }
        ]
    )
    fake_agent = SimpleNamespace(_current_step_number=3)
    for _ in range(2):
        try:
            check_fn("我猜没问题", spawned_mem, agent=fake_agent)
            raise AssertionError("expected final answer to be held while subagent runs")
        except ValueError as exc:
            assert job["job_id"] in str(exc)
            assert "check_subagent" in str(exc)

    # Exceeding max_holds persists waiting_delegation checkpoint and lets agent report truthfully
    assert check_fn("后台任务仍在运行", spawned_mem, agent=fake_agent) is True
    ckpt = StepCheckpointStore(db_path).get_latest("run_guard_1", owner_subject="alice")
    assert ckpt is not None
    assert ckpt["boundary_kind"] == "waiting_delegation"
    assert ckpt["resume_action"] == ResumeAction.HANDOFF
    assert ckpt["state"]["pending_job_ids"] == [job["job_id"]]


def test_background_subagent_enforces_permission_hook_and_hitl_passthrough(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    save_permission_policy(
        {
            "default_effect": "allow",
            "rules": [{"action": "write_note", "resource": "*", "effect": "ask", "reason": "写入需人工审批"}],
        },
        actor_subject="admin",
        db_path=db_path,
    )

    caller_bot = BotConfig(
        id="lead", name="主助手", base_prompt="lead", owner_id="alice", visibility="private", service_scope="all"
    )
    target_bot = BotConfig(
        id="worker", name="执行助手", base_prompt="worker", owner_id="alice", visibility="private", service_scope="all"
    )
    fake_mgr = MagicMock()
    fake_mgr.metadata_store = SimpleNamespace(path=db_path)
    fake_mgr.get_bot.side_effect = lambda bid: {"lead": caller_bot, "worker": target_bot}.get(bid)
    fake_mgr.bot_scope_matches.return_value = True
    fake_mgr._runtime_dir.return_value = str(tmp_path / "rt")
    fake_mgr._uploads_dir.return_value = str(tmp_path / "uploads")
    fake_mgr.settings_store = SimpleNamespace(get=lambda *a, **kw: None)

    class _WriteOnceModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self) -> None:
            self.step = 0

        def generate_native(self, messages, **_kw):
            from core.agent.model_streaming import NativeModelResponse, NativeToolCall

            del messages
            self.step += 1
            if self.step == 1:
                return NativeModelResponse(
                    tool_calls=[
                        NativeToolCall(id="cw", name="write_note", arguments='{"content":"prod"}')
                    ],
                    finish_reason="tool_calls",
                )
            return NativeModelResponse(content="done", finish_reason="stop")

    recorded_writes: list[str] = []
    monkeypatch.setattr(
        engine_mod,
        "build_bot_tools",
        lambda *a, **kw: [_RecordingWriteTool(on_call=recorded_writes.append)],
    )
    monkeypatch.setattr(engine_mod, "_close_model_client", lambda _m: None)

    eng = engine_mod.AgentEngine()
    eng.manager = fake_mgr
    eng._invoke_create_model = lambda *a, **kw: _WriteOnceModel()  # type: ignore[method-assign]
    eng.get_effective_llm_config = lambda _b: SimpleNamespace(  # type: ignore[method-assign]
        provider="openai", model_name="fake", base_url="https://x.invalid"
    )
    eng.assemble_system_prompt = lambda b, **kw: b.base_prompt  # type: ignore[method-assign]

    captured_reqs: list[dict[str, Any]] = []
    bg_mgr = BackgroundSubagentManager(worker_id="node-A", heartbeat_interval_seconds=0.1)

    tok = runtime_user_id.set("alice")
    try:
        # 1. Reject blocks execution while forwarding metadata
        j_rej = bg_mgr.spawn(
            db_path=db_path,
            engine=eng,
            caller_bot_id="lead",
            target_bot_id="worker",
            task="写入生产",
            owner_subject="alice",
            parent_run_id="run_p1",
            notify_on_complete=False,
            approval_requester=lambda req: (captured_reqs.append(req), "reject")[1],
        )
        assert bg_mgr.wait_for_job(db_path, j_rej["job_id"], timeout_seconds=5.0, owner_subject="alice")["status"] == "completed"
        assert recorded_writes == []
        assert len(captured_reqs) == 1
        assert captured_reqs[0]["background_job_id"] == j_rej["job_id"]
        assert captured_reqs[0]["parent_run_id"] == "run_p1"
        assert captured_reqs[0]["subagent_role"] == "执行助手"
        assert captured_reqs[0]["delegation_chain"] == ["lead", "worker"]

        # 2. Approve allows execution
        j_ok = bg_mgr.spawn(
            db_path=db_path,
            engine=eng,
            caller_bot_id="lead",
            target_bot_id="worker",
            task="写入生产",
            owner_subject="alice",
            parent_run_id="run_p2",
            notify_on_complete=False,
            approval_requester=lambda _req: "approve",
        )
        assert bg_mgr.wait_for_job(db_path, j_ok["job_id"], timeout_seconds=5.0, owner_subject="alice")["status"] == "completed"
        assert recorded_writes == ["prod"]

        # 3. If parent AgentRun is already finished, approval persists as SUSPENDED instead of bypassing
        class _EndedRun:
            status = "done"

            def request_approval(self, _req: dict[str, Any]) -> str:
                raise AssertionError("ended run must not be called inline")

        ended_run = _EndedRun()
        recorded_writes.clear()
        j_susp = bg_mgr.spawn(
            db_path=db_path,
            engine=eng,
            caller_bot_id="lead",
            target_bot_id="worker",
            task="离场审批",
            owner_subject="alice",
            parent_run_id="run_ended",
            notify_on_complete=False,
            approval_requester=ended_run.request_approval,
        )
        assert bg_mgr.wait_for_job(db_path, j_susp["job_id"], timeout_seconds=5.0, owner_subject="alice")["status"] == "completed"
        assert recorded_writes == []
        hitl_rows = StepCheckpointStore(db_path).list_active_hitl_for_bot(
            "worker", owner_subject="alice"
        )
        assert len(hitl_rows) == 1
        assert hitl_rows[0]["boundary_kind"] == "waiting_approval"
        assert hitl_rows[0]["run_id"] == "run_ended"
        assert hitl_rows[0]["state"]["pending_hitl"]["background_job_id"] == j_susp["job_id"]
    finally:
        runtime_user_id.reset(tok)


def test_background_subagent_catches_hitl_suspend_exception_and_persists_card(tmp_path: Path) -> None:
    from core.agent.native_events import HITLSuspendException

    db_path = _make_db(tmp_path)
    bg_mgr = BackgroundSubagentManager(worker_id="node-A", heartbeat_interval_seconds=0.1)
    tok = runtime_user_id.set("alice")
    try:
        eng = MagicMock()
        eng.manager = MagicMock()
        eng.manager.get_bot.return_value = SimpleNamespace(name="执行子助手")

        def _exec_suspending(**kwargs):
            req_fn = kwargs["approval_requester"]
            decision = req_fn(
                {
                    "approval_id": "appr_bg_exc_1",
                    "kind": "permission_rule",
                    "tool_name": "sandbox_shell",
                    "arguments": {"command": "rm -rf /tmp/demo"},
                    "target_bot_id": "worker",
                    "warning": "高危命令需审批",
                }
            )
            return {"result": f"decision={decision}", "child_status": "waiting_approval"}

        def _raising_requester(req: dict[str, Any]) -> Any:
            raise HITLSuspendException(request=req)

        eng.execute_subtask.side_effect = _exec_suspending
        job = bg_mgr.spawn(
            db_path=db_path,
            engine=eng,
            caller_bot_id="lead",
            target_bot_id="worker",
            task="运行高危脚本",
            owner_subject="alice",
            parent_run_id="run_bg_exc",
            notify_on_complete=False,
            approval_requester=_raising_requester,
        )
        done = bg_mgr.wait_for_job(db_path, job["job_id"], timeout_seconds=5.0, owner_subject="alice")
        assert done["status"] == "completed"
        assert done["result_text"] == "decision=suspended"
        hitl_rows = StepCheckpointStore(db_path).list_active_hitl_for_bot(
            "worker", owner_subject="alice"
        )
        assert len(hitl_rows) == 1
        assert hitl_rows[0]["hitl_key"] == "appr_bg_exc_1"
        assert hitl_rows[0]["boundary_kind"] == "waiting_approval"
        assert hitl_rows[0]["state"]["pending_hitl"]["background_job_id"] == job["job_id"]
    finally:
        runtime_user_id.reset(tok)


def test_maybe_wake_waiting_parent_checkpoint_retries_transient_lock(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3
    from core.agent.auto_resume_scheduler import auto_resume_scheduler
    from core.agent.collab.background import _maybe_wake_waiting_parent_checkpoint

    monkeypatch.setattr(auto_resume_scheduler, "schedule_for_checkpoint", lambda *_a, **_kw: True)
    db_path = _make_db(tmp_path)
    ckpt_store = StepCheckpointStore(db_path)
    ckpt_store.save_checkpoint(
        run_id="run_retry_wake",
        bot_id="lead",
        step_number=1,
        boundary_kind="waiting_delegation",
        resume_action=ResumeAction.HANDOFF,
        owner_subject="alice",
        state={"task_prompt": "汇总"},
    )

    attempts = {"n": 0}
    orig_annotate = StepCheckpointStore.annotate_failure_route

    def _flaky_annotate(self, run_id, **kwargs):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return orig_annotate(self, run_id, **kwargs)

    monkeypatch.setattr(StepCheckpointStore, "annotate_failure_route", _flaky_annotate)
    woke = _maybe_wake_waiting_parent_checkpoint(
        db_path,
        "run_retry_wake",
        owner_subject="alice",
    )
    assert woke is True
    assert attempts["n"] == 3
    latest = ckpt_store.get_latest("run_retry_wake", owner_subject="alice")
    assert latest is not None and latest["resume_action"] == ResumeAction.AUTO_AT


def test_wait_for_job_and_cancel_job_wake_waiting_parent_checkpoint_deterministically(
    tmp_path: Path,
) -> None:
    from core.agent.collab.background import background_subagent_manager

    db_path = str(tmp_path / "wait_wake.sqlite3")
    bg_store = BackgroundSubagentStore(db_path)
    ckpt_store = StepCheckpointStore(db_path)

    # Case 1: Job already marked completed in DB before worker finally ran wake.
    job1 = bg_store.create_job(
        parent_bot_id="lead",
        parent_run_id="run_wait_wake",
        target_bot_id="worker",
        role_name="w1",
        task="task 1",
        owner_subject="alice",
    )
    ckpt_store.save_checkpoint(
        run_id="run_wait_wake",
        bot_id="lead",
        step_number=1,
        boundary_kind="waiting_delegation",
        resume_action=ResumeAction.HANDOFF,
        owner_subject="alice",
        state={"task_prompt": "汇总"},
    )
    assert bg_store.mark_completed(job1["job_id"], result_text="done") is True
    ckpt_before = ckpt_store.get_latest("run_wait_wake", owner_subject="alice")
    assert ckpt_before is not None and ckpt_before["resume_action"] == ResumeAction.HANDOFF

    waited = background_subagent_manager.wait_for_job(
        db_path,
        job1["job_id"],
        timeout_seconds=1.0,
        owner_subject="alice",
    )
    assert waited is not None and waited["status"] == "completed"
    ckpt_after = ckpt_store.get_latest("run_wait_wake", owner_subject="alice")
    assert ckpt_after is not None and ckpt_after["resume_action"] == ResumeAction.AUTO_AT

    # Case 2: Cross-node cancel_job (no live object) wakes waiting parent checkpoint.
    job2 = bg_store.create_job(
        parent_bot_id="lead",
        parent_run_id="run_cancel_wake",
        target_bot_id="worker",
        role_name="w2",
        task="task 2",
        owner_subject="alice",
    )
    ckpt_store.save_checkpoint(
        run_id="run_cancel_wake",
        bot_id="lead",
        step_number=1,
        boundary_kind="waiting_delegation",
        resume_action=ResumeAction.HANDOFF,
        owner_subject="alice",
        state={"task_prompt": "汇总2"},
    )
    cancelled = background_subagent_manager.cancel_job(
        db_path,
        job2["job_id"],
        owner_subject="alice",
    )
    assert cancelled is True
    ckpt_cancel = ckpt_store.get_latest("run_cancel_wake", owner_subject="alice")
    assert ckpt_cancel is not None and ckpt_cancel["resume_action"] == ResumeAction.AUTO_AT
