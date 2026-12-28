"""Tests for the final 3 Harness last-mile items:
1. Checkpoint resume closure (store helpers, agent step continuation, HTTP endpoints)
2. EvalStore wired into online after_turn self-evolution gating
3. Enriched batch_delegation approval payload and delegation_runner extraction compatibility
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent.checkpoint_store import (
    StepCheckpointHook,
    StepCheckpointStore,
    checkpoint_public_summary,
    reset_checkpoint_schema_cache,
)
from core.agent.collab.runtime import run_delegation_batch
from core.agent.context_runtime import ConversationHistoryStep
from core.agent.eval_store import EvalStore
from core.agent.evolution import (
    EvolutionStore,
    analyze_turn_for_evolution,
    build_structural_eval_replay_fn,
    reset_evolution_schema_cache,
)
from core.agent.loop_hooks import LoopHookContext
from core.agent.models import BotConfig
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.run_manager import AgentRunManager
from core.auth import CurrentUser, current_user


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "harness_last_mile.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_checkpoint_schema_cache()
    reset_evolution_schema_cache()
    return str(db_file)


def test_checkpoint_store_helpers_and_hook_step_number(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    fake_agent = SimpleNamespace(
        memory=SimpleNamespace(steps=[{"assistant_message": {"role": "assistant", "content": "hi"}, "tool_messages": []}]),
        _activated_tool_order=["search_knowledge"],
        _tool_clear_watermark=None,
        _file_ops_ledger=None,
    )
    hook = StepCheckpointHook(
        store,
        run_id="run_safe_1",
        bot_id="bot_a",
        agent_getter=lambda: fake_agent,
        issuer="",
        tenant_id="",
        owner_subject="local",
    )
    hook.on_step_completed(LoopHookContext(step_number=2, task="检查昨日报错日志"))

    # Unsafe checkpoint on another run should NOT appear in list_resumable_checkpoints
    store.save_checkpoint(
        run_id="run_unsafe_1",
        bot_id="bot_a",
        step_number=3,
        boundary_kind="in_flight_mutation",
        state={"tool_name": "delete_user"},
        issuer="",
        tenant_id="",
        owner_subject="local",
    )

    latest = store.get_latest_for_bot("bot_a", owner_subject="local", active_only=True)
    assert latest is not None
    assert latest["run_id"] == "run_unsafe_1"

    latest_safe = store.get_latest_for_bot("bot_a", owner_subject="local", active_only=True, safe_only=True)
    assert latest_safe is not None
    assert latest_safe["run_id"] == "run_safe_1"
    assert latest_safe["step_number"] == 2
    assert latest_safe["state"]["step_number"] == 2

    summary = checkpoint_public_summary(latest_safe)
    assert summary["run_id"] == "run_safe_1"
    assert summary["step_number"] == 2
    assert summary["side_effect_safe"] is True
    assert "state" not in summary
    assert summary["task_preview"] == "检查昨日报错日志"

    resumable = store.list_resumable_checkpoints(bot_id="bot_a", owner_subject="local")
    assert [r["run_id"] for r in resumable] == ["run_safe_1"]

    # Completing the run removes it from resumable checkpoints
    changed = store.mark_run_completed("run_safe_1")
    assert changed == 1
    assert store.list_resumable_checkpoints(bot_id="bot_a", owner_subject="local") == []


def test_native_agent_hydrate_and_resume_step_number() -> None:
    seen_steps: list[int] = []

    class _FakeModel:
        model_id = "fake-model"
        _provider = "openai"
        api_base = "https://example.invalid/v1"

        def generate_native_stream(self, messages, **kwargs):
            from core.agent.model_streaming import NativeStreamDelta

            yield NativeStreamDelta(content="续跑完成")

    class _StepSpyHook:
        def on_round_start(self, ctx):
            seen_steps.append(ctx.step_number)
            return []

        def on_before_llm(self, ctx):
            return None

        def on_before_tool(self, ctx, **kwargs):
            return None

        def on_step_completed(self, ctx):
            return None

        def on_turn_end(self, ctx):
            return None

    agent = NativeToolCallingAgent(
        tools=[],
        model=_FakeModel(),
        instructions="test",
        max_steps=6,
        stream_outputs=True,
        hooks=[_StepSpyHook()],
    )
    agent.memory.steps.append(ConversationHistoryStep(background_summary="bg", messages=[]))
    agent.hydrate_from_checkpoint(
        {
            "step_number": 2,
            "memory_steps": [
                {
                    "assistant_message": {"role": "assistant", "content": "step2"},
                    "tool_messages": [],
                }
            ],
        }
    )
    assert isinstance(agent.memory.steps[0], ConversationHistoryStep)
    assert len(agent.memory.steps) == 2

    out = agent.run("继续任务", reset=False)
    assert "续跑完成" in out
    assert seen_steps == [3]


def test_checkpoint_http_endpoints_resume_and_refuse_unsafe(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    ckpt_safe = store.save_checkpoint(
        run_id="run_ok_1",
        bot_id="bot_1",
        step_number=2,
        boundary_kind="step_completed",
        state={"task": "汇总报告", "step_number": 2, "memory_steps": []},
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )
    store.save_checkpoint(
        run_id="run_bad_1",
        bot_id="bot_1",
        step_number=4,
        boundary_kind="in_flight_mutation",
        state={"tool_name": "drop_table"},
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )

    from contextlib import nullcontext

    history: list[dict] = [
        {"id": "u1", "role": "user", "content": "汇总报告", "metadata": {}},
        {
            "id": "a1",
            "role": "assistant",
            "content": "⚠️ 任务中断",
            "metadata": {"run_id": "run_ok_1", "interrupted": True},
        },
    ]
    fake_bot = BotConfig(id="bot_1", name="Test Bot", base_prompt="sys", owner_id="alice", visibility="private")
    fake_manager = MagicMock()
    fake_manager.metadata_store = SimpleNamespace(path=db_path)
    fake_manager.get_bot.return_value = fake_bot
    fake_manager.bot_scope_matches.return_value = True
    fake_manager._history_storage_lock.side_effect = lambda *a, **kw: nullcontext()
    fake_manager.get_last_user_message.side_effect = lambda *a, **kw: next(
        (m for m in reversed(history) if m["role"] == "user"), None
    )
    fake_manager.get_history.side_effect = lambda *a, **kw: list(history[-kw.get("limit", 10) :])
    fake_manager.pop_last_assistant_message.side_effect = lambda *a, **kw: history.pop() if history and history[-1]["role"] == "assistant" else None

    started_runs: list[dict] = []

    class _FakeEngine:
        def run_agent_stream(self, bot_id, user_message, **kwargs):
            started_runs.append({"bot_id": bot_id, "user_message": user_message, "kwargs": kwargs})
            yield {"event": "chunk", "data": {"delta": "已从第3步继续"}}
            yield {"event": "done", "data": {"status": "success"}}

    run_mgr = AgentRunManager(db_path=db_path)
    fake_user = CurrentUser(subject="alice", roles=("admin",), claims={})

    monkeypatch.setattr(agent_dependencies, "bot_manager", fake_manager)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _FakeEngine())
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", run_mgr)

    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: fake_user
    client = TestClient(app)

    # Latest checkpoint endpoint returns public summary (no raw state blob)
    resp_latest = client.get("/api/agent/bots/bot_1/checkpoints/latest?run_id=run_ok_1")
    assert resp_latest.status_code == 200
    data_latest = resp_latest.json()
    assert data_latest["checkpoint"]["checkpoint_id"] == ckpt_safe["checkpoint_id"]
    assert data_latest["checkpoint"]["step_number"] == 2
    assert "state" not in data_latest["checkpoint"]

    # Unsafe checkpoint must be refused with HTTP 409
    resp_bad = client.post("/api/agent/bots/bot_1/runs/run_bad_1/resume")
    assert resp_bad.status_code == 409

    # Safe checkpoint streams SSE and atomically claims the checkpoint
    resp_ok = client.post("/api/agent/bots/bot_1/runs/run_ok_1/resume")
    assert resp_ok.status_code == 200
    body = resp_ok.text
    assert "event: sync" in body
    assert started_runs
    assert started_runs[0]["kwargs"]["resume_checkpoint"]["checkpoint_id"] == ckpt_safe["checkpoint_id"]
    assert started_runs[0]["kwargs"]["skip_user_append"] is True
    # Popped the interrupted tail message
    assert len(history) == 1

    # Second resume attempt on already-claimed checkpoint must get 409
    resp_dup = client.post("/api/agent/bots/bot_1/runs/run_ok_1/resume")
    assert resp_dup.status_code == 409


def test_eval_store_structural_replay_into_after_turn_evolution(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    eval_store = EvalStore(db_path)
    eval_store.capture_case(
        title="拉取昨日告警汇总",
        bot_id="bot_evo",
        prompt="查询昨日告警并汇总",
        owner_id="local",
        issuer="",
        tenant_id="",
        expected_tools=["search_knowledge"],
        expected_keywords=["告警"],
        baseline_metrics={"passed": True, "steps": 4},
    )
    cases = [c for c in eval_store.list_cases(owner_id="local", issuer="", tenant_id="") if c["bot_id"] == "bot_evo"]
    assert len(cases) == 1

    from core.agent.evolution import MIN_EVOLUTION_TOOL_CALLS

    evo_store = EvolutionStore(db_path)
    tool_calls = [
        {"name": "search_knowledge", "args": {"query": "告警"}},
        {"name": "run_python", "args": {"code": "print('告警统计')"}},
        {"name": "read_file", "args": {"path": "a.log"}},
    ]
    while len(tool_calls) < MIN_EVOLUTION_TOOL_CALLS:
        tool_calls.append({"name": "run_python", "args": {"code": f"print({len(tool_calls)})"}})
    code_blocks = [{"code": "# 告警汇总\nprint('告警总量: 5')\n"}]

    res = analyze_turn_for_evolution(
        store=evo_store,
        bot_id="bot_evo",
        topic_id="t1",
        user_prompt="查询昨日告警并汇总",
        assistant_content="已统计告警数量为 5 条。",
        tool_calls=tool_calls,
        code_blocks=code_blocks,
        eval_cases=cases,
        replay_fn=lambda case, draft: build_structural_eval_replay_fn(
            {"draft": draft},
            tool_calls=tool_calls,
            assistant_content="已统计告警数量为 5 条。",
        )(case, draft),
        issuer="",
        tenant_id="",
        owner_subject="local",
    )
    assert res["analyzed"] is True
    assert res["eval_gate"]["mode"] == "static_and_eval"
    assert res["eval_gate"]["cases_evaluated"] == 1
    assert res["eval_gate"]["passed"] is True
    assert res["eval_gate"]["candidate_avg_steps"] == 1.0
    assert res["eval_gate"]["baseline_avg_steps"] == 4.0

    # Regression case: missing required keyword fails structural replay
    replay_fail = build_structural_eval_replay_fn(
        {"draft": {"code": "print('hello')"}},
        tool_calls=[],
        assistant_content="no match",
    )
    out = replay_fail({"expected_tools": ["missing_tool"], "expected_keywords": ["告警"], "baseline_metrics": {"steps": 3}}, {"code": "print('hello')"})
    assert out["candidate_passed"] is False


def test_batch_delegation_approval_payload_and_delegation_runner_monkeypatch(tmp_path: Path, monkeypatch) -> None:
    captured_requests: list[dict] = []

    def _approve(req: dict) -> str:
        captured_requests.append(req)
        return "approve"

    tasks = [
        {"target_bot_id": "b1", "agent_name": "Bot 1", "task": "task 1"},
        {"target_bot_id": "b2", "agent_name": "Bot 2", "task": "task 2"},
        {"target_bot_id": "b3", "agent_name": "Bot 3", "task": "task 3"},
    ]
    results = run_delegation_batch(
        tasks,
        lambda idx, item, gate: {"result": f"done-{idx}"},
        require_batch_approval=True,
        approval_requester=_approve,
    )
    assert len(results) == 3
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req["kind"] == "batch_delegation"
    assert req["approval_id"].startswith("batch_")
    assert req["payload"]["count"] == 3
    assert len(req["payload"]["tasks"]) == 3
    assert req["target_summary"]

    # Verify delegation_runner resolves monkeypatched core.agent.engine.NativeToolCallingAgent
    from core.agent import engine as engine_mod

    seen_init = {"called": False}

    class _PatchedAgent:
        def __init__(self, *args, **kwargs):
            seen_init["called"] = True
            self._current_step_number = 1
            self.memory = SimpleNamespace(steps=[])

        def run(self, prompt, **kwargs):
            return "patched-result"

    monkeypatch.setattr(engine_mod, "NativeToolCallingAgent", _PatchedAgent)
    monkeypatch.setattr(engine_mod, "load_delegation_limits", lambda: SimpleNamespace(max_depth=3, max_total_calls=10, max_steps_per_child=5, total_step_budget=20))

    bot_caller = BotConfig(id="caller", name="Caller", base_prompt="c", service_scope="none", owner_id="local", visibility="public")
    bot_target = BotConfig(id="target", name="Target", base_prompt="t", service_scope="none", owner_id="local", visibility="public")
    fake_mgr = MagicMock()
    fake_mgr.metadata_store = None
    fake_mgr._runtime_dir.return_value = str(tmp_path / "rt")
    fake_mgr._uploads_dir.return_value = str(tmp_path / "uploads")
    fake_mgr.settings_store = SimpleNamespace(get=lambda *a, **kw: None)
    fake_mgr.get_bot.side_effect = lambda bid: {"caller": bot_caller, "target": bot_target}.get(bid)
    fake_mgr.bot_scope_matches.return_value = True
    fake_mgr.get_llm_config.return_value = SimpleNamespace(provider="openai", model_name="m", base_url="", api_key="k", max_steps=10)
    fake_mgr.list_memories.return_value = []
    fake_mgr.list_script_skills.return_value = []
    fake_mgr._history_storage_lock.side_effect = lambda *a, **kw: __import__("contextlib").nullcontext()

    eng = engine_mod.AgentEngine(manager=fake_mgr)
    monkeypatch.setattr(eng, "get_effective_llm_config", lambda bot: SimpleNamespace(provider="openai", model_name="m", base_url="", api_key="k", max_steps=10))
    monkeypatch.setattr(eng, "_invoke_create_model", lambda *a, **kw: SimpleNamespace(cancel=lambda: None))
    monkeypatch.setattr(eng, "assemble_system_prompt", lambda *a, **kw: "sys")
    monkeypatch.setattr(engine_mod, "build_bot_tools", lambda *a, **kw: [])
    from core.agent.capabilities import load_capability_snapshot

    res = eng.execute_subtask(
        "caller",
        "target",
        "hello",
        isolated_session=True,
        capability_snapshot=load_capability_snapshot(fake_mgr),
    )
    assert seen_init["called"] is True
    assert "patched-result" in str(res)
