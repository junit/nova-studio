"""Batch 6 tests: AUTO_ON_BOOT / REPAIR_THEN_CONTINUE recovery, persistent always-allow approvals, and checkpointed update_plan."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_runtime_routes
from apis.agent_schemas import ApprovalDecisionPayload
from core.agent.auto_resume_scheduler import AutoResumeScheduler
from core.agent.checkpoint_store import (
    MAX_AUTO_RESUME_ATTEMPTS,
    ResumeAction,
    StepCheckpointHook,
    StepCheckpointStore,
    checkpoint_public_summary,
    repair_checkpoint_state_for_resume,
    reset_checkpoint_schema_cache,
)
from core.agent.execution_guard import ApprovalDenialBreaker
from core.agent.loop_hooks import LoopHookContext
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.permission_policy import (
    PermissionAlwaysAllowStore,
    PermissionRule,
    PermissionRuleset,
    PermissionRulesetHook,
    reset_permission_always_schema_cache,
)
from core.agent.run_manager import AgentRun
from core.agent.tool_plan import UpdatePlanTool
from core.auth import CurrentUser, current_user


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "batch6.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_checkpoint_schema_cache()
    reset_permission_always_schema_cache()
    return str(db_file)


def test_update_plan_checkpoint_persistence_hydration_and_clear(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)
    current_plan = [
        {"id": "1", "content": "拉取近7天日志", "status": "completed"},
        {"id": "2", "content": "定位报错根因", "status": "in_progress"},
    ]
    fake_agent = SimpleNamespace(
        memory=SimpleNamespace(steps=[]),
        _activated_tool_order=[],
        _tool_clear_watermark=None,
        _file_ops_ledger=None,
        _auto_resume_attempts=1,
    )
    hook = StepCheckpointHook(
        store,
        run_id="run_plan_1",
        bot_id="bot_a",
        agent_getter=lambda: fake_agent,
        plan_getter=lambda: current_plan,
        owner_subject="alice",
    )
    hook.on_step_completed(LoopHookContext(step_number=2, task="排查服务抖动"))

    latest = store.get_latest("run_plan_1", owner_subject="alice")
    assert latest is not None
    assert latest["state"]["plan"] == current_plan
    assert latest["state"]["auto_resume_attempts"] == 1
    assert checkpoint_public_summary(latest)["plan_count"] == 2

    # Hydrate into NativeToolCallingAgent and verify prompt reminder + clear on live update_plan
    class _FakeModel:
        model_id = "fake-model"
        _provider = "openai"
        api_base = "https://example.invalid/v1"

        def __init__(self) -> None:
            self.calls = 0

        def generate_native_stream(self, messages, **kwargs):
            from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta

            self.calls += 1
            if self.calls == 1:
                assert any("断点恢复任务清单" in str(m.get("content") or "") for m in messages)
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="call_plan_1",
                            name="update_plan",
                            arguments=json.dumps(
                                {
                                    "todos": [
                                        {"id": "1", "content": "拉取近7天日志", "status": "completed"},
                                        {"id": "2", "content": "定位报错根因", "status": "completed"},
                                    ]
                                },
                                ensure_ascii=False,
                            ),
                        )
                    ]
                )
            else:
                assert not any("断点恢复任务清单" in str(m.get("content") or "") for m in messages)
                yield NativeStreamDelta(content="已完成排查")

    recorded: list[list[dict[str, str]]] = []
    agent = NativeToolCallingAgent(
        tools=[UpdatePlanTool(plan_recorder=recorded.append)],
        model=_FakeModel(),
        instructions="test",
        max_steps=6,
        stream_outputs=True,
    )
    agent.hydrate_from_checkpoint(latest["state"])
    assert agent._auto_resume_attempts == 1
    assert len(agent._restored_plan) == 2

    out = agent.run("继续排查", reset=False)
    assert "已完成排查" in out
    assert agent._restored_plan == []
    assert len(recorded) == 1
    assert recorded[0][1]["status"] == "completed"


def test_repair_checkpoint_state_for_resume_fixes_dangling_and_truncates() -> None:
    long_text = "x" * 900
    state = {
        "task": "长任务",
        "auto_resume_attempts": 0,
        "plan": [{"id": "1", "content": "保留计划", "status": "in_progress"}],
        "memory_steps": [
            {
                "assistant_message": {
                    "role": "assistant",
                    "tool_calls": [{"id": "c1", "type": "function"}],
                },
                "tool_messages": [
                    {"role": "tool", "tool_call_id": "c1", "content": long_text},
                    {"role": "tool", "tool_call_id": "orphan", "content": "should drop"},
                ],
            },
            {
                "assistant_message": {"role": "assistant", "content": "no tools"},
                "tool_messages": [{"role": "tool", "tool_call_id": "stale", "content": "drop"}],
            },
            {
                "assistant_message": {
                    "role": "assistant",
                    "tool_calls": [{"id": "c3", "type": "function"}],
                },
                "tool_messages": [],
            },
            {
                "assistant_message": {"role": "assistant", "content": "s4"},
                "tool_messages": [],
            },
            {
                "assistant_message": {"role": "assistant", "content": "s5"},
                "tool_messages": [],
            },
        ],
    }

    repaired = repair_checkpoint_state_for_resume(state, max_older_tool_chars=200)
    assert repaired["auto_resume_attempts"] == 1
    assert repaired["force_context_compaction"] is True
    assert repaired["plan"] == state["plan"]

    steps = repaired["memory_steps"]
    assert len(steps) == 5
    # Orphan dropped, older long tool output truncated
    assert [m["tool_call_id"] for m in steps[0]["tool_messages"]] == ["c1"]
    assert len(steps[0]["tool_messages"][0]["content"]) < 250
    assert "[断点修复截断]" in steps[0]["tool_messages"][0]["content"]
    # Orphan on tool-less assistant message dropped
    assert steps[1]["tool_messages"] == []
    # Missing tool result synthesized
    assert [m["tool_call_id"] for m in steps[2]["tool_messages"]] == ["c3"]
    assert "上次中断导致该工具结果缺失" in steps[2]["tool_messages"][0]["content"]


def test_auto_resume_scheduler_boot_and_repair_sweeps(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)
    scheduler = AutoResumeScheduler()

    # 1. Recent safe AUTO_ON_BOOT -> should resume
    boot_ok = store.save_checkpoint(
        run_id="run_boot_ok",
        bot_id="bot_boot",
        step_number=2,
        boundary_kind="step_completed",
        state={"task": "重启续跑任务", "memory_steps": []},
        resume_action=ResumeAction.AUTO_ON_BOOT,
        owner_subject="local",
    )
    # 2. Expired AUTO_ON_BOOT -> should be skipped
    boot_old = store.save_checkpoint(
        run_id="run_boot_old",
        bot_id="bot_old",
        step_number=1,
        boundary_kind="step_completed",
        state={"task": "过时任务", "memory_steps": []},
        resume_action=ResumeAction.AUTO_ON_BOOT,
        owner_subject="local",
    )
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE agent_step_checkpoints SET updated_at = ? WHERE checkpoint_id = ?",
        (time.time() - 7200, boot_old["checkpoint_id"]),
    )
    conn.commit()
    conn.close()

    # 3. ON_FIX / HANDOFF / unsafe -> should NEVER resume
    store.save_checkpoint(
        run_id="run_on_fix",
        bot_id="bot_fix",
        step_number=1,
        boundary_kind="step_completed",
        state={"task": "人工停止"},
        resume_action=ResumeAction.ON_FIX,
        owner_subject="local",
    )
    store.save_checkpoint(
        run_id="run_unsafe",
        bot_id="bot_unsafe",
        step_number=1,
        boundary_kind="in_flight_mutation",
        state={"tool_name": "delete_instance"},
        owner_subject="local",
    )

    # 4. Attempt-capped REPAIR_THEN_CONTINUE -> should downgrade to HANDOFF instead of resuming
    capped = store.save_checkpoint(
        run_id="run_capped",
        bot_id="bot_cap",
        step_number=3,
        boundary_kind="step_completed",
        state={"task": "反复崩溃任务", "auto_resume_attempts": MAX_AUTO_RESUME_ATTEMPTS},
        resume_action=ResumeAction.REPAIR_THEN_CONTINUE,
        owner_subject="local",
    )

    # 5. Active REPAIR_THEN_CONTINUE -> should repair state and resume in sweep_due_checkpoints
    store.save_checkpoint(
        run_id="run_repair_ok",
        bot_id="bot_repair",
        step_number=2,
        boundary_kind="step_completed",
        state={
            "task": "上下文超限任务",
            "memory_steps": [
                {
                    "assistant_message": {
                        "role": "assistant",
                        "tool_calls": [{"id": "missing_tc", "type": "function"}],
                    },
                    "tool_messages": [],
                }
            ],
        },
        resume_action=ResumeAction.REPAIR_THEN_CONTINUE,
        owner_subject="local",
    )

    launched: list[dict] = []
    run_mgr = MagicMock()
    run_mgr.get_active_run.return_value = None
    run_mgr.start_run.side_effect = lambda **kw: launched.append(kw)
    bot_mgr = MagicMock()
    bot_mgr.get_last_user_message.return_value = None
    bot_mgr.get_history.return_value = []

    resumed_boot = scheduler.sweep_boot_checkpoints(
        db_path,
        bot_manager=bot_mgr,
        engine=MagicMock(),
        run_manager=run_mgr,
        max_age_seconds=3600.0,
    )
    assert resumed_boot == 2
    by_bot = {item["bot_id"]: item for item in launched}
    assert set(by_bot.keys()) == {"bot_boot", "bot_repair"}
    assert by_bot["bot_boot"]["resume_checkpoint"]["state"]["auto_resume_attempts"] == 1
    repaired_ckpt_state = by_bot["bot_repair"]["resume_checkpoint"]["state"]
    assert repaired_ckpt_state["force_context_compaction"] is True
    assert repaired_ckpt_state["auto_resume_attempts"] == 1
    assert repaired_ckpt_state["memory_steps"][0]["tool_messages"][0]["tool_call_id"] == "missing_tc"

    # Capped checkpoint must have been downgraded to HANDOFF
    refreshed_capped = store.get_by_id(capped["checkpoint_id"])
    assert refreshed_capped is not None
    assert refreshed_capped["resume_action"] == ResumeAction.HANDOFF
    assert store.get_by_id(boot_ok["checkpoint_id"])["status"] == "resumed"


def test_permission_always_allow_store_hook_and_api(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    always_store = PermissionAlwaysAllowStore(db_path)

    # Bare wildcard allow must be refused
    assert always_store.grant("*", "*", owner_subject="alice") is None

    # Hook persists "always" decision and subsequent hook instance skips approval prompt
    ruleset = PermissionRuleset(
        [
            PermissionRule(action="sandbox_shell", resource="echo *", effect="ask"),
            PermissionRule(action="sandbox_shell", resource="echo secret*", effect="deny"),
        ]
    )
    asked_calls: list[dict] = []

    def _requester(req: dict) -> str:
        asked_calls.append(req)
        return "always"

    hook1 = PermissionRulesetHook(
        ruleset=ruleset,
        fallback_ruleset=always_store.load_fallback_ruleset(owner_subject="alice", bot_id="bot_1"),
        approval_requester=_requester,
        on_always_allow=lambda r: always_store.grant(
            r.action, r.resource, owner_subject="alice", bot_id="bot_1", created_by="alice"
        ),
    )
    dec1 = hook1.on_guard_tool(
        LoopHookContext(step_number=1, task="t"),
        tool_name="sandbox_shell",
        call_id="c1",
        arguments={"command": "echo hi"},
    )
    assert dec1 is not None and dec1.action == "allow"
    assert len(asked_calls) == 1
    assert asked_calls[0]["allow_always"] is True

    # Fresh hook instance loads persisted grant -> no prompt for "echo hi"
    asked_calls.clear()
    hook2 = PermissionRulesetHook(
        ruleset=ruleset,
        fallback_ruleset=always_store.load_fallback_ruleset(owner_subject="alice", bot_id="bot_1"),
        approval_requester=_requester,
    )
    dec2 = hook2.on_guard_tool(
        LoopHookContext(step_number=2, task="t"),
        tool_name="sandbox_shell",
        call_id="c2",
        arguments={"command": "echo hi"},
    )
    assert dec2 is not None and dec2.action == "allow"
    assert asked_calls == []

    # Persisted always-allow must NEVER override explicit deny
    dec_deny = hook2.on_guard_tool(
        LoopHookContext(step_number=3, task="t"),
        tool_name="sandbox_shell",
        call_id="c3",
        arguments={"command": "echo secret123"},
    )
    assert dec_deny is not None and dec_deny.action == "deny"

    # API list/revoke endpoints with user scoping
    fake_manager = MagicMock()
    fake_manager.metadata_store = SimpleNamespace(path=db_path)
    monkeypatch.setattr(agent_dependencies, "bot_manager", fake_manager)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    alice = CurrentUser(subject="alice", roles=(), claims={})
    bob = CurrentUser(subject="bob", roles=(), claims={})
    active_user = {"user": alice}
    app.dependency_overrides[current_user] = lambda: active_user["user"]
    client = TestClient(app)

    res_list = client.get("/api/agent/security/permission-always-allows")
    assert res_list.status_code == 200
    grants = res_list.json()["grants"]
    assert len(grants) == 1
    rule_id = grants[0]["rule_id"]

    # Bob cannot see or revoke Alice's grant
    active_user["user"] = bob
    assert client.get("/api/agent/security/permission-always-allows").json()["grants"] == []
    assert client.delete(f"/api/agent/security/permission-always-allows/{rule_id}").status_code == 404

    # Alice can revoke her own grant
    active_user["user"] = alice
    assert client.delete(f"/api/agent/security/permission-always-allows/{rule_id}").status_code == 200
    assert always_store.list_grants(owner_subject="alice") == []


def test_approval_pipeline_accepts_always_decision() -> None:
    payload = ApprovalDecisionPayload(decision="always")
    assert payload.decision == "always"

    breaker = ApprovalDenialBreaker(limit=2)
    breaker.record_denial("x")
    wrapped = breaker.wrap_requester(lambda _req: "always")
    assert wrapped({}) == "always"
    assert breaker.count == 0

    run = AgentRun(run_id="r1", bot_id="b1", user_message="hi", user_id="alice")
    run.status = "running"
    run.pending_approval = {"approval_id": "ap1", "durable": False}
    run._approval_consumed = False
    assert run.resolve_approval("ap1", "always") is True
    assert run._approval_decision == "always"
