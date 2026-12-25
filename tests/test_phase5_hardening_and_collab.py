"""Comprehensive tests for Phase 5A (runtime, protocol & guard hardening)
and Phase 5B (concurrent multi-agent fan-out & update_plan tool).
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from core.agent.bot_manager import BotManager
from core.agent.context_runtime import estimate_model_context_window
from core.agent.engine import AgentEngine
from core.agent.model_catalog import (
    clear_catalog_override_cache,
    resolve_model_capabilities,
)
from core.agent.model_streaming import (
    NativeModelResponse,
    NativeStreamDelta,
    NativeToolCall,
    NativeToolCallDelta,
    RobustStreamingOpenAIServerModel,
    TokenUsage,
    _sanitize_assistant_messages,
)
from core.agent.native_agent import (
    FinalAnswerEvent,
    NativeToolCallingAgent,
    _coerce_tool_arguments,
    repair_tool_arguments_json,
)
from core.agent.protocols import (
    AnthropicMessagesModel,
    GoogleGenAIModel,
    OpenAIResponsesModel,
)
from core.agent.run_manager import AgentRun
from core.agent.tool_base import BaseTool
from core.agent.tool_plan import MAX_PLAN_ITEMS, UpdatePlanTool, normalize_plan_todos
from core.agent.tools import CallAgentTool
from core.runtime_context import runtime_tool_call_id


# ---------------------------------------------------------------------------
# 5A-1: Model catalog sampling/compat fields & external JSON overrides
# ---------------------------------------------------------------------------

def test_model_catalog_sampling_compat_and_context_window():
    o3 = resolve_model_capabilities("openai", "o3-mini")
    assert o3.supports_temperature is False
    assert o3.max_tokens_field == "max_completion_tokens"
    assert o3.supports_developer_role is True
    assert o3.context_window == 200_000

    gpt5 = resolve_model_capabilities("openai", "gpt-5")
    assert gpt5.supports_temperature is False
    assert gpt5.max_tokens_field == "max_completion_tokens"
    assert gpt5.supports_developer_role is True
    assert gpt5.context_window == 400_000
    assert gpt5.supports_vision is True

    kimi25 = resolve_model_capabilities("moonshot", "kimi-k2.5-preview")
    assert kimi25.fixed_temperature == 1.0
    assert kimi25.context_window == 256_000
    assert kimi25.supports_vision is True

    assert estimate_model_context_window("gpt-5", "openai") == 400_000
    assert estimate_model_context_window("gemini-2.5-pro", "google") == 1_000_000


def test_external_catalog_overrides_hot_reload_and_fail_open(tmp_path, monkeypatch):
    override_file = tmp_path / "model_catalog_overrides.json"
    monkeypatch.setenv("NOVA_STUDIO_MODEL_CATALOG_OVERRIDES_PATH", str(override_file))
    clear_catalog_override_cache()

    try:
        # 1. Rules + WeKnora providers format
        override_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "match": "custom-reasoner*",
                            "capabilities": {
                                "supports_temperature": False,
                                "max_tokens_field": "max_completion_tokens",
                                "context_window": 321_000,
                                "supports_vision": True,
                            },
                        }
                    ],
                    "providers": {
                        "acme": [
                            {
                                "id": "acme-x1",
                                "compat": {
                                    "fixed_temperature": 0.7,
                                    "thinking_format": "enable-thinking",
                                },
                                "thinking_levels": {"off": None},
                            }
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        caps = resolve_model_capabilities("openai", "custom-reasoner-v2")
        assert caps.supports_temperature is False
        assert caps.max_tokens_field == "max_completion_tokens"
        assert caps.context_window == 321_000
        assert caps.supports_vision is True
        assert estimate_model_context_window("custom-reasoner-v2", "openai") == 321_000

        acme_caps = resolve_model_capabilities("acme", "acme-x1")
        assert acme_caps.fixed_temperature == 0.7
        assert acme_caps.thinking_format == "enable-thinking"
        assert acme_caps.thinking_levels.supports("off") is False

        # 2. Malformed JSON fails open without crashing
        override_file.write_text("{broken json", encoding="utf-8")
        # Force distinct mtime/size cache check
        clear_catalog_override_cache()
        fallback = resolve_model_capabilities("openai", "custom-reasoner-v2")
        assert fallback.supports_temperature is True
    finally:
        clear_catalog_override_cache()


def test_openai_model_sampling_compat_and_400_fallbacks():
    # o3 on OpenAI endpoint drops temperature, renames max_tokens, uses developer role, strips tool is_error
    model_o3 = RobustStreamingOpenAIServerModel(
        model_id="o3-mini",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        provider="openai",
        temperature=0.3,
    )
    kwargs = model_o3._prepare_native_completion_kwargs(
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "tool", "tool_call_id": "t1", "content": "boom", "is_error": True},
        ],
        max_tokens=512,
        temperature=0.3,
    )
    assert "temperature" not in kwargs
    assert "max_tokens" not in kwargs
    assert kwargs["max_completion_tokens"] == 512
    assert kwargs["messages"][0]["role"] == "developer"
    assert "is_error" not in kwargs["messages"][1]

    # kimi-k2.5 forces fixed_temperature=1.0
    model_kimi = RobustStreamingOpenAIServerModel(
        model_id="kimi-k2.5",
        api_base="https://api.moonshot.cn/v1",
        api_key="sk-test",
        provider="moonshot",
        temperature=0.2,
    )
    kimi_kwargs = model_kimi._prepare_native_completion_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.2,
    )
    assert kimi_kwargs["temperature"] == 1.0

    # Sanitizer strips is_error without mutating caller history
    orig_tool = {"role": "tool", "tool_call_id": "c1", "content": "err", "is_error": True}
    sanitized = _sanitize_assistant_messages([orig_tool])
    assert "is_error" not in sanitized[0]
    assert orig_tool["is_error"] is True

    # 400 fallback for rejected temperature and max_tokens -> max_completion_tokens
    generic = RobustStreamingOpenAIServerModel(
        model_id="custom-compat-model",
        api_base="https://example.com/v1",
        api_key="sk-test",
        provider="custom",
        temperature=0.2,
    )
    seen_calls: list[dict[str, Any]] = []

    def _fake_fn(**call_kwargs):
        seen_calls.append(dict(call_kwargs))
        if "temperature" in call_kwargs:
            raise RuntimeError("400 Unsupported parameter: temperature")
        if "max_tokens" in call_kwargs:
            raise RuntimeError("400 Use max_completion_tokens instead of max_tokens")
        return "ok"

    result = generic._call_with_reasoning_fallback(
        _fake_fn, {"model": "custom-compat-model", "temperature": 0.2, "max_tokens": 128}
    )
    assert result == "ok"
    assert len(seen_calls) == 3
    assert "temperature" not in seen_calls[2]
    assert "max_tokens" not in seen_calls[2]
    assert seen_calls[2]["max_completion_tokens"] == 128
    assert generic._temperature_disabled is True
    assert generic._max_completion_tokens_fallback is True


# ---------------------------------------------------------------------------
# 5A-2: Native protocol hardening
# ---------------------------------------------------------------------------

class _FakeStreamResponse:
    def __init__(self, status_code: int, lines: list[str] | None = None, text: str = "", headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._lines = lines or []
        self.text = text
        self.headers = headers or {}
        self.closed = False

    def iter_lines(self):
        yield from self._lines

    def close(self):
        self.closed = True


class _ScriptedHttpClient:
    def __init__(self, responses: list[Any]):
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, headers: dict[str, str], json: dict[str, Any]):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "json": deepcopy(json)})
        item = self._responses.pop(0)

        @contextmanager
        def _cm():
            if isinstance(item, Exception):
                raise item
            yield item

        return _cm()

    def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
        self.calls.append({"method": "POST", "url": url, "headers": dict(headers), "json": deepcopy(json)})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def test_native_protocol_stream_transient_retry_and_thinking_strip():
    # 1. 429 retry before first delta succeeds
    client_retry = _ScriptedHttpClient(
        [
            _FakeStreamResponse(429, text="rate limited", headers={"Retry-After": "0"}),
            _FakeStreamResponse(
                200,
                lines=[
                    'event: message_start',
                    'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":4,"cache_creation_input_tokens":3}}}',
                    '',
                    'event: content_block_delta',
                    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}',
                    '',
                    'event: message_stop',
                    'data: {"type":"message_stop"}',
                    '',
                ],
            ),
        ]
    )
    ant = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="sk-ant",
        reasoning_effort="medium",
        http_client=client_retry,
    )
    deltas = list(ant.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert len(client_retry.calls) == 2
    assert any(d.content == "ok" for d in deltas)
    stop_delta = deltas[-1]
    assert stop_delta.token_usage is not None
    assert stop_delta.token_usage.cached_input_tokens == 4
    assert stop_delta.provider_metadata == {"cache_creation_input_tokens": 3}

    # 2. HTTP 400 thinking rejection strips thinking fields and retries once (Anthropic)
    client_strip = _ScriptedHttpClient(
        [
            _FakeStreamResponse(400, text="thinking.budget_tokens is not supported"),
            _FakeStreamResponse(
                200,
                lines=[
                    'event: content_block_delta',
                    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"clean"}}',
                    '',
                ],
            ),
        ]
    )
    ant2 = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="sk-ant",
        reasoning_effort="medium",
        http_client=client_strip,
    )
    out2 = list(ant2.generate_native_stream([{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]))
    assert any(d.content == "clean" for d in out2)
    assert "thinking" in client_strip.calls[0]["json"]
    assert "thinking" not in client_strip.calls[1]["json"]
    assert "anthropic-beta" not in client_strip.calls[1]["headers"]
    assert ant2._thinking_params_disabled is True

    # 3. Gemini 400 thinking strip + error tool response format
    client_gem = _ScriptedHttpClient(
        [
            _FakeStreamResponse(400, text="Unknown field thinkingConfig"),
            _FakeStreamResponse(
                200,
                lines=['data: {"candidates":[{"content":{"parts":[{"text":"gem"}]}}]}', ''],
            ),
        ]
    )
    gem = GoogleGenAIModel(
        model_id="gemini-2.5-pro",
        api_base="https://generativelanguage.googleapis.com/v1beta",
        api_key="gk",
        reasoning_effort="low",
        http_client=client_gem,
    )
    _url, _hdr, req_payload = gem.build_request(
        [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "fetch", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "timeout", "is_error": True},
        ]
    )
    fn_resp = req_payload["contents"][-1]["parts"][0]["functionResponse"]["response"]
    assert fn_resp == {"error": "timeout"}

    gem_deltas = list(gem.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert any(d.content == "gem" for d in gem_deltas)
    assert "thinkingConfig" in client_gem.calls[0]["json"]["generationConfig"]
    assert "thinkingConfig" not in client_gem.calls[1]["json"]["generationConfig"]

    # 4. OpenAI Responses 400 thinking strip
    client_resp = _ScriptedHttpClient(
        [
            _FakeStreamResponse(400, text="reasoning parameter unsupported"),
            _FakeStreamResponse(
                200,
                lines=['data: {"type":"response.output_text.delta","delta":"resp"}', ''],
            ),
        ]
    )
    resp_model = OpenAIResponsesModel(
        model_id="gpt-5",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        reasoning_effort="medium",
        http_client=client_resp,
    )
    resp_deltas = list(resp_model.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert any(d.content == "resp" for d in resp_deltas)
    assert "reasoning" in client_resp.calls[0]["json"]
    assert "reasoning" not in client_resp.calls[1]["json"]
    assert "include" not in client_resp.calls[1]["json"]


def test_native_protocol_char_cap_repetition_breaker_and_anthropic_tool_image():
    # Anthropic tool_result supports is_error + image blocks
    ant = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="sk-ant",
    )
    _url, _hdr, payload = ant.build_request(
        [
            {
                "role": "tool",
                "tool_call_id": "t1",
                "is_error": True,
                "content": [
                    {"type": "text", "text": "截图如下"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            }
        ]
    )
    tool_blk = payload["messages"][0]["content"][0]
    assert tool_blk["is_error"] is True
    assert tool_blk["content"][0] == {"type": "text", "text": "截图如下"}
    assert tool_blk["content"][1]["source"]["type"] == "base64"

    # Char cap breaker
    cap_client = _ScriptedHttpClient(
        [
            _FakeStreamResponse(
                200,
                lines=[
                    'event: content_block_delta',
                    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"0123456789ABCDEF"}}',
                    '',
                ],
            )
        ]
    )
    cap_model = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="sk-ant",
        max_content_chars=10,
        http_client=cap_client,
    )
    with pytest.raises(RuntimeError, match="超过单步上限"):
        list(cap_model.generate_native_stream([{"role": "user", "content": "hi"}]))

    # Repetition loop breaker
    phrase = "重复输出的异常内容片段12345 "
    rep_lines = [
        'event: content_block_delta\n'
        + f'data: {json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": phrase * 8}}, ensure_ascii=False)}\n\n'
    ]
    rep_client = _ScriptedHttpClient([_FakeStreamResponse(200, lines=rep_lines[0].splitlines())])
    rep_model = AnthropicMessagesModel(
        model_id="claude-sonnet-4-20250514",
        api_base="https://api.anthropic.com",
        api_key="sk-ant",
        http_client=rep_client,
    )
    with pytest.raises(RuntimeError, match="重复循环"):
        list(rep_model.generate_native_stream([{"role": "user", "content": "hi"}]))


# ---------------------------------------------------------------------------
# 5A-3: Tool JSON repair, schema coercion & built-in RepeatedActionGuard
# ---------------------------------------------------------------------------

def test_repair_tool_arguments_json_and_schema_coercion():
    # Valid fast path
    assert repair_tool_arguments_json('{"a": 1}') == ({"a": 1}, None)
    assert repair_tool_arguments_json("  ") == ({}, None)
    # Markdown fence + trailing comma
    assert repair_tool_arguments_json('```json\n{"a": 1, "b": 2,}\n```') == ({"a": 1, "b": 2}, None)
    # Missing closing brace
    assert repair_tool_arguments_json('{"a": 1, "nested": {"x": 2') == ({"a": 1, "nested": {"x": 2}}, None)
    # Single-quoted Python dict
    assert repair_tool_arguments_json("{'a': True, 'b': 'ok'}") == ({"a": True, "b": "ok"}, None)
    # Non-object rejected
    _, err = repair_tool_arguments_json("[1, 2, 3]")
    assert err is not None

    class _DummyTool:
        inputs = {
            "count": {"type": "integer"},
            "ratio": {"type": "number"},
            "enabled": {"type": "boolean"},
            "tags": {"type": "array"},
            "meta": {"type": "object"},
            "label": {"type": "string"},
        }

        def forward(self, count, ratio, enabled, tags, meta, label):
            return (count, ratio, enabled, tags, meta, label)

    coerced = _coerce_tool_arguments(
        _DummyTool(),
        {
            "count": "10.0",
            "ratio": "3.14",
            "enabled": "yes",
            "tags": '["a", "b",]',
            "meta": "{'k': 'v'}",
            "label": True,
        },
    )
    assert coerced["count"] == 10 and type(coerced["count"]) is int
    assert coerced["ratio"] == pytest.approx(3.14)
    assert coerced["enabled"] is True
    assert coerced["tags"] == ["a", "b"]
    assert coerced["meta"] == {"k": "v"}
    assert coerced["label"] == "true"


def test_native_agent_builtin_repeated_action_guard_stops_subagent():
    class _FailingTool(BaseTool):
        name = "flaky_tool"
        description = "Always fails"
        inputs = {"x": {"type": "string", "description": "input"}}
        output_type = "string"

        def forward(self, x: str) -> str:
            raise ValueError("persistent failure")

    calls = 0

    class _LoopModel:
        model_id = "mock"
        _provider = "openai"

        def generate_native_stream(self, messages, **kwargs):
            nonlocal calls
            calls += 1
            yield NativeStreamDelta(
                tool_calls=[
                    NativeToolCallDelta(
                        index=0,
                        id=f"c_{calls}",
                        name="flaky_tool",
                        arguments='{"x": "same"}',
                    )
                ],
                token_usage=TokenUsage(input_tokens=10, output_tokens=5),
            )

    agent = NativeToolCallingAgent(
        tools=[_FailingTool()],
        model=_LoopModel(),
        max_steps=10,
        stream_outputs=True,
        repeated_action_limit=3,
    )
    events = list(agent.run("run flaky", stream=True))
    final_events = [e for e in events if isinstance(e, FinalAnswerEvent)]
    assert len(final_events) == 1
    assert final_events[0].stop_reason == "repeated_action"
    assert calls == 3


# ---------------------------------------------------------------------------
# 5B-1: Concurrent CallAgentTool fan-out & orchestration upsert
# ---------------------------------------------------------------------------

def test_concurrent_call_agent_fan_out_and_run_snapshot_upsert(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot_a = manager.create_bot("bot_live", name="直播巡检官", description="检查直播", base_prompt="a")
    bot_b = manager.create_bot("bot_audio", name="音频诊断官", description="检查音频", base_prompt="b")

    barrier = threading.Barrier(2, timeout=3.0)
    recorded: list[dict[str, Any]] = []
    rec_lock = threading.Lock()

    def _record(item: dict[str, Any]) -> None:
        with rec_lock:
            recorded.append(item)

    class _ParallelEngine:
        def execute_subtask(self, caller_bot_id, target_bot_id, task, **kwargs):
            # Both subagents must enter concurrently to pass the barrier.
            barrier.wait()
            return f"done:{target_bot_id}:{task}"

    call_tool = CallAgentTool(
        bot_id="default_assistant",
        bot_manager=manager,
        engine=_ParallelEngine(),
        orchestration_recorder=_record,
    )
    assert call_tool.concurrent_safe is True

    step = 0

    class _FanOutModel:
        model_id = "mock"
        _provider = "openai"

        def generate_native_stream(self, messages, **kwargs):
            nonlocal step
            step += 1
            if step == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="tc_a", name="call_agent", arguments=json.dumps({"agent_name": bot_a.id, "task": "check live"}, ensure_ascii=False)),
                        NativeToolCallDelta(index=1, id="tc_b", name="call_agent", arguments=json.dumps({"agent_name": bot_b.id, "task": "check audio"}, ensure_ascii=False)),
                    ],
                    token_usage=TokenUsage(input_tokens=10, output_tokens=5),
                )
            else:
                yield NativeStreamDelta(content="both done", token_usage=TokenUsage(input_tokens=10, output_tokens=5))

    agent = NativeToolCallingAgent(tools=[call_tool], model=_FanOutModel(), max_steps=4, stream_outputs=True)
    answer = agent.run("parallel check")
    assert answer == "both done"

    # Both tool results preserved in call order
    tool_msgs = agent.memory.steps[0]["tool_messages"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["tc_a", "tc_b"]
    assert f"done:{bot_a.id}:check live" in tool_msgs[0]["content"]
    assert f"done:{bot_b.id}:check audio" in tool_msgs[1]["content"]
    assert {r["orchestration_id"] for r in recorded} == {"tc_a", "tc_b"}

    # AgentRun snapshot upserts running -> success cleanly
    run = AgentRun("run_orch", "default_assistant", "hi")
    run.dispatch_event("orchestration", {"orchestration_id": "tc_a", "caller_bot_id": "default_assistant", "target_bot_name": "A", "task": "t", "status": "running"})
    run.dispatch_event("orchestration", {"orchestration_id": "tc_a", "caller_bot_id": "default_assistant", "target_bot_id": bot_a.id, "target_bot_name": "A", "task": "t", "status": "success"})
    snap = run.to_dict()
    assert len(snap["orchestrations"]) == 1
    assert snap["orchestrations"][0]["status"] == "success"


# ---------------------------------------------------------------------------
# 5B-2: UpdatePlanTool, SSE event & history/snapshot persistence
# ---------------------------------------------------------------------------

def test_update_plan_tool_normalization_and_engine_persistence(tmp_path, monkeypatch):
    # Direct unit tests for normalize_plan_todos & UpdatePlanTool
    many = [{"content": f"item {i}", "status": "weird" if i == 0 else "in_progress"} for i in range(25)]
    normalized = normalize_plan_todos(many)
    assert len(normalized) == MAX_PLAN_ITEMS
    assert normalized[0]["id"] == "step-1"
    assert normalized[0]["status"] == "pending"

    captured: list[list[dict[str, str]]] = []
    tool = UpdatePlanTool(plan_recorder=captured.append)
    out = tool.forward(
        [
            {"id": "s1", "content": "查指标", "status": "completed", "note": "OK"},
            {"id": "s2", "content": "查日志", "status": "in_progress"},
            {"id": "s3", "content": "写报告", "status": "in_progress"},
        ]
    )
    assert "已完成 1/3" in out
    assert "多个 in_progress" in out
    assert len(captured) == 1 and len(captured[0]) == 3

    # End-to-end AgentEngine stream yields plan_updated, sets done.plan, and saves metadata.plan
    manager = BotManager(data_dir=str(tmp_path / "engine_data"))
    engine = AgentEngine(manager)

    call_count = 0

    class _FakeModel:
        model_id = "mock"
        _provider = "openai"
        _owns_client = False

        def generate_native_stream(self, messages, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="plan_1",
                            name="update_plan",
                            arguments=json.dumps(
                                {
                                    "todos": [
                                        {"id": "p1", "content": "第一步", "status": "completed"},
                                        {"id": "p2", "content": "第二步", "status": "in_progress"},
                                    ]
                                },
                                ensure_ascii=False,
                            ),
                        )
                    ],
                    token_usage=TokenUsage(input_tokens=10, output_tokens=5),
                )
            else:
                yield NativeStreamDelta(content="计划执行完毕", token_usage=TokenUsage(input_tokens=10, output_tokens=5))

        def close(self):
            pass

    monkeypatch.setattr(engine, "create_model", lambda *_a, **_kw: _FakeModel())
    # Force lightweight scope to avoid Docker startup in unit test
    bot = manager.get_bot("default_assistant")
    assert bot is not None
    bot.service_scope = "none"
    manager.save_bot(bot)

    events = list(engine.run_agent_stream("default_assistant", "帮我做三步规划"))
    plan_events = [e for e in events if e["event"] == "plan_updated"]
    # Initial update + automatic finalization of remaining in_progress item on clean answer
    assert len(plan_events) == 2
    assert plan_events[0]["data"]["todos"][0]["content"] == "第一步"
    assert plan_events[0]["data"]["todos"][1]["status"] == "in_progress"
    assert plan_events[1]["data"]["todos"][1]["status"] == "completed"

    exec_events = [e for e in events if e["event"] == "execution_result"]
    assert len(exec_events) == 1
    assert isinstance(exec_events[0]["data"].get("duration_s"), float)
    assert exec_events[0]["data"]["duration_s"] >= 0.0

    done_event = next(e for e in events if e["event"] == "done")
    assert len(done_event["data"]["plan"]) == 2
    assert done_event["data"]["plan"][1]["status"] == "completed"

    history = manager.get_history("default_assistant", limit=5)
    assistant_msg = next(m for m in reversed(history) if m["role"] == "assistant")
    assert len(assistant_msg["metadata"]["plan"]) == 2
    assert assistant_msg["metadata"]["plan"][1]["status"] == "completed"
    assert isinstance(assistant_msg["metadata"]["execution_logs"][0].get("duration_s"), float)

    # AgentRun snapshot preserves plan
    run = AgentRun("run_plan", "default_assistant", "hi")
    run.dispatch_event("plan_updated", {"todos": plan_events[0]["data"]["todos"]})
    assert len(run.to_dict()["plan"]) == 2
