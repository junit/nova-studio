"""Batch A regression tests verifying production hot-path wiring for:
1. error_classifier -> model_streaming (_ModelRetryer & is_failover_eligible_error)
2. isolated sandbox eval_gate -> engine_post_run.schedule_after_turn_evolution
3. LANE_INTERACTIVE command lane -> run_workers.execute_run_worker
4. --multiturn / --judge CLI -> scripts/run_evals.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest

from core.agent import engine_post_run, model_streaming, run_workers
from core.agent.command_lanes import command_lane_scheduler
from core.agent.error_classifier import FailoverReason, classify_error
from core.agent.model_streaming import _ModelRetryer, is_failover_eligible_error
from core.agent.run_entity import AgentRun
from evals.runner import build_llm_judge_fn, run_multiturn_suite


class _HttpStatusError(Exception):
    def __init__(self, message: str, status_code: int, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})


# ---------------------------------------------------------------------------
# 1. error_classifier -> model_streaming
# ---------------------------------------------------------------------------

def test_classifier_extracts_retry_after_header_and_transport_classes():
    err = _HttpStatusError("rate limited", 429, headers={"Retry-After": "7"})
    cls = classify_error(err)
    assert cls.reason == FailoverReason.RATE_LIMIT
    assert cls.retryable is True
    assert cls.retry_after_explicit is True
    assert cls.retry_after_seconds == 7.0

    t_cls = classify_error(httpx2.ReadTimeout("timed out"))
    assert t_cls.reason == FailoverReason.TIMEOUT
    assert t_cls.retryable is True
    assert t_cls.should_fallback_model is True

    c_cls = classify_error(httpx2.ConnectError("connection refused"))
    assert c_cls.reason == FailoverReason.NETWORK_TRANSIENT
    assert c_cls.retryable is True
    assert c_cls.should_fallback_model is True


def test_retrier_and_failover_delegate_to_error_classifier(monkeypatch: pytest.MonkeyPatch):
    assert _ModelRetryer._is_retryable(_HttpStatusError("limit", 429)) is True
    assert _ModelRetryer._is_retryable(_HttpStatusError("unavailable", 503)) is True
    assert _ModelRetryer._is_retryable(httpx2.ReadTimeout("slow")) is True
    assert _ModelRetryer._is_retryable(httpx2.ConnectError("reset")) is True

    assert _ModelRetryer._is_retryable(_HttpStatusError("bad request", 400)) is False
    assert _ModelRetryer._is_retryable(_HttpStatusError("unauthorized", 401)) is False
    assert _ModelRetryer._is_retryable(_HttpStatusError("forbidden", 403)) is False
    assert _ModelRetryer._is_retryable(RuntimeError("context_length exceeded")) is False
    assert _ModelRetryer._is_retryable(RuntimeError("模型请求已取消")) is False

    # Retry-After header is respected when wait_seconds > 0
    slept: list[float] = []
    monkeypatch.setattr(model_streaming.time, "sleep", slept.append)
    calls = {"n": 0}

    def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HttpStatusError("slow down", 429, headers={"Retry-After": "4"})
        return "ok"

    retrier = _ModelRetryer(max_attempts=2, wait_seconds=0.5)
    assert retrier(_flaky) == "ok"
    assert slept == [4.0]

    # Failover eligibility
    assert is_failover_eligible_error(_HttpStatusError("limit", 429)) is True
    assert is_failover_eligible_error(_HttpStatusError("bad gateway", 502)) is True
    assert is_failover_eligible_error(_HttpStatusError("unauthorized", 401)) is True
    assert is_failover_eligible_error(_HttpStatusError("model not found", 404)) is True
    assert is_failover_eligible_error(httpx2.ReadTimeout("timeout")) is True

    assert is_failover_eligible_error(_HttpStatusError("bad request", 400)) is False
    assert is_failover_eligible_error(_HttpStatusError("unprocessable", 422)) is False
    assert is_failover_eligible_error(_HttpStatusError("resource missing", 404)) is False
    assert is_failover_eligible_error(RuntimeError("context_length exceeded")) is False
    assert is_failover_eligible_error(RuntimeError("cancelled by user")) is False


# ---------------------------------------------------------------------------
# 2. sandbox eval_gate -> engine_post_run.schedule_after_turn_evolution
# ---------------------------------------------------------------------------

def test_engine_post_run_wires_sandbox_eval_gate(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from core.agent import eval_store as eval_store_mod
    from core.agent import evolution as evolution_mod
    from core.agent.evolution import eval_gate as eval_gate_mod

    db_path = str(tmp_path / "evo.db")
    captured_replay_modes: list[str] = []
    sandbox_calls: list[dict[str, object]] = []

    def _fake_run_skill_in_sandbox(python_code, *, kwargs=None, **_rest):
        sandbox_calls.append({"code": python_code, "kwargs": dict(kwargs or {})})
        return {
            "ok": True,
            "result": {"doubled": 42},
            "stdout": '{"doubled": 42}',
            "error": "",
            "timed_out": False,
            "backend": "container_sandbox",
        }

    monkeypatch.setattr(eval_gate_mod, "run_skill_in_sandbox", _fake_run_skill_in_sandbox)

    fake_case = {
        "id": "case-sandbox-1",
        "bot_id": "bot-evo",
        "sandbox_replay": True,
        "replay_kwargs": {"x": 21},
        "expected_json_keys": ["doubled"],
        "expected_output_contains": ["42"],
    }
    monkeypatch.setattr(
        eval_store_mod.EvalStore,
        "list_cases",
        lambda self, **_kw: [fake_case],
    )
    monkeypatch.setattr(
        evolution_mod.after_turn_scheduler,
        "schedule",
        lambda _key, fn: fn(),
    )

    def _fake_analyze(**kwargs):
        replay_fn = kwargs["replay_fn"]
        res = replay_fn(fake_case, {"python_code": "def run(x=0):\n    return {'doubled': x * 2}\n"})
        captured_replay_modes.append(str(res.get("execution_mode") or ""))
        assert res["candidate_passed"] is True

    monkeypatch.setattr(evolution_mod, "analyze_turn_for_evolution", _fake_analyze)

    fake_engine = SimpleNamespace(
        manager=SimpleNamespace(
            metadata_store=SimpleNamespace(path=db_path),
            get_high_risk_keywords=lambda: [],
            list_script_skills=lambda _bot_id: [],
        ),
        create_summary_model=lambda _cfg: None,
    )
    tool_calls = [{"name": "cloud_call", "args": {"action": "Ping"}, "is_error": False} for _ in range(5)]

    monkeypatch.setenv("NOVA_STUDIO_SKILL_SANDBOX_EVAL_ENABLED", "true")
    engine_post_run.schedule_after_turn_evolution(
        fake_engine,
        bot_id="bot-evo",
        hierarchical_ctx=None,
        user_message="run job",
        final_answer="done",
        llm_cfg=SimpleNamespace(api_key=""),
        accumulated_tool_calls=tool_calls,
        accumulated_code_blocks=[],
    )
    assert captured_replay_modes == ["sandbox_replay"]
    assert len(sandbox_calls) == 1
    assert sandbox_calls[0]["kwargs"] == {"x": 21}

    # Disable env flag -> falls back to structural replay (no sandbox_replay mode)
    captured_modes_fallback: list[str] = []

    def _fake_analyze_fallback(**kwargs):
        replay_fn = kwargs["replay_fn"]
        res = replay_fn(fake_case, {"python_code": "def run(x=0):\n    return {'doubled': x * 2}\n"})
        captured_modes_fallback.append(str(res.get("execution_mode") or ""))

    monkeypatch.setattr(evolution_mod, "analyze_turn_for_evolution", _fake_analyze_fallback)
    monkeypatch.setenv("NOVA_STUDIO_SKILL_SANDBOX_EVAL_ENABLED", "false")
    engine_post_run.schedule_after_turn_evolution(
        fake_engine,
        bot_id="bot-evo",
        hierarchical_ctx=None,
        user_message="run job",
        final_answer="done",
        llm_cfg=SimpleNamespace(api_key=""),
        accumulated_tool_calls=tool_calls,
        accumulated_code_blocks=[],
    )
    assert len(sandbox_calls) == 1
    assert captured_modes_fallback != ["sandbox_replay"]


# ---------------------------------------------------------------------------
# 3. LANE_INTERACTIVE -> run_workers.execute_run_worker
# ---------------------------------------------------------------------------

def test_execute_run_worker_acquires_interactive_lane_and_serializes_same_session():
    observed_active_in_stream: list[int] = []
    concurrency_lock = threading.Lock()
    state = {"in_flight": 0, "max_in_flight": 0}

    class _FakeEngine:
        def run_agent_stream(self, *_args, **_kwargs):
            snap = command_lane_scheduler.snapshot_stats()
            observed_active_in_stream.append(int(snap["lanes"]["interactive"]["active"]))
            with concurrency_lock:
                state["in_flight"] += 1
                state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
            try:
                time.sleep(0.08)
                yield {"event": "done", "data": {"status": "success"}}
            finally:
                with concurrency_lock:
                    state["in_flight"] -= 1

    class _FakeManager:
        _lock = threading.Lock()
        active_bot_runs: dict[str, str] = {}

        def _start_remote_control_watcher(self, _run):
            return lambda: None

        def _evict_stale_runs_unlocked(self):
            return None

    run1 = AgentRun("run-lane-1", "bot-lane", "hi 1", user_id="u1", issuer="iss", tenant_id="t1")
    run2 = AgentRun("run-lane-2", "bot-lane", "hi 2", user_id="u1", issuer="iss", tenant_id="t1")
    mgr = _FakeManager()
    eng = _FakeEngine()

    t1 = threading.Thread(target=run_workers.execute_run_worker, args=(mgr, run1, eng, None))
    t2 = threading.Thread(target=run_workers.execute_run_worker, args=(mgr, run2, eng, None))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert len(observed_active_in_stream) == 2
    assert all(count >= 1 for count in observed_active_in_stream)
    assert state["max_in_flight"] == 1
    assert run1.status == "done" and run2.status == "done"


# ---------------------------------------------------------------------------
# 4. scripts/run_evals.py --multiturn & --judge CLI
# ---------------------------------------------------------------------------

def test_run_evals_cli_multiturn_and_judge_skip(tmp_path, monkeypatch: pytest.MonkeyPatch):
    repo_root = Path(__file__).resolve().parent.parent
    out_file = tmp_path / "eval_mt.json"
    env = {"PATH": subprocess.os.environ.get("PATH", "")}
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/run_evals.py",
            "--multiturn",
            "--judge",
            "--min-pass-rate",
            "1.0",
            "--json-out",
            str(out_file),
        ],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Multi-turn Evals (judge=off): 3/3 passed (100.0%)" in proc.stdout
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["multiturn"]["total"] == 3
    assert saved["multiturn"]["overall_score"] == 1.0
    assert saved["multiturn"]["judge_enabled"] is False
    assert "judge_skipped_reason" in saved["multiturn"]

    # Mocked fail-closed judge catches malformed output cleanly
    bad_judge = build_llm_judge_fn(lambda _prompt: "not json")
    res = run_multiturn_suite(judge_fn=bad_judge)
    assert res["judge_enabled"] is True
    assert res["failed"] == res["total"]
    assert res["overall_score"] == 0.0
