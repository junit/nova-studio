"""Batch 8 tests: async background subagents and ephemeral (on-the-fly) subagents."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent import engine as engine_mod
from core.agent.collab import (
    BackgroundSubagentManager,
    reset_background_subagent_schema_cache,
)
from core.agent.delegation_runner import _narrow_ephemeral_service_scope
from core.agent.models import BotConfig
from core.agent.tools import CheckSubagentTool, SpawnSubagentTool
from core.auth import CurrentUser, current_user
from core.runtime_context import (
    is_read_only_mode,
    runtime_user_id,
)


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "batch8.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_background_subagent_schema_cache()
    return str(db_file)


def test_ephemeral_service_scope_never_escalates() -> None:
    assert _narrow_ephemeral_service_scope("none", "all") == "none"
    assert _narrow_ephemeral_service_scope("none", "aliyun") == "none"
    assert _narrow_ephemeral_service_scope("aliyun", "all") == "none"
    assert _narrow_ephemeral_service_scope("aliyun", "tencent") == "none"
    assert _narrow_ephemeral_service_scope("aliyun", "aliyun") == "aliyun"
    assert _narrow_ephemeral_service_scope("aliyun", None) == "aliyun"
    assert _narrow_ephemeral_service_scope("all", "aliyun") == "aliyun"
    assert _narrow_ephemeral_service_scope("all", "none") == "none"
    assert _narrow_ephemeral_service_scope("all", None) == "all"


def test_ephemeral_subagent_executes_without_registered_target_and_enforces_read_only(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = _make_db(tmp_path)
    caller_bot = BotConfig(
        id="lead",
        name="主助手",
        base_prompt="lead prompt",
        owner_id="alice",
        visibility="private",
        service_scope="all",
    )
    fake_manager = MagicMock()
    fake_manager.database_path = db_path
    fake_manager.metadata_store = SimpleNamespace(path=db_path)
    fake_manager.get_bot.side_effect = lambda bid: caller_bot if bid == "lead" else None
    fake_manager.bot_scope_matches.return_value = True
    fake_manager._runtime_dir.return_value = str(tmp_path / "rt")
    fake_manager._uploads_dir.return_value = str(tmp_path / "uploads")
    fake_manager.settings_store = SimpleNamespace(get=lambda *a, **kw: None)

    observed: dict = {}

    class _FakeAgent:
        def __init__(self, **kwargs):
            observed["instructions"] = kwargs["instructions"]
            observed["max_steps"] = kwargs["max_steps"]
            self._current_step_number = 1
            self.last_stop_reason = ""
            self.monitor = SimpleNamespace(
                get_total_token_counts=lambda: SimpleNamespace(
                    input_tokens=10, cached_input_tokens=4, output_tokens=5
                )
            )

        def run(self, prompt, **kwargs):
            observed["read_only_in_run"] = is_read_only_mode()
            return "安全审计完成：未发现高危风险。"

    monkeypatch.setattr(engine_mod, "NativeToolCallingAgent", _FakeAgent)
    monkeypatch.setattr(engine_mod, "build_bot_tools", lambda *a, **kw: [])
    monkeypatch.setattr(engine_mod, "_close_model_client", lambda m: None)

    eng = engine_mod.AgentEngine()
    eng.manager = fake_manager
    eng._invoke_create_model = lambda *a, **kw: MagicMock()  # type: ignore[method-assign]
    eng.get_effective_llm_config = lambda bot: SimpleNamespace(  # type: ignore[method-assign]
        provider="openai", model_name="fake", base_url="https://x.invalid"
    )
    eng.assemble_system_prompt = lambda bot, **kw: bot.base_prompt  # type: ignore[method-assign]

    tok_user = runtime_user_id.set("alice")
    try:
        meta = eng.execute_subtask(
            caller_bot_id="lead",
            target_bot_id="ephemeral",
            task="审查这段配置",
            isolated_session=True,
            ephemeral_spec={
                "role_name": "安全审计官",
                "instructions": "专注只读风险审查",
                "max_steps": 3,
                "service_scope": "none",
            },
            return_meta=True,
        )
    finally:
        runtime_user_id.reset(tok_user)

    assert meta["ephemeral"] is True
    assert meta["role_name"] == "安全审计官"
    assert meta["child_status"] == "completed"
    assert meta["token_usage"]["total_tokens"] == 15
    assert "专注只读风险审查" in observed["instructions"]
    assert observed["max_steps"] <= 3
    assert observed["read_only_in_run"] is True


def test_background_subagent_spawn_wait_notify_and_cancel(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    mgr = BackgroundSubagentManager()

    # 1. Fast background job notifies parent run follow_up queue
    follow_ups: list[str] = []
    fake_parent_run = SimpleNamespace(enqueue_follow_up=follow_ups.append)
    fake_run_mgr = MagicMock()
    fake_run_mgr.get_active_run.return_value = fake_parent_run

    fast_engine = MagicMock()
    fast_engine.manager = MagicMock()
    fast_engine.manager.database_path = db_path
    fast_engine.manager.get_bot.return_value = SimpleNamespace(name="数据分析师")

    def _fast_exec(**kwargs):
        time.sleep(0.05)
        return {
            "delegation_id": "del_1",
            "child_status": "completed",
            "result": "统计结果：P99 延迟 120ms",
            "parsed_output": {"p99_ms": 120},
            "artifacts": [{"filename": "latency.csv"}],
            "token_usage": {"total_tokens": 42},
        }

    fast_engine.execute_subtask.side_effect = _fast_exec
    job = mgr.spawn(
        db_path=db_path,
        engine=fast_engine,
        caller_bot_id="lead",
        target_bot_id="analyst",
        task="分析延迟",
        owner_subject="alice",
        run_manager=fake_run_mgr,
    )
    assert job["status"] == "queued"

    done = mgr.wait_for_job(db_path, job["job_id"], timeout_seconds=5.0, owner_subject="alice")
    assert done is not None
    assert done["status"] == "completed"
    assert done["parsed_output"] == {"p99_ms": 120}
    assert done["artifacts"] == [{"filename": "latency.csv"}]
    assert len(follow_ups) == 1
    assert "P99 延迟 120ms" in follow_ups[0]

    # 2. Slow background job can be cancelled cleanly
    started = threading.Event()
    slow_engine = MagicMock()
    slow_engine.manager = MagicMock()
    slow_engine.manager.database_path = db_path
    slow_engine.manager.get_bot.return_value = SimpleNamespace(name="慢速研究员")

    def _slow_exec(**kwargs):
        started.set()
        for _ in range(100):
            time.sleep(0.05)
        return {"result": "never"}

    slow_engine.execute_subtask.side_effect = _slow_exec
    slow_job = mgr.spawn(
        db_path=db_path,
        engine=slow_engine,
        caller_bot_id="lead",
        ephemeral_spec={"role_name": "慢速研究员"},
        task="长耗时扫描",
        owner_subject="alice",
        notify_on_complete=False,
    )
    assert started.wait(timeout=2.0)
    assert mgr.cancel_job(db_path, slow_job["job_id"], owner_subject="alice") is True
    # Already terminal -> cancel returns False
    assert mgr.cancel_job(db_path, slow_job["job_id"], owner_subject="alice") is False
    cancelled = mgr.get_job(db_path, slow_job["job_id"], owner_subject="alice")
    assert cancelled is not None and cancelled["status"] == "cancelled"


def test_spawn_and_check_tools_and_http_endpoints(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    bot_mgr = MagicMock()
    bot_mgr.database_path = db_path
    bot_mgr.metadata_store = SimpleNamespace(path=db_path)
    bot_mgr.get_bot.return_value = BotConfig(
        id="lead", name="主助手", base_prompt="sys", owner_id="alice", visibility="private"
    )
    bot_mgr.bot_scope_matches.return_value = True

    fake_eng = MagicMock()
    fake_eng.manager = bot_mgr
    fake_eng.execute_subtask.return_value = {
        "delegation_id": "d_sync",
        "child_status": "completed",
        "result": "工具同步完成",
        "ephemeral": True,
        "role_name": "临时复核员",
    }

    spawn_tool = SpawnSubagentTool("lead", bot_mgr, fake_eng)
    check_tool = CheckSubagentTool("lead", bot_mgr)

    tok = runtime_user_id.set("alice")
    try:
        sync_out = json.loads(
            spawn_tool.forward(task="复核结果", role_name="临时复核员", instructions="严格检查")
        )
        assert sync_out["ok"] is True and sync_out["mode"] == "sync"

        bg_out = json.loads(
            spawn_tool.forward(
                task="后台复核",
                role_name="临时复核员",
                instructions="后台检查",
                background=True,
            )
        )
        assert bg_out["ok"] is True and bg_out["mode"] == "background"
        jid = bg_out["job"]["job_id"]

        waited = json.loads(check_tool.forward(action="wait", job_id=jid, timeout_seconds=5))
        assert waited["ok"] is True and waited["job"]["status"] == "completed"

        listed = json.loads(check_tool.forward(action="list"))
        assert listed["ok"] is True and len(listed["jobs"]) == 1
    finally:
        runtime_user_id.reset(tok)

    # HTTP endpoints enforce user isolation and 404/409 semantics
    monkeypatch.setattr(agent_dependencies, "bot_manager", bot_mgr)
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    active = {"user": CurrentUser(subject="alice", roles=(), claims={})}
    app.dependency_overrides[current_user] = lambda: active["user"]
    client = TestClient(app)

    assert len(client.get("/api/agent/bots/lead/subagents").json()["jobs"]) == 1
    assert client.get(f"/api/agent/bots/lead/subagents/{jid}").status_code == 200
    assert client.post(f"/api/agent/bots/lead/subagents/{jid}/cancel").status_code == 409

    active["user"] = CurrentUser(subject="bob", roles=(), claims={})
    assert client.get("/api/agent/bots/lead/subagents").status_code == 403
    assert client.get(f"/api/agent/bots/lead/subagents/{jid}").status_code == 403
