"""Tests for the 4 Orca-inspired reliability & proactive enhancements:
1. AUTO_AT rate-limit auto-resume scheduler
2. Mutation receipts (write-action idempotency ledger) for durable approvals & webhooks
3. Reversible sleep memory consolidation (Undo) + 14-day ReaddGuard
4. Proactive read-only patrol (Look Around) + actionable suggestions lifecycle
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_lifecycle
from core.agent.auto_resume_scheduler import AutoResumeScheduler
from core.agent.checkpoint_store import (
    ResumeAction,
    StepCheckpointStore,
    checkpoint_public_summary,
    reset_checkpoint_schema_cache,
)
from core.agent.evolution import (
    MemoryConsolidationHistoryStore,
    MemoryReaddBlockedError,
    apply_sleep_consolidation,
    find_recently_removed_match,
    reset_consolidation_history_schema_cache,
    undo_sleep_consolidation,
)
from core.agent.models import BotConfig, MemoryItem
from core.agent.mutation_receipts import (
    MutationReceiptConflictError,
    MutationReceiptStore,
    reset_mutation_receipt_schema_cache,
)
from core.agent.proactive_patrol import (
    NO_SUGGESTIONS_MARKER,
    ProactivePatrolStore,
    parse_patrol_suggestions,
    reset_patrol_schema_cache,
    run_bot_read_only_patrol,
)
from core.agent.tool_memory import SaveMemoryTool
from core.auth import CurrentUser, current_user


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "orca_enhancements.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_checkpoint_schema_cache()
    reset_mutation_receipt_schema_cache()
    reset_consolidation_history_schema_cache()
    reset_patrol_schema_cache()
    return str(db_file)


def test_auto_at_failure_route_and_sweep_resume(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    safe = store.save_checkpoint(
        run_id="run_429",
        bot_id="bot_a",
        step_number=2,
        boundary_kind="step_completed",
        state={"task": "汇总日报", "step_number": 2, "memory_steps": []},
        owner_subject="alice",
    )
    unsafe = store.save_checkpoint(
        run_id="run_unsafe",
        bot_id="bot_a",
        step_number=3,
        boundary_kind="in_flight_mutation",
        state={"tool_name": "delete_user"},
        owner_subject="alice",
    )

    # Unsafe checkpoint must NEVER be promoted to AUTO_AT
    assert store.annotate_failure_route("run_unsafe", resume_action=ResumeAction.AUTO_AT, retry_after=1.0, owner_subject="alice") is None
    assert store.get_by_id(unsafe["checkpoint_id"])["resume_action"] == ResumeAction.HANDOFF

    # Safe checkpoint gets annotated with AUTO_AT and retry_after
    annotated = store.annotate_failure_route(
        "run_429",
        resume_action=ResumeAction.AUTO_AT,
        retry_after=10.0,
        owner_subject="alice",
    )
    assert annotated is not None
    assert annotated["resume_action"] == ResumeAction.AUTO_AT
    summary = checkpoint_public_summary(annotated)
    assert summary["resume_at"] is not None

    # Not due yet
    assert store.list_due_auto_at_checkpoints(now=annotated["updated_at"] + 2.0) == []
    # Due after retry_after
    due = store.list_due_auto_at_checkpoints(now=annotated["updated_at"] + 15.0)
    assert [r["checkpoint_id"] for r in due] == [safe["checkpoint_id"]]

    started: list[dict] = []
    history = [
        {"id": "u1", "role": "user", "content": "汇总日报", "metadata": {}},
        {"id": "a1", "role": "assistant", "content": "429", "metadata": {"run_id": "run_429", "error": "429"}},
    ]
    fake_bot_mgr = MagicMock()
    fake_bot_mgr._history_storage_lock.side_effect = lambda *a, **kw: nullcontext()
    fake_bot_mgr.get_last_user_message.return_value = history[0]
    fake_bot_mgr.get_history.side_effect = lambda *a, **kw: list(history)
    fake_bot_mgr.pop_last_assistant_message.side_effect = lambda *a, **kw: history.pop()

    fake_run_mgr = MagicMock()
    fake_run_mgr.get_active_run.return_value = None
    fake_run_mgr.start_run.side_effect = lambda **kw: started.append(kw)

    sched = AutoResumeScheduler()
    count = sched.sweep_due_checkpoints(
        db_path,
        bot_manager=fake_bot_mgr,
        engine=object(),
        run_manager=fake_run_mgr,
        now=annotated["updated_at"] + 15.0,
    )
    assert count == 1
    assert len(started) == 1
    assert started[0]["resume_checkpoint"]["checkpoint_id"] == safe["checkpoint_id"]
    assert started[0]["skip_user_append"] is True
    # Tail error message was popped
    assert len(history) == 1

    # Second sweep must NOT replay already-claimed checkpoint
    assert (
        sched.sweep_due_checkpoints(
            db_path,
            bot_manager=fake_bot_mgr,
            engine=object(),
            run_manager=fake_run_mgr,
            now=annotated["updated_at"] + 30.0,
        )
        == 0
    )


def test_mutation_receipts_idempotency_and_conflict(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = MutationReceiptStore(db_path)

    first = store.begin("automation:auto1", "idem-key-1", method="trigger:webhook", payload={"id": 42})
    assert first["disposition"] == "started"

    # Concurrent retry while pending sees 'pending'
    dup_pending = store.begin("automation:auto1", "idem-key-1", method="trigger:webhook", payload={"id": 42})
    assert dup_pending["disposition"] == "pending"

    # Complete the receipt
    store.complete(
        "automation:auto1",
        "idem-key-1",
        method="trigger:webhook",
        payload_hash=first["payload_hash"],
        receipt={"accepted": True, "run_id": "run_xyz"},
    )
    replay = store.begin("automation:auto1", "idem-key-1", method="trigger:webhook", payload={"id": 42})
    assert replay["disposition"] == "completed"
    assert replay["row"]["receipt"]["run_id"] == "run_xyz"

    # Reusing the same idempotency key with a DIFFERENT payload raises conflict
    with pytest.raises(MutationReceiptConflictError):
        store.begin("automation:auto1", "idem-key-1", method="trigger:webhook", payload={"id": 99})

    # Discarding pending works for transient failures
    tx2 = store.begin("durable_approval", "appr_2", method="DeleteUser", payload={"u": "bob"})
    assert tx2["disposition"] == "started"
    assert store.discard_pending("durable_approval", "appr_2") is True
    tx2_retry = store.begin("durable_approval", "appr_2", method="DeleteUser", payload={"u": "bob"})
    assert tx2_retry["disposition"] == "started"


def test_memory_consolidation_undo_and_readd_guard(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    memories: dict[str, MemoryItem] = {
        "m1": MemoryItem(key="m1", content="线上监控群 ID 为 10023", created_at="2026-12-01T00:00:00Z", updated_at="2026-12-20T00:00:00Z"),
        "m2": MemoryItem(key="m2", content="线上监控群 ID 为 10023", created_at="2026-12-01T00:00:00Z", updated_at="2026-12-19T00:00:00Z"),
        "m3": MemoryItem(key="m3", content="灰度环境域名为 staging.example.com", created_at="2026-12-01T00:00:00Z", updated_at="2026-12-18T00:00:00Z"),
    }

    class _FakeMemBotManager:
        def __init__(self) -> None:
            self.metadata_store = SimpleNamespace(path=db_path)

        def list_memories(self, bot_id: str):
            return list(memories.values())

        def save_memory(self, bot_id: str, key: str, content: str, *, bypass_readd_guard: bool = False):
            if not bypass_readd_guard and key not in memories:
                recent = MemoryConsolidationHistoryStore(db_path).recent_removed_items(bot_id)
                match = find_recently_removed_match(content, recent)
                if match is not None:
                    raise MemoryReaddBlockedError(match["content"])
            item = MemoryItem(key=key, content=content, created_at="2026-12-25T00:00:00Z", updated_at="2026-12-25T00:00:00Z")
            memories[key] = item
            return item

        def delete_memory(self, bot_id: str, key: str):
            return memories.pop(key, None) is not None

    mgr = _FakeMemBotManager()
    report = apply_sleep_consolidation(mgr, "bot_mem", dry_run=False, now=time.time())
    assert report["l1_deduped"] == 1
    assert report.get("history_id")
    assert report.get("undoable") is True
    assert len(memories) == 2

    # SaveMemoryTool catches MemoryReaddBlockedError gracefully when resurrecting exact removed content
    save_tool = SaveMemoryTool("bot_mem", mgr)  # type: ignore[arg-type]
    msg = save_tool.forward("m_dup_new", "线上监控群 ID 为 10023")
    assert "跳过" in msg
    assert "m_dup_new" not in memories

    # Different numeric ID is treated as a distinct new fact and allowed!
    msg_new_num = save_tool.forward("m_new_group", "线上监控群 ID 为 88990")
    assert "已保存" in msg_new_num
    assert "m_new_group" in memories

    # Undo restores the removed entry and marks history undone
    undo_res = undo_sleep_consolidation(mgr, "bot_mem", report["history_id"])
    assert undo_res["status"] == "undone"
    assert undo_res["restored_count"] == 1
    assert "m2" in memories

    # Re-undoing raises RuntimeError
    with pytest.raises(RuntimeError):
        undo_sleep_consolidation(mgr, "bot_mem", report["history_id"])


def test_proactive_patrol_read_only_and_routes(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    store = ProactivePatrolStore(db_path)

    # Parser handles NO_SUGGESTIONS marker and fenced JSON
    assert parse_patrol_suggestions(NO_SUGGESTIONS_MARKER) == []
    parsed = parse_patrol_suggestions(
        '```json\n[{"title":"核查昨日错误日志","why":"发现 3 次超时","ask":"请查看昨日错误日志并给出原因","severity":"warning"}]\n```'
    )
    assert len(parsed) == 1
    assert parsed[0]["severity"] == "warning"

    seen_kwargs: list[dict] = []
    fake_bot = BotConfig(id="bot_p", name="Ops Bot", base_prompt="ops", owner_id="alice", visibility="private")
    fake_mgr = MagicMock()
    fake_mgr.metadata_store = SimpleNamespace(path=db_path)
    fake_mgr.get_bot.return_value = fake_bot
    fake_mgr.bot_scope_matches.return_value = True

    class _PatrolEngine:
        def run_agent_stream(self, bot_id, prompt, **kwargs):
            seen_kwargs.append(kwargs)
            yield {
                "event": "chunk",
                "data": {
                    "delta": '[{"title":"检查磁盘水位","why":"接近 85%","ask":"检查服务器磁盘占用","severity":"urgent"}]'
                },
            }
            yield {"event": "done", "data": {"status": "success"}}

    fake_user = CurrentUser(subject="alice", roles=("admin",), claims={})
    monkeypatch.setattr(agent_dependencies, "bot_manager", fake_mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", _PatrolEngine())

    app = FastAPI()
    app.include_router(agent_lifecycle.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: fake_user
    client = TestClient(app)

    # Enable patrol config
    r_put = client.put(
        "/api/agent/bots/bot_p/patrol",
        json={"enabled": True, "interval_minutes": 120, "focus": "关注磁盘和告警"},
    )
    assert r_put.status_code == 200
    assert r_put.json()["config"]["enabled"] is True
    assert r_put.json()["config"]["interval_minutes"] == 120

    # Trigger patrol run: must run strictly read-only & skip history persistence
    r_run = client.post("/api/agent/bots/bot_p/patrol/run")
    assert r_run.status_code == 200
    assert seen_kwargs[0]["read_only_mode"] is True
    assert seen_kwargs[0]["skip_history_persist"] is True
    assert seen_kwargs[0]["skip_user_append"] is True
    created = r_run.json()["created"]
    assert len(created) == 1
    sug_id = created[0]["suggestion_id"]

    # Running patrol again does NOT duplicate existing open suggestion
    r_run2 = client.post("/api/agent/bots/bot_p/patrol/run")
    assert r_run2.status_code == 200
    assert r_run2.json()["created"] == []

    # Dismissing prevents re-creating on subsequent run
    r_dis = client.post(f"/api/agent/bots/bot_p/suggestions/{sug_id}/dismiss")
    assert r_dis.status_code == 200
    assert r_dis.json()["suggestion"]["status"] == "dismissed"

    r_run3 = client.post("/api/agent/bots/bot_p/patrol/run")
    assert r_run3.status_code == 200
    assert r_run3.json()["created"] == []

    # Direct accept test on a freshly saved suggestion
    fresh = store.save_suggestions(
        "bot_p",
        [{"title": "复核慢查询", "why": "出现 2 条 >3s SQL", "ask": "分析慢查询日志", "severity": "info"}],
        owner_subject="alice",
    )
    assert len(fresh) == 1
    r_acc = client.post(f"/api/agent/bots/bot_p/suggestions/{fresh[0]['suggestion_id']}/accept")
    assert r_acc.status_code == 200
    assert r_acc.json()["suggestion"]["status"] == "started"

    # Undo route rejects non-existent history with 404
    r_undo = client.post("/api/agent/bots/bot_p/memory/consolidate/mch_missing/undo")
    assert r_undo.status_code == 404


def test_new_stores_prune_old_terminal_rows_only(tmp_path):
    import sqlite3
    import time

    from core.agent.checkpoint_store import StepCheckpointStore
    from core.agent.evolution.memory_sleep import MemoryConsolidationHistoryStore
    from core.agent.proactive_patrol import ProactivePatrolStore

    db_path = str(tmp_path / "prune.sqlite3")
    old_ts = time.time() - 40 * 86400

    # 1. StepCheckpointStore: delete old terminal, keep active & recent terminal
    cp_store = StepCheckpointStore(db_path)
    cp_active = cp_store.save_checkpoint(
        run_id="r_active",
        bot_id="b1",
        step_number=1,
        boundary_kind="step_completed",
        state={"task": "keep active"},
    )
    cp_old_done = cp_store.save_checkpoint(
        run_id="r_done",
        bot_id="b1",
        step_number=1,
        boundary_kind="step_completed",
        state={"task": "old done"},
    )
    cp_recent_done = cp_store.save_checkpoint(
        run_id="r_recent",
        bot_id="b1",
        step_number=1,
        boundary_kind="step_completed",
        state={"task": "recent done"},
    )
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE agent_step_checkpoints SET updated_at = ? WHERE checkpoint_id = ?",
        (old_ts, cp_active["checkpoint_id"]),
    )
    conn.execute(
        "UPDATE agent_step_checkpoints SET status = 'completed', updated_at = ? WHERE checkpoint_id = ?",
        (old_ts, cp_old_done["checkpoint_id"]),
    )
    conn.execute(
        "UPDATE agent_step_checkpoints SET status = 'completed' WHERE checkpoint_id = ?",
        (cp_recent_done["checkpoint_id"],),
    )
    conn.commit()
    conn.close()

    assert cp_store.prune_old(max_age_seconds=30 * 86400) == 1
    assert cp_store.get_by_id(cp_active["checkpoint_id"]) is not None
    assert cp_store.get_by_id(cp_old_done["checkpoint_id"]) is None
    assert cp_store.get_by_id(cp_recent_done["checkpoint_id"]) is not None

    # 2. ProactivePatrolStore: delete old dismissed/started, keep open
    patrol = ProactivePatrolStore(db_path)
    saved = patrol.save_suggestions(
        "b1",
        [
            {"title": "open item", "why": "w", "ask": "a", "severity": "info"},
            {"title": "old dismissed", "why": "w", "ask": "a", "severity": "info"},
            {"title": "old started", "why": "w", "ask": "a", "severity": "info"},
        ],
    )
    open_id, dis_id, start_id = (item["suggestion_id"] for item in saved)
    patrol.dismiss_suggestion(dis_id, "b1")
    patrol.accept_suggestion(start_id, "b1")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE agent_proactive_suggestions SET updated_at = ?",
        (old_ts,),
    )
    conn.commit()
    conn.close()

    assert patrol.prune_old(max_age_seconds=30 * 86400) == 2
    remaining = patrol.list_suggestions("b1", limit=10)
    assert [r["suggestion_id"] for r in remaining] == [open_id]

    # 3. MemoryConsolidationHistoryStore: delete >30d, keep recent
    hist = MemoryConsolidationHistoryStore(db_path)
    old_h = hist.record_applied(
        bot_id="b1",
        removed_items=[],
        before_updated_items=[],
        summary={"removed": 0},
        now=old_ts,
    )
    new_h = hist.record_applied(
        bot_id="b1",
        removed_items=[],
        before_updated_items=[],
        summary={"removed": 0},
    )
    assert hist.prune_old(max_age_seconds=30 * 86400) == 1
    assert hist.get_history(old_h["history_id"], bot_id="b1") is None
    assert hist.get_history(new_h["history_id"], bot_id="b1") is not None
