"""Tests for Batch 3 P1 capabilities: permission policy persistence/wiring,
follow_up dual queue, pre-compaction memory flush, and FTS5/BM25 memory recall.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.agent.compaction import (
    PreCompactionMemoryFlusher,
    build_pre_compaction_snapshot,
)
from core.agent.context_runtime import ConversationHistoryStep
from core.agent.memory_search import search_memories, tokenize_for_memory_search
from core.agent.model_streaming import (
    NativeStreamDelta,
    NativeToolCallDelta,
)
from core.agent.native_agent import (
    FinalAnswerEvent,
    FollowUpInjected,
    NativeToolCallingAgent,
    SteerInjected,
)
from core.agent.permission_policy import (
    load_permission_policy,
    parse_permission_policy,
    save_permission_policy,
)
from core.agent.run_manager import AgentRun
from core.agent.tool_base import BaseTool
from core.agent.tool_memory import RecallMemoryTool


def test_permission_policy_persistence_and_sanitization(tmp_path):
    db_path = str(tmp_path / "perm.sqlite3")
    saved = save_permission_policy(
        {
            "default_effect": "ask",
            "rules": [
                {"action": "sandbox_shell", "resource": "rm *", "effect": "deny", "reason": "禁止删文件"},
                {"action": "read_file", "resource": "*", "effect": "allow"},
                {"action": "", "resource": "*", "effect": "allow"},  # dropped
                {"action": "browser_open", "resource": "https://*", "effect": "bogus"},  # coerced to ask
            ],
        },
        actor_subject="admin",
        issuer="iss1",
        tenant_id="t1",
        db_path=db_path,
    )
    assert saved["default_effect"] == "ask"
    assert len(saved["rules"]) == 3
    assert saved["rules"][2]["effect"] == "ask"

    ruleset, default_eff = load_permission_policy(db_path, issuer="iss1", tenant_id="t1")
    assert default_eff == "ask"
    assert ruleset.evaluate_one("sandbox_shell", "rm -rf /").effect == "deny"
    assert ruleset.evaluate_one("read_file", "a.txt").effect == "allow"
    assert ruleset.evaluate_one("browser_open", "https://example.com").effect == "ask"

    # Unset tenant falls back to global empty -> allow
    empty_rs, empty_def = load_permission_policy(db_path, issuer="other", tenant_id="other")
    assert empty_rs.rules == ()
    assert empty_def == "allow"


class _DummyReadTool(BaseTool):
    name = "ping"
    description = "ping"
    inputs = {"msg": {"type": "string"}}
    output_type = "string"

    def forward(self, msg: str) -> str:
        return f"pong:{msg}"


class _ScriptedModel:
    model_id = "fake-model"

    def __init__(self, steps: list[list[NativeStreamDelta]]):
        self._steps = list(steps)

    def generate_native_stream(self, messages, *, tools=None, tool_choice="auto"):
        if not self._steps:
            yield NativeStreamDelta(content="end")
            return
        yield from self._steps.pop(0)


def test_follow_up_queue_waits_for_turn_completion_unlike_steer():
    fu_queue = ["请再补充风险清单"]
    drained_at_events: list[str] = []

    def _drain_fu():
        if fu_queue:
            drained_at_events.append("drained")
            return [fu_queue.pop(0)]
        return []

    model = _ScriptedModel(
        [
            [NativeStreamDelta(tool_calls=[NativeToolCallDelta(index=0, id="c1", name="ping", arguments='{"msg":"hi"}')])],
            [NativeStreamDelta(content="第一轮完成")],
            [NativeStreamDelta(content="风险清单：1. 超时 2. 限流")],
        ]
    )
    agent = NativeToolCallingAgent(
        model=model,
        tools=[_DummyReadTool()],
        max_steps=4,
        stream_outputs=True,
        follow_up_drainer=_drain_fu,
    )
    events = list(agent._run_stream("开始排查"))
    fu_events = [e for e in events if isinstance(e, FollowUpInjected)]
    steer_events = [e for e in events if isinstance(e, SteerInjected)]
    finals = [e for e in events if isinstance(e, FinalAnswerEvent)]

    assert steer_events == []
    assert len(fu_events) == 1
    assert fu_events[0].step == 2  # NOT step 1 (tool call step)!
    assert fu_events[0].message == "请再补充风险清单"
    assert len(finals) == 1
    assert "风险清单" in finals[0].content


def test_agent_run_follow_up_fifo_one_at_a_time():
    run = AgentRun("run_fu", "bot_1", "hello", user_id="alice")
    assert run.enqueue_follow_up("first follow up") is True
    assert run.enqueue_follow_up("second follow up") is True
    assert run.drain_follow_ups() == ["first follow up"]
    assert run.drain_follow_ups() == ["second follow up"]
    assert run.drain_follow_ups() == []


def test_pre_compaction_memory_flusher_idempotent_and_safety_guards():
    saved: list[tuple[str, str]] = []
    flusher = PreCompactionMemoryFlusher(topic_id="topic_42")
    messages = [
        {"role": "user", "content": "请排查 group_123456 的禁言问题，别泄露 sk-secret-1234567890abcdef123456"},
        {"role": "assistant", "content": "检查发现 API 返回 ErrorCode=10004"},
    ]

    # Safety skips
    assert flusher.flush(1, messages, save_fn=lambda k, v: saved.append((k, v)), read_only=True).skipped_reason == "read_only_mode"
    assert flusher.flush(1, messages, save_fn=lambda k, v: saved.append((k, v)), tainted=True).skipped_reason == "untrusted_web_tainted"
    assert flusher.flush(1, messages, save_fn=lambda k, v: saved.append((k, v)), skip_persist=True).skipped_reason == "skip_history_persist"
    assert saved == []

    # First real flush succeeds and redacts secret
    res1 = flusher.flush(
        1,
        messages,
        file_ops_xml="<read-files>logs.txt</read-files>",
        save_fn=lambda k, v: saved.append((k, v)),
    )
    assert res1.flushed is True
    assert res1.saved_key == "compaction_snapshot:topic_42"
    assert len(saved) == 1
    assert "sk-secret-1234567890abcdef123456" not in saved[0][1]
    assert "group_123456" in saved[0][1]
    assert "logs.txt" in saved[0][1]

    # Second flush for same epoch is idempotent no-op
    res2 = flusher.flush(1, messages, save_fn=lambda k, v: saved.append((k, v)))
    assert res2.flushed is False
    assert res2.skipped_reason == "already_flushed"
    assert len(saved) == 1


def test_native_agent_triggers_pre_compaction_flush_before_level2_summary():
    flush_calls: list[tuple[int, int, str]] = []

    def _on_flush(epoch: int, compacted: list[dict[str, Any]], file_xml: str):
        flush_calls.append((epoch, len(compacted), file_xml))

    agent = NativeToolCallingAgent(
        model=_ScriptedModel([]),
        tools=[],
        max_steps=3,
        semantic_compactor=lambda msgs: "摘要结果",
        pre_compaction_flush=_on_flush,
    )
    history = [
        {"role": "user", "content": f"用户需求 {i} group_id=100{i} " + ("内容" * 120)}
        for i in range(6)
    ]
    agent.memory.steps.append(ConversationHistoryStep(background_summary="", messages=history))
    agent._overflow_compaction_level = 2
    agent.write_memory_to_messages("继续")
    assert len(flush_calls) == 1
    assert flush_calls[0][0] == 1
    assert flush_calls[0][1] >= 1

    # Calling write_memory_to_messages again does not re-trigger flush
    agent.write_memory_to_messages("再继续")
    assert len(flush_calls) == 1


def test_memory_search_fts5_bm25_key_weight_cjk_and_recency():
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(days=1)).isoformat()
    old_iso = (now - timedelta(days=180)).isoformat()

    def _mem(key: str, content: str, ts: str):
        return SimpleNamespace(
            key=key,
            content=content,
            updated_at=ts,
            created_at=ts,
            model_dump=lambda k=key, c=content, t=ts: {
                "key": k,
                "content": c,
                "updated_at": t,
                "created_at": t,
            },
        )

    memories = [
        _mem("general_note", "昨天提到直播推流域名配置可能需要检查", old_iso),
        _mem("推流域名_主站", "push.example.com", recent_iso),
        _mem("old_timeout_cfg", "超时阈值设为 30 秒", old_iso),
        _mem("new_timeout_cfg", "超时阈值设为 30 秒", recent_iso),
    ]

    # Key match + recent outranks body match
    hits = search_memories(memories, "推流域名", now_ts=now.timestamp())
    assert len(hits) >= 2
    assert hits[0]["key"] == "推流域名_主站"

    # Recency breaks identical relevance ties
    timeout_hits = search_memories(memories, "超时阈值", now_ts=now.timestamp())
    assert timeout_hits[0]["key"] == "new_timeout_cfg"
    assert timeout_hits[1]["key"] == "old_timeout_cfg"

    # RecallMemoryTool delegates cleanly and preserves 'all'
    mgr = MagicMock()
    mgr.list_memories.return_value = memories
    tool = RecallMemoryTool("b1", mgr)
    assert len(tool.forward("all")) == 4
    assert len(tool.forward(None)) == 4
    assert tool.forward("push.example.com")[0]["key"] == "推流域名_主站"

    # Mixed tokenization splits composite identifiers + CJK bigrams
    toks = tokenize_for_memory_search("group_id 群禁言")
    assert "group_id" in toks
    assert "group" in toks
    assert "群禁" in toks
    assert "禁言" in toks
