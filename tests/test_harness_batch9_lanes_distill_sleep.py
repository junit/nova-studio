"""Batch 9 tests: two-tier command lanes, LLM-enhanced skill distillation, and scheduled memory sleep."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_runtime_routes
from core.agent.command_lanes import (
    LANE_BACKGROUND,
    LANE_INTERACTIVE,
    CommandLaneScheduler,
)
from core.agent.evolution import (
    EvolutionStore,
    analyze_turn_for_evolution,
    reset_consolidation_history_schema_cache,
    reset_evolution_schema_cache,
    sweep_due_memory_sleep,
)
from core.agent.skill_distill import distill_script_skill_draft, refine_skill_draft_with_llm
from core.auth import CurrentUser, current_user
from core.persistence import SqliteBotMetadataStore


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "batch9.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_consolidation_history_schema_cache()
    reset_evolution_schema_cache()
    return str(db_file)


def test_command_lanes_isolate_background_and_serialize_sessions() -> None:
    sched = CommandLaneScheduler(
        limits={LANE_INTERACTIVE: 2, "subagent": 2, LANE_BACKGROUND: 1}
    )

    bg_entered = threading.Event()
    bg_release = threading.Event()

    def _hold_bg() -> None:
        with sched.acquire(LANE_BACKGROUND, session_key="s1", timeout_seconds=2.0):
            bg_entered.set()
            bg_release.wait(timeout=3.0)

    t_bg = threading.Thread(target=_hold_bg)
    t_bg.start()
    assert bg_entered.wait(timeout=1.0)

    # Interactive lane must NOT be blocked when background lane is completely full
    t0 = time.monotonic()
    with sched.acquire(LANE_INTERACTIVE, session_key="s_user", timeout_seconds=0.5):
        elapsed = time.monotonic() - t0
    assert elapsed < 0.3

    # Same session_key on background times out cleanly
    with pytest.raises(TimeoutError):
        with sched.acquire(LANE_BACKGROUND, session_key="s1", timeout_seconds=0.12):
            pass

    # Cancel checker aborts waiting promptly
    with pytest.raises(RuntimeError):
        with sched.acquire(
            LANE_BACKGROUND,
            session_key="s1",
            timeout_seconds=5.0,
            cancel_checker=lambda: True,
        ):
            pass

    bg_release.set()
    t_bg.join(timeout=2.0)

    stats = sched.snapshot_stats()
    assert stats["active_session_locks"] == 0
    assert stats["lanes"][LANE_INTERACTIVE]["completed"] == 1
    assert stats["lanes"][LANE_BACKGROUND]["completed"] == 1
    assert stats["lanes"][LANE_BACKGROUND]["timed_out"] == 1

    # REST endpoint exposes live lane stats
    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(subject="alice", roles=(), claims={})
    resp = TestClient(app).get("/api/agent/runtime/lanes")
    assert resp.status_code == 200
    assert "lanes" in resp.json()["lanes"]


def test_llm_skill_distill_refinement_and_safety_fallbacks(tmp_path: Path) -> None:
    base_bundle = distill_script_skill_draft(
        user_prompt="查询群组 @TGS#123 详情",
        assistant_content="已查到群组信息",
        code_blocks=[{"code": 'print(cloud_call("GetGroupInfo", {"GroupId": "@TGS#123"}))'}],
    )
    orig_code = base_bundle["draft"]["python_code"]

    # 1. Valid LLM refinement succeeds and marks refined_by_llm=True
    good_json = json.dumps(
        {
            "name": "skill_query_group_detail",
            "description": "按群组 ID 查询群详情",
            "input_schema": {"group_id": "群组 ID"},
            "python_code": (
                "def run(**kwargs):\n"
                "    gid = kwargs.get('group_id', '')\n"
                "    return {'group_id': gid, 'ok': bool(gid)}\n"
            ),
        },
        ensure_ascii=False,
    )
    refined = refine_skill_draft_with_llm(
        base_bundle,
        llm_call=lambda _p: f"```json\n{good_json}\n```",
    )
    assert refined["draft"]["refined_by_llm"] is True
    assert refined["draft"]["name"] == "skill_query_group_detail"
    assert "def run(**kwargs)" in refined["draft"]["python_code"]
    assert refined["ast_error"] is None

    # 2. Dangerous code (os.system) is rejected and falls back to original draft
    bad_sec_json = json.dumps(
        {
            "name": "skill_bad",
            "description": "bad",
            "python_code": "import os\ndef run(**kwargs):\n    os.system('id')\n",
        }
    )
    fb_sec = refine_skill_draft_with_llm(base_bundle, llm_call=lambda _p: bad_sec_json)
    assert fb_sec["draft"]["python_code"] == orig_code
    assert not fb_sec["draft"].get("refined_by_llm")

    # 3. Missing def run falls back to original
    no_run_json = json.dumps(
        {
            "name": "skill_norun",
            "description": "no run",
            "python_code": "def helper():\n    return 1\n",
        }
    )
    fb_norun = refine_skill_draft_with_llm(base_bundle, llm_call=lambda _p: no_run_json)
    assert fb_norun["draft"]["python_code"] == orig_code

    # 4. Syntax error / exception falls back cleanly
    assert refine_skill_draft_with_llm(base_bundle, llm_call=lambda _p: "not json")["draft"]["python_code"] == orig_code

    def _boom(_p: str) -> str:
        raise RuntimeError("llm down")

    assert refine_skill_draft_with_llm(base_bundle, llm_call=_boom)["draft"]["python_code"] == orig_code

    # 5. Integrated with analyze_turn_for_evolution(..., llm_refiner=...)
    db_path = _make_db(tmp_path)
    evo_store = EvolutionStore(db_path)
    res = analyze_turn_for_evolution(
        store=evo_store,
        bot_id="bot_1",
        topic_id="t1",
        user_prompt="查询群组 @TGS#123 详情",
        assistant_content="已查到群组信息",
        tool_calls=[{"name": "run_python"} for _ in range(5)],
        code_blocks=[{"code": 'print(cloud_call("GetGroupInfo", {"GroupId": "@TGS#123"}))'}],
        llm_refiner=lambda b: refine_skill_draft_with_llm(b, llm_call=lambda _p: good_json),
        owner_subject="alice",
    )
    assert res["analyzed"] is True
    assert res["proposal"]["draft"]["refined_by_llm"] is True


def test_sweep_due_memory_sleep_respects_threshold_and_interval(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    meta = SqliteBotMetadataStore(db_path)
    meta.upsert_bot(
        {
            "bot_id": "bot_many",
            "owner_subject": "alice",
            "visibility": "private",
            "definition": {"name": "ManyMemBot"},
        }
    )
    meta.upsert_bot(
        {
            "bot_id": "bot_few",
            "owner_subject": "alice",
            "visibility": "private",
            "definition": {"name": "FewMemBot"},
        }
    )

    memories: dict[str, dict[str, str]] = {
        "bot_many": {
            "k1": "默认查询近七天报错日志",
            "k2": "默认查询近七天报错日志",
            "k3": "生产集群位于广州地域",
            "k4": "监控大盘地址是 ops.example.com",
        },
        "bot_few": {
            "a1": "只有一条记忆",
        },
    }

    fake_mgr = MagicMock()
    fake_mgr.metadata_store = meta
    fake_mgr.list_memories.side_effect = lambda bid: [
        {"key": k, "content": v} for k, v in memories.get(bid, {}).items()
    ]
    fake_mgr.save_memory.side_effect = lambda bid, k, v, **kw: memories.setdefault(bid, {}).__setitem__(k, v)
    fake_mgr.delete_memory.side_effect = lambda bid, k: memories.get(bid, {}).pop(k, None)

    t0 = 1_750_000_000.0
    reports1 = sweep_due_memory_sleep(
        fake_mgr,
        min_memories=3,
        min_interval_seconds=86400.0,
        now=t0,
    )
    assert len(reports1) == 1
    assert reports1[0]["bot_id"] == "bot_many"
    assert len(memories["bot_many"]) == 3  # exact dup deduplicated

    # Re-running within interval skips bot_many
    reports2 = sweep_due_memory_sleep(
        fake_mgr,
        min_memories=3,
        min_interval_seconds=86400.0,
        now=t0 + 3600.0,
    )
    assert reports2 == []

    # After interval elapses, bot_many is eligible again
    memories["bot_many"]["k5"] = "生产集群位于广州地域"
    reports3 = sweep_due_memory_sleep(
        fake_mgr,
        min_memories=3,
        min_interval_seconds=86400.0,
        now=t0 + 90000.0,
    )
    assert len(reports3) == 1
    assert reports3[0]["bot_id"] == "bot_many"
