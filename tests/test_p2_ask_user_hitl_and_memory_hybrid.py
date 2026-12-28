"""Regression tests for P2-8 (ask_user unified HITL checkpoints) and P2-9 (hybrid vector memory + tombstones)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.checkpoint_store import (
    ResumeAction,
    StepCheckpointStore,
    checkpoint_to_question_card,
    reset_checkpoint_schema_cache,
)
from core.agent.evolution.memory_sleep import MemoryReaddBlockedError
from core.agent.memory_hybrid import (
    MemoryTombstoneStore,
    MemoryVectorStore,
    memory_content_hash,
    reset_memory_hybrid_schema_cache,
)
from core.agent.memory_search import search_memories_hybrid
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.models import BotConfig
from core.agent.questions import QuestionValidationError
from core.agent.tool_base import BaseTool
from core.agent.tool_memory import RecallMemoryTool, SaveMemoryTool
from core.agent.tools import AskUserTool
from core.auth import CurrentUser, current_user


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "p2_batch_b.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_checkpoint_schema_cache()
    reset_memory_hybrid_schema_cache()
    return str(db_file)


_SAMPLE_QUESTIONS = [
    {
        "id": "q1",
        "question": "发布到哪个环境？",
        "header": "环境",
        "multi_select": False,
        "allow_other": True,
        "options": [
            {"label": "staging", "description": "预发验证", "recommended": True},
            {"label": "prod", "description": "正式环境", "recommended": False},
        ],
    }
]


# ---------------------------------------------------------------------------
# P2-8: ask_user unified HITL checkpoint tests
# ---------------------------------------------------------------------------


def test_checkpoint_resolve_question_atomic_lifecycle_and_guards(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    def _seed(qid: str, *, expires_at: float | None = None, owner: str = "alice") -> dict[str, Any]:
        exp = expires_at if expires_at is not None else time.time() + 300.0
        return store.save_checkpoint(
            run_id=f"run_{qid}",
            bot_id="lead",
            step_number=1,
            boundary_kind="waiting_human_help",
            resume_action=ResumeAction.WAIT_INPUT,
            hitl_key=qid,
            owner_subject=owner,
            state={
                "task": "需要确认环境",
                "pending_hitl": {
                    "question_id": qid,
                    "questions": _SAMPLE_QUESTIONS,
                    "asked_at": time.time(),
                    "expires_at": exp,
                    "timeout_seconds": 300.0,
                },
            },
        )

    saved = _seed("ask_ok")
    card = checkpoint_to_question_card(saved)
    assert card["question_id"] == "ask_ok"
    assert card["status"] == "pending"
    assert card["durable"] is True

    # Does NOT leak into approvals list
    assert store.list_active_hitl_for_bot("lead", owner_subject="alice") == []
    assert len(store.list_active_questions_for_bot("lead", owner_subject="alice")) == 1

    # Initiator guard
    out_f, _ = store.resolve_question_atomic(
        "ask_ok", bot_id="lead", action="answer", answers=[{"question_id": "q1", "selected": ["staging"]}], owner_subject="bob"
    )
    assert out_f == "forbidden"

    # Invalid answer raises WITHOUT consuming checkpoint
    with pytest.raises(QuestionValidationError):
        store.resolve_question_atomic(
            "ask_ok", bot_id="lead", action="answer", answers=[{"question_id": "q1", "selected": ["invalid_option"]}], owner_subject="alice"
        )
    assert len(store.list_active_questions_for_bot("lead", owner_subject="alice")) == 1

    # Valid answer succeeds, duplicate submission conflicts
    out_ok, claimed = store.resolve_question_atomic(
        "ask_ok", bot_id="lead", action="answer", answers=[{"question_id": "q1", "selected": ["staging"]}], owner_subject="alice"
    )
    assert out_ok == "resolved" and claimed is not None
    assert claimed["state"]["pending_hitl"]["question_response"]["status"] == "answered"
    out_dup, _ = store.resolve_question_atomic("ask_ok", bot_id="lead", action="skip", owner_subject="alice")
    assert out_dup == "conflict"

    # Expiry guard
    _seed("ask_exp", expires_at=time.time() - 5.0)
    out_exp, _ = store.resolve_question_atomic("ask_exp", bot_id="lead", action="skip", owner_subject="alice")
    assert out_exp == "expired"

    # cancel_active_hitl_for_bot cancels waiting_human_help
    _seed("ask_cancel")
    assert store.cancel_active_hitl_for_bot("lead", owner_subject="alice") == 1
    assert store.list_active_questions_for_bot("lead", owner_subject="alice") == []


def test_e2e_engine_ask_user_suspend_http_answer_and_resume(tmp_path: Path, monkeypatch) -> None:
    import core.agent.engine as engine_mod
    from core.agent.memory import memory_manager

    manager = BotManager(data_dir=str(tmp_path / "data"))
    db_path = manager.metadata_store.path
    reset_checkpoint_schema_cache()
    monkeypatch.setattr(engine_mod, "UniversalCloudClient", MagicMock())

    read_calls: list[str] = []

    class _ReadTool(BaseTool):
        name = "read_item"
        description = "read"
        inputs = {"item_id": {"type": "string", "description": "id"}}
        output_type = "string"
        concurrent_safe = True

        def forward(self, item_id: str) -> str:
            read_calls.append(item_id)
            return f"read:{item_id}"

    r0 = _ReadTool()
    monkeypatch.setattr(
        engine_mod,
        "build_bot_tools",
        lambda *_a, **kw: [r0, AskUserTool(kw.get("question_requester"), kw.get("interaction_recorder"))],
    )

    seen_tool_outputs: list[str] = []

    class _ScriptedModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self) -> None:
            self.turn = 0

        def generate_native_stream(self, messages, **_kw):
            self.turn += 1
            if self.turn == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="q_r0", name="read_item", arguments='{"item_id":"A"}'),
                        NativeToolCallDelta(
                            index=1,
                            id="q_ask1",
                            name="ask_user",
                            arguments=json.dumps({"questions": _SAMPLE_QUESTIONS}, ensure_ascii=False),
                        ),
                    ],
                    finish_reason="tool_calls",
                )
            else:
                for m in messages:
                    if m.get("role") == "tool" and m.get("tool_call_id") == "q_ask1":
                        seen_tool_outputs.append(str(m.get("content") or ""))
                yield NativeStreamDelta(content="已按 staging 执行完成", finish_reason="stop")

    model = _ScriptedModel()
    engine = engine_mod.AgentEngine(manager)
    monkeypatch.setattr(engine, "create_model", lambda *_a, **_kw: model)
    monkeypatch.setattr(
        engine,
        "get_effective_llm_config",
        lambda _: SimpleNamespace(
            model_name="mock",
            provider="openai",
            max_steps=6,
            api_key="k",
            base_url="",
            topic_idle_timeout_minutes=0,
            reasoning_effort="",
        ),
    )
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda *_a, **_kw: "Synthetic prompt")
    monkeypatch.setattr(
        memory_manager,
        "build_hierarchical_context",
        lambda **kw: SimpleNamespace(task_prompt=kw["user_message"]),
    )
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **_kw: None)

    events1 = list(
        engine.run_agent_stream(
            "default_assistant",
            "请帮我发布",
            run_id="run_q_e2e",
            question_suspend_enabled=True,
        )
    )
    q_ev = next(e["data"] for e in events1 if e["event"] == "question_required")
    susp_ev = next(e["data"] for e in events1 if e["event"] == "suspended")
    done_ev = next(e["data"] for e in events1 if e["event"] == "done")
    assert q_ev["status"] == "pending" and q_ev["durable"] is True
    assert susp_ev["boundary_kind"] == "waiting_human_help" and susp_ev["blocked_index"] == 1
    assert done_ev["status"] == "waiting_human_help"
    assert read_calls == ["A"]

    # Resolve via HTTP endpoint -> returns resumed_run_id
    captured_claimed: list[dict[str, Any]] = []
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(subject="local", roles=frozenset({"operator"}), claims={})
    monkeypatch.setattr(
        agent_dependencies,
        "bot_manager",
        SimpleNamespace(
            metadata_store=SimpleNamespace(path=db_path),
            get_bot=lambda bid: BotConfig(id=bid, name="Default", base_prompt="sys", owner_id="local", visibility="public"),
            bot_scope_matches=lambda *_a, **_kw: True,
        ),
    )
    monkeypatch.setattr(
        agent_dependencies,
        "agent_run_manager",
        SimpleNamespace(
            resolve_question=lambda *_a, **_kw: "not_found",
            resume_checkpoint_run=lambda claimed, *_a, **_kw: (captured_claimed.append(claimed), SimpleNamespace(run_id="run_q_resumed"))[1],
        ),
    )
    monkeypatch.setattr(agent_dependencies, "agent_engine", engine)
    client = TestClient(app)
    resp = client.post(
        f"/api/agent/bots/default_assistant/questions/{q_ev['question_id']}",
        json={
            "run_id": "run_q_e2e",
            "action": "answer",
            "answers": [{"question_id": "q1", "selected": ["staging"]}],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["resumed_run_id"] == "run_q_resumed"
    assert len(captured_claimed) == 1

    # Resume engine with claimed checkpoint -> tool 0 NOT replayed, AskUserTool receives exact answer
    events2 = list(
        engine.run_agent_stream(
            "default_assistant",
            "请帮我发布",
            run_id="run_q_e2e",
            resume_checkpoint=captured_claimed[0],
            question_suspend_enabled=True,
            skip_user_append=True,
        )
    )
    done2 = next(e["data"] for e in events2 if e["event"] == "done")
    msg2 = next(e["data"] for e in events2 if e["event"] == "message")
    assert done2["status"] == "success"
    assert "staging" in msg2["content"]
    assert read_calls == ["A"], "completed tool 0 must not replay on question resume"
    assert seen_tool_outputs and "staging" in seen_tool_outputs[0] and "answered" in seen_tool_outputs[0]


# ---------------------------------------------------------------------------
# P2-9: Hybrid vector memory recall & forget tombstones
# ---------------------------------------------------------------------------


def test_search_memories_hybrid_recalls_semantic_match_without_keyword_overlap() -> None:
    memories = [
        {"key": "alert_channel", "content": "线上报警默认发送到夜班值守群"},
        {"key": "lunch_pref", "content": "中午通常点沙拉和美式咖啡"},
    ]
    # Orthogonal unit vectors; query aligns purely with alert_channel despite 0 overlapping tokens.
    mem_vecs = {
        "alert_channel": np.array([1.0, 0.0, 0.0], dtype=np.float32),
        "lunch_pref": np.array([0.0, 1.0, 0.0], dtype=np.float32),
    }
    q_vec = np.array([0.96, 0.05, 0.0], dtype=np.float32)

    hits = search_memories_hybrid(
        memories,
        "故障通知发哪里",
        query_vector=q_vec,
        memory_vectors=mem_vecs,
        limit=2,
        vector_min_sim=0.3,
    )
    assert hits and hits[0]["key"] == "alert_channel"

    # Graceful fallback when vectors omitted
    assert search_memories_hybrid(memories, "故障通知发哪里") == []


def test_bot_manager_memory_vector_cache_and_forget_tombstone_lifecycle(
    tmp_path: Path, monkeypatch
) -> None:
    import core.agent.rag_embeddings as rag_emb_mod

    manager = BotManager(data_dir=str(tmp_path / "mem_bots"))
    bot_id = "default_assistant"
    db_path = manager.metadata_store.path
    reset_memory_hybrid_schema_cache()

    embed_calls: list[list[str]] = []

    def _fake_embed(texts: list[str], **_kw):
        embed_calls.append(list(texts))
        out = []
        for t in texts:
            low = t.lower()
            if any(k in low for k in ("报警", "值守", "故障", "通知")):
                out.append(np.array([1.0, 0.0, 0.0], dtype=np.float32))
            else:
                out.append(np.array([0.0, 1.0, 0.0], dtype=np.float32))
        return out

    monkeypatch.setattr(
        rag_emb_mod,
        "resolve_rag_runtime_configs",
        lambda *_a, **_kw: (
            {
                "enabled": True,
                "provider": "openai",
                "model_name": "text-embed-mock",
                "base_url": "https://embed.example/v1",
                "api_key": "k",
            },
            {"enabled": False},
        ),
    )
    monkeypatch.setattr(rag_emb_mod, "embed_texts", _fake_embed)

    manager.save_memory(bot_id, "oncall_group", "线上报警默认通知夜班值守群 @TGS#900")
    manager.save_memory(bot_id, "coffee_note", "喜欢冰美式无糖")
    embed_calls.clear()

    # First search hits cached vectors (only embeds query!)
    hits1 = manager.search_memories(bot_id, "故障发哪里")
    assert hits1 and hits1[0]["key"] == "oncall_group"
    assert embed_calls == [["故障发哪里"]]

    # Fallback gracefully if embed API errors
    monkeypatch.setattr(rag_emb_mod, "embed_texts", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("offline")))
    hits_fb = manager.search_memories(bot_id, "值守群")
    assert hits_fb and hits_fb[0]["key"] == "oncall_group"

    # RecallMemoryTool routes through BotManager.search_memories
    recall_tool = RecallMemoryTool(bot_id, manager)
    assert recall_tool.forward("值守群")[0]["key"] == "oncall_group"

    # Delete creates forget tombstone & removes cached vector
    assert manager.delete_memory(bot_id, "oncall_group") is True
    tombs = manager.list_memory_tombstones(bot_id)
    assert any(t["memory_key"] == "oncall_group" for t in tombs)
    vecs = MemoryVectorStore(db_path).list_vectors(bot_id, embedding_model="text-embed-mock")
    assert "oncall_group" not in vecs

    # Re-adding forgotten fact (even under a NEW key!) is blocked
    with pytest.raises(MemoryReaddBlockedError):
        manager.save_memory(bot_id, "renamed_group", "线上报警默认通知夜班值守群 @TGS#900")

    save_tool = SaveMemoryTool(bot_id, manager)
    msg = save_tool.forward("renamed_group", "线上报警默认通知夜班值守群 @TGS#900")
    assert "ℹ️" in msg

    # Adding a genuinely different fact under the same key succeeds & clears tombstone
    manager.save_memory(bot_id, "oncall_group", "已迁移到新的 SRE 应急响应群 @TGS#2026")
    assert not any(t["memory_key"] == "oncall_group" for t in manager.list_memory_tombstones(bot_id))

    # bypass_readd_guard=True allows explicit override
    MemoryTombstoneStore(db_path).record_tombstone(
        bot_id, "old_k", "临时测试旧事实", issuer="", tenant_id="", owner_subject="local"
    )
    assert memory_content_hash("临时测试旧事实") == memory_content_hash(" 临时测试旧事实 ")
    item = manager.save_memory(bot_id, "new_k", "临时测试旧事实", bypass_readd_guard=True)
    assert item.key == "new_k"


def test_memory_tombstone_http_api_unblock_prune_and_retention_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time

    from apis import agent_lifecycle
    from core.persistence import SqliteAuditStore, cleanup_retention_records, load_retention_policy, open_database

    manager = BotManager(data_dir=str(tmp_path / "tomb_api"))
    bot = manager.create_bot("tomb_bot", "Tomb Bot", owner_id="local")
    manager.save_memory(bot.id, "env_pref", "默认发布到预发集群 staging-hz")
    assert manager.delete_memory(bot.id, "env_pref") is True

    audits: list[dict[str, Any]] = []
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(
        agent_dependencies,
        "_write_agent_audit",
        lambda user, **kw: audits.append({"user": user.subject, **kw}),
    )

    api = FastAPI()
    api.include_router(agent_lifecycle.router, prefix="/api/agent")
    api.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="local",
        roles=frozenset({"operator"}),
        claims={},
    )
    client = TestClient(api)

    list_resp = client.get(f"/api/agent/bots/{bot.id}/memory/tombstones")
    assert list_resp.status_code == 200
    tombs = list_resp.json()["tombstones"]
    assert len(tombs) == 1 and tombs[0]["memory_key"] == "env_pref"

    # Re-adding is blocked before unblocking the tombstone
    with pytest.raises(MemoryReaddBlockedError):
        manager.save_memory(bot.id, "env_pref_2", "默认发布到预发集群 staging-hz")

    clear_resp = client.delete(f"/api/agent/bots/{bot.id}/memory/tombstones/env_pref")
    assert clear_resp.status_code == 200
    assert clear_resp.json() == {"success": True, "cleared": True, "key": "env_pref"}
    assert any(a["action"] == "agent.memory.tombstone_clear" for a in audits)

    # Clearing again returns 404
    missing_resp = client.delete(f"/api/agent/bots/{bot.id}/memory/tombstones/env_pref")
    assert missing_resp.status_code == 404

    # After clearing, saving the same content succeeds again
    restored = manager.save_memory(bot.id, "env_pref_2", "默认发布到预发集群 staging-hz")
    assert restored.key == "env_pref_2"

    # MemoryTombstoneStore.prune_old deletes only expired entries
    db_path = manager.metadata_store.path
    tomb_store = MemoryTombstoneStore(db_path)
    now = _time.time()
    tomb_store.record_tombstone(bot.id, "old_tomb", "过期事实", now=now - 100 * 86400.0)
    tomb_store.record_tombstone(bot.id, "fresh_tomb", "近期事实", now=now)
    assert tomb_store.prune_old(max_age_seconds=0) == 0
    assert tomb_store.prune_old(max_age_seconds=90 * 86400.0) == 1
    remaining_keys = [t["memory_key"] for t in tomb_store.list_tombstones(bot.id)]
    assert remaining_keys == ["fresh_tomb"]

    # load_retention_policy and cleanup_retention_records respect env vars and explicit overrides
    monkeypatch.setenv("NOVA_STUDIO_AUDIT_RETENTION_DAYS", "7")
    monkeypatch.setenv("NOVA_STUDIO_MEMORY_TOMBSTONE_RETENTION_DAYS", "45")
    monkeypatch.setenv("NOVA_STUDIO_RETENTION_SWEEP_INTERVAL_SECONDS", "10")
    policy = load_retention_policy()
    assert policy["audit_retention_days"] == 7
    assert policy["memory_tombstone_retention_days"] == 45
    assert policy["sweep_interval_seconds"] == 60  # clamped minimum

    audit_store = SqliteAuditStore(db_path)
    old_evt = audit_store.append(action="test.old", resource_type="bot", outcome="SUCCESS")
    fresh_evt = audit_store.append(action="test.fresh", resource_type="bot", outcome="SUCCESS")
    conn = open_database(db_path)
    try:
        conn.execute("UPDATE audit_events SET created_at = ? WHERE event_id = ?", (now - 10 * 86400.0, old_evt))
        conn.commit()
    finally:
        conn.close()

    # Explicit override disables audit pruning even when env says 7 days
    assert cleanup_retention_records(db_path, audit_retention_days=0)["audit_events"] == 0
    # Default uses env policy (7 days)
    assert cleanup_retention_records(db_path)["audit_events"] == 1
    assert [e["event_id"] for e in audit_store.list_recent()] == [fresh_evt]
