"""Adversarial regression tests for Batch 2: stream duration relaxation, proactive/split-turn/intra-run compaction, and max-min fair output budgets."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

import core.agent.model_streaming as ms_mod
import core.agent.web_search as ws_mod
from core.agent.compaction import (
    compute_summarizer_input_budget,
    fit_summarizer_input,
    split_turn_prefix,
)
from core.agent.context_runtime import ConversationHistoryStep
from core.agent.model_streaming import (
    DEFAULT_MAX_STREAM_DURATION_SECONDS,
    NativeStreamDelta,
    RobustStreamingOpenAIServerModel,
)
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.output_budget import (
    apply_fair_item_budgets,
    split_budget_fairly,
    truncate_fairly,
)
from core.agent.protocols.anthropic_messages import AnthropicMessagesModel
from core.agent.tool_workspace import GrepFilesTool
from core.agent.tools import SearchKnowledgeTool
from core.agent.web_search import WebSearchConfig, WebSearchTool


def _sse_body(events: list[dict[str, Any]]) -> str:
    return "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events) + "data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# 1. Stream duration cap relaxed (stall watchdog stays authoritative)
# ---------------------------------------------------------------------------

def test_stream_duration_default_is_1800s_and_env_overridable(monkeypatch: pytest.MonkeyPatch) -> None:
    assert DEFAULT_MAX_STREAM_DURATION_SECONDS == 1800.0
    monkeypatch.delenv("NOVA_STUDIO_MAX_STREAM_DURATION_SECONDS", raising=False)

    openai_model = RobustStreamingOpenAIServerModel(
        model_id="glm-flash",
        api_base="https://model-runtime.invalid/v1",
        api_key="synthetic-key",
    )
    ant_model = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="synthetic-key",
    )
    assert openai_model._max_stream_duration_seconds == 1800.0
    assert ant_model._max_stream_duration_seconds == 1800.0

    monkeypatch.setenv("NOVA_STUDIO_MAX_STREAM_DURATION_SECONDS", "0")
    openai_unlimited = RobustStreamingOpenAIServerModel(
        model_id="glm-flash",
        api_base="https://model-runtime.invalid/v1",
        api_key="synthetic-key",
    )
    ant_unlimited = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="synthetic-key",
    )
    assert openai_unlimited._max_stream_duration_seconds == 0.0
    assert ant_unlimited._max_stream_duration_seconds == 0.0

    monkeypatch.setenv("NOVA_STUDIO_MAX_STREAM_DURATION_SECONDS", "45")
    openai_env = RobustStreamingOpenAIServerModel(
        model_id="glm-flash",
        api_base="https://model-runtime.invalid/v1",
        api_key="synthetic-key",
    )
    ant_env = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="synthetic-key",
    )
    assert openai_env._max_stream_duration_seconds == 45.0
    assert ant_env._max_stream_duration_seconds == 45.0


def test_long_active_stream_past_300s_is_not_killed_when_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOVA_STUDIO_MAX_STREAM_DURATION_SECONDS", raising=False)

    clock = {"now": 1000.0}
    orig_monotonic = time.monotonic

    def _fake_monotonic() -> float:
        return clock["now"]

    def _handler(_request: httpx2.Request) -> httpx2.Response:
        chunks = [{"choices": [{"index": 0, "delta": {"content": f"t{i}"}}]} for i in range(6)]
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_sse_body(chunks),
        )

    # Advance monotonic clock by 100s per chunk (total > 500s > old 300s cap),
    # while watchdog still runs against real time (well under 60s stall timeout).
    monkeypatch.setattr(ms_mod.time, "monotonic", _fake_monotonic)
    with httpx2.Client(transport=httpx2.MockTransport(_handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="glm-flash",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            stream_stall_timeout_seconds=60.0,
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        orig_iter = model._request_completion

        def _advancing_completion(**kw):
            stream = orig_iter(**kw)
            for item in stream:
                clock["now"] += 100.0
                yield item

        model._request_completion = _advancing_completion  # type: ignore[method-assign]
        deltas = list(model.generate_native_stream([{"role": "user", "content": "long"}]))
    assert clock["now"] >= 1500.0
    assert "".join(d.content for d in deltas) == "t0t1t2t3t4t5"
    assert callable(orig_monotonic)


def test_slow_drip_stream_past_1800s_is_aborted_by_default_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOVA_STUDIO_MAX_STREAM_DURATION_SECONDS", raising=False)

    clock = {"now": 1000.0}

    def _fake_monotonic() -> float:
        return clock["now"]

    def _handler(_request: httpx2.Request) -> httpx2.Response:
        chunks = [{"choices": [{"index": 0, "delta": {"content": f"t{i}"}}]} for i in range(6)]
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_sse_body(chunks),
        )

    monkeypatch.setattr(ms_mod.time, "monotonic", _fake_monotonic)
    with httpx2.Client(transport=httpx2.MockTransport(_handler)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="glm-flash",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            stream_stall_timeout_seconds=60.0,
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        orig_iter = model._request_completion

        def _slow_drip(**kw):
            stream = orig_iter(**kw)
            for item in stream:
                clock["now"] += 400.0
                yield item

        model._request_completion = _slow_drip  # type: ignore[method-assign]
        with pytest.raises(TimeoutError, match="1800秒"):
            list(model.generate_native_stream([{"role": "user", "content": "drip"}]))


# ---------------------------------------------------------------------------
# 2. Compaction input guard, SplitTurn prefix, proactive L2, intra-run, anti-loop
# ---------------------------------------------------------------------------

def test_fit_summarizer_input_and_split_turn_prefix() -> None:
    msgs = [
        {"role": "user", "content": "old-1 " + "a" * 2000},
        {"role": "assistant", "content": "old-2 " + "b" * 2000},
        {"role": "user", "content": "mid " + "c" * 400},
        {"role": "assistant", "content": "latest " + "d" * 400},
    ]
    kept, omitted = fit_summarizer_input(msgs, max_input_tokens=400)
    assert omitted == 2
    assert len(kept) == 2
    assert kept[0]["content"].startswith("mid ")
    assert kept[1]["content"].startswith("latest ")

    # Even if single newest message exceeds budget, keep at least 1 message
    kept_one, omitted_one = fit_summarizer_input(msgs, max_input_tokens=10)
    assert len(kept_one) == 1
    assert omitted_one == 3
    assert kept_one[0]["content"].startswith("latest ")

    # Empty & non-positive budget boundaries
    assert fit_summarizer_input([], max_input_tokens=100) == ([], 0)
    assert fit_summarizer_input(msgs, max_input_tokens=0) == (msgs, 0)

    # split_turn_prefix: cut on assistant walks back to nearest user
    conv = [
        {"role": "user", "content": "u0"},
        {"role": "assistant", "content": "a0"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "assistant", "content": "a2"},
    ]
    hist, prefix = split_turn_prefix(conv, cut_index=4)
    assert [m["content"] for m in hist] == ["u0", "a0"]
    assert [m["content"] for m in prefix] == ["u1", "a1"]

    # cut on user -> no split turn prefix
    hist2, prefix2 = split_turn_prefix(conv, cut_index=2)
    assert [m["content"] for m in hist2] == ["u0", "a0"]
    assert prefix2 == []

    assert compute_summarizer_input_budget(1000) == 2000
    assert compute_summarizer_input_budget(100_000, reserve_tokens=4096, existing_summary_tokens=1000) == 54_904


def test_proactive_level2_compaction_fits_input_and_preserves_omitted_anchors() -> None:
    compactor_inputs: list[list[dict[str, Any]]] = []

    def _fake_compactor(slice_msgs: list[dict[str, Any]]) -> str:
        compactor_inputs.append(list(slice_msgs))
        return "语义摘要内容"

    class _OkModel:
        model_id = "mock"
        _provider = "openai"

        def generate_native_stream(self, messages, **_kw):
            del messages
            yield NativeStreamDelta(content="ok", finish_reason="stop")

    agent = NativeToolCallingAgent(
        tools=[],
        model=_OkModel(),
        instructions="sys",
        context_window=10_000,
        stream_outputs=True,
        semantic_compactor=_fake_compactor,
    )
    # Build history well past 85% of 10k window and exceeding summarizer_budget (~2000 tok)
    agent.memory.steps.append(
        ConversationHistoryStep(
            background_summary="",
            messages=[
                {"role": "user", "content": "关键故障锚点 `AuthFailure.SecretIdNotFound` " + "x" * 10_000},
                {"role": "assistant", "content": "分析过程1 " + "y" * 10_000},
                {"role": "user", "content": "第二轮 " + "z" * 10_000},
                {"role": "assistant", "content": "分析过程2 " + "w" * 10_000},
                {"role": "user", "content": "最新问题"},
                {"role": "assistant", "content": "最新回复"},
            ],
        )
    )
    list(agent.run("继续", stream=True, reset=False))
    # Proactively reached Level 2 without needing a provider context_length_exceeded error
    assert agent._overflow_compaction_level == 2
    assert compactor_inputs, "expected proactive semantic compaction call"
    # Oldest messages trimmed before calling compactor
    assert len(compactor_inputs[0]) < 4
    assert agent._semantic_compacted_summary is not None
    assert "已省略" in agent._semantic_compacted_summary
    # Hard anchor from omitted oldest message preserved via full-slice extraction
    assert "AuthFailure.SecretIdNotFound" in agent._semantic_compacted_summary


def test_split_turn_prefix_only_keeps_file_ops_and_anchors_without_polluting_checkpoint() -> None:
    saved_checkpoints: list[dict[str, Any]] = []

    def _compactor(_slice_msgs: list[dict[str, Any]]) -> str:
        return "仅摘要本轮前序进展，未提报错码"

    class _OkModel:
        model_id = "mock"
        _provider = "openai"

        def generate_native_stream(self, messages, **_kw):
            del messages
            yield NativeStreamDelta(content="ok", finish_reason="stop")

    agent = NativeToolCallingAgent(
        tools=[],
        model=_OkModel(),
        instructions="sys",
        context_window=8_000,
        stream_outputs=True,
        semantic_compactor=_compactor,
        checkpoint_saver=saved_checkpoints.append,
    )
    # Single in-progress user turn -> cut lands on assistant, so complete_history is []
    agent.memory.steps.append(
        ConversationHistoryStep(
            background_summary="",
            messages=[
                {"role": "user", "content": "排查 `ServiceUnavailable.ClusterBusy` 问题 " + "u" * 16_000},
                {"role": "assistant", "content": "中间分析1 " + "a" * 16_000},
                {"role": "assistant", "content": "中间分析2 " + "b" * 2_000},
                {"role": "assistant", "content": "最新草稿"},
            ],
        )
    )
    agent.memory.steps.append(
        {
            "step_number": 1,
            "assistant_message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_r1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "config/prod.yaml"}'},
                    }
                ],
            },
            "tool_messages": [
                {"role": "tool", "tool_call_id": "call_r1", "content": "ok"}
            ],
        }
    )
    agent._overflow_compaction_level = 2
    agent.write_memory_to_messages("继续")

    assert agent._semantic_compacted_summary is not None
    assert "<read-files>" in agent._semantic_compacted_summary
    assert "config/prod.yaml" in agent._semantic_compacted_summary
    assert "ServiceUnavailable.ClusterBusy" in agent._semantic_compacted_summary
    assert saved_checkpoints == []


def test_intra_run_tool_rounds_compaction_and_exhaustion_guard() -> None:
    calls: list[list[dict[str, Any]]] = []

    def _compactor(slice_msgs: list[dict[str, Any]]) -> str:
        calls.append(list(slice_msgs))
        return "早期步骤已完成排查"

    class _OkModel:
        model_id = "mock"
        _provider = "openai"

        def generate_native_stream(self, messages, **_kw):
            del messages
            yield NativeStreamDelta(content="done", finish_reason="stop")

    agent = NativeToolCallingAgent(
        tools=[],
        model=_OkModel(),
        instructions="sys",
        context_window=8_000,
        stream_outputs=True,
        semantic_compactor=_compactor,
    )
    for step in range(1, 7):
        agent.memory.steps.append(
            {
                "step_number": step,
                "assistant_message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"c{step}",
                            "type": "function",
                            "function": {"name": "search_logs", "arguments": "{}"},
                        }
                    ],
                },
                "tool_messages": [
                    {
                        "role": "tool",
                        "tool_call_id": f"c{step}",
                        "content": f"step-{step} err=LimitExceeded.QpsLimit " + ("L" * 8000),
                    }
                ],
            }
        )

    agent._overflow_compaction_level = 2
    wire = agent.write_memory_to_messages("汇总")
    # Stored steps untouched
    assert len(agent.memory.steps) == 6
    assert len(calls) == 1
    assert any("本轮前 4 步工具执行压缩摘要" in str(m.get("content") or "") for m in wire)
    assert any("LimitExceeded.QpsLimit" in str(m.get("content") or "") for m in wire)
    # Only the 2 most recent tool steps remain verbatim in tool messages
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c5", "c6"]

    # Calling write_memory_to_messages again without new rounds reuses cache (no loop)
    agent.write_memory_to_messages("汇总")
    assert len(calls) == 1

    # Anti-loop exhaustion guard: when Level 2 yields no token reduction, do not re-trigger
    exhaust_calls = {"n": 0}

    def _no_shrink_compactor(slice_msgs: list[dict[str, Any]]) -> str:
        exhaust_calls["n"] += 1
        return "X" * sum(len(str(m.get("content") or "")) for m in slice_msgs)

    agent2 = NativeToolCallingAgent(
        tools=[],
        model=_OkModel(),
        instructions="sys",
        context_window=2_000,
        stream_outputs=True,
        semantic_compactor=_no_shrink_compactor,
    )
    agent2.memory.steps.append(
        ConversationHistoryStep(
            background_summary="",
            messages=[
                {"role": "user", "content": "u1 " + "A" * 5000},
                {"role": "assistant", "content": "a1 " + "B" * 5000},
                {"role": "user", "content": "u2"},
                {"role": "assistant", "content": "a2"},
            ],
        )
    )
    list(agent2.run("q1", stream=True, reset=False))
    first_count = exhaust_calls["n"]
    assert first_count >= 1
    assert agent2._compaction_exhausted_at > 0
    list(agent2.run("q2", stream=True, reset=False))
    assert exhaust_calls["n"] == first_count


# ---------------------------------------------------------------------------
# 3. Max-min fair output budget allocation across multi-record tools
# ---------------------------------------------------------------------------

def test_split_budget_fairly_invariants() -> None:
    assert split_budget_fairly(1000, []) == []
    assert split_budget_fairly(0, [10, 20, 30]) == [0, 0, 0]

    # Small items keep 100% of their size and donate slack to the giant item
    caps = split_budget_fairly(1000, [100, 100, 2000, 200])
    assert caps == [100, 100, 600, 200]
    assert sum(caps) <= 1000
    assert all(0 <= c <= s for c, s in zip(caps, [100, 100, 2000, 200]))

    # Multiple oversized items split remaining budget evenly
    caps2 = split_budget_fairly(1000, [50, 900, 900])
    assert caps2 == [50, 475, 475]
    assert sum(caps2) <= 1000

    assert truncate_fairly("hello", 10) == "hello"
    assert truncate_fairly("a" * 100, 0) == ""
    clipped = truncate_fairly("a" * 100, 30)
    assert len(clipped) <= 30 and "公平预算截断" in clipped

    out = apply_fair_item_budgets(["short1", "X" * 500, "short2"], total_chars=100)
    assert out[0] == "short1" and out[2] == "short2"
    assert len(out[1]) <= 88


def test_search_knowledge_tool_fair_budget_keeps_short_chunks_intact() -> None:
    class _FakeRag:
        def search(self, *_a, **_kw):
            return [
                {
                    "doc_id": "d1",
                    "doc_name": "giant.md",
                    "chunk_index": 0,
                    "title": "巨型切片",
                    "score": 0.99,
                    "content": "G" * 20_000,
                    "citation": "[giant.md#0]",
                },
                {
                    "doc_id": "d2",
                    "doc_name": "s1.md",
                    "chunk_index": 1,
                    "title": "关键结论1",
                    "score": 0.88,
                    "content": "SHORT_FACT_ALPHA_" + "1" * 180,
                    "citation": "[s1.md#1]",
                },
                {
                    "doc_id": "d3",
                    "doc_name": "s2.md",
                    "chunk_index": 2,
                    "title": "关键结论2",
                    "score": 0.82,
                    "content": "SHORT_FACT_BETA_" + "2" * 180,
                    "citation": "[s2.md#2]",
                },
                {
                    "doc_id": "d4",
                    "doc_name": "s3.md",
                    "chunk_index": 3,
                    "title": "关键结论3",
                    "score": 0.75,
                    "content": "SHORT_FACT_GAMMA_" + "3" * 180,
                    "citation": "[s3.md#3]",
                },
            ]

    tool = SearchKnowledgeTool(bot_id="b1", rag_mgr=_FakeRag())
    rendered = tool.forward("test")
    assert "【1】" in rendered and "【2】" in rendered and "【3】" in rendered and "【4】" in rendered
    assert "SHORT_FACT_ALPHA_" + "1" * 180 in rendered
    assert "SHORT_FACT_BETA_" + "2" * 180 in rendered
    assert "SHORT_FACT_GAMMA_" + "3" * 180 in rendered
    assert "公平预算截断" in rendered


def test_grep_files_and_web_search_apply_fair_item_budgets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # GrepFilesTool: 30 long 450-char matches (>10,000 total) + short matches stay intact
    log_file = tmp_path / "app.log"
    lines = [f"ERR_LONG_{i:02d} " + ("L" * 440) for i in range(28)]
    lines.append("ERR_SHORT_A exact-needle-alpha")
    lines.append("ERR_SHORT_B exact-needle-beta")
    log_file.write_text("\n".join(lines), encoding="utf-8")

    class _FakeManager:
        def get_uploads_dir(self, _bot_id: str) -> str:
            return str(tmp_path)

        def list_bot_files(self, _bot_id: str) -> list[dict[str, str]]:
            return [{"saved_name": "app.log", "original_name": "app.log"}]

    tool = GrepFilesTool(bot_id="b1", bot_manager=_FakeManager())
    res = tool.forward(query="ERR_", max_matches=40, context_lines=0)
    texts = [m["text"] for m in res["matches"]]
    assert sum(len(t) for t in texts) <= 10_000
    assert "ERR_SHORT_A exact-needle-alpha" in texts
    assert "ERR_SHORT_B exact-needle-beta" in texts
    assert res["truncated"] is True
    assert "read_file_lines" in str(res.get("hint") or "")

    # WebSearchTool: 1 giant snippet + 2 short snippets
    monkeypatch.setattr(
        ws_mod,
        "load_web_search_config",
        lambda _s: WebSearchConfig(provider="tavily", api_key="k"),
    )
    monkeypatch.setattr(
        ws_mod,
        "execute_web_search",
        lambda *_a, **_kw: {
            "query": "q",
            "provider": "tavily",
            "count": 3,
            "results": [
                {"title": "Giant", "url": "https://a.example", "snippet": "W" * 15_000},
                {"title": "S1", "url": "https://b.example", "snippet": "BRIEF_ONE"},
                {"title": "S2", "url": "https://c.example", "snippet": "BRIEF_TWO"},
            ],
        },
    )
    ws_tool = WebSearchTool(bot_id="b1", manager=SimpleNamespace(settings_store=None, audit_store=None))
    ws_res = ws_tool.forward("q")
    snips = [r["snippet"] for r in ws_res["results"]]
    assert sum(len(s) for s in snips) <= 8_000
    assert snips[1] == "BRIEF_ONE"
    assert snips[2] == "BRIEF_TWO"
    assert "公平预算截断" in snips[0]
