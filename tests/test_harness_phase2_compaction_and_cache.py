"""Phase 2 harness tests: deterministic tool-output clearing watermark, safe cut points,
mechanical file-ops ledger, identifier gap checks & degraded fallback, cache economics,
and persisted context checkpoints.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from core.agent.bot_manager import BotManager
from core.agent.compaction import (
    CLEARED_PLACEHOLDER,
    FileOpsLedger,
    build_degraded_archive,
    check_summary_gaps,
    clear_old_tool_outputs,
    extract_critical_identifiers,
    extract_file_ops_from_rounds,
    is_safe_cut_point,
    render_file_ops_xml,
    repair_summary_with_gaps,
    select_cut_point,
    should_keep_cache_warm,
    summarize_run_cache_economics,
)
from core.agent.memory import memory_manager
from core.agent.memory_compactor import compact_deterministic
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.tracing import RunTracePayload, build_langfuse_batch_payload, build_otlp_payload


def _round(step: int, call_id: str, content: str, *, tool_name: str = "read_file", args: dict | None = None):
    return {
        "step_number": step,
        "assistant_message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps(args or {}, ensure_ascii=False),
                    },
                }
            ],
        },
        "tool_messages": [
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": content,
            }
        ],
    }


def test_tool_clear_watermark_protects_recent_skips_media_and_is_deterministic():
    big_a = "A" * 20_000
    big_b = "B" * 20_000
    big_c = "C" * 20_000
    img_round = {
        "step_number": 2,
        "assistant_message": {"role": "assistant", "content": None, "tool_calls": []},
        "tool_messages": [
            {
                "role": "tool",
                "tool_call_id": "call_img",
                "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}],
            }
        ],
    }
    small_round = _round(3, "call_small", "short ok")
    rounds = [
        _round(1, "call_1", big_a),
        img_round,
        small_round,
        _round(4, "call_2", big_b),
        _round(5, "call_3", big_c),
        _round(6, "call_4", "recent-1-" + "x" * 1200),
        _round(7, "call_5", "recent-2-" + "y" * 1200),
        _round(8, "call_6", "recent-3-" + "z" * 1200),
    ]

    # With huge target window and small candidates, threshold not met -> no clearing.
    noop = clear_old_tool_outputs(rounds[:3], target_context_tokens=128_000)
    assert noop.cleared_count == 0
    assert noop.watermark_tool_call_id is None

    # Crossing >= 8k saved tokens advances watermark deterministically.
    # target_context_tokens=32_000 -> protected budget = 8_000 tokens; trailing 3 (~900 tok)
    # + big_c (~5_000 tok) stay protected, while call_1 & call_2 (~10_000 tok) are cleared.
    first = clear_old_tool_outputs(rounds, target_context_tokens=32_000, min_saved_tokens=8_000)
    assert first.watermark_advanced is True
    assert first.watermark_tool_call_id == "call_2"
    assert first.rounds[0]["tool_messages"][0]["content"] == CLEARED_PLACEHOLDER
    assert first.rounds[1]["tool_messages"][0]["content"][0]["type"] == "image_url"
    assert first.rounds[2]["tool_messages"][0]["content"] == "short ok"
    assert first.rounds[3]["tool_messages"][0]["content"] == CLEARED_PLACEHOLDER
    # call_3 stays protected by the token budget and trailing 3 results remain untouched.
    assert first.rounds[4]["tool_messages"][0]["content"] == big_c
    assert first.rounds[-1]["tool_messages"][0]["content"].startswith("recent-3-")

    # Subsequent call appending a new round with the existing watermark keeps the exact same cleared prefix.
    extended = [*rounds, _round(9, "call_7", "new tail")]
    second = clear_old_tool_outputs(
        extended,
        existing_watermark=first.watermark_tool_call_id,
        target_context_tokens=128_000,
        min_saved_tokens=50_000,
    )
    assert second.watermark_advanced is False
    assert second.watermark_tool_call_id == "call_2"
    assert second.cleared_call_ids == first.cleared_call_ids
    assert second.rounds[0]["tool_messages"][0]["content"] == CLEARED_PLACEHOLDER
    # Original input rounds were never mutated.
    assert rounds[0]["tool_messages"][0]["content"] == big_a


def test_cutpoint_never_splits_tool_group_and_handles_nothing_to_compact():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1 " + "x" * 800},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "result " + "y" * 800},
        {"role": "assistant", "content": "done turn 1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    assert is_safe_cut_point(msgs, 3) is False  # tool message
    assert is_safe_cut_point(msgs, 0) is True
    assert is_safe_cut_point(msgs, 2) is True  # assistant(tool_calls) starts atomic group

    decision = select_cut_point(msgs, keep_recent_tokens=100)
    assert not decision.nothing_to_compact
    assert is_safe_cut_point(msgs, decision.cut_index)
    assert msgs[decision.cut_index]["role"] != "tool"

    # Single atomic group cannot be compacted.
    tiny = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "big"},
    ]
    tiny_decision = select_cut_point(tiny, keep_recent_tokens=10)
    assert tiny_decision.nothing_to_compact is True
    assert tiny_decision.cut_index == 0

    # Cutting on assistant message marks split_turn=True.
    mid_msgs = [
        {"role": "user", "content": "u1 " + "a" * 600},
        {"role": "assistant", "content": "a1 " + "b" * 600},
        {"role": "assistant", "content": "a2 " + "c" * 600},
    ]
    split_dec = select_cut_point(mid_msgs, keep_recent_tokens=200)
    assert split_dec.split_turn is True


def test_file_ops_ledger_extracts_and_caps():
    rounds = [
        _round(1, "c1", "ok", tool_name="read_file", args={"file_path": "core/agent/engine.py"}),
        _round(2, "c2", "ok", tool_name="save_file", args={"filename": "report.csv"}),
        _round(
            3,
            "c3",
            "ok",
            tool_name="run_python",
            args={"code": "df.to_excel('summary.xlsx')\nwith open('notes.txt', 'r') as f: pass\nsave_file('chart.png', b'')"},
        ),
        _round(4, "c4", "ok", tool_name="read_file", args={"file_path": "core/agent/engine.py"}),
    ]
    ledger = extract_file_ops_from_rounds(rounds, max_files=50)
    assert ledger.read_files == ["core/agent/engine.py", "notes.txt"]
    assert ledger.modified_files == ["report.csv", "summary.xlsx", "chart.png"]

    xml = render_file_ops_xml(ledger)
    assert "<read-files>" in xml and "core/agent/engine.py" in xml
    assert "<modified-files>" in xml and "summary.xlsx" in xml

    # Round-trip & cap at 50 entries.
    many_reads = [f"file_{i}.py" for i in range(60)]
    capped = FileOpsLedger.from_dict({"read_files": many_reads, "modified_files": []})
    assert len(capped.read_files) == 50
    assert capped.read_files[-1] == "file_59.py"


def test_gap_check_repair_and_degraded_archive():
    source_msgs = [
        {"role": "user", "content": "请修复 `core/agent/engine.py` 和 run_abc123456 里的 TimeoutError，并确认 api_key=sk-SecretValue1234567890 不泄露。"},
        {"role": "assistant", "content": "先检查 ~/...foo.py 与 web/src/lib/threadLedger.ts"},
    ]
    ids = extract_critical_identifiers(source_msgs)
    assert "core/agent/engine.py" in ids
    assert "run_abc123456" in ids
    assert not any("sk-SecretValue" in x for x in ids)

    report = check_summary_gaps(
        "已检查 ~/...foo.py 并准备修复。",
        ids,
        prior_open_items=["补齐 OTLP 导出单测验证"],
    )
    assert report.has_gaps is True
    assert "core/agent/engine.py" in report.missing_identifiers
    assert "~/...foo.py" in report.abbreviated_paths
    assert "补齐 OTLP 导出单测验证" in report.dropped_open_items

    repaired = repair_summary_with_gaps(
        "已检查 ~/...foo.py 并准备修复。",
        report,
        file_ops_block="<read-files>\ncore/agent/engine.py\n</read-files>",
    )
    assert "<identifiers>" in repaired
    assert "补齐 OTLP 导出单测验证" in repaired
    assert "<read-files>" in repaired

    degraded = build_degraded_archive(source_msgs)
    assert degraded["degraded"] is True
    assert "sk-SecretValue" not in degraded["summary"]
    assert "<identifiers>" in degraded["summary"]

    det = compact_deterministic(source_msgs)
    assert det["degraded"] is False
    assert "gap_report" in det


def test_cache_economics_keep_alive_and_summary():
    # Below 1024 cached tokens -> never warm.
    assert should_keep_cache_warm(cached_tokens=512, uncached_tokens=50, warm_calls_so_far=0, had_cache_miss=False) is False
    # After any cache miss -> stop warming.
    assert should_keep_cache_warm(cached_tokens=10_000, uncached_tokens=50, warm_calls_so_far=0, had_cache_miss=True) is False
    # Profitable warm call.
    assert should_keep_cache_warm(cached_tokens=10_000, uncached_tokens=200, warm_calls_so_far=0, had_cache_miss=False) is True
    # Cumulative warm spend exceeding single miss cost -> stop.
    assert should_keep_cache_warm(cached_tokens=10_000, uncached_tokens=200, warm_calls_so_far=20, had_cache_miss=False) is False

    econ = summarize_run_cache_economics(
        [
            {"step": 1, "prompt_tokens": 10_000, "cached_input_tokens": 0},
            {"step": 2, "prompt_tokens": 10_500, "cached_input_tokens": 10_000},
            {"step": 3, "prompt_tokens": 11_000, "cached_input_tokens": 2_000, "prefix_diverged_at": "tools"},
        ]
    )
    assert econ["total_input_tokens"] == 31_500
    assert econ["total_cached_tokens"] == 12_000
    assert econ["divergence_count"] == 1
    assert econ["divergence_events"] == [{"step": 3, "diverged_at": "tools"}]
    assert econ["keep_alive_worthwhile"] is False

    trace = RunTracePayload(
        run_id="run-econ-1",
        bot_id="b1",
        bot_name="Bot",
        user_id="u1",
        provider="anthropic",
        model="claude",
        status="done",
        started_at_ns=1_000_000_000,
        ended_at_ns=2_000_000_000,
        metrics={"cache_economics": econ, "steps": []},
    )
    otlp = build_otlp_payload(trace)
    root_attrs = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
    assert {"key": "nova.cache.divergence_count", "value": {"intValue": "1"}} in root_attrs

    lf = build_langfuse_batch_payload(trace)
    assert lf["batch"][0]["body"]["metadata"]["cache_economics"]["divergence_count"] == 1


def test_context_checkpoint_persistence_topic_isolation_and_mid_run_save(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "bot_data"))
    bot = manager.create_bot("ckpt_bot", name="CkptBot", service_scope="none")
    bot_dir = manager._runtime_dir(bot.id)

    saved = memory_manager.save_context_checkpoint(
        bot.id,
        bot_dir,
        {
            "summary": "mid-run summary",
            "file_ops": {"read_files": ["a.py"], "modified_files": ["b.py"]},
            "tool_clear_watermark": "call_1",
            "degraded": False,
        },
        manager=manager,
        topic_id="topic-A",
    )
    assert saved is True
    loaded = memory_manager.get_context_checkpoint(bot_dir, bot_id=bot.id, manager=manager, topic_id="topic-A")
    assert loaded is not None and loaded["tool_clear_watermark"] == "call_1"
    assert memory_manager.get_context_checkpoint(bot_dir, bot_id=bot.id, manager=manager, topic_id="topic-B") is None

    # Regular deterministic summary update preserves existing checkpoint & appends file ops XML.
    hist = [{"id": "m1", "role": "user", "content": "请继续分析 a.py"}]
    summary = memory_manager.build_or_update_session_summary(
        bot.id, bot_dir, hist, manager=manager, topic_id="topic-A"
    )
    assert "<read-files>" in summary and "a.py" in summary
    assert memory_manager.get_context_checkpoint(bot_dir, bot_id=bot.id, manager=manager, topic_id="topic-A") is not None

    # NativeToolCallingAgent saves mid-run checkpoint when level 2 compaction runs.
    captured: list[dict] = []
    agent = NativeToolCallingAgent(
        tools=[],
        model=SimpleNamespace(model_id="m"),
        instructions="sys",
        context_window=4000,
        semantic_compactor=lambda _msgs: "compacted overview",
        checkpoint_saver=captured.append,
        initial_checkpoint={"file_ops": {"read_files": ["seed.py"], "modified_files": []}, "tool_clear_watermark": "w0"},
    )
    agent.memory.steps.append(
        SimpleNamespace(
            background_summary="",
            messages=[
                {"role": "user", "content": "u1 " + "x" * 6000},
                {"role": "assistant", "content": "a1 " + "y" * 6000},
                {"role": "user", "content": "u2 " + "z" * 2000},
                {"role": "assistant", "content": "a2"},
            ],
        )
    )
    agent._overflow_compaction_level = 2
    msgs = agent.write_memory_to_messages("continue")
    assert len(captured) == 1
    assert captured[0]["degraded"] is False
    assert "seed.py" in captured[0]["summary"]
    assert captured[0]["tool_clear_watermark"] == "w0"
    assert any("compacted overview" in str(m.get("content") or "") for m in msgs)


def test_fold_watermark_eliminates_sliding_window_prefix_divergence_on_128k_run():
    from core.agent.context_runtime import compute_intra_run_fold_char_cap
    from core.agent.prefix_divergence import PrefixDivergenceTracker

    assert compute_intra_run_fold_char_cap(64_000) == 36_000
    assert compute_intra_run_fold_char_cap(128_000) == 72_000
    assert compute_intra_run_fold_char_cap(200_000) == 112_500
    assert compute_intra_run_fold_char_cap(400_000) == 120_000

    agent = NativeToolCallingAgent(
        tools=[],
        model=SimpleNamespace(model_id="glm-5.3-flash"),
        instructions="sys",
        context_window=128_000,
    )
    tracker = PrefixDivergenceTracker()
    step_timings: list[dict] = []

    # 18 rounds ~67k total chars (matching real browser-snapshot session scale)
    for step in range(1, 19):
        content = f"snapshot-{step}:" + ("s" * 3_500)
        rnd = _round(step, f"call_b_{step}", content, tool_name="browser_snapshot")
        rnd["assistant_message"]["reasoning_content"] = f"r-{step}-" + ("t" * 200)
        agent.memory.steps.append(rnd)
        wire = agent.write_memory_to_messages("收集网页信息")
        div = tracker.observe("glm-5.3-flash", [], wire)
        step_timings.append(
            {
                "step": step,
                "prompt_tokens": 5_000 + step * 800,
                "cached_input_tokens": 0 if step == 1 else 4_500 + (step - 1) * 800,
                "prefix_diverged_at": div.diverged_at,
            }
        )

    assert agent._fold_watermark is None
    econ = summarize_run_cache_economics(step_timings)
    assert econ["divergence_count"] == 0
    assert econ["keep_alive_worthwhile"] is True


def test_fold_watermark_advances_in_sparse_batches_and_pins_prefix():
    from core.agent.prefix_divergence import PrefixDivergenceTracker

    agent = NativeToolCallingAgent(
        tools=[],
        model=SimpleNamespace(model_id="dummy"),
        instructions="sys",
        context_window=64_000,
    )
    tracker = PrefixDivergenceTracker()
    divergences: list[tuple[int, str]] = []
    prev_wire: list[dict] | None = None
    pinned_after_advance: str | None = None
    stable_append_seen = False

    # 12 rounds x 6,000 chars = 72,000 chars on a 64k window (cap = 36,000).
    for step in range(1, 13):
        rnd = _round(step, f"call_w_{step}", f"obs-{step}-" + ("x" * 6_000), tool_name="browser_snapshot")
        rnd["assistant_message"]["reasoning_content"] = f"reason-{step}"
        agent.memory.steps.append(rnd)
        wire = agent.write_memory_to_messages("连续抓取")
        div = tracker.observe("dummy", [], wire)
        if div.diverged:
            divergences.append((step, str(div.diverged_at)))
            pinned_after_advance = agent._fold_watermark
        elif pinned_after_advance is not None and prev_wire is not None:
            assert agent._fold_watermark == pinned_after_advance
            assert wire[: len(prev_wire)] == prev_wire
            stable_append_seen = True
        prev_wire = wire

    # 12 rounds x 6,000 chars on a 36,000-char cap (3-round protected tail ~18,000 chars)
    # should advance in sparse 3-step batches (6, 9, 12), never on every step.
    assert divergences == [(6, "messages[1]"), (9, "messages[7]"), (12, "messages[13]")]
    assert stable_append_seen is True


def test_fold_watermark_syncs_with_tool_clear_watermark_and_preserves_media():
    from core.agent.context_runtime import fold_native_tool_rounds_with_watermark

    media_payload = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + ("A" * 1000)}}]
    inline_data_uri = "data:image/png;base64," + ("B" * 1000)
    rounds = [
        {
            "step_number": 1,
            "assistant_message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": "stale-reason-1",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
            },
            "tool_messages": [{"role": "tool", "tool_call_id": "c1", "content": "o1-" + ("x" * 900)}],
        },
        {
            "step_number": 2,
            "assistant_message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": "stale-reason-2",
                "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
            },
            "tool_messages": [{"role": "tool", "tool_call_id": "c2", "content": inline_data_uri}],
        },
        {
            "step_number": 3,
            "assistant_message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": "keep-3",
                "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
            },
            "tool_messages": [{"role": "tool", "tool_call_id": "c3", "content": media_payload}],
        },
        _round(4, "c4", "recent-4"),
        _round(5, "c5", "recent-5"),
        _round(6, "c6", "recent-6"),
    ]
    res = fold_native_tool_rounds_with_watermark(
        rounds,
        max_total_chars=100_000,
        existing_watermark=None,
        min_watermark="c2",
    )
    assert res.watermark == "c2"
    assert res.watermark_advanced is True
    assistants = [m for m in res.messages if m.get("role") == "assistant"]
    assert "reasoning_content" not in assistants[0]
    assert "reasoning_content" not in assistants[1]
    assert assistants[2]["reasoning_content"] == "keep-3"
    tool_msgs = [m for m in res.messages if m.get("role") == "tool"]
    assert tool_msgs[1]["content"] == inline_data_uri
    assert tool_msgs[2]["content"] == media_payload

    # Aggressive mode must also preserve data:image/ strings verbatim.
    aggr = fold_native_tool_rounds_with_watermark(rounds, aggressive=True)
    aggr_tools = [m for m in aggr.messages if m.get("role") == "tool"]
    assert aggr_tools[1]["content"] == inline_data_uri
    assert aggr_tools[2]["content"] == media_payload


def test_fold_watermark_persists_in_checkpoint_and_hydrates_on_resume(tmp_path):
    from core.agent.checkpoint_store import StepCheckpointHook, StepCheckpointStore, reset_checkpoint_schema_cache
    from core.agent.loop_hooks import LoopHookContext

    db_path = str(tmp_path / "fold_wm.sqlite3")
    reset_checkpoint_schema_cache()
    store = StepCheckpointStore(db_path)

    rounds = [
        _round(step, f"call_r_{step}", f"obs-{step}-" + ("z" * 6_000), tool_name="browser_snapshot")
        for step in range(1, 9)
    ]
    for r in rounds:
        r["assistant_message"]["reasoning_content"] = f"r-{r['step_number']}"

    agent_1 = NativeToolCallingAgent(
        tools=[],
        model=SimpleNamespace(model_id="dummy"),
        instructions="sys",
        context_window=64_000,
    )
    agent_1.memory.steps.extend(rounds)
    wire_before = agent_1.write_memory_to_messages("继续任务")
    assert agent_1._fold_watermark is not None

    hook = StepCheckpointHook(
        store,
        run_id="run_fold_wm_1",
        bot_id="bot_a",
        agent_getter=lambda: agent_1,
        owner_subject="alice",
    )
    hook.on_step_completed(LoopHookContext(step_number=8, task="继续任务"))

    ckpt = store.get_latest("run_fold_wm_1", owner_subject="alice")
    assert ckpt is not None
    assert ckpt["state"]["fold_watermark"] == agent_1._fold_watermark

    agent_2 = NativeToolCallingAgent(
        tools=[],
        model=SimpleNamespace(model_id="dummy"),
        instructions="sys",
        context_window=64_000,
    )
    agent_2.hydrate_from_checkpoint(ckpt["state"])
    assert agent_2._fold_watermark == agent_1._fold_watermark
    wire_after = agent_2.write_memory_to_messages("继续任务")
    assert wire_after == wire_before


def test_compaction_overflow_guards_silent_limit_and_strict_fallback_budget():
    from core.agent.context_runtime import is_context_overflow_error, response_hit_context_limit
    from core.agent.model_streaming import NativeStreamDelta, is_length_finish_reason

    # 1. Throttling / rate-limit mentioning "too many tokens" must NOT be classified as overflow.
    assert is_context_overflow_error(RuntimeError("ThrottlingException: Too many tokens, please wait")) is False
    assert is_context_overflow_error(RuntimeError("Rate limit exceeded: too many tokens")) is False
    assert is_context_overflow_error(RuntimeError("model_context_window_exceeded")) is True
    assert is_context_overflow_error(RuntimeError("request_too_large")) is True
    assert is_length_finish_reason("model_context_window_exceeded") is True

    # 2. Silent context-window cap detection (z.ai / GLM / MiMo shapes).
    assert response_hit_context_limit(
        prompt_tokens=130_000, output_tokens=20, finish_reason="stop", context_window=128_000
    ) is True
    assert response_hit_context_limit(
        prompt_tokens=127_000, output_tokens=0, finish_reason="length", context_window=128_000
    ) is True
    assert response_hit_context_limit(
        prompt_tokens=50_000, output_tokens=100, finish_reason="length", context_window=128_000, completion_budget=4096
    ) is True
    assert response_hit_context_limit(
        prompt_tokens=50_000, output_tokens=100, finish_reason="stop", context_window=128_000
    ) is False

    # 3. NativeToolCallingAgent automatically compacts and retries on silent context-window cap.
    class _SilentCapModel:
        model_id = "glm-5.3-flash"

        def __init__(self) -> None:
            self.calls = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                yield NativeStreamDelta(
                    finish_reason="model_context_window_exceeded",
                    token_usage=SimpleNamespace(input_tokens=129_000, output_tokens=0, cached_input_tokens=0),
                )
            else:
                yield NativeStreamDelta(content="已压缩并完成", finish_reason="stop")

    model = _SilentCapModel()
    agent = NativeToolCallingAgent(
        tools=[],
        model=model,
        instructions="sys",
        context_window=128_000,
        stream_outputs=True,
    )
    out = agent.run("继续分析")
    assert out == "已压缩并完成"
    assert model.calls == 2
    assert agent._overflow_compaction_level == 1

    # 4. Degraded fallback strips duplicate <read-files> and strictly obeys max_chars & max_tokens.
    msgs = [
        {"role": "user", "content": f"第 {i} 轮排查 core/agent/engine_{i}.py 错误 " + ("x" * 300)}
        for i in range(1, 25)
    ]
    prev = (
        "长期目标：保持 API 兼容。\n\n"
        "<read-files>\nold_stale.py\n</read-files>\n\n"
        "<modified-files>\nold_mod.py\n</modified-files>\n\n"
        + ("历史背景" * 300)
    )
    degraded = build_degraded_archive(
        msgs,
        max_chars=1200,
        file_ops_block="<read-files>\nfresh.py\n</read-files>",
        previous_summary=prev,
        max_tokens=800,
    )
    assert degraded["degraded"] is True
    assert len(degraded["summary"]) <= 1200
    assert "old_stale.py" not in degraded["summary"]
    assert degraded["summary"].count("<read-files>") <= 1
    assert "长期目标：保持 API 兼容" in degraded["summary"]
