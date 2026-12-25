"""Comprehensive tests for NativeToolCallingAgent, RunPythonTool, and native model streaming."""

from __future__ import annotations

import json
import threading

import httpx
import pytest
from openai import OpenAI
from core.agent.tool_base import BaseTool as Tool

from core.agent.engine import AgentEngine
from core.agent.execution_guard import RepeatedActionGuard
from core.agent.sandbox import DockerSandboxExecutor
from core.agent.model_streaming import (
    NativeStreamDelta,
    NativeToolCallDelta,
    RobustStreamingOpenAIServerModel,
    TokenUsage,
)
from core.agent.native_agent import (
    AnswerDelta,
    AnswerStart,
    FinalAnswerEvent,
    NativeToolCallingAgent,
    ReasoningDelta,
    RunPythonTool,
    StepCompleted,
    ToolCallResult,
    ToolCallStart,
    tool_to_openai_schema,
)
from core.runtime_context import capability_cancellation


def _sse_body(chunks: list[dict]) -> str:
    return "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


def test_tool_to_openai_schema_normalizes_all_registered_tools():
    from core.agent import tool_cloud, tool_memory, tools, web_access
    from core.extensions import agent_tools
    import inspect

    checked = 0
    for mod in (tool_cloud, tool_memory, tools, web_access, agent_tools):
        for _name, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, Tool) and cls is not Tool:
                schema = tool_to_openai_schema(cls)
                params = schema["function"]["parameters"]
                assert params["type"] == "object"
                for prop_name, prop_spec in params["properties"].items():
                    assert "nullable" not in prop_spec, f"{cls.name}.{prop_name} leaked nullable"
                    assert prop_spec.get("type") != "any", f"{cls.name}.{prop_name} has raw 'any'"
                    if prop_spec.get("type") == "array":
                        assert "items" in prop_spec, f"{cls.name}.{prop_name} missing items"
                checked += 1

    py_schema = tool_to_openai_schema(RunPythonTool)
    assert py_schema["function"]["name"] == "run_python"
    assert py_schema["function"]["parameters"]["required"] == ["code"]
    assert checked >= 15


def test_native_agent_direct_markdown_answer_with_nested_fences_quotes_and_code_tag():
    tricky_markdown = (
        "排查完成！以下是完整 Markdown 报告：\n"
        '"""三引号说明与引号测试"""\n'
        "```bash\n"
        "curl -s https://example.test/api\n"
        "```\n"
        "内联示例 <code>demo</code> 以及闭合标签测试。"
    )

    class StreamMockModel:
        def generate_native_stream(self, messages, **kwargs):
            assert kwargs.get("tool_choice") == "auto"
            yield NativeStreamDelta(reasoning="只需直接文字回复。")
            half = len(tricky_markdown) // 2
            yield NativeStreamDelta(content=tricky_markdown[:half])
            yield NativeStreamDelta(
                content=tricky_markdown[half:],
                token_usage=TokenUsage(input_tokens=12, output_tokens=34),
            )

    agent = NativeToolCallingAgent(
        tools=[],
        model=StreamMockModel(),
        instructions="你是助手",
        stream_outputs=True,
    )
    events = list(agent.run("给个报告模板", stream=True))
    deltas = "".join(e.delta for e in events if isinstance(e, AnswerDelta))
    assert deltas == tricky_markdown
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.streamed is True
    assert final.content == tricky_markdown
    assert not any(isinstance(e, ToolCallStart) for e in events)
    usage = agent.monitor.get_total_token_counts()
    assert (usage.input_tokens, usage.output_tokens) == (12, 34)


def test_native_agent_direct_tool_call_skips_sandbox_worker_and_streams_answer():
    class EchoTool(Tool):
        name = "lookup_stream"
        description = "Lookup stream state"
        inputs = {"domain": {"type": "string", "description": "domain"}}
        output_type = "string"

        def forward(self, domain: str) -> dict:
            return {"domain": domain, "status": "active"}

    class FakeExecutor:
        def __init__(self):
            self.called = False

        def send_tools(self, _tools):
            self.called = True

        def __call__(self, _code):
            self.called = True

    class MockModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(
                            index=0,
                            id="call_lookup_1",
                            name="lookup_stream",
                            arguments='{"domain": "play.test.com"}',
                        )
                    ]
                )
            else:
                tool_msg = next(m for m in reversed(messages) if m.get("role") == "tool")
                data = json.loads(tool_msg["content"])
                yield NativeStreamDelta(content=f"域名 {data['domain']} 当前状态：{data['status']}")

    executor = FakeExecutor()
    agent = NativeToolCallingAgent(
        tools=[EchoTool()],
        model=MockModel(),
        instructions="助手",
        stream_outputs=True,
        executor=executor,
    )
    events = list(agent.run("查流状态", stream=True))
    assert not executor.called, "Direct tool calls must not spawn or invoke run_python executor"
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(starts) == 1 and starts[0].tool_name == "lookup_stream"
    assert len(results) == 1 and '"status": "active"' in results[0].output
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.content == "域名 play.test.com 当前状态：active"


def test_native_agent_run_python_executes_real_sandbox_and_persists_state():
    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        class MockModel:
            def __init__(self):
                self.turns = 0

            def generate_native_stream(self, messages, **_kwargs):
                self.turns += 1
                if self.turns == 1:
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=0,
                                id="call_py_1",
                                name="run_python",
                                arguments=json.dumps(
                                    {"code": "```python\ncounter = counter + 2\nprint('SUM=', counter)\n```"}
                                ),
                            )
                        ]
                    )
                else:
                    tool_msg = next(m for m in reversed(messages) if m.get("role") == "tool")
                    yield NativeStreamDelta(content=f"计算完成：{tool_msg['content']}")

        agent = NativeToolCallingAgent(
            tools=[],
            model=MockModel(),
            instructions="助手",
            stream_outputs=True,
            executor=executor,
        )
        agent.state["counter"] = 40
        events = list(agent.run("累加", stream=True))
        assert agent.state["counter"] == 42
        final = next(e for e in events if isinstance(e, FinalAnswerEvent))
        assert "SUM= 42" in final.content
    finally:
        executor.close()


def test_native_agent_resets_preamble_and_recovers_malformed_json_args():
    class EchoTool(Tool):
        name = "ping_service"
        description = "Ping"
        inputs = {"name": {"type": "string", "description": "name"}}
        output_type = "string"

        def forward(self, name: str) -> str:
            return f"pong:{name}"

    class MockModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(content="我先调用工具检查。")
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="bad_1", name="ping_service", arguments="{broken json")
                    ]
                )
            elif self.turns == 2:
                assert "JSON 参数解析失败" in messages[-1]["content"]
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="good_2", name="ping_service", arguments='{"name": "im"}')
                    ]
                )
            else:
                yield NativeStreamDelta(content="服务健康：" + messages[-1]["content"])

    agent = NativeToolCallingAgent(tools=[EchoTool()], model=MockModel(), stream_outputs=True)
    events = list(agent.run("健康检查", stream=True))
    starts = [e for e in events if isinstance(e, AnswerStart)]
    assert [s.reset for s in starts] == [False]
    assert "我先调用工具检查。" in "".join(e.delta for e in events if isinstance(e, ReasoningDelta))
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert results[0].is_error is True
    assert results[1].is_error is False and results[1].output == "pong:im"
    assert next(e for e in events if isinstance(e, FinalAnswerEvent)).content == "服务健康：pong:im"


def test_native_agent_max_steps_summary_and_guard_and_final_answer_checks():
    class AlwaysToolModel:
        def __init__(self):
            self.calls = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.calls += 1
            if tools is None:
                yield NativeStreamDelta(content="步数已达上限，已汇总已获取日志。")
            else:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id=f"c{self.calls}", name="ping_service", arguments='{"name": "live"}')
                    ]
                )

    class PingTool(Tool):
        name = "ping_service"
        description = "Ping"
        inputs = {"name": {"type": "string", "description": "name"}}
        output_type = "string"

        def forward(self, name: str) -> str:
            return f"ok:{name}"

    agent = NativeToolCallingAgent(tools=[PingTool()], model=AlwaysToolModel(), max_steps=2, stream_outputs=True)
    events = list(agent.run("循环任务", stream=True))
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.is_max_steps_reached is True
    assert "汇总" in final.content

    # RepeatedActionGuard catches 3 identical direct tool calls
    guard = RepeatedActionGuard(limit=3)
    steps = [e for e in events if isinstance(e, StepCompleted)]
    assert not guard.observe(steps[0])
    assert not guard.observe(steps[1])
    assert guard.observe(steps[1])

    # final_answer_checks rejects and injects feedback
    class CheckedModel:
        def __init__(self):
            self.calls = 0
            self.seen_messages = []

        def generate_native_stream(self, messages, **_kwargs):
            self.calls += 1
            self.seen_messages.append(messages)
            if self.calls == 1:
                yield NativeStreamDelta(content="REJECT_ME")
            else:
                assert "REJECT_REASON" in str(messages[-1])
                yield NativeStreamDelta(content="APPROVED_ANSWER")

    checked = NativeToolCallingAgent(
        tools=[],
        model=CheckedModel(),
        stream_outputs=True,
        final_answer_checks=[lambda ans, _mem, agent=None: (_ for _ in ()).throw(ValueError("REJECT_REASON")) if ans == "REJECT_ME" else True],
    )
    checked_events = list(checked.run("校验测试", stream=True))
    assert next(e for e in checked_events if isinstance(e, FinalAnswerEvent)).content == "APPROVED_ANSWER"


def test_robust_streaming_native_http_roundtrip_and_cancellation():
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if body.get("stream"):
            sse = _sse_body([
                {"choices": [{"index": 0, "delta": {"reasoning_content": "先想一步。"}}]},
                {"choices": [{"index": 0, "delta": {"content": "<thi"}}]},
                {"choices": [{"index": 0, "delta": {"content": "nk>行内思考</th"}}]},
                {"choices": [{"index": 0, "delta": {"content": "ink>最终正文！```bash\necho ok\n```"}}]},
                {"choices": [{"index": 0, "delta": {}}], "usage": {"prompt_tokens": 5, "completion_tokens": 9}},
            ])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)
        return httpx.Response(
            200,
            json={
                "id": "cmp-1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "<think>隐藏思考</think>回复完成",
                            "tool_calls": [
                                {"id": "call_1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAI(api_key="test-key", base_url="http://offline.invalid/v1", max_retries=0, http_client=http_client)
        model = RobustStreamingOpenAIServerModel(model_id="deepseek-chat", client=client, retry=False)

        tools = [tool_to_openai_schema(RunPythonTool)]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "<think>drop</think>",
                "tool_calls": [{"id": "old", "type": "function", "function": {"name": "run_python", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "old", "content": "ok"},
        ]
        deltas = list(model.generate_native_stream(messages, tools=tools))
        assert "".join(d.reasoning for d in deltas) == "先想一步。行内思考"
        assert "".join(d.content for d in deltas) == "最终正文！```bash\necho ok\n```"
        assert "stop" not in seen_payloads[0]
        assert seen_payloads[0]["tool_choice"] == "auto"
        assert seen_payloads[0]["messages"][-1] == {"role": "tool", "tool_call_id": "old", "content": "ok"}
        assert seen_payloads[0]["messages"][2]["tool_calls"][0]["id"] == "old"

        non_stream = model.generate_native(messages, tools=tools)
        assert non_stream.reasoning == "隐藏思考"
        assert non_stream.content == "回复完成"
        assert non_stream.tool_calls[0].name == "ping"

        stopped = threading.Event()
        stopped.set()
        with capability_cancellation(stopped.is_set):
            with pytest.raises(RuntimeError, match="已取消"):
                list(model.generate_native_stream(messages, tools=tools))


def test_sandbox_introspection_guide_and_live_symbol_schema(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.memory import memory_manager

    manager = BotManager(data_dir=str(tmp_path / "bots"))
    engine = AgentEngine(manager)
    bot = manager.get_bot("default_assistant")
    assert bot is not None
    prompt = engine.assemble_system_prompt(bot)
    assert "隔离容器" in prompt and "run_python" in prompt

    many_vars = {f"var_{i}": i for i in range(60)}
    inspect_block, _ = memory_manager.inspect_sandbox_variables(many_vars)
    assert "较早活跃变量未全量展开" in inspect_block
    assert "禁用 globals()/dir()" not in inspect_block

    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    executor.additional_functions["live_call"] = lambda *a, **k: {"ok": True}
    try:
        seen_descriptions: list[str] = []
        seen_user_prompts: list[str] = []

        class ProbeModel:
            def __init__(self):
                self.turns = 0

            def generate_native_stream(self, messages, tools=None, **_kwargs):
                self.turns += 1
                py_schema = next(t for t in (tools or []) if t["function"]["name"] == "run_python")
                seen_descriptions.append(py_schema["function"]["description"])
                if self.turns == 1:
                    seen_user_prompts.append(str(messages[-1]["content"]))
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(index=0, id="probe_dir", name="run_python", arguments='{"code": "print(dir())"}')
                        ]
                    )
                else:
                    tool_msg = messages[-1]["content"]
                    assert "live_call" in tool_msg and "cached_rows" in tool_msg
                    yield NativeStreamDelta(content="已直接识别可用符号。")

        agent = NativeToolCallingAgent(
            tools=[],
            model=ProbeModel(),
            instructions="base",
            stream_outputs=True,
            executor=executor,
        )
        agent.state["cached_rows"] = [1, 2, 3]
        events = list(agent.run("检查可用工具", stream=True))
        assert "live_call" in seen_descriptions[0] and "cached_rows" not in seen_descriptions[0]
        assert "cached_rows" in seen_user_prompts[0]
        assert any(isinstance(e, ToolCallResult) and not e.is_error and "live_call" in e.output for e in events)
        assert next(e for e in events if isinstance(e, FinalAnswerEvent)).content == "已直接识别可用符号。"
    finally:
        executor.close()


def test_agent_run_reset_and_dict_tool_arguments_serialization():
    from core.agent.run_manager import AgentRun

    run = AgentRun("reset-run", "default_assistant", "task")
    run.dispatch_event("answer_start", {"reset": False})
    run.dispatch_event("chunk", {"delta": "先查询"})
    assert run.content == "先查询"
    run.dispatch_event("answer_start", {"reset": True})
    assert run.content == ""
    run.dispatch_event("chunk", {"delta": "最终报告"})
    assert run.content == "最终报告"

    extracted = RobustStreamingOpenAIServerModel._extract_native_tool_calls(
        [{"id": "c1", "function": {"name": "cloud_call", "arguments": {"DomainName": "中文.test", "Count": 2}}}]
    )
    assert len(extracted) == 1
    assert json.loads(extracted[0].arguments) == {"DomainName": "中文.test", "Count": 2}


def test_sandbox_signatures_include_memory_and_files_and_preamble_avoids_flicker():
    from core.agent.native_agent import AnswerDelta, AnswerStart, _format_sandbox_signature_hints

    hints = _format_sandbox_signature_hints(
        ["save_memory", "recall_memory", "read_file", "render_chart", "list_files", "web_fetch"]
    )
    assert "save_memory(key, content)" in hints
    assert "recall_memory(keyword='')" in hints
    assert "read_file(file_path)" in hints
    assert "render_chart(chart_type, title, labels, data)" in hints
    assert "list_files()" in hints
    assert "web_fetch(url)" in hints

    class PreambleModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(content="先查一下当前状态，稍等：")
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="tc_1", name="echo_tool", arguments='{"text": "ok"}')
                    ]
                )
            else:
                yield NativeStreamDelta(content="最终结论：一切正常。")

    class EchoTool:
        name = "echo_tool"
        description = "echo"
        inputs = {"text": {"type": "string", "description": "text"}}

        def forward(self, text: str) -> str:
            return f"echo:{text}"

    agent = NativeToolCallingAgent(
        tools=[EchoTool()],
        model=PreambleModel(),
        instructions="base",
        stream_outputs=True,
    )
    events = list(agent.run("检查状态", stream=True))
    answer_starts = [e for e in events if isinstance(e, AnswerStart)]
    answer_deltas = "".join(e.delta for e in events if isinstance(e, AnswerDelta))
    reasoning_deltas = "".join(e.delta for e in events if isinstance(e, ReasoningDelta))
    assert len(answer_starts) == 1
    assert answer_starts[0].reset is False
    assert answer_deltas == "最终结论：一切正常。"
    assert "先查一下当前状态，稍等：" in reasoning_deltas
    assert next(e for e in events if isinstance(e, FinalAnswerEvent)).streamed is True


def test_reasoning_content_replay_excludes_preamble_and_summary_disables_thinking():
    from copy import deepcopy

    captured_calls: list[dict] = []

    class ReplayModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(
            self,
            messages,
            tools=None,
            tool_choice="auto",
            reasoning_effort_override=None,
        ):
            captured_calls.append(
                {
                    "messages": deepcopy(messages),
                    "tools": tools,
                    "reasoning_effort_override": reasoning_effort_override,
                }
            )
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(reasoning="step1 plan")
                yield NativeStreamDelta(content="ui preamble")
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="tc_1", name="echo_tool", arguments='{"text": "hi"}')
                    ]
                )
            elif self.turns == 2:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="tc_2", name="echo_tool", arguments='{"text": "again"}')
                    ]
                )
            else:
                yield NativeStreamDelta(content="max steps summary")

    class EchoTool(Tool):
        name = "echo_tool"
        description = "echo"
        inputs = {"text": {"type": "string", "description": "text"}}

        def forward(self, text: str) -> str:
            return f"echo:{text}"

    agent = NativeToolCallingAgent(
        tools=[EchoTool()],
        model=ReplayModel(),
        instructions="base",
        max_steps=2,
        stream_outputs=True,
    )
    events = list(agent.run("check", stream=True))
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.is_max_steps_reached is True
    assert final.content == "max steps summary"

    # Step 2 sees only genuine model reasoning_content, NOT ui preamble text.
    step2_assistant = next(m for m in captured_calls[1]["messages"] if m.get("role") == "assistant")
    assert step2_assistant["reasoning_content"] == "step1 plan"
    assert "ui preamble" not in step2_assistant["reasoning_content"]

    # Max-steps tool-free summary explicitly disables thinking.
    assert captured_calls[0]["reasoning_effort_override"] is None
    assert captured_calls[1]["reasoning_effort_override"] is None
    assert captured_calls[2]["tools"] is None
    assert captured_calls[2]["reasoning_effort_override"] == "off"


def test_parallel_read_only_tool_execution_order_context_and_barriers():
    import threading
    import time
    from core.runtime_context import runtime_user_id

    timeline: list[str] = []
    timeline_lock = threading.Lock()

    class SlowReadTool(Tool):
        name = "slow_read"
        description = "read-only"
        concurrent_safe = True
        inputs = {"label": {"type": "string", "description": "label"}}

        def forward(self, label: str) -> str:
            user = runtime_user_id.get()
            with timeline_lock:
                timeline.append(f"start:{label}:{user}")
            time.sleep(0.15)
            with timeline_lock:
                timeline.append(f"end:{label}")
            return f"read:{label}:{user}"

    class BarrierWriteTool(Tool):
        name = "seq_write"
        description = "sequential barrier"
        concurrent_safe = False
        inputs = {"label": {"type": "string", "description": "label"}}

        def forward(self, label: str) -> str:
            with timeline_lock:
                timeline.append(f"write:{label}")
            return f"wrote:{label}"

    class ParallelModel:
        def __init__(self):
            self.turns = 0
            self.step2_messages = []

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="c1", name="slow_read", arguments='{"label": "a"}'),
                        NativeToolCallDelta(index=1, id="c2", name="slow_read", arguments='{"label": "b"}'),
                        NativeToolCallDelta(index=2, id="c3", name="slow_read", arguments='{"label": "c"}'),
                        NativeToolCallDelta(index=3, id="c4", name="seq_write", arguments='{"label": "w"}'),
                        NativeToolCallDelta(index=4, id="c5", name="slow_read", arguments='{"label": "d"}'),
                    ]
                )
            else:
                self.step2_messages = list(messages)
                yield NativeStreamDelta(content="done")

    model = ParallelModel()
    agent = NativeToolCallingAgent(
        tools=[SlowReadTool(), BarrierWriteTool()],
        model=model,
        instructions="base",
        stream_outputs=True,
    )
    token = runtime_user_id.set("alice")
    try:
        t0 = time.monotonic()
        events = list(agent.run("go", stream=True))
        elapsed = time.monotonic() - t0
    finally:
        runtime_user_id.reset(token)

    # 3x 0.15s parallel reads + 1x 0.15s post-barrier read must run far faster than 0.60s sequential.
    assert elapsed < 0.50, f"expected parallel speedup, got {elapsed:.3f}s"

    # Exact result order preserved & ContextVar propagated into worker threads.
    tool_results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [(r.call_id, r.output) for r in tool_results] == [
        ("c1", "read:a:alice"),
        ("c2", "read:b:alice"),
        ("c3", "read:c:alice"),
        ("c4", "wrote:w"),
        ("c5", "read:d:alice"),
    ]

    # Barrier preserved: a/b/c finished before write:w, and read:d started after write:w.
    write_pos = timeline.index("write:w")
    assert timeline.index("end:a") < write_pos
    assert timeline.index("end:b") < write_pos
    assert timeline.index("end:c") < write_pos
    assert timeline.index("start:d:alice") > write_pos


def test_fold_native_tool_rounds_keeps_recent_reasoning_only():
    from core.agent.context_runtime import fold_native_tool_rounds

    rounds = [
        {
            "step_number": idx,
            "assistant_message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": f"reason-{idx}-" + ("r" * 40),
                "_provider_metadata": {"sig": f"sig-{idx}"},
                "tool_calls": [{"id": f"c{idx}", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
            },
            "tool_messages": [{"role": "tool", "tool_call_id": f"c{idx}", "content": f"obs-{idx}-" + ("x" * 60)}],
        }
        for idx in range(1, 6)
    ]

    # 1. Under budget: prefix stays byte-stable for Prompt Cache hits.
    wire_5 = fold_native_tool_rounds(rounds)
    round_6 = {
        "step_number": 6,
        "assistant_message": {
            "role": "assistant",
            "content": None,
            "reasoning_content": "reason-6",
            "tool_calls": [{"id": "c6", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
        },
        "tool_messages": [{"role": "tool", "tool_call_id": "c6", "content": "obs-6"}],
    }
    wire_6 = fold_native_tool_rounds([*rounds, round_6])
    assert wire_6[: len(wire_5)] == wire_5
    assert wire_5[0]["reasoning_content"].startswith("reason-1-")

    # 2. Over budget or aggressive: older rounds strip reasoning/metadata and preserve recent tail.
    wire_over = fold_native_tool_rounds(rounds, max_total_chars=200)
    assistants_over = [m for m in wire_over if m.get("role") == "assistant"]
    assert "reasoning_content" not in assistants_over[0]
    assert "_provider_metadata" not in assistants_over[0]
    assert assistants_over[-1]["reasoning_content"].startswith("reason-5-")

    wire_aggr = fold_native_tool_rounds(rounds, aggressive=True)
    assistants_aggr = [m for m in wire_aggr if m.get("role") == "assistant"]
    assert "reasoning_content" not in assistants_aggr[0]
    assert "_provider_metadata" not in assistants_aggr[0]
    assert "reasoning_content" not in assistants_aggr[-1]


def test_token_calibrator_learns_ratio_and_ignores_invalid_samples():
    from core.agent.context_runtime import TokenCalibrator, estimate_messages_tokens

    cal = TokenCalibrator()
    base = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello world"}]
    # First call only sets baseline.
    assert cal.observe(base, tool_tokens=50, prompt_tokens=100, rewrites=0) == 1.0

    # Append a chunk estimated at > 256 tokens; provider counts ~2x our heuristic.
    added_msg = {"role": "tool", "tool_call_id": "t1", "content": "x" * 1600}
    step2 = [*base, added_msg]
    est_added = estimate_messages_tokens([added_msg])
    assert est_added >= 256
    scale = cal.observe(step2, tool_tokens=50, prompt_tokens=100 + est_added * 2, rewrites=0)
    assert 1.9 <= scale <= 2.1

    # Image turn is ignored.
    img_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "look" * 100},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }
    step3 = [*step2, img_msg]
    scale_after_img = cal.observe(step3, tool_tokens=50, prompt_tokens=5000, rewrites=0)
    assert scale_after_img == scale

    # Context rewrite resets comparability cleanly.
    step4 = [*step3, {"role": "assistant", "content": "a" * 1600}]
    assert cal.observe(step4, tool_tokens=50, prompt_tokens=5100, rewrites=1) == scale


def test_is_context_overflow_error_classification():
    from core.agent.context_runtime import is_context_overflow_error

    assert is_context_overflow_error(RuntimeError("This model's maximum context length is 128000 tokens"))
    assert is_context_overflow_error(RuntimeError("error code: context_length_exceeded"))
    assert is_context_overflow_error(RuntimeError("Range of input length should be [1, 131072]"))
    assert is_context_overflow_error(RuntimeError("输入上下文超长，请缩减内容"))

    class _StatusErr(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.status_code = code

    assert is_context_overflow_error(_StatusErr(413, "payload too large")) is True
    assert is_context_overflow_error(_StatusErr(429, "rate limit token limit exceeded")) is False
    assert is_context_overflow_error(_StatusErr(401, "invalid api key")) is False


def test_native_agent_overflow_auto_compacts_retries_and_preserves_prefix():
    from copy import deepcopy

    seen_calls: list[list[dict]] = []
    attempts = {"step2": 0}

    class OverflowModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            seen_calls.append(deepcopy(messages))
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="c1", name="big_tool", arguments="{}")
                    ]
                )
            elif self.turns == 2:
                attempts["step2"] += 1
                raise RuntimeError("This model's maximum context length is 4096 tokens")
            else:
                yield NativeStreamDelta(content="recovered ok")

    class BigTool(Tool):
        name = "big_tool"
        description = "returns big output"
        inputs = {}

        def forward(self) -> str:
            return "DATA-" * 1200

    agent = NativeToolCallingAgent(
        tools=[BigTool()],
        model=OverflowModel(),
        instructions="STABLE-SYSTEM-PROMPT",
        max_steps=4,
        stream_outputs=True,
    )
    events = list(agent.run("analyze", stream=True))
    final = next(e for e in events if isinstance(e, FinalAnswerEvent))
    assert final.content == "recovered ok"
    assert attempts["step2"] == 1

    # System and initial user prefix stay byte-for-byte identical across all turns.
    assert seen_calls[0][0] == seen_calls[1][0] == seen_calls[2][0]
    assert seen_calls[0][1] == seen_calls[1][1] == seen_calls[2][1]

    # Retry turn aggressively compacted the large tool observation and appended a trailing notice.
    raw_len = len(seen_calls[1][3]["content"])
    compacted_len = len(seen_calls[2][3]["content"])
    assert compacted_len < raw_len
    assert "运行时系统提示" in seen_calls[2][-1]["content"]


def test_mid_run_steering_boundaries_and_overrun():
    from copy import deepcopy
    from core.agent.native_agent import SteerInjected

    # Case 1: Steer arrives during Step 1 tool call -> injected before Step 2.
    queue_1 = []
    seen_1 = []

    class ToolSteerModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            seen_1.append(deepcopy(messages))
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(
                    tool_calls=[NativeToolCallDelta(index=0, id="c1", name="t1", arguments="{}")]
                )
            else:
                yield NativeStreamDelta(content="adjusted after steer")

    class SteerTriggerTool(Tool):
        name = "t1"
        description = "enqueues steer"
        inputs = {}

        def forward(self) -> str:
            queue_1.append("改查生产环境 ap-shanghai")
            return "ok"

    def drain_1():
        items = list(queue_1)
        queue_1.clear()
        return items

    agent1 = NativeToolCallingAgent(
        tools=[SteerTriggerTool()],
        model=ToolSteerModel(),
        instructions="sys",
        max_steps=3,
        stream_outputs=True,
        steer_drainer=drain_1,
    )
    events1 = list(agent1.run("check", stream=True))
    injected1 = [e for e in events1 if isinstance(e, SteerInjected)]
    assert len(injected1) == 1
    assert "ap-shanghai" in injected1[0].message
    assert any("【用户运行中补充指令】" in str(m.get("content", "")) for m in seen_1[1])
    assert next(e for e in events1 if isinstance(e, FinalAnswerEvent)).content == "adjusted after steer"

    # Case 2: Steer arrives right as max_steps=1 returns a final answer -> allows 1 overrun revision.
    queue_2 = ["补充一句风险提示"]
    seen_2 = []

    class AnswerSteerModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            seen_2.append(deepcopy(messages))
            self.turns += 1
            if self.turns == 1:
                yield NativeStreamDelta(content="初版结论")
            else:
                yield NativeStreamDelta(content="修订版结论（含风险提示）")

    def drain_2():
        items = list(queue_2)
        queue_2.clear()
        return items

    agent2 = NativeToolCallingAgent(
        tools=[],
        model=AnswerSteerModel(),
        instructions="sys",
        max_steps=1,
        stream_outputs=True,
        steer_drainer=drain_2,
        max_steer_overruns=1,
    )
    events2 = list(agent2.run("report", stream=True))
    assert any(isinstance(e, SteerInjected) for e in events2)
    final2 = next(e for e in events2 if isinstance(e, FinalAnswerEvent))
    assert final2.content == "修订版结论（含风险提示）"
    assert len(seen_2) == 2


def test_step_telemetry_and_semantic_compactor_on_level2_overflow():
    from core.agent.context_runtime import ConversationHistoryStep
    from core.agent.llm_types import TokenUsage

    compactor_calls = []

    def fake_compactor(history_slice):
        compactor_calls.append(history_slice)
        return "【语义压缩摘要】之前讨论了生产环境域名 prod.example.com"

    class TelemetryOverflowModel:
        def __init__(self):
            self.turns = 0

        def generate_native_stream(self, messages, tools=None, **_kwargs):
            self.turns += 1
            if self.turns == 1:
                raise RuntimeError("context_length_exceeded")
            if self.turns == 2:
                raise RuntimeError("context_length_exceeded")
            yield NativeStreamDelta(
                token_usage=TokenUsage(input_tokens=1000, output_tokens=50, cached_input_tokens=750)
            )
            yield NativeStreamDelta(content="done")

    agent = NativeToolCallingAgent(
        tools=[],
        model=TelemetryOverflowModel(),
        instructions="sys",
        max_steps=2,
        stream_outputs=True,
        semantic_compactor=fake_compactor,
    )
    agent.memory.steps.append(
        ConversationHistoryStep(
            background_summary="",
            messages=[
                {"role": "user", "content": "msg1"},
                {"role": "assistant", "content": "ans1"},
                {"role": "user", "content": "msg2"},
                {"role": "assistant", "content": "ans2"},
                {"role": "user", "content": "msg3"},
                {"role": "assistant", "content": "ans3"},
            ],
        )
    )
    events = list(agent.run("final?", stream=True, reset=False))
    assert len(compactor_calls) == 1
    assert len(compactor_calls[0]) == 4
    completed = next(e for e in events if isinstance(e, StepCompleted))
    assert completed.prompt_tokens == 1000
    assert completed.cached_input_tokens == 750
    assert completed.output_tokens == 50
    assert completed.ttft_ms is not None and completed.llm_ms >= 0
    totals = agent.monitor.get_total_token_counts()
    assert totals.cached_input_tokens == 750
