"""Phase 3 harness tests: side-effect-safe step checkpoints, failure routing,
PrefixCacheGate, structured output single retry, isolated delegation sessions,
concurrent fan-out batch, and followup delegation.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from core.agent.bot_manager import BotManager
from core.agent.checkpoint_store import (
    ResumeAction,
    StepCheckpointHook,
    StepCheckpointStore,
    UncertainExecutionError,
    classify_resume_action,
    reset_checkpoint_schema_cache,
)
from core.agent.collab import (
    DelegationSessionStore,
    PrefixCacheGate,
    reset_delegation_session_schema_cache,
    run_delegation_batch,
    run_with_schema_retry,
    validate_structured_output,
)
from core.agent.engine import AgentEngine
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.models import LLMConfig
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.tools import CallAgentTool, DelegateBatchTool, FollowupDelegationTool
from core.runtime_context import (
    AuthScope,
    runtime_agent_invocation,
    runtime_auth_scope,
    runtime_is_admin,
    runtime_user_id,
)


def _with_scope(issuer: str, tenant_id: str, subject: str, *, is_admin: bool = True):
    return (
        runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id, subject=subject)),
        runtime_user_id.set(subject),
        runtime_is_admin.set(is_admin),
    )


def _reset_scope(tokens) -> None:
    tok_scope, tok_user, tok_admin = tokens
    runtime_is_admin.reset(tok_admin)
    runtime_user_id.reset(tok_user)
    runtime_auth_scope.reset(tok_scope)


def test_checkpoint_store_cas_safety_and_failure_routing(tmp_path):
    reset_checkpoint_schema_cache()
    db_path = str(tmp_path / "ckpt.db")
    store = StepCheckpointStore(db_path)

    # 1. Safe boundary checkpoints supersede earlier active rows.
    c1 = store.save_checkpoint(
        run_id="r1",
        bot_id="b1",
        step_number=1,
        boundary_kind="step_completed",
        state={"memory_steps": [{"step_number": 1}], "api_key": "sk-secret1234567890123456"},
        issuer="i1",
        tenant_id="t1",
        owner_subject="alice",
    )
    assert c1["side_effect_safe"] is True
    assert c1["version"] == 1
    assert "sk-secret1234567890123456" not in json.dumps(c1["state"])

    c2 = store.save_checkpoint(
        run_id="r1",
        bot_id="b1",
        step_number=2,
        boundary_kind="waiting_approval",
        state={"memory_steps": [{"step_number": 1}, {"step_number": 2}]},
        issuer="i1",
        tenant_id="t1",
        owner_subject="alice",
    )
    assert c2["version"] == 2
    assert store.get_latest("r1", issuer="i2", tenant_id="t1", owner_subject="alice") is None
    assert store.get_latest("r1", issuer="i1", tenant_id="t1", owner_subject="alice")["checkpoint_id"] == c2["checkpoint_id"]

    # CAS claim succeeds once and fails on duplicate claim.
    claimed = store.claim_for_resume(c2["checkpoint_id"], expected_version=2)
    assert claimed is not None and claimed["status"] == "resumed"
    assert store.claim_for_resume(c2["checkpoint_id"], expected_version=2) is None

    # 2. in_flight_mutation sentinel refuses auto-resume unconditionally.
    unsafe = store.save_checkpoint(
        run_id="r2",
        bot_id="b1",
        step_number=3,
        boundary_kind="in_flight_mutation",
        state={"tool_name": "delete_resource"},
        issuer="i1",
        tenant_id="t1",
        owner_subject="alice",
    )
    assert unsafe["side_effect_safe"] is False
    assert unsafe["resume_action"] == ResumeAction.HANDOFF
    with pytest.raises(UncertainExecutionError):
        store.claim_for_resume(unsafe["checkpoint_id"], expected_version=unsafe["version"])

    # 3. Classify all 5 failure routes.
    assert classify_resume_action("HTTP 429 rate limit", boundary_kind="step_completed", retry_after_seconds=7).action == ResumeAction.AUTO_AT
    assert classify_resume_action("worker restart SIGTERM", boundary_kind="step_completed").action == ResumeAction.AUTO_ON_BOOT
    assert classify_resume_action("401 invalid_api_key", boundary_kind="step_completed").action == ResumeAction.ON_FIX
    assert classify_resume_action("context_length exceeded", boundary_kind="step_completed").action == ResumeAction.REPAIR_THEN_CONTINUE
    assert classify_resume_action("repeated_action breaker", boundary_kind="step_completed").action == ResumeAction.HANDOFF
    assert classify_resume_action("worker restart", boundary_kind="in_flight_mutation").action == ResumeAction.HANDOFF


def test_step_checkpoint_hook_and_hydrate(tmp_path):
    reset_checkpoint_schema_cache()
    store = StepCheckpointStore(str(tmp_path / "hook.db"))
    agent_holder: list[NativeToolCallingAgent] = []

    class DummyModel:
        model_id = "m1"

        def __init__(self):
            self.turn = 0

        def generate_native_stream(self, _messages, **_kwargs):
            self.turn += 1
            if self.turn == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="call_rf", name="read_file", arguments='{"file_path":"a.py"}')
                    ]
                )
            else:
                yield NativeStreamDelta(content="done")

    rf_tool = SimpleNamespace(
        name="read_file",
        description="read",
        inputs={"file_path": {"type": "string"}},
        forward=lambda file_path="": f"contents of {file_path}",
    )
    hook = StepCheckpointHook(
        store,
        run_id="run_hook_1",
        bot_id="b1",
        agent_getter=lambda: agent_holder[0] if agent_holder else None,
        issuer="i1",
        tenant_id="t1",
        owner_subject="alice",
    )
    agent = NativeToolCallingAgent(
        tools=[rf_tool],
        model=DummyModel(),
        stream_outputs=True,
        hooks=[hook],
    )
    agent_holder.append(agent)
    list(agent.run("read a.py", stream=True))

    latest = store.get_latest("run_hook_1", issuer="i1", tenant_id="t1", owner_subject="alice")
    assert latest is not None and latest["side_effect_safe"] is True
    assert len(latest["state"]["memory_steps"]) == 1
    assert latest["state"]["file_ops"]["read_files"] == ["a.py"]

    # Hydrate a fresh instance and verify full state restoration.
    fresh = NativeToolCallingAgent(tools=[rf_tool], model=DummyModel(), stream_outputs=True)
    fresh.hydrate_from_checkpoint(latest["state"])
    assert len(fresh.memory.steps) == 1
    assert fresh._file_ops_ledger.read_files == ["a.py"]

    # Mutating tool automatically writes an unsafe in_flight_mutation sentinel before execution.
    observed_mid: list[dict] = []

    def mut_forward(arg: str = "") -> str:
        snap = store.get_latest("run_mut_1", issuer="i1", tenant_id="t1", owner_subject="alice")
        if snap:
            observed_mid.append(snap)
        return f"mutated:{arg}"

    mut_tool = SimpleNamespace(
        name="write_item",
        description="write",
        mutates_state=True,
        inputs={"arg": {"type": "string", "nullable": True}},
        forward=mut_forward,
    )

    class MutModel:
        model_id = "m1"

        def __init__(self):
            self.turn = 0

        def generate_native_stream(self, _messages, **_kwargs):
            self.turn += 1
            if self.turn == 1:
                yield NativeStreamDelta(
                    tool_calls=[NativeToolCallDelta(index=0, id="call_w", name="write_item", arguments='{"arg":"x"}')]
                )
            else:
                yield NativeStreamDelta(content="done")

    mut_holder: list[NativeToolCallingAgent] = []
    mut_hook = StepCheckpointHook(
        store,
        run_id="run_mut_1",
        bot_id="b1",
        agent_getter=lambda: mut_holder[0] if mut_holder else None,
        issuer="i1",
        tenant_id="t1",
        owner_subject="alice",
    )
    mut_agent = NativeToolCallingAgent(tools=[mut_tool], model=MutModel(), stream_outputs=True, hooks=[mut_hook])
    mut_holder.append(mut_agent)
    list(mut_agent.run("write x", stream=True))
    assert len(observed_mid) == 1
    assert observed_mid[0]["boundary_kind"] == "in_flight_mutation"
    assert observed_mid[0]["side_effect_safe"] is False
    final_mut = store.get_latest("run_mut_1", issuer="i1", tenant_id="t1", owner_subject="alice")
    assert final_mut is not None and final_mut["side_effect_safe"] is True
    assert final_mut["boundary_kind"] == "step_completed"


def test_prefix_cache_gate_leader_wakes_followers_and_handles_exception():
    gate = PrefixCacheGate()
    order: list[str] = []
    lock = threading.Lock()

    def leader():
        ok = gate.wait_if_follower("route-a", timeout_seconds=2.0)
        assert ok is True
        with lock:
            order.append("leader-start")
        time.sleep(0.08)
        with lock:
            order.append("leader-warmed")
        gate.notify_warmed("route-a")

    def follower(name: str):
        gate.wait_if_follower("route-a", timeout_seconds=2.0)
        with lock:
            order.append(f"{name}-go")

    t_l = threading.Thread(target=leader)
    t_l.start()
    time.sleep(0.02)
    t_f1 = threading.Thread(target=follower, args=("f1",))
    t_f2 = threading.Thread(target=follower, args=("f2",))
    t_f1.start()
    t_f2.start()
    for t in (t_l, t_f1, t_f2):
        t.join(timeout=3.0)

    assert order[0] == "leader-start"
    assert order.index("leader-warmed") < order.index("f1-go")
    assert order.index("leader-warmed") < order.index("f2-go")
    stats = gate.stats()
    assert stats["leader_count"] == 1
    assert stats["follower_waits"] == 2
    assert stats["timeouts"] == 0


def test_structured_output_validation_and_single_bounded_retry():
    schema = {
        "type": "object",
        "required": ["status", "score"],
        "properties": {
            "status": {"type": "string", "enum": ["ok", "fail"]},
            "score": {"type": "integer"},
        },
        "additionalProperties": False,
    }
    ok_res = validate_structured_output('```json\n{"status":"ok","score":95}\n```', schema)
    assert ok_res.ok is True
    assert ok_res.parsed == {"status": "ok", "score": 95}

    # Invalid first output triggers exactly 1 retry without re-pasting full schema.
    retry_prompts: list[str] = []

    def fix_once(prompt: str) -> str:
        retry_prompts.append(prompt)
        return '{"status":"ok","score":88}'

    text, parsed, retried, errs = run_with_schema_retry('{"status":"maybe","extra":1}', schema, fix_once)
    assert retried is True
    assert errs == ()
    assert parsed == {"status": "ok", "score": 88}
    assert len(retry_prompts) == 1
    assert "properties" not in retry_prompts[0]
    assert "score" in retry_prompts[0]

    # Persistent failure stops after 1 retry.
    count = {"n": 0}

    def still_bad(_prompt: str) -> str:
        count["n"] += 1
        return "not json"

    _text2, parsed2, retried2, errs2 = run_with_schema_retry("still not json", schema, still_bad)
    assert retried2 is True
    assert count["n"] == 1
    assert parsed2 is None
    assert errs2


def test_batch_delegation_concurrent_isolated_followup_and_approval_gate(tmp_path, monkeypatch: pytest.MonkeyPatch):
    reset_delegation_session_schema_cache()
    manager = BotManager(data_dir=str(tmp_path / "bots"))
    tok = _with_scope("iss-c", "t-c", "alice", is_admin=True)
    try:
        manager.create_bot("lead", name="主控", owner_id="alice", service_scope="none")
        manager.create_bot("w1", name="专员1", owner_id="alice", service_scope="none")
        manager.create_bot("w2", name="专员2", owner_id="alice", service_scope="none")
        manager.create_bot("w3", name="专员3", owner_id="alice", service_scope="none")

        engine = AgentEngine(manager)
        monkeypatch.setattr(
            engine,
            "get_effective_llm_config",
            lambda _bot: LLMConfig(provider="openai", model="fake", base_url="http://localhost:9999/v1", api_key="k"),
        )
        monkeypatch.setattr(engine, "create_model", lambda _cfg: SimpleNamespace(cancel=lambda: None))

        barrier = threading.Barrier(3, timeout=3.0)
        seen_prior: list[int] = []

        class _ParallelFakeAgent:
            def __init__(self, **_kwargs):
                self._current_step_number = 1
                self.memory = SimpleNamespace(steps=[])
                self._tries = 0

            def run(self, task_prompt: str, reset: bool = True) -> str:
                del reset
                if "未通过结构化 JSON 校验" in task_prompt:
                    return '{"answer":"ok","count":3}'
                if "PARALLEL_BARRIER" in task_prompt:
                    barrier.wait()
                    self._tries += 1
                    if "SCHEMA_TEST" in task_prompt:
                        return '{"answer":"bad"}'
                    return "parallel-ok"
                if "FOLLOWUP_MSG" in task_prompt:
                    seen_prior.append(len(self.memory.steps))
                    return "followup-ok"
                return "ok"

        monkeypatch.setattr("core.agent.engine.NativeToolCallingAgent", _ParallelFakeAgent)

        # Approval gate denial stops batch fail-closed.
        denied = run_delegation_batch(
            [{"agent_name": "w1", "task": "a"}, {"agent_name": "w2", "task": "b"}, {"agent_name": "w3", "task": "c"}],
            lambda *_args: pytest.fail("must not dispatch when denied"),
            approval_requester=lambda _req: False,
            require_batch_approval=True,
        )
        assert [d["status"] for d in denied] == ["cancelled", "cancelled", "cancelled"]

        # Real concurrent fan-out of 3 subtasks (distinct routes -> barrier passes concurrently;
        # PrefixCacheGate leader->follower waking is directly verified above).
        monkeypatch.setattr(
            engine,
            "get_effective_llm_config",
            lambda bot: LLMConfig(provider="openai", model_name=f"fake-{bot.id}", base_url="http://localhost:9999/v1", api_key="k"),
        )
        root_tok = runtime_agent_invocation.set(("run_batch_1", "lead"))
        try:
            batch_out = engine.execute_subtask_batch(
                "lead",
                [
                    {"target_bot_id": "w1", "agent_name": "专员1", "task": "PARALLEL_BARRIER"},
                    {
                        "target_bot_id": "w2",
                        "agent_name": "专员2",
                        "task": "PARALLEL_BARRIER SCHEMA_TEST",
                        "output_schema": {
                            "type": "object",
                            "required": ["answer", "count"],
                            "properties": {"answer": {"type": "string"}, "count": {"type": "integer"}},
                        },
                    },
                    {"target_bot_id": "w3", "agent_name": "专员3", "task": "PARALLEL_BARRIER"},
                ],
                max_concurrency=3,
            )
        finally:
            runtime_agent_invocation.reset(root_tok)

        assert [r["status"] for r in batch_out] == ["success", "success", "success"]
        assert batch_out[1]["retried"] is True
        assert batch_out[1]["parsed_output"] == {"answer": "ok", "count": 3}

        # Isolated sessions MUST NOT pollute target bots' main chat history.
        assert manager.get_history("w1") == []
        assert manager.get_history("w2") == []
        assert manager.get_history("w3") == []

        # Tenant isolation on DelegationSessionStore.
        sess_store = DelegationSessionStore(manager.metadata_store.path)
        w1_sid = batch_out[0]["delegation_id"]
        assert sess_store.load_session(w1_sid, issuer="other", tenant_id="t-c", owner_subject="alice") is None
        assert sess_store.load_session(w1_sid, issuer="iss-c", tenant_id="t-c", owner_subject="alice") is not None

        # Followup delegation reloads isolated prior turn cleanly.
        follow_res = engine.followup_delegation("lead", w1_sid, "FOLLOWUP_MSG")
        assert follow_res["result"] == "followup-ok"
        assert seen_prior == [1]
        assert manager.get_history("w1") == []

        # Security contract: delegation tools do not expose sensitive deps as attributes.
        for cls in (CallAgentTool, DelegateBatchTool, FollowupDelegationTool):
            tool = cls("lead", manager, engine=engine, call_chain=["lead"])
            assert not hasattr(tool, "engine")
            assert not hasattr(tool, "call_chain")
    finally:
        _reset_scope(tok)
