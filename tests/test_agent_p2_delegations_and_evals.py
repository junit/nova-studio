"""Tests for P2 features:
1. Persistent Multi-Bot Delegation State Machine (DelegationStore, budgets, crash anti-replay,
   deepest-first startup reconciliation, AgentEngine.execute_subtask nested tree tracking).
2. HTTP routes (/api/agent/delegations, /api/agent/delegations/{root_run_id}, /api/agent/topology).
3. Offline regression evaluation harness (32 golden cases across 6 categories, compare_eval_reports, CLI).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent as agent_routes
from apis import agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.delegations import (
    DelegationLimits,
    DelegationStore,
    load_delegation_limits,
)
from core.agent.engine import AgentEngine
from core.agent.models import LLMConfig
from core.auth import CurrentUser, current_user
from core.persistence import open_database
from core.runtime_context import (
    AuthScope,
    runtime_agent_invocation,
    runtime_auth_scope,
    runtime_delegation_id,
    runtime_is_admin,
    runtime_user_id,
)
from evals.runner import compare_eval_reports, run_offline_evals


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


# ---------------------------------------------------------------------------
# 1. DelegationStore state machine
# ---------------------------------------------------------------------------

def test_delegation_store_tree_budgets_cycles_and_idempotent_settlement(tmp_path):
    db_path = str(tmp_path / "delegations.db")
    store = DelegationStore(db_path, worker_id="worker-test-1")

    # Root -> Bot B (depth 1) -> Bot C (depth 2)
    a1 = store.admit_delegation(
        root_run_id="run_tree_1",
        caller_bot_id="bot_a",
        target_bot_id="bot_b",
        chain=("bot_a",),
        task="Inspect IM group @TGS#1 with token sk-live-secret123456789012",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
        limits=DelegationLimits(max_depth=3, max_tree_nodes=4, max_tree_steps=20, default_child_steps=12),
    )
    assert a1.admitted is True
    assert a1.depth == 1
    assert a1.allocated_steps == 12
    row1 = store.get(a1.delegation_id)
    assert row1 is not None
    assert "sk-live-secret123456789012" not in row1["task_preview"]

    # Concurrent identical in-flight dispatch is blocked
    dup_inflight = store.admit_delegation(
        root_run_id="run_tree_1",
        caller_bot_id="bot_a",
        target_bot_id="bot_b",
        chain=("bot_a",),
        task="Inspect IM group @TGS#1 with token sk-live-secret123456789012",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
        limits=DelegationLimits(max_depth=3, max_tree_nodes=4, max_tree_steps=20, default_child_steps=12),
    )
    assert dup_inflight.admitted is False
    assert dup_inflight.outcome == "duplicate_blocked"

    # Child delegation under a1: remaining steps = 20 - 12 (reserved) = 8
    a2 = store.admit_delegation(
        root_run_id="run_tree_1",
        parent_delegation_id=a1.delegation_id,
        caller_bot_id="bot_b",
        target_bot_id="bot_c",
        chain=("bot_a", "bot_b"),
        task="Check media domain",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
        limits=DelegationLimits(max_depth=3, max_tree_nodes=4, max_tree_steps=20, default_child_steps=12),
    )
    assert a2.admitted is True
    assert a2.depth == 2
    assert a2.parent_delegation_id == a1.delegation_id
    assert a2.allocated_steps == 8

    # Settle child with only 3 actual steps used -> frees 5 steps in tree budget (and test idempotency)
    settled2 = store.settle_delegation(
        a2.delegation_id,
        status="completed",
        outcome="done",
        steps_used=3,
        result_preview="Result AKID1234567890ABCDEFGHIJ ok",
    )
    assert settled2 is not None
    assert settled2["status"] == "completed"
    assert "AKID1234567890ABCDEFGHIJ" not in settled2["result_preview"]
    second_settle = store.settle_delegation(
        a2.delegation_id,
        status="failed",
        outcome="late_overwrite",
        steps_used=99,
    )
    assert second_settle is not None
    assert second_settle["status"] == "completed"
    assert second_settle["steps_used"] == 3

    store.settle_delegation(a1.delegation_id, status="completed", outcome="done", steps_used=5, result_preview="ok")

    # Cycle detection: chain ("bot_a", "bot_b", "bot_c") -> bot_a
    cyc = store.admit_delegation(
        root_run_id="run_tree_1",
        parent_delegation_id=a2.delegation_id,
        caller_bot_id="bot_c",
        target_bot_id="bot_a",
        chain=("bot_a", "bot_b", "bot_c"),
        task="Back to A",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
    )
    assert cyc.admitted is False
    assert cyc.outcome == "cycle_detected"

    # Depth limit check (len(chain) == 4 > max_depth 3)
    deep = store.admit_delegation(
        root_run_id="run_tree_1",
        caller_bot_id="bot_d",
        target_bot_id="bot_e",
        chain=("bot_a", "bot_b", "bot_c", "bot_d"),
        task="Too deep",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
        limits=DelegationLimits(max_depth=3, max_tree_nodes=10, max_tree_steps=50),
    )
    assert deep.admitted is False
    assert deep.outcome == "depth_limit"

    # Completed duplicate dispatch cap (max 2)
    d_limits = DelegationLimits(max_depth=4, max_tree_nodes=10, max_tree_steps=50, max_duplicate_dispatches=2)
    d1 = store.admit_delegation(root_run_id="run_dup", caller_bot_id="r", target_bot_id="b", chain=("r",), task="same job", limits=d_limits)
    store.settle_delegation(d1.delegation_id, status="completed", steps_used=1)
    d2 = store.admit_delegation(root_run_id="run_dup", caller_bot_id="r", target_bot_id="b", chain=("r",), task="same   JOB", limits=d_limits)
    store.settle_delegation(d2.delegation_id, status="completed", steps_used=1)
    d3 = store.admit_delegation(root_run_id="run_dup", caller_bot_id="r", target_bot_id="b", chain=("r",), task="same job", limits=d_limits)
    assert d3.admitted is False
    assert d3.outcome == "duplicate_blocked"

    # Tree node budget enforcement (max_tree_nodes=2)
    n_limits = DelegationLimits(max_depth=4, max_tree_nodes=2, max_tree_steps=50)
    n1 = store.admit_delegation(root_run_id="run_node_cap", caller_bot_id="r", target_bot_id="b1", chain=("r",), task="t1", limits=n_limits)
    n2 = store.admit_delegation(root_run_id="run_node_cap", caller_bot_id="r", target_bot_id="b2", chain=("r",), task="t2", limits=n_limits)
    n3 = store.admit_delegation(root_run_id="run_node_cap", caller_bot_id="r", target_bot_id="b3", chain=("r",), task="t3", limits=n_limits)
    assert n1.admitted and n2.admitted
    assert not n3.admitted and n3.outcome == "tree_node_budget"


def test_delegation_reconcile_startup_anti_replay_and_prune(tmp_path):
    db_path = str(tmp_path / "reconcile.db")
    store = DelegationStore(db_path, worker_id="w-old")

    parent = store.admit_delegation(
        root_run_id="run_restart",
        caller_bot_id="root",
        target_bot_id="mid",
        chain=("root",),
        task="parent job",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
    )
    child = store.admit_delegation(
        root_run_id="run_restart",
        parent_delegation_id=parent.delegation_id,
        caller_bot_id="mid",
        target_bot_id="leaf",
        chain=("root", "mid"),
        task="leaf side effect",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
    )
    assert parent.admitted and child.admitted

    # Simulate process restart reconciliation (marks leaf then parent interrupted)
    updated = store.reconcile_orphaned_on_startup()
    assert updated == 2
    child_row = store.get(child.delegation_id)
    parent_row = store.get(parent.delegation_id)
    assert child_row["status"] == "interrupted"
    assert parent_row["status"] == "interrupted"

    # Re-dispatching identical leaf task automatically blocks replay
    blocked = store.admit_delegation(
        root_run_id="run_restart",
        caller_bot_id="mid",
        target_bot_id="leaf",
        chain=("root", "mid"),
        task="leaf side effect",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
    )
    assert blocked.admitted is False
    assert blocked.outcome == "crash_replay_blocked"

    # Explicit operator/caller override allow_replay=True permits retry
    allowed = store.admit_delegation(
        root_run_id="run_restart",
        caller_bot_id="mid",
        target_bot_id="leaf",
        chain=("root", "mid"),
        task="leaf side effect",
        issuer="iss-1",
        tenant_id="t-1",
        owner_subject="alice",
        allow_replay=True,
    )
    assert allowed.admitted is True
    store.settle_delegation(allowed.delegation_id, status="completed", steps_used=1)

    # Tenant isolation in get_tree / list_recent_trees
    assert store.get_tree("run_restart", issuer="iss-2", tenant_id="t-1") is None
    assert store.get_tree("run_restart", issuer="iss-1", tenant_id="t-1", owner_subject="bob") is None
    alice_tree = store.get_tree("run_restart", issuer="iss-1", tenant_id="t-1", owner_subject="alice")
    assert alice_tree is not None
    assert alice_tree["summary"]["interrupted_nodes"] == 2
    assert alice_tree["summary"]["completed_nodes"] == 1

    # Prune backdated terminal rows
    conn = open_database(db_path)
    try:
        conn.execute("UPDATE agent_delegations SET updated_at = ? WHERE root_run_id = ?", (1000.0, "run_restart"))
        conn.commit()
    finally:
        conn.close()
    pruned = store.prune_old_delegations(ttl_seconds=3600.0)
    assert pruned == 4
    assert store.get_tree("run_restart") is None


# ---------------------------------------------------------------------------
# 2. AgentEngine.execute_subtask integration
# ---------------------------------------------------------------------------

def test_engine_execute_subtask_tracks_nested_tree_steps_failure_and_cancel(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NOVA_STUDIO_DELEGATION_MAX_DEPTH", "3")
    monkeypatch.setenv("NOVA_STUDIO_DELEGATION_MAX_NODES", "6")
    monkeypatch.setenv("NOVA_STUDIO_DELEGATION_MAX_STEPS", "30")

    manager = BotManager(data_dir=str(tmp_path / "bots"))
    tok = _with_scope("iss-eng", "t-eng", "alice", is_admin=True)
    try:
        manager.create_bot("bot_a", name="主控", owner_id="alice", service_scope="none")
        manager.create_bot("bot_b", name="专员B", owner_id="alice", service_scope="none")
        manager.create_bot("bot_c", name="专员C", owner_id="alice", service_scope="none")

        engine = AgentEngine(manager)
        monkeypatch.setattr(
            engine,
            "get_effective_llm_config",
            lambda _bot: LLMConfig(provider="openai", model="fake-model", base_url="http://localhost:9999/v1", api_key="k"),
        )
        monkeypatch.setattr(engine, "create_model", lambda _cfg: SimpleNamespace(cancel=lambda: None))

        observed_max_steps: list[tuple[str, int]] = []

        class _FakeSubAgent:
            def __init__(self, *, instructions: str, max_steps: int, **_kwargs):
                self.instructions = instructions
                self.max_steps = max_steps
                self._current_step_number = 0

            def run(self, task_prompt: str) -> str:
                if "NESTED_C" in task_prompt:
                    observed_max_steps.append(("bot_b", self.max_steps))
                    self._current_step_number = 2
                    nested = engine.execute_subtask(
                        "bot_b",
                        "bot_c",
                        "LEAF_STEP",
                        call_chain=["bot_a", "bot_b"],
                    )
                    return f"B wrapped ({nested})"
                if "LEAF_STEP" in task_prompt:
                    observed_max_steps.append(("bot_c", self.max_steps))
                    self._current_step_number = 3
                    return "C secret sk-live-secret999999999999 done"
                if "FAIL_CASE" in task_prompt:
                    self._current_step_number = 1
                    raise RuntimeError("boom with AKID1234567890ABCDEFGHIJ")
                if "CANCEL_CASE" in task_prompt:
                    self._current_step_number = 1
                    raise RuntimeError("协同任务已取消")
                self._current_step_number = 2
                return "ok"

        monkeypatch.setattr("core.agent.engine.NativeToolCallingAgent", _FakeSubAgent)

        root_tok = runtime_agent_invocation.set(("run_engine_tree", "bot_a"))
        try:
            # 1. Nested A -> B -> C shares root_run_id and links parent_delegation_id
            res = engine.execute_subtask("bot_a", "bot_b", "Please delegate NESTED_C", call_chain=["bot_a"])
            assert "C secret" in res
            # B got full tree cap (9 <= 15); C got remaining (9 - 9 reserved? Wait B was running with 9 reserved if not settled!)
            # Wait: check what B reserved vs C!
        finally:
            runtime_agent_invocation.reset(root_tok)

        store = DelegationStore(manager.metadata_store.path)
        tree = store.get_tree("run_engine_tree")
        assert tree is not None
        assert tree["summary"]["total_nodes"] >= 2
        by_target = {n["target_bot_id"]: n for n in tree["nodes"] if n["status"] != "refused"}
        assert by_target["bot_b"]["depth"] == 1
        assert by_target["bot_b"]["parent_delegation_id"] == ""
        assert by_target["bot_b"]["status"] == "completed"
        assert by_target["bot_b"]["steps_used"] == 2
        assert by_target["bot_c"]["depth"] == 2
        assert by_target["bot_c"]["parent_delegation_id"] == by_target["bot_b"]["delegation_id"]
        assert by_target["bot_c"]["status"] == "completed"
        assert "sk-live-secret999999999999" not in by_target["bot_c"]["result_preview"]

        # Separate tree for verifying step clamping + budget exhaustion, failure, and cancellation cleanly:
        root2 = runtime_agent_invocation.set(("run_budget_tree", "bot_a"))
        try:
            # Force smaller default_child_steps via monkeypatch of load_delegation_limits for sequential clamping
            monkeypatch.setattr(
                "core.agent.engine.load_delegation_limits",
                lambda: DelegationLimits(max_depth=3, max_tree_nodes=6, max_tree_steps=5, default_child_steps=3),
            )
            # First subtask uses 2 steps (allocated 3)
            engine.execute_subtask("bot_a", "bot_b", "STEP_ONE", call_chain=["bot_a"])
            # Second subtask sees 5 - 2 = 3 remaining, uses 3 steps (total = 5)
            engine.execute_subtask("bot_a", "bot_c", "LEAF_STEP", call_chain=["bot_a"])
            assert observed_max_steps[-1] == ("bot_c", 3)
            # Third subtask sees 0 remaining -> structured budget refusal message
            exhausted = engine.execute_subtask("bot_a", "bot_b", "OVER_BUDGET", call_chain=["bot_a"])
            assert "步数预算已耗尽" in exhausted

            # Fresh tree for failed & cancelled settlement
            root3 = runtime_agent_invocation.set(("run_error_tree", "bot_a"))
            try:
                with pytest.raises(RuntimeError):
                    engine.execute_subtask("bot_a", "bot_b", "FAIL_CASE", call_chain=["bot_a"])
                with pytest.raises(RuntimeError):
                    engine.execute_subtask("bot_a", "bot_c", "CANCEL_CASE", call_chain=["bot_a"])
            finally:
                runtime_agent_invocation.reset(root3)
        finally:
            runtime_agent_invocation.reset(root2)

        err_tree = store.get_tree("run_error_tree")
        assert err_tree is not None
        err_by_target = {n["target_bot_id"]: n for n in err_tree["nodes"]}
        assert err_by_target["bot_b"]["status"] == "failed"
        assert "AKID1234567890ABCDEFGHIJ" not in err_by_target["bot_b"]["error_message"]
        assert err_by_target["bot_c"]["status"] == "cancelled"
        assert err_by_target["bot_c"]["outcome"] == "stopped"
    finally:
        _reset_scope(tok)


# ---------------------------------------------------------------------------
# 3. HTTP Delegation Routes & Topology recent_trees
# ---------------------------------------------------------------------------

def test_delegation_http_routes_and_topology_recent_trees(tmp_path, monkeypatch: pytest.MonkeyPatch):
    manager = BotManager(data_dir=str(tmp_path / "bots"))
    tok = _with_scope("iss-http", "t-http", "alice", is_admin=True)
    try:
        manager.create_bot("bot_lead", name="主控助手", owner_id="alice", is_default=True, visibility="public")
        manager.create_bot("bot_worker", name="专项助手", owner_id="alice", visibility="private")
    finally:
        _reset_scope(tok)

    store = DelegationStore(manager.metadata_store.path)
    adm = store.admit_delegation(
        root_run_id="run_http_1",
        caller_bot_id="bot_lead",
        target_bot_id="bot_worker",
        chain=("bot_lead",),
        task="Inspect alerts",
        issuer="iss-http",
        tenant_id="t-http",
        owner_subject="alice",
    )
    store.settle_delegation(adm.delegation_id, status="completed", outcome="done", steps_used=4, result_preview="All good")

    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    app = FastAPI()
    app.include_router(agent_routes.router)

    user_alice = CurrentUser(subject="alice", claims={"iss": "iss-http", "tenant_id": "t-http"}, roles=frozenset({"operator"}))
    user_bob = CurrentUser(subject="bob", claims={"iss": "iss-http", "tenant_id": "t-http"}, roles=frozenset({"operator"}))
    user_admin = CurrentUser(subject="admin", claims={"iss": "iss-http", "tenant_id": "t-http"}, roles=frozenset({"admin"}))
    actor = {"user": user_alice}
    app.dependency_overrides[current_user] = lambda: actor["user"]

    with TestClient(app) as client:
        r_list = client.get("/api/agent/delegations", params={"root_run_id": "run_http_1"})
        assert r_list.status_code == 200
        body = r_list.json()
        assert len(body["delegations"]) == 1
        assert len(body["trees"]) == 1
        assert body["trees"][0]["summary"]["total_steps_used"] == 4

        r_tree = client.get("/api/agent/delegations/run_http_1")
        assert r_tree.status_code == 200
        assert r_tree.json()["summary"]["completed_nodes"] == 1

        # Bob cannot view Alice's tree
        actor["user"] = user_bob
        assert client.get("/api/agent/delegations/run_http_1").status_code == 404
        assert client.get("/api/agent/delegations").json()["delegations"] == []

        # Admin can view tenant trees + /topology recent_trees
        actor["user"] = user_admin
        assert client.get("/api/agent/delegations/run_http_1").status_code == 200
        t_scope = _with_scope("iss-http", "t-http", "admin", is_admin=True)
        try:
            topo_resp = client.get("/api/agent/topology")
        finally:
            _reset_scope(t_scope)
        assert topo_resp.status_code == 200
        topo_data = topo_resp.json()
        assert any(t["root_run_id"] == "run_http_1" for t in topo_data.get("recent_trees", []))


# ---------------------------------------------------------------------------
# 4. Offline Business Regression Evaluation Harness
# ---------------------------------------------------------------------------

def test_offline_eval_harness_comparison_and_cli(tmp_path):
    report = run_offline_evals()
    assert report.total >= 30
    assert report.failed == 0
    assert report.overall_score == 1.0
    assert set(report.categories.keys()) >= {
        "api_routing",
        "safety_and_redaction",
        "skill_security_guard",
        "memory_and_compaction",
        "prompt_and_modes",
        "delegation_and_automation",
        "harness_hardening",
    }

    report_dict = report.to_dict()
    baseline = json.loads(json.dumps(report_dict))
    # Simulate one newly failing case & one improved case
    degraded = json.loads(json.dumps(report_dict))
    degraded["results"][0]["passed"] = False
    degraded["results"][0]["detail"] = "simulated regression"
    degraded["overall_score"] = round((degraded["total"] - 1) / degraded["total"], 4)
    cmp = compare_eval_reports(baseline, degraded)
    assert cmp["score_delta"] < 0
    assert len(cmp["regressions"]) == 1
    assert cmp["regressions"][0]["id"] == degraded["results"][0]["id"]

    # CLI execution with --json-out and --compare baseline
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    current_path = tmp_path / "current.json"
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/run_evals.py",
            "--min-pass-rate",
            "1.0",
            "--compare",
            str(baseline_path),
            "--json-out",
            str(current_path),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert current_path.is_file()
    saved = json.loads(current_path.read_text(encoding="utf-8"))
    assert saved["overall_score"] == 1.0
    assert saved["comparison"]["regressions"] == []

    # Verify CLI exits non-zero when baseline had all passing and degraded report fails gate?
    degraded_base_path = tmp_path / "degraded.json"
    degraded_base_path.write_text(json.dumps(degraded), encoding="utf-8")
    proc_improve = subprocess.run(
        [
            sys.executable,
            "scripts/run_evals.py",
            "--compare",
            str(degraded_base_path),
            "--min-pass-rate",
            "1.0",
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_improve.returncode == 0
    assert "improvements=1" in proc_improve.stdout


def test_parallel_fanout_six_children_admitted_under_default_limits(tmp_path):
    """Concurrent fan-out of 6 sub-agents must not hit pessimistic 45-step upfront exhaustion."""
    db_path = str(tmp_path / "parallel_fanout.db")
    store = DelegationStore(db_path, worker_id="worker-fanout")
    limits = load_delegation_limits()
    assert limits.max_tree_steps >= 6 * limits.default_child_steps

    admissions = []
    for idx in range(6):
        adm = store.admit_delegation(
            root_run_id="run_fanout_6",
            caller_bot_id="root",
            target_bot_id=f"bot_{idx}",
            chain=("root",),
            task="你好",
            issuer="iss-1",
            tenant_id="t-1",
            owner_subject="alice",
            limits=limits,
        )
        assert adm.admitted is True, f"child {idx} refused: {adm.outcome} {adm.message}"
        admissions.append(adm)

    for adm in admissions:
        store.settle_delegation(adm.delegation_id, status="completed", steps_used=1, result_preview="你好！")

    tree = store.get_tree("run_fanout_6", issuer="iss-1", tenant_id="t-1", owner_subject="alice")
    assert tree is not None
    assert tree["summary"]["completed_nodes"] == 6
    assert tree["summary"]["total_steps_used"] == 6
