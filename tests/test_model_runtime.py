"""Exercise the installed model adapter, without real provider credentials/I/O."""

from __future__ import annotations

import json
import builtins

import httpx
import pytest

from core.agent.model_streaming import RobustStreamingOpenAIServerModel
from core.agent.model_runtime import check_model_runtime


def test_real_model_adapter_initializes_without_provider_request(monkeypatch):
    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("Model construction must not contact a provider")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected_request)
    model = RobustStreamingOpenAIServerModel(
        model_id="runtime-check",
        api_base="https://model-runtime.invalid/v1",
        api_key="synthetic-runtime-check",
    )
    model.client.close()


def test_model_startup_check_initializes_and_closes_real_client(monkeypatch):
    import openai

    closed = []
    close_client = openai.OpenAI.close

    def close(client):
        closed.append(client)
        close_client(client)

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("Startup check must not contact a provider")

    monkeypatch.setattr(openai.OpenAI, "close", close)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected_request)
    check_model_runtime()
    assert len(closed) == 1
    assert closed[0].is_closed()


def test_model_startup_check_rejects_missing_openai_extra(monkeypatch):
    original_import = builtins.__import__

    def missing_openai(name, *args, **kwargs):
        if name == "openai":
            raise ModuleNotFoundError("No module named 'openai'")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_openai)
    with pytest.raises(RuntimeError, match=r"openai.*uv sync --locked"):
        check_model_runtime()


def test_http_startup_refuses_missing_model_runtime(monkeypatch):
    import app as app_module
    from fastapi.testclient import TestClient

    def missing_runtime():
        raise RuntimeError("synthetic missing model runtime")

    monkeypatch.setattr(app_module, "check_model_runtime", missing_runtime)
    monkeypatch.setattr(app_module, "check_pdf_runtime", lambda: None)
    with pytest.raises(RuntimeError, match="synthetic missing model runtime"):
        with TestClient(app_module.app):
            pytest.fail("HTTP server must refuse to start without its model runtime")


def test_real_model_adapter_streams_openai_compatible_response():
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        chunks = [
            {"choices": [{"index": 0, "delta": {"reasoning_content": "分析"}}]},
            {"choices": [{"index": 0, "delta": {"content": "检查通过"}}]},
            {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}},
        ]
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="runtime-check",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-runtime-check",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(model.generate_stream([{"role": "user", "content": "check"}]))
    assert "".join(delta.content or "" for delta in deltas) == "<think>分析</think>检查通过"
    assert deltas[-1].token_usage.input_tokens == 2
    assert deltas[-1].token_usage.output_tokens == 3
    assert len(requests) == 1
    assert requests[0]["stream"] is True
    assert requests[0]["model"] == "runtime-check"


def test_agent_runtime_has_no_smolagents_dependency_and_container_sandbox_works():
    import subprocess
    import sys

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import core.agent.engine, core.agent.model_streaming, core.agent.sandbox; "
                "assert 'smolagents' not in sys.modules, sys.modules.get('smolagents')"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr or probe.stdout

    from core.agent.sandbox import DockerSandboxExecutor, InterpreterError
    from core.agent.tool_base import BaseTool

    sb = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        sb.send_tools({"final_answer": lambda value: value})
        res = sb(
            """
import datetime, time, collections
class Box:
    def __init__(self, v):
        self.v = v

match Box({"a": 1, "b": 2}):
    case Box(v=data):
        merged = {**data, "c": 3}

Point = collections.namedtuple("Point", ["x", "y"])
dt = datetime.datetime.strptime("2026-12-22", "%Y-%m-%d")
if (total := sum(x for row in [[1, 2], [3, 4]] for x in row)) == 10:
    msg = f"{merged!r}:{total}:{dt.year}:{Point(1, 2).x}:{'中文'.encode('gbk').decode('gbk')}"
msg
"""
        )
        assert res.output == "{'a': 1, 'b': 2, 'c': 3}:10:2026:1:中文"

        sb("temp_var = 42")
        assert sb("temp_var").output == 42
        sb("del temp_var")
        assert "temp_var" not in sb.state
        with pytest.raises(InterpreterError, match="NameError"):
            sb("temp_var")
    finally:
        sb.close()

    # BaseTool._validate_inputs enforces required args and rejects bool for integer.
    class DemoTool(BaseTool):
        name = "demo_tool"
        description = "demo"
        inputs = {
            "count": {"type": "integer", "description": "item count"},
            "label": {"type": "string", "description": "optional", "nullable": True},
        }
        output_type = "string"

        def forward(self, count: int, label: str | None = None) -> str:
            return f"{label}:{count}"

    tool = DemoTool()
    with pytest.raises(ValueError, match="缺少必填参数 'count'"):
        tool.validate_and_call()
    with pytest.raises(ValueError, match="期望 integer，实际收到 bool"):
        tool.validate_and_call(count=True)
    assert tool.validate_and_call(count=3, label="ok") == "ok:3"


def test_reasoning_effort_vendor_translation_matrix():
    from core.agent.model_streaming import build_reasoning_request_params

    # Default sends nothing for maximum compatibility (except non-stream DashScope protection).
    assert build_reasoning_request_params("zhipu", "zhipu/glm-5.3-flash", "default") == {}
    assert build_reasoning_request_params("openai", "gpt-5", None) == {}
    assert build_reasoning_request_params("qwen", "qwen3-32b", "default", stream=False) == {
        "extra_body": {"enable_thinking": False}
    }

    # Zhipu GLM-5.3* supports graded reasoning_effort and is always-on (cannot disable).
    assert build_reasoning_request_params("custom", "zhipu/glm-5.3-flash", "off") == {}
    assert build_reasoning_request_params("custom", "zhipu/glm-5.3-flash", "low") == {
        "reasoning_effort": "low",
        "extra_body": {"thinking": {"type": "enabled"}},
    }
    assert build_reasoning_request_params("zhipu", "glm-5.3-flash", "medium") == {
        "reasoning_effort": "high",
        "extra_body": {"thinking": {"type": "enabled"}},
    }
    assert build_reasoning_request_params("zhipu", "glm-5.3", "high") == {
        "reasoning_effort": "high",
        "extra_body": {"thinking": {"type": "enabled"}},
    }

    # Earlier GLM reasoning models only support on/off thinking toggle.
    assert build_reasoning_request_params("zhipu", "glm-5.1", "off") == {
        "extra_body": {"thinking": {"type": "disabled"}}
    }
    assert build_reasoning_request_params("zhipu", "glm-4.6", "low") == {
        "extra_body": {"thinking": {"type": "enabled"}}
    }

    # Qwen3.8* excludes thinking_budget when reasoning_effort is set and clamps high -> medium.
    assert build_reasoning_request_params("qwen", "qwen3.8-max", "low") == {
        "reasoning_effort": "low",
        "extra_body": {"enable_thinking": True},
    }
    assert build_reasoning_request_params("qwen", "qwen3.8-max", "high") == {
        "reasoning_effort": "medium",
        "extra_body": {"enable_thinking": True},
    }

    # Qwen3 / QwQ.
    assert build_reasoning_request_params("qwen", "qwen3-32b", "off") == {
        "extra_body": {"enable_thinking": False}
    }
    assert build_reasoning_request_params("qwen", "qwen3-32b", "high", stream=False) == {
        "extra_body": {"enable_thinking": False}
    }
    assert build_reasoning_request_params("custom", "qwen/qwen3-235b", "low") == {
        "extra_body": {"enable_thinking": True, "thinking_budget": 1024}
    }
    assert build_reasoning_request_params("qwen", "qwq-plus", "off") == {}
    assert build_reasoning_request_params("qwen", "qwq-plus", "medium") == {
        "extra_body": {"enable_thinking": True, "thinking_budget": 4096}
    }
    assert build_reasoning_request_params("qwen", "qwen3-max", "high") == {
        "extra_body": {"enable_thinking": True, "thinking_budget": 16384}
    }

    # vLLM / SGLang and OpenRouter dialects.
    assert build_reasoning_request_params("vllm", "qwen3-32b", "off") == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}
    }
    assert build_reasoning_request_params("sglang", "deepseek-v3", "high") == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": True}}
    }
    assert build_reasoning_request_params(
        "openrouter", "anthropic/claude-sonnet-4", "medium"
    ) == {"extra_body": {"reasoning": {"effort": "medium"}}}
    assert build_reasoning_request_params(
        "custom",
        "openai/gpt-5",
        "off",
        base_url="https://openrouter.ai/api/v1",
    ) == {"extra_body": {"reasoning": {"enabled": False}}}

    # DeepSeek chat vs fixed-thinking reasoner vs v4.
    assert build_reasoning_request_params("deepseek", "deepseek-chat", "off") == {
        "extra_body": {"thinking": {"type": "disabled"}}
    }
    assert build_reasoning_request_params("deepseek", "deepseek-reasoner", "off") == {}
    assert build_reasoning_request_params("deepseek", "deepseek-v4-pro", "low") == {
        "reasoning_effort": "high",
        "extra_body": {"thinking": {"type": "enabled"}},
    }

    # Ollama local models.
    assert build_reasoning_request_params("ollama", "qwen3:8b", "off") == {
        "extra_body": {"think": False}
    }
    assert build_reasoning_request_params("ollama", "deepseek-r1:8b", "high") == {
        "extra_body": {"think": True}
    }

    # OpenAI o-series vs GPT-5 vs legacy non-reasoning models.
    assert build_reasoning_request_params("openai", "o3-mini", "off") == {"reasoning_effort": "low"}
    assert build_reasoning_request_params("openai", "o3-mini", "high") == {"reasoning_effort": "high"}
    assert build_reasoning_request_params("openai", "gpt-5", "off") == {"reasoning_effort": "none"}
    assert build_reasoning_request_params("openai", "gpt-4o", "off") == {}
    assert build_reasoning_request_params("qwen", "qwen2.5-coder-32b-instruct", "off") == {}
    assert build_reasoning_request_params("zhipu", "glm-4-flash", "high") == {}


def test_reasoning_params_auto_fallback_on_400_and_persists_per_bot(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.engine import AgentEngine
    from core.agent.models import LLMConfig, ProviderProfile

    seen_payloads: list[dict] = []

    def provider(request):
        body = json.loads(request.content)
        seen_payloads.append(body)
        if len(seen_payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "unknown field: thinking"}},
            )
        if body.get("stream"):
            sse = (
                f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': 'ok-stream'}}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)
        return httpx.Response(
            200,
            json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok-sync"}}]},
        )

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="zhipu/glm-5.1",
            provider="custom",
            reasoning_effort="off",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(model.generate_native_stream([{"role": "user", "content": "hi"}]))
        assert "".join(d.content for d in deltas) == "ok-stream"
        # Call 1 included thinking; call 2 stripped it automatically.
        assert seen_payloads[0].get("thinking") == {"type": "disabled"}
        assert "thinking" not in seen_payloads[1]

        # Call 3 remembers the model rejected thinking and omits it immediately.
        sync_resp = model.generate_native([{"role": "user", "content": "hi2"}])
        assert sync_resp.content == "ok-sync"
        assert "thinking" not in seen_payloads[2]
        assert len(seen_payloads) == 3

    # Verify DB persistence & per-bot override resolution.
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    mgr.save_llm_config(
        LLMConfig(
            provider="custom",
            model_name="zhipu/glm-5.3-flash",
            base_url="https://model-runtime.invalid/v1",
            api_key="sk-test-key",
            reasoning_effort="medium",
            provider_profiles={
                "custom": ProviderProfile(
                    model_name="zhipu/glm-5.3-flash",
                    base_url="https://model-runtime.invalid/v1",
                    api_key="sk-test-key",
                    reasoning_effort="medium",
                )
            },
        )
    )
    loaded = mgr.get_llm_config()
    assert loaded.reasoning_effort == "medium"
    assert loaded.provider_profiles["custom"].reasoning_effort == "medium"

    bot = mgr.create_bot("fast_bot", "极速助手", model_override={"reasoning_effort": "off"})
    engine = AgentEngine(mgr)
    assert engine.get_effective_llm_config(bot).reasoning_effort == "off"
    default_bot = mgr.get_bot("default_assistant")
    assert default_bot is not None
    assert engine.get_effective_llm_config(default_bot).reasoning_effort == "medium"


def test_reasoning_content_replay_policy_and_400_fallback():
    seen_payloads: list[dict] = []

    def provider(request):
        body = json.loads(request.content)
        seen_payloads.append(body)
        if len(seen_payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "unknown field: reasoning_content"}},
            )
        sse = (
            f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'reasoning': 'alt-r', 'content': 'done'}}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    history = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "step1 thoughts",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "pong"},
    ]

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        # Reasoning model preserves reasoning_content, then strips & remembers after 400.
        model = RobustStreamingOpenAIServerModel(
            model_id="deepseek-chat",
            provider="deepseek",
            reasoning_effort="low",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        deltas = list(model.generate_native_stream(history))
        assert "".join(d.reasoning for d in deltas) == "alt-r"
        assert "".join(d.content for d in deltas) == "done"
        assert seen_payloads[0]["messages"][1]["reasoning_content"] == "step1 thoughts"
        assert "reasoning_content" not in seen_payloads[1]["messages"][1]

        # Non-reasoning legacy model proactively strips reasoning_content before sending.
        legacy = RobustStreamingOpenAIServerModel(
            model_id="gpt-4o",
            provider="openai",
            reasoning_effort="low",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        list(legacy.generate_native_stream(history))
        assert "reasoning_content" not in seen_payloads[2]["messages"][1]


def test_reasoning_effort_override_is_per_call_only():
    seen_payloads: list[dict] = []

    def provider(request):
        body = json.loads(request.content)
        seen_payloads.append(body)
        sse = (
            f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': 'ok'}}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        model = RobustStreamingOpenAIServerModel(
            model_id="gpt-5",
            provider="openai",
            reasoning_effort="high",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        list(model.generate_native_stream([{"role": "user", "content": "1"}]))
        list(
            model.generate_native_stream(
                [{"role": "user", "content": "2"}],
                reasoning_effort_override="off",
            )
        )
        list(model.generate_native_stream([{"role": "user", "content": "3"}]))

    assert seen_payloads[0]["reasoning_effort"] == "high"
    assert seen_payloads[1]["reasoning_effort"] == "none"
    assert seen_payloads[2]["reasoning_effort"] == "high"


def test_prompt_cache_key_gating_and_400_fallback():
    seen_payloads: list[dict] = []

    def provider(request):
        body = json.loads(request.content)
        seen_payloads.append(body)
        if len(seen_payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "unknown field: prompt_cache_key"}},
            )
        sse = (
            f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': 'ok'}}]})}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        # OpenAI GPT-5 sends prompt_cache_key, then strips & remembers after 400.
        oa = RobustStreamingOpenAIServerModel(
            model_id="gpt-5",
            provider="openai",
            prompt_cache_key="nova:bot-1",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        list(oa.generate_native_stream([{"role": "user", "content": "hi"}]))
        assert seen_payloads[0]["prompt_cache_key"] == "nova:bot-1"
        assert "prompt_cache_key" not in seen_payloads[1]
        list(oa.generate_native_stream([{"role": "user", "content": "hi2"}]))
        assert "prompt_cache_key" not in seen_payloads[2]

        # Non-OpenAI / custom provider omits prompt_cache_key proactively.
        zhipu = RobustStreamingOpenAIServerModel(
            model_id="glm-5.3-flash",
            provider="zhipu",
            prompt_cache_key="nova:bot-1",
            api_base="https://model-runtime.invalid/v1",
            api_key="synthetic-key",
            client_kwargs={"http_client": client, "max_retries": 0},
        )
        list(zhipu.generate_native_stream([{"role": "user", "content": "hi3"}]))
        assert "prompt_cache_key" not in seen_payloads[3]


def test_create_summary_model_disables_thinking(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.engine import AgentEngine
    from core.agent.models import LLMConfig

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    engine = AgentEngine(mgr)
    summary_model = engine.create_summary_model(
        LLMConfig(
            provider="openai",
            model_name="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="sk-test-summary",
            reasoning_effort="high",
        )
    )
    try:
        assert summary_model._reasoning_effort == "off"
    finally:
        summary_model.close()


def test_stream_stall_watchdog_aborts_and_fails_over():
    import threading
    import time
    from core.agent.model_streaming import FallbackModelProxy, NativeStreamDelta

    closed = threading.Event()

    class _HangingStream:
        def __iter__(self):
            return self

        def __next__(self):
            closed.wait(timeout=2.0)
            raise RuntimeError("socket closed")

        def close(self):
            closed.set()

    primary = RobustStreamingOpenAIServerModel(
        model_id="slow-primary",
        provider="custom",
        api_base="https://model-runtime.invalid/v1",
        api_key="synthetic-key",
        stream_stall_timeout_seconds=0.12,
        client_kwargs={"max_retries": 0},
    )
    primary._request_completion = lambda **_kw: _HangingStream()

    # Standalone model raises TimeoutError rapidly on idle stall and closes stream.
    t0 = time.monotonic()
    with pytest.raises(TimeoutError, match="空闲超时"):
        list(primary.generate_native_stream([{"role": "user", "content": "hi"}]))
    elapsed = time.monotonic() - t0
    assert closed.is_set()
    assert elapsed < 0.8, f"watchdog should abort quickly, took {elapsed:.3f}s"

    # FallbackModelProxy fails over cleanly when primary stalls before visible output.
    closed.clear()

    class _HealthyBackup:
        model_id = "fast-backup"
        _owns_client = False

        def generate_native_stream(self, _messages, **_kw):
            yield NativeStreamDelta(content="backup-ok")

    proxy = FallbackModelProxy(primary, [("fast-backup", lambda: _HealthyBackup())])
    deltas = list(proxy.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert "".join(d.content for d in deltas) == "backup-ok"
    assert proxy.model_id == "fast-backup"
