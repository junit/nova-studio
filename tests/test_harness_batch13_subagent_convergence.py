"""Batch B regression tests:
1. Delegation tools converged from 6 -> 2 (call_agent + manage_subagents).
2. call_agent supports sync registered bot, ephemeral read-only specialist,
   mode='background' async job spawning, and delegation_id follow-up.
3. manage_subagents supports list_agents, list_jobs, status, wait, cancel with isolation.
4. BackgroundSubagentStore.reconcile_orphaned_on_startup marks queued/running jobs interrupted.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

from core.agent.bot_manager import BotManager
from core.agent.collab.background import BackgroundSubagentStore, background_subagent_manager
from core.agent.tools import CallAgentTool, ManageSubagentsTool, build_bot_tools
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id
from core.tim_client import TimClient


def _make_manager(tmp_path):
    mgr = BotManager(data_dir=str(tmp_path / "bots"))
    tok_scope = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="alice"))
    tok_user = runtime_user_id.set("alice")
    try:
        mgr.create_bot("lead", name="主控助手", owner_id="alice", is_default=True, visibility="public")
        mgr.create_bot("worker", name="专项助手", owner_id="alice", visibility="private")
    finally:
        runtime_user_id.reset(tok_user)
        runtime_auth_scope.reset(tok_scope)
    return mgr


def test_build_bot_tools_converges_delegation_to_two_tools(tmp_path):
    mgr = _make_manager(tmp_path)
    tim = TimClient(config={"sdkappid": 1400000000, "admin_user": "adm", "secret_key": "key"})
    tools = build_bot_tools("lead", mgr, tim)
    names = {t.name for t in tools}
    assert "call_agent" in names
    assert "manage_subagents" in names
    for legacy in ("list_agents", "delegate_batch", "followup_delegation", "spawn_subagent", "check_subagent"):
        assert legacy not in names


def test_call_agent_unified_modes_and_manage_subagents(tmp_path):
    mgr = _make_manager(tmp_path)
    seen: list[dict] = []

    class _FakeEngine:
        def execute_subtask(self, **kwargs):
            seen.append({"kind": "execute_subtask", **kwargs})
            if kwargs.get("ephemeral_spec"):
                time.sleep(0.05)
                return {
                    "result": "ephemeral ok",
                    "delegation_id": "dlg-eph-1",
                    "child_status": "completed",
                    "artifacts": [],
                }
            return {
                "result": "worker ok",
                "delegation_id": "dlg-sync-1",
                "child_status": "completed",
                "artifacts": [],
            }

        def followup_delegation(self, **kwargs):
            seen.append({"kind": "followup", **kwargs})
            return {"result": "followup ok", "delegation_id": kwargs["delegation_id"]}

        def record_orchestration(self, _rec):
            return None

    eng = _FakeEngine()
    call_tool = CallAgentTool("lead", mgr, eng)
    manage_tool = ManageSubagentsTool("lead", mgr)

    tok_scope = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="alice"))
    tok_user = runtime_user_id.set("alice")
    try:
        # 1. Classic sync registered bot
        classic_out = call_tool.forward("专项助手", "检查指标")
        assert "专项助手" in classic_out
        assert "worker ok" in classic_out
        assert "dlg-sync-1" in classic_out

        # 2. Sync ephemeral specialist (default read_only=True)
        eph_raw = call_tool.forward(
            task="快速分析日志",
            role_name="日志分析师",
            instructions="只读总结异常",
            token_budget=500,
        )
        eph = json.loads(eph_raw)
        assert eph["ok"] is True and eph["mode"] == "sync"
        eph_call = next(c for c in seen if c.get("ephemeral_spec"))
        assert eph_call["ephemeral_spec"]["read_only"] is True
        assert eph_call["token_budget"] == 500

        # 3. Follow-up existing delegation_id
        fu_raw = call_tool.forward(delegation_id="dlg-sync-1", task="补充说明错误码")
        fu = json.loads(fu_raw)
        assert fu["ok"] is True and fu["mode"] == "followup"
        assert fu["result"] == "followup ok"

        # 4. Background mode + manage_subagents inspect & wait
        bg_raw = call_tool.forward(
            task="后台调研",
            role_name="研究员",
            instructions="只读整理要点",
            mode="background",
        )
        bg = json.loads(bg_raw)
        assert bg["ok"] is True and bg["mode"] == "background"
        job_id = bg["job"]["job_id"]

        roster = json.loads(manage_tool.forward(action="list_agents"))
        assert roster["ok"] is True and roster["action"] == "list_agents"
        assert any(a["id"] == "worker" for a in roster["agents"])

        jobs = json.loads(manage_tool.forward(action="list_jobs"))
        assert jobs["ok"] is True
        assert any(j["job_id"] == job_id for j in jobs["jobs"])

        waited = json.loads(manage_tool.forward(action="wait", job_id=job_id, timeout_seconds=5))
        assert waited["ok"] is True
        assert waited["job"]["status"] == "completed"
    finally:
        runtime_user_id.reset(tok_user)
        runtime_auth_scope.reset(tok_scope)


def test_background_subagent_startup_orphan_reconciliation(tmp_path):
    db_path = str(tmp_path / "bg_reconcile.db")
    store = BackgroundSubagentStore(db_path)

    q = store.create_job(
        parent_bot_id="lead",
        target_bot_id="worker",
        role_name="专项助手",
        task="queued task",
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )
    r = store.create_job(
        parent_bot_id="lead",
        target_bot_id="worker",
        role_name="专项助手",
        task="running task",
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )
    store.mark_running(r["job_id"])
    d = store.create_job(
        parent_bot_id="lead",
        target_bot_id="worker",
        role_name="专项助手",
        task="done task",
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )
    store.mark_completed(d["job_id"], result_text="ok")

    reconciled = store.reconcile_orphaned_on_startup()
    assert reconciled == 2

    q_job = store.get_job(q["job_id"], owner_subject="alice")
    r_job = store.get_job(r["job_id"], owner_subject="alice")
    d_job = store.get_job(d["job_id"], owner_subject="alice")
    assert q_job is not None and q_job["status"] == "interrupted"
    assert r_job is not None and r_job["status"] == "interrupted"
    assert "重启" in r_job["error_message"]
    assert d_job is not None and d_job["status"] == "completed"

    # wait_for_job returns immediately for interrupted terminal jobs
    t0 = time.monotonic()
    waited = background_subagent_manager.wait_for_job(
        db_path, r["job_id"], timeout_seconds=5.0, owner_subject="alice"
    )
    assert waited is not None and waited["status"] == "interrupted"
    assert (time.monotonic() - t0) < 1.0
