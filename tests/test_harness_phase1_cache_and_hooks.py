"""Phase 1 harness tests: prefix divergence, cache-stable deferred tools,
cache_control relay fallback (4xx + HTTP 200 SSE error), and loop hooks.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core.agent.loop_hooks import AgentLoopHook, LoopHookContext, LoopHookRunner
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.native_agent import (
    FinalAnswerEvent,
    NativeToolCallingAgent,
    StepCompleted,
)
from core.agent.prefix_divergence import PrefixDivergenceTracker, strip_cache_control
from core.agent.protocols.anthropic_messages import AnthropicMessagesModel
from core.agent.protocols.base import (
    StreamEarlyError,
    clear_cache_control_fallback_cache,
    is_cache_control_unsupported,
)
from core.agent.tracing import RunTracePayload, build_langfuse_batch_payload, build_otlp_payload


def _make_tool(name: str, desc: str = "desc"):
    return SimpleNamespace(
        name=name,
        description=desc,
        inputs={"arg": {"type": "string", "description": "input", "nullable": True}},
        forward=lambda arg="": f"{name}:{arg}",
    )


def test_prefix_divergence_tracker_detects_exact_segment():
    tracker = PrefixDivergenceTracker()
    tools = [{"type": "function", "function": {"name": "a", "parameters": {}}}]
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
    ]

    first = tracker.observe("m1", tools, msgs)
    assert not first.diverged
    assert first.diverged_at is None

    # Cache control marker placement differences must NOT trigger divergence.
    msgs_with_cc = [
        {"role": "system", "content": "sys", "cache_control": {"type": "ephemeral"}},
        {"role": "user", "content": "u1", "cache_control": {"type": "ephemeral"}},
        {"role": "assistant", "content": "a1"},
    ]
    assert strip_cache_control(msgs_with_cc)[0] == {"role": "system", "content": "sys"}
    append_ok = tracker.observe("m1", tools, msgs_with_cc)
    assert not append_ok.diverged
    assert append_ok.diverged_at is None
    assert append_ok.matched_messages == 1

    # Mutating model reports "model".
    diff_model = tracker.observe("m2", tools, msgs_with_cc)
    assert diff_model.diverged and diff_model.diverged_at == "model"

    # Mutating tools reports "tools".
    diff_tools = tracker.observe(
        "m2",
        [{"type": "function", "function": {"name": "b", "parameters": {}}}],
        msgs_with_cc,
    )
    assert diff_tools.diverged and diff_tools.diverged_at == "tools"

    # Mutating system reports "system".
    diff_sys = tracker.observe(
        "m2",
        [{"type": "function", "function": {"name": "b", "parameters": {}}}],
        [{"role": "system", "content": "sys2"}, {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}],
    )
    assert diff_sys.diverged and diff_sys.diverged_at == "system"

    # Mutating message[1] reports "messages[1]".
    diff_msg = tracker.observe(
        "m2",
        [{"type": "function", "function": {"name": "b", "parameters": {}}}],
        [{"role": "system", "content": "sys2"}, {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a_mut"}],
    )
    assert diff_msg.diverged and diff_msg.diverged_at == "messages[1]"

    # Truncation reports index equal to new length.
    diff_trunc = tracker.observe(
        "m2",
        [{"type": "function", "function": {"name": "b", "parameters": {}}}],
        [{"role": "system", "content": "sys2"}, {"role": "user", "content": "u1"}],
    )
    assert diff_trunc.diverged and diff_trunc.diverged_at == "messages[1]"


def test_deferred_tool_activation_keeps_search_tools_desc_frozen_and_appends_order():
    many_tools = [
        _make_tool("cloud_call", "Call cloud API"),
        _make_tool("save_memory", "Save memory"),
        _make_tool("zeta_tool", "Zeta extension"),
        _make_tool("alpha_tool", "Alpha extension"),
    ] + [_make_tool(f"extra_tool_{i}", f"Extra {i}") for i in range(12)]

    seen_search_descs: list[str] = []
    seen_dynamic_orders: list[list[str]] = []

    class RecordingModel:
        model_id = "test-model"

        def __init__(self):
            self.turn = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.turn += 1
            search_schema = next(t for t in tools if t["function"]["name"] == "search_tools")
            seen_search_descs.append(search_schema["function"]["description"])
            names = [t["function"]["name"] for t in tools]
            seen_dynamic_orders.append(
                [n for n in names if n not in {"cloud_call", "search_tools"}]
            )
            if self.turn == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0, id="c1", name="search_tools", arguments='{"query": "zeta"}'
                        )
                    ]
                )
            elif self.turn == 2:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0, id="c2", name="search_tools", arguments='{"query": "alpha"}'
                        )
                    ]
                )
            else:
                yield NativeStreamDelta(content="done")

    agent = NativeToolCallingAgent(
        tools=many_tools,
        model=RecordingModel(),
        instructions="Static instructions",
        stream_outputs=True,
        deferred_tool_threshold=8,
    )
    events = list(agent.run("activate deferred", stream=True))
    steps = [e for e in events if isinstance(e, StepCompleted)]
    assert len(seen_search_descs) == 3
    assert seen_search_descs[0] == seen_search_descs[1] == seen_search_descs[2]
    assert seen_dynamic_orders[0] == []
    assert seen_dynamic_orders[1] == ["zeta_tool"]
    # alpha_tool must be APPENDED after zeta_tool, never sorted ahead of it.
    assert seen_dynamic_orders[2] == ["zeta_tool", "alpha_tool"]
    assert steps[1].prefix_diverged_at == "tools"


def test_loop_hooks_order_notice_and_fail_open():
    calls: list[str] = []

    class RecordingHook(AgentLoopHook):
        def on_round_start(self, ctx: LoopHookContext) -> str | None:
            calls.append(f"round_start:{ctx.step_number}")
            return "HOOK_NOTICE_OK" if ctx.step_number == 1 else None

        def on_before_llm(self, ctx: LoopHookContext) -> None:
            calls.append(f"before_llm:{ctx.step_number}")

        def on_after_tool(self, ctx: LoopHookContext, *, tool_name: str, call_id: str, output: str, is_error: bool) -> None:
            calls.append(f"after_tool:{tool_name}:{is_error}")

        def on_step_completed(self, ctx: LoopHookContext) -> None:
            calls.append(f"step_completed:{ctx.step_number}")

        def on_before_final(self, ctx: LoopHookContext) -> str | None:
            calls.append("before_final")
            return f"{ctx.final_content} [checked]"

        def on_turn_end(self, ctx: LoopHookContext) -> None:
            calls.append(f"turn_end:{ctx.final_content}")

    class BrokenHook(AgentLoopHook):
        def on_round_start(self, ctx: LoopHookContext) -> str | None:
            raise RuntimeError("boom round")

        def on_before_llm(self, ctx: LoopHookContext) -> None:
            raise RuntimeError("boom llm")

        def on_turn_end(self, ctx: LoopHookContext) -> None:
            raise RuntimeError("boom end")

    seen_prompts: list[str] = []

    class SimpleModel:
        model_id = "hook-model"

        def __init__(self):
            self.turn = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.turn += 1
            if self.turn == 1:
                seen_prompts.append(str(messages[-1]["content"]))
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="t1", name="echo_tool", arguments='{"arg":"hi"}')
                    ]
                )
            else:
                yield NativeStreamDelta(content="all good")

    agent = NativeToolCallingAgent(
        tools=[_make_tool("echo_tool")],
        model=SimpleModel(),
        stream_outputs=True,
        hooks=[BrokenHook(), RecordingHook()],
    )
    events = list(agent.run("run with hooks", stream=True))
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.content == "all good [checked]"
    assert "HOOK_NOTICE_OK" in seen_prompts[0]
    assert calls == [
        "round_start:1",
        "before_llm:1",
        "after_tool:echo_tool:False",
        "step_completed:1",
        "round_start:2",
        "before_llm:2",
        "before_final",
        "step_completed:2",
        "turn_end:all good [checked]",
    ]
    assert LoopHookRunner([]) is not None


class _FakeResponse:
    def __init__(self, status_code: int, *, text: str = "", lines: list[str] | None = None, json_data=None):
        self.status_code = status_code
        self.text = text
        self._lines = lines or []
        self._json_data = json_data or {}
        self.headers = {}

    def iter_lines(self):
        yield from self._lines

    def json(self):
        return self._json_data

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def json_dumps_snapshot(obj):
    return json.loads(json.dumps(obj))


def test_anthropic_cache_control_fallback_on_400_and_200_sse_error():
    clear_cache_control_fallback_cache()
    recorded_payloads: list[dict] = []

    class FakeStreamClient:
        def __init__(self, mode: str):
            self.mode = mode
            self.calls = 0

        def stream(self, _method, _url, headers=None, json=None):
            del headers
            self.calls += 1
            recorded_payloads.append(json_dumps_snapshot(json))
            if self.calls == 1:
                if self.mode == "http400":
                    return _FakeResponse(400, text='{"error":{"message":"Extra inputs are not permitted: cache_control"}}')
                return _FakeResponse(
                    200,
                    lines=[
                        "event: error",
                        'data: {"type":"error","error":{"type":"invalid_request_error","message":"cache_control is not supported"}}',
                        "",
                    ],
                )
            return _FakeResponse(
                200,
                lines=[
                    "event: content_block_start",
                    'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":"ok"}}',
                    "",
                    "event: message_stop",
                    'data: {"type":"message_stop"}',
                    "",
                ],
            )

    # Case 1: HTTP 400 rejection
    model_400 = AnthropicMessagesModel(
        model_id="claude-relay-400",
        api_base="https://relay400.example/v1",
        api_key="k",
        http_client=FakeStreamClient("http400"),
    )
    deltas = list(model_400.generate_native_stream([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]))
    assert "".join(d.content for d in deltas) == "ok"
    assert "cache_control" in json.dumps(recorded_payloads[0])
    assert "cache_control" not in json.dumps(recorded_payloads[1])
    assert is_cache_control_unsupported("https://relay400.example/v1", "claude-relay-400")

    # Subsequent model instance for the same endpoint skips cache_control upfront.
    recorded_payloads.clear()
    model_cached = AnthropicMessagesModel(
        model_id="claude-relay-400",
        api_base="https://relay400.example/v1",
        api_key="k",
        http_client=FakeStreamClient("http400"),
    )
    model_cached.client.calls = 1  # return ok immediately
    list(model_cached.generate_native_stream([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]))
    assert "cache_control" not in json.dumps(recorded_payloads[0])

    # Case 2: HTTP 200 SSE inline error on first frame
    recorded_payloads.clear()
    model_200 = AnthropicMessagesModel(
        model_id="claude-relay-200",
        api_base="https://relay200.example/v1",
        api_key="k",
        http_client=FakeStreamClient("sse200"),
    )
    deltas_200 = list(model_200.generate_native_stream([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]))
    assert "".join(d.content for d in deltas_200) == "ok"
    assert "cache_control" in json.dumps(recorded_payloads[0])
    assert "cache_control" not in json.dumps(recorded_payloads[1])
    assert is_cache_control_unsupported("https://relay200.example/v1", "claude-relay-200")
    clear_cache_control_fallback_cache()


def test_anthropic_sse_non_cache_error_and_mid_stream_error_do_not_retry():
    clear_cache_control_fallback_cache()

    class NonCacheErrorClient:
        def __init__(self, emit_first: bool):
            self.emit_first = emit_first
            self.calls = 0

        def stream(self, *_args, **_kwargs):
            self.calls += 1
            lines = []
            if self.emit_first:
                lines.extend([
                    "event: content_block_start",
                    'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":"partial"}}',
                    "",
                ])
            lines.extend([
                "event: error",
                'data: {"type":"error","error":{"type":"overloaded_error","message":"cache_control overloaded"}}'
                if self.emit_first
                else 'data: {"type":"error","error":{"type":"rate_limit_error","message":"quota exceeded"}}',
                "",
            ])
            return _FakeResponse(200, lines=lines)

    client_early = NonCacheErrorClient(emit_first=False)
    model_early = AnthropicMessagesModel(
        model_id="claude-err",
        api_base="https://err.example/v1",
        api_key="k",
        http_client=client_early,
    )
    with pytest.raises(StreamEarlyError, match="quota exceeded"):
        list(model_early.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert client_early.calls == 1

    client_mid = NonCacheErrorClient(emit_first=True)
    model_mid = AnthropicMessagesModel(
        model_id="claude-mid",
        api_base="https://mid.example/v1",
        api_key="k",
        http_client=client_mid,
    )
    got: list[str] = []
    with pytest.raises(RuntimeError, match="overloaded"):
        for d in model_mid.generate_native_stream([{"role": "user", "content": "hi"}]):
            got.append(d.content)
    assert got == ["partial"]
    assert client_mid.calls == 1
    clear_cache_control_fallback_cache()


def test_tracing_includes_prefix_diverged_at():
    trace = RunTracePayload(
        run_id="run-div-1",
        bot_id="bot1",
        bot_name="Bot",
        user_id="u1",
        provider="anthropic",
        model="claude",
        status="done",
        started_at_ns=1_000_000_000,
        ended_at_ns=2_000_000_000,
        metrics={
            "steps": [
                {
                    "step": 2,
                    "llm_ms": 100,
                    "tool_ms": 50,
                    "prompt_tokens": 1000,
                    "cached_input_tokens": 200,
                    "output_tokens": 100,
                    "prefix_diverged_at": "tools",
                }
            ]
        },
    )
    otlp = build_otlp_payload(trace)
    step_span = next(
        s for s in otlp["resourceSpans"][0]["scopeSpans"][0]["spans"] if s["name"] == "agent.step.2"
    )
    assert {"key": "nova.prefix_diverged_at", "value": {"stringValue": "tools"}} in step_span["attributes"]

    lf = build_langfuse_batch_payload(trace)
    gen = next(e for e in lf["batch"] if e["type"] == "generation-create")
    assert gen["body"]["metadata"]["prefix_diverged_at"] == "tools"
