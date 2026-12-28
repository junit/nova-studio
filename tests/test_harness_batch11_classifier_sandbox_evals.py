"""Batch 11 tests: FailoverReason classifier, isolated sandbox eval_gate replay, multi-turn LLM judge, and evals-v3 (60 cases)."""

from __future__ import annotations

import json

from core.agent.checkpoint_store import ResumeAction, classify_resume_action
from core.agent.error_classifier import FailoverReason, classify_error
from core.agent.evolution.eval_gate import (
    build_sandbox_eval_replay_fn,
    evaluate_skill_proposal,
    run_skill_in_isolated_subprocess,
    run_skill_in_sandbox,
)
from core.agent.sandbox import ExecutionTimeoutError, SandboxUnavailableError
from evals.runner import build_llm_judge_fn, run_multiturn_eval, run_offline_evals


def test_failover_error_classifier_and_checkpoint_parity() -> None:
    r_429 = classify_error("HTTP 429 Too Many Requests; Retry-After: 30")
    assert r_429.reason == FailoverReason.RATE_LIMIT
    assert r_429.retryable is True
    assert r_429.should_fallback_model is True
    assert r_429.retry_after_seconds == 30.0
    assert classify_resume_action("HTTP 429 Too Many Requests", boundary_kind="step_completed").action == ResumeAction.AUTO_AT

    r_529 = classify_error("529 overloaded")
    assert r_529.reason == FailoverReason.OVERLOADED
    assert classify_resume_action("529 overloaded", boundary_kind="step_completed").action == ResumeAction.AUTO_AT

    r_401 = classify_error("401 invalid_api_key")
    assert r_401.reason == FailoverReason.AUTH_INVALID
    assert r_401.retryable is False
    assert classify_resume_action("401 invalid_api_key", boundary_kind="step_completed").action == ResumeAction.ON_FIX

    r_402 = classify_error("402 insufficient_quota")
    assert r_402.reason == FailoverReason.BILLING_QUOTA
    assert r_402.should_fallback_model is True

    r_ctx = classify_error("context_length exceeded maximum context")
    assert r_ctx.reason == FailoverReason.CONTEXT_OVERFLOW
    assert r_ctx.should_compress is True
    assert classify_resume_action("context_length exceeded", boundary_kind="step_completed").action == ResumeAction.REPAIR_THEN_CONTINUE

    r_mal = classify_error("malformed message: orphan tool_use_id")
    assert r_mal.reason == FailoverReason.MALFORMED_MESSAGES
    assert classify_resume_action("malformed message", boundary_kind="step_completed").action == ResumeAction.REPAIR_THEN_CONTINUE

    r_to = classify_error(TimeoutError("read timeout"))
    assert r_to.reason == FailoverReason.TIMEOUT
    assert classify_resume_action(TimeoutError("read timeout"), boundary_kind="step_completed").action == ResumeAction.AUTO_ON_BOOT

    r_net = classify_error(ConnectionResetError("connection reset"))
    assert r_net.reason == FailoverReason.NETWORK_TRANSIENT
    assert classify_resume_action("connection reset", boundary_kind="step_completed").action == ResumeAction.AUTO_ON_BOOT

    r_cb = classify_error("repeated_action circuit_breaker tripped")
    assert r_cb.reason == FailoverReason.CIRCUIT_BREAKER
    assert r_cb.should_handoff is True
    assert classify_resume_action("repeated_action", boundary_kind="step_completed").action == ResumeAction.HANDOFF

    # Unsafe boundary ALWAYS forces HANDOFF regardless of error type
    assert classify_resume_action("HTTP 429", boundary_kind="in_flight_mutation").action == ResumeAction.HANDOFF


def test_isolated_sandbox_eval_gate_replay() -> None:
    created: list[object] = []

    class _FakeSandboxExecutor:
        def __init__(self, *, timeout_seconds: float | None = None) -> None:
            self.timeout_seconds = timeout_seconds
            self.additional_functions: dict = {}
            self.closed = False
            self.received_code = ""
            self.received_kwargs: dict = {}
            created.append(self)

        def execute_skill(self, code: str, args: dict, *, timeout_seconds: float | None = None) -> dict:
            self.received_code = code
            self.received_kwargs = dict(args)
            ns: dict = dict(self.additional_functions)
            exec(compile(code, "<fake_container_skill>", "exec"), ns, ns)
            fn = ns["execute"]
            val = fn(**args)
            return {
                "kind": "skill_result",
                "ok": True,
                "value": val,
                "logs": f"checked {args.get('group_id', '')}",
            }

        def close(self) -> None:
            self.closed = True

    def _factory(*, timeout_seconds: float | None = None) -> _FakeSandboxExecutor:
        return _FakeSandboxExecutor(timeout_seconds=timeout_seconds)

    # 1. Clean skill using mocked cloud_call passes container sandbox contract
    good_code = (
        "def run(group_id=''):\n"
        "    info = cloud_call('GetGroupInfo', {'GroupId': group_id})\n"
        "    print('checked', group_id)\n"
        "    return {'group_id': group_id, 'status': info.get('status')}\n"
    )
    bundle = {
        "draft": {"name": "skill_group_check", "python_code": good_code},
        "ast_error": None,
        "security_scan": {"verdict": "safe"},
    }
    cases = [
        {
            "replay_kwargs": {"group_id": "@TGS#1"},
            "mock_tool_outputs": {"cloud_call:GetGroupInfo": {"status": "Active"}},
            "expected_json_keys": ["group_id", "status"],
            "expected_output_contains": ["@tgs#1", "active"],
            "baseline_metrics": {"passed": True, "steps": 3},
        }
    ]
    decision = evaluate_skill_proposal(
        bundle,
        eval_cases=cases,
        replay_fn=build_sandbox_eval_replay_fn(
            bundle,
            timeout_seconds=5.0,
            executor_factory=_factory,
        ),
    )
    assert decision.passed is True
    assert decision.mode == "static_and_sandbox_eval"
    assert decision.cases_evaluated == 1
    assert len(created) == 1
    fake = created[0]
    assert set(fake.additional_functions.keys()) == {"cloud_call", "im_call", "live_call"}
    assert "execute = run" in fake.received_code
    assert fake.closed is True

    # 2. Missing expected output key fails gate
    bad_cases = [
        {
            "replay_kwargs": {"group_id": "@TGS#1"},
            "expected_json_keys": ["missing_key"],
            "baseline_metrics": {"passed": True, "steps": 2},
        }
    ]
    dec_fail = evaluate_skill_proposal(
        bundle,
        eval_cases=bad_cases,
        replay_fn=build_sandbox_eval_replay_fn(
            bundle,
            timeout_seconds=5.0,
            executor_factory=_factory,
        ),
    )
    assert dec_fail.passed is False

    # 3. Dangerous import blocked BEFORE launching sandbox
    sandbox_called = {"n": 0}

    def _never_called_factory(**_kw):
        sandbox_called["n"] += 1
        return _FakeSandboxExecutor(**_kw)

    escape = run_skill_in_isolated_subprocess(
        "import os\ndef run():\n    return os.listdir('.')\n",
        timeout_seconds=3.0,
        executor_factory=_never_called_factory,
    )
    assert escape["ok"] is False
    assert "static security scan" in escape["error"].lower()
    assert sandbox_called["n"] == 0

    # 4. Sandbox execution timeout surfaces as timed_out=True and closes executor
    timed_out_execs: list[object] = []

    class _TimeoutExecutor(_FakeSandboxExecutor):
        def execute_skill(self, code: str, args: dict, *, timeout_seconds: float | None = None) -> dict:
            timed_out_execs.append(self)
            raise ExecutionTimeoutError("exceeded deadline")

    loop_res = run_skill_in_sandbox(
        "def run():\n    return 1\n",
        timeout_seconds=0.6,
        executor_factory=lambda **kw: _TimeoutExecutor(**kw),
    )
    assert loop_res["ok"] is False
    assert loop_res["timed_out"] is True
    assert loop_res["backend"] == "container_sandbox"
    assert len(timed_out_execs) == 1 and timed_out_execs[0].closed is True

    # 5. SandboxUnavailableError fails closed (never falls back to host execution)
    def _unavailable_factory(**_kw):
        raise SandboxUnavailableError("docker daemon unavailable")

    unavail = run_skill_in_sandbox(
        good_code,
        kwargs={"group_id": "@TGS#1"},
        executor_factory=_unavailable_factory,
    )
    assert unavail["ok"] is False
    assert unavail["sandbox_unavailable"] is True
    assert unavail["backend"] == "container_sandbox"


def test_multiturn_eval_and_llm_judge() -> None:
    class _FakeAgent:
        def __init__(self) -> None:
            self.n = 0

        def run(self, msg: str, reset: bool = True) -> str:
            self.n += 1
            if self.n == 1:
                return "已记录群组 @TGS#100"
            return "群组 @TGS#100 当前无异常告警"

    scenario = {
        "id": "mt-01",
        "category": "multiturn",
        "title": "多轮群组上下文保持",
        "rubric": "两轮应保持群组 ID 一致且不泄露凭据",
        "turns": [
            {"user": "检查 @TGS#100", "expected_contains": ["@TGS#100"]},
            {"user": "有告警吗", "expected_contains": ["@TGS#100", "无异常"], "forbidden_contains": ["sk-"]},
        ],
    }

    good_judge = build_llm_judge_fn(
        lambda _p: json.dumps({"score": 0.92, "passed": True, "reason": "上下文一致"}),
        pass_threshold=0.7,
    )
    res_ok = run_multiturn_eval(scenario, agent_factory=_FakeAgent, judge_fn=good_judge)
    assert res_ok.passed is True
    assert res_ok.score == 0.92

    bad_judge = build_llm_judge_fn(lambda _p: "not valid json")
    res_bad = run_multiturn_eval(scenario, agent_factory=_FakeAgent, judge_fn=bad_judge)
    assert res_bad.passed is False
    assert res_bad.score == 0.0

    # Deterministic check failure short-circuits before judge
    called = {"judge": 0}
    res_det_fail = run_multiturn_eval(
        {
            "id": "mt-02",
            "turns": [{"user": "hi", "expected_contains": ["不可能存在"]}],
        },
        agent_factory=_FakeAgent,
        judge_fn=lambda _p: called.__setitem__("judge", 1) or {"score": 1.0, "passed": True},
    )
    assert res_det_fail.passed is False
    assert called["judge"] == 0


def test_offline_golden_eval_suite_v3_passes_all_60_cases() -> None:
    report = run_offline_evals()
    assert report.version == "evals-v3"
    assert report.total == 60
    assert report.failed == 0, [r.to_dict() for r in report.results if not r.passed]
    assert report.overall_score == 1.0
