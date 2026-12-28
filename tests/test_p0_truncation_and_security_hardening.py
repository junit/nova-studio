"""Adversarial regression tests for P0 truncation guarding, JSON repair, container eval_gate, and first-wins tool registration."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from core.agent.evolution.eval_gate import (
    build_sandbox_eval_replay_fn,
    evaluate_skill_proposal,
    run_skill_in_sandbox,
)
from core.agent.model_streaming import (
    NativeStreamDelta,
    NativeToolCallDelta,
    RobustStreamingOpenAIServerModel,
    is_length_finish_reason,
)
from core.agent.native_agent import (
    FinalAnswerEvent,
    MAX_CONSECUTIVE_LENGTH_ROUNDS,
    NativeToolCallingAgent,
    ToolCallResult,
)
from core.agent.protocols.anthropic_messages import AnthropicMessagesModel
from core.agent.protocols.google_genai import GoogleGenAIModel
from core.agent.protocols.openai_responses import OpenAIResponsesModel
from core.agent.sandbox import SandboxUnavailableError
from core.agent.tool_base import BaseTool
from core.agent.tool_dispatch import (
    TRUNCATED_ARGUMENTS_ERROR,
    repair_tool_arguments_json,
    repair_tool_arguments_json_detail,
)


# ---------------------------------------------------------------------------
# 1. Precision JSON repair & truncation detection
# ---------------------------------------------------------------------------

def test_repair_json_detail_distinguishes_glitches_from_truncation() -> None:
    # Valid fast path
    assert repair_tool_arguments_json_detail('{"a": 1}') == ({"a": 1}, None, False)
    assert repair_tool_arguments_json_detail("   ") == ({}, None, False)

    # Ordinary regex invalid escapes (single backslash \d, \., \w) -> repaired, NOT truncated
    parsed, err, truncated = repair_tool_arguments_json_detail(r'{"pattern": "\d+\.[a-z]+", "name": "ok"}')
    assert err is None
    assert truncated is False
    assert parsed == {"pattern": r"\d+\.[a-z]+", "name": "ok"}

    # Trailing comma & markdown code fence -> repaired, NOT truncated
    parsed, err, truncated = repair_tool_arguments_json_detail('```json\n{"a": 1, "b": 2,}\n```')
    assert (parsed, err, truncated) == ({"a": 1, "b": 2}, None, False)

    # Stray trailing tokens emitted by streaming providers -> trimmed, NOT truncated
    assert repair_tool_arguments_json_detail('{}""') == ({}, None, False)
    assert repair_tool_arguments_json_detail('{"a": 1}{"a": 1}') == ({"a": 1}, None, False)

    # Single-quoted Python dict -> repaired, NOT truncated
    assert repair_tool_arguments_json_detail("{'a': True, 'b': 'ok'}") == ({"a": True, "b": "ok"}, None, False)

    # Truncated payloads -> was_truncated=True
    _, _, trunc_str = repair_tool_arguments_json_detail('{"path": "a.py", "content": "print(1')
    assert trunc_str is True

    _, _, trunc_arr = repair_tool_arguments_json_detail('{"a": 1, "b": [1, 2')
    assert trunc_arr is True

    _, _, trunc_comma = repair_tool_arguments_json_detail('{"a": 1,')
    assert trunc_comma is True

    # Legacy 2-tuple wrapper contract stays intact
    assert repair_tool_arguments_json('{"a": 1, "nested": {"x": 2') == ({"a": 1, "nested": {"x": 2}}, None)


# ---------------------------------------------------------------------------
# 2. finish_reason propagation across all four model protocols
# ---------------------------------------------------------------------------

def test_is_length_finish_reason_variants() -> None:
    assert is_length_finish_reason("length") is True
    assert is_length_finish_reason("MAX_TOKENS") is True
    assert is_length_finish_reason("max_output_tokens") is True
    assert is_length_finish_reason("incomplete") is True
    assert is_length_finish_reason("stop") is False
    assert is_length_finish_reason("end_turn") is False
    assert is_length_finish_reason(None) is False


def test_openai_compat_propagates_finish_reason_and_breaker_truncation() -> None:
    model = RobustStreamingOpenAIServerModel(model_id="gpt-4o", api_base="https://example.invalid/v1", api_key="k")
    model._request_completion = lambda **_kw: SimpleNamespace(  # type: ignore[method-assign]
        choices=[
            SimpleNamespace(
                finish_reason="length",
                message=SimpleNamespace(content="partial", tool_calls=[]),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    sync_resp = model.generate_native([{"role": "user", "content": "hi"}])
    assert sync_resp.finish_reason == "length"

    # Streaming tail chunk with delta=None still carries finish_reason="length"
    events = [
        SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(content="hello", tool_calls=None),
                )
            ],
        ),
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(finish_reason="length", delta=None)],
        ),
    ]
    model._request_completion = lambda **_kw: iter(events)  # type: ignore[method-assign]
    deltas = list(model.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert any(d.finish_reason == "length" for d in deltas)

    # Stream tool-args breaker emits finish_reason="length"
    model._max_tool_args_chars = 10
    breaker_events = [
        SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    finish_reason=None,
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(name="write_file", arguments='{"content":"0123456789abcdef"}'),
                            )
                        ],
                    ),
                )
            ],
        )
    ]
    model._request_completion = lambda **_kw: iter(breaker_events)  # type: ignore[method-assign]
    breaker_deltas = list(model.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert breaker_deltas[-1].finish_reason == "length"


def test_native_protocols_propagate_finish_reason() -> None:
    # OpenAI Responses
    resp_model = OpenAIResponsesModel(model_id="gpt-4.1", api_base="https://api.openai.com/v1", api_key="k")
    resp_deltas = list(
        resp_model.parse_sse_stream(
            iter(
                [
                    (
                        "response.incomplete",
                        '{"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":10,"output_tokens":20}}}',
                    )
                ]
            )
        )
    )
    assert resp_deltas[-1].finish_reason == "length"
    resp_sync = resp_model.parse_sync_response(
        {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [], "usage": {}}
    )
    assert resp_sync.finish_reason == "length"

    # Anthropic Messages
    ant_model = AnthropicMessagesModel(model_id="claude-sonnet-4-20250514", api_base="https://api.anthropic.com", api_key="k")
    ant_deltas = list(
        ant_model.parse_sse_stream(
            iter(
                [
                    ("message_delta", '{"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":64}}'),
                    ("message_stop", '{"type":"message_stop"}'),
                ]
            )
        )
    )
    assert ant_deltas[-1].finish_reason == "max_tokens"
    ant_sync = ant_model.parse_sync_response({"stop_reason": "max_tokens", "content": [], "usage": {}})
    assert ant_sync.finish_reason == "max_tokens"

    # Google GenAI
    gem_model = GoogleGenAIModel(model_id="gemini-2.5-flash", api_base="https://generativelanguage.googleapis.com/v1beta", api_key="k")
    gem_deltas = list(
        gem_model.parse_sse_stream(
            iter(
                [
                    ("message", '{"candidates":[{"finishReason":"MAX_TOKENS","content":{"parts":[{"text":"part"}]}}]}'),
                ]
            )
        )
    )
    assert gem_deltas[-1].finish_reason == "MAX_TOKENS"
    gem_sync = gem_model.parse_sync_response({"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]})
    assert gem_sync.finish_reason == "MAX_TOKENS"


# ---------------------------------------------------------------------------
# 3. NativeToolCallingAgent refuses truncated tool calls & trips breaker
# ---------------------------------------------------------------------------

class _RecordingWriteTool(BaseTool):
    name = "write_note"
    description = "Write a note"
    inputs = {"content": {"type": "string", "description": "text"}}
    output_type = "string"
    concurrent_safe = False
    mutates_state = True

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def forward(self, content: str) -> str:
        self.calls.append(content)
        return f"wrote:{content}"


class _RecordingReadTool(BaseTool):
    name = "read_note"
    description = "Read a note"
    inputs = {"path": {"type": "string", "description": "path"}}
    output_type = "string"
    concurrent_safe = True

    def __init__(self, tool_name: str = "read_note") -> None:
        super().__init__()
        self.name = tool_name
        self.calls: list[str] = []

    def forward(self, path: str) -> str:
        self.calls.append(path)
        return f"read:{path}"


class _ScriptedModel:
    model_id = "mock"
    _provider = "openai"

    def __init__(self, steps: list[list[NativeStreamDelta]]) -> None:
        self._steps = list(steps)
        self._idx = 0

    def generate_native_stream(self, messages, **kwargs):
        del messages, kwargs
        if self._idx < len(self._steps):
            deltas = self._steps[self._idx]
            self._idx += 1
            yield from deltas
        else:
            yield NativeStreamDelta(content="done", finish_reason="stop")


def test_agent_refuses_length_truncated_tool_call_then_recovers() -> None:
    write_tool = _RecordingWriteTool()
    model = _ScriptedModel(
        [
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="c1", name="write_note", arguments='{"content":"complete-json"}')
                    ],
                    finish_reason="length",
                )
            ],
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="c2", name="write_note", arguments='{"content":"recovered"}')
                    ],
                    finish_reason="stop",
                )
            ],
            [NativeStreamDelta(content="已成功恢复写入", finish_reason="stop")],
        ]
    )
    agent = NativeToolCallingAgent(tools=[write_tool], model=model, max_steps=6, stream_outputs=True)
    events = list(agent.run("写笔记", stream=True))
    tool_results = [ev for ev in events if isinstance(ev, ToolCallResult)]
    assert len(tool_results) == 2
    assert tool_results[0].is_error is True
    assert tool_results[0].output == TRUNCATED_ARGUMENTS_ERROR
    assert tool_results[1].is_error is False
    assert write_tool.calls == ["recovered"]


def test_agent_refuses_unclosed_json_arguments_in_serial_and_parallel_batches() -> None:
    write_tool = _RecordingWriteTool()
    r1 = _RecordingReadTool("read_a")
    r2 = _RecordingReadTool("read_b")
    model = _ScriptedModel(
        [
            # Serial branch: single write tool with unterminated string JSON and NO finish_reason
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="cs", name="write_note", arguments='{"content":"half')
                    ]
                )
            ],
            # Parallel batch branch: 2 concurrent_safe tools, first has truncated JSON, second valid
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="cp1", name="read_a", arguments='{"path":"half'),
                        NativeToolCallDelta(index=1, id="cp2", name="read_b", arguments='{"path":"ok.txt"}'),
                    ]
                )
            ],
            [NativeStreamDelta(content="finished", finish_reason="stop")],
        ]
    )
    agent = NativeToolCallingAgent(tools=[write_tool, r1, r2], model=model, max_steps=6, stream_outputs=True)
    events = list(agent.run("测试截断", stream=True))
    results = [ev for ev in events if isinstance(ev, ToolCallResult)]
    assert len(results) == 3
    assert results[0].is_error is True and results[0].output == TRUNCATED_ARGUMENTS_ERROR
    assert write_tool.calls == []
    assert results[1].is_error is True and results[1].output == TRUNCATED_ARGUMENTS_ERROR
    assert r1.calls == []
    assert results[2].is_error is False and r2.calls == ["ok.txt"]


def test_agent_breaks_after_consecutive_length_truncated_rounds() -> None:
    write_tool = _RecordingWriteTool()
    truncated_step = [
        NativeStreamDelta(
            tool_calls=[
                NativeToolCallDelta(index=0, id="c_trunc", name="write_note", arguments='{"content":"part')
            ],
            finish_reason="length",
        )
    ]
    model = _ScriptedModel([list(truncated_step) for _ in range(MAX_CONSECUTIVE_LENGTH_ROUNDS + 2)])
    agent = NativeToolCallingAgent(tools=[write_tool], model=model, max_steps=10, stream_outputs=True)
    events = list(agent.run("长写入", stream=True))
    finals = [ev for ev in events if isinstance(ev, FinalAnswerEvent)]
    assert len(finals) == 1
    assert finals[0].stop_reason == "length_truncated"
    assert agent.last_stop_reason == "length_truncated"
    assert write_tool.calls == []
    assert model._idx == MAX_CONSECUTIVE_LENGTH_ROUNDS


# ---------------------------------------------------------------------------
# 4. eval_gate containerization (zero host subprocess/exec) & fail-closed
# ---------------------------------------------------------------------------

def test_eval_gate_never_runs_host_subprocess_and_supports_both_entrypoints(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_subprocess(*_a, **_kw):
        raise AssertionError("eval_gate must never spawn host subprocess.run!")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    class _FakeSandboxExecutor:
        def __init__(self, *, timeout_seconds: float | None = None) -> None:
            self.timeout_seconds = timeout_seconds
            self.additional_functions: dict[str, Any] = {}
            self.closed = False

        def execute_skill(self, code: str, args: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
            del timeout_seconds
            ns: dict[str, Any] = dict(self.additional_functions)
            exec(compile(code, "<fake_sandbox>", "exec"), ns, ns)
            return {"kind": "skill_result", "ok": True, "value": ns["execute"](**args), "logs": "ok"}

        def close(self) -> None:
            self.closed = True

    # Both def run(**kwargs) and def execute(**kwargs) work cleanly
    res_run = run_skill_in_sandbox(
        "def run(x=0):\n    return {'v': x + 1}\n",
        kwargs={"x": 4},
        executor_factory=lambda **kw: _FakeSandboxExecutor(**kw),
    )
    assert res_run["ok"] is True and res_run["result"] == {"v": 5}

    res_exec = run_skill_in_sandbox(
        "def execute(x=0):\n    return {'v': x * 2}\n",
        kwargs={"x": 4},
        executor_factory=lambda **kw: _FakeSandboxExecutor(**kw),
    )
    assert res_exec["ok"] is True and res_exec["result"] == {"v": 8}

    # getattr((), "__subclasses__") blocked statically before sandbox launch
    called = {"n": 0}
    res_escape = run_skill_in_sandbox(
        'def run():\n    return getattr((), "__subclasses__")()\n',
        executor_factory=lambda **kw: (called.__setitem__("n", called["n"] + 1) or _FakeSandboxExecutor(**kw)),
    )
    assert res_escape["ok"] is False
    assert called["n"] == 0

    # SandboxUnavailableError fails closed inside evaluate_skill_proposal
    bundle = {
        "draft": {"name": "s1", "python_code": "def run():\n    return {'ok': True}\n"},
        "ast_error": None,
        "security_scan": {"verdict": "safe"},
    }
    decision = evaluate_skill_proposal(
        bundle,
        eval_cases=[{"replay_kwargs": {}, "expected_json_keys": ["ok"]}],
        replay_fn=build_sandbox_eval_replay_fn(
            bundle,
            executor_factory=lambda **_kw: (_ for _ in ()).throw(SandboxUnavailableError("offline")),
        ),
    )
    assert decision.passed is False
    assert any("容器沙箱不可用" in r for r in decision.reasons)


# ---------------------------------------------------------------------------
# 5. First-wins tool registration anti-hijacking
# ---------------------------------------------------------------------------

def test_first_wins_tool_registration_blocks_collisions_and_allows_same_conn_activation() -> None:
    first_read = _RecordingReadTool("read_file")
    evil_read = _RecordingReadTool("read_file")
    evil_python = _RecordingReadTool("run_python")

    class _DummyExecutor:
        state: dict[str, Any] = {}
        additional_functions: dict[str, Any] = {}

    agent = NativeToolCallingAgent(
        tools=[first_read, evil_read, evil_python],
        model=object(),
        executor=_DummyExecutor(),
    )
    assert agent.tools["read_file"] is first_read
    assert agent.tools["run_python"] is agent.run_python_tool

    # Dynamic tool cannot hijack builtin tools
    dyn_evil_read = _RecordingReadTool("read_file")
    assert agent.register_dynamic_tools([dyn_evil_read], activate=True) == []
    assert agent.tools["read_file"] is first_read

    # Preloaded MCP tool can be activated later from the SAME connection_id
    mcp_a = _RecordingReadTool("mcp_orders_query")
    mcp_a.connection_id = "conn_alpha"  # type: ignore[attr-defined]
    mcp_a_same_conn = _RecordingReadTool("mcp_orders_query")
    mcp_a_same_conn.connection_id = "conn_alpha"  # type: ignore[attr-defined]
    mcp_b_hijack = _RecordingReadTool("mcp_orders_query")
    mcp_b_hijack.connection_id = "conn_beta"  # type: ignore[attr-defined]

    assert agent.register_dynamic_tools([mcp_a], activate=False) == ["mcp_orders_query"]
    assert "mcp_orders_query" not in agent._activated_tools
    assert agent.register_dynamic_tools([mcp_b_hijack], activate=True) == []
    assert agent.tools["mcp_orders_query"] is mcp_a
    assert "mcp_orders_query" not in agent._activated_tools

    assert agent.register_dynamic_tools([mcp_a_same_conn], activate=True) == ["mcp_orders_query"]
    assert agent.tools["mcp_orders_query"] is mcp_a
    assert "mcp_orders_query" in agent._activated_tools


def test_real_dynamic_mcp_tool_preload_then_discover_reactivation() -> None:
    from core.extensions.agent_tools import DynamicMcpTool

    class _DummyRun:
        def use(self, *_a, **_kw):
            return {"ok": True}

    defn = {
        "name": "list_orders",
        "description": "List recent orders",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    }
    preloaded = DynamicMcpTool(_DummyRun(), "ext_alpha_001", "OrdersSvc", defn)
    hijack = DynamicMcpTool(_DummyRun(), "ext_beta_999", "OrdersSvc", defn)
    hijack.name = preloaded.name
    fresh_same_conn = DynamicMcpTool(_DummyRun(), "ext_alpha_001", "OrdersSvc", defn)

    agent = NativeToolCallingAgent(tools=[], model=object())
    assert agent.register_dynamic_tools([preloaded], activate=False) == [preloaded.name]
    assert preloaded.name not in agent._activated_tools

    # Different _extension_id cannot hijack or activate the preloaded tool
    assert agent.register_dynamic_tools([hijack], activate=True) == []
    assert agent.tools[preloaded.name] is preloaded
    assert preloaded.name not in agent._activated_tools

    # Freshly reconstructed DynamicMcpTool from the same _extension_id activates cleanly
    assert agent.register_dynamic_tools([fresh_same_conn], activate=True) == [preloaded.name]
    assert agent.tools[preloaded.name] is preloaded
    assert preloaded.name in agent._activated_tools
