"""Unit and integration tests for native Anthropic, Google Gemini, and OpenAI Responses adapters."""

from __future__ import annotations

import json

import httpx2

from core.agent.bot_manager import BotManager
from core.agent.engine import AgentEngine
from core.agent.model_catalog import resolve_api_protocol
from core.agent.model_streaming import (
    NativeStreamDelta,
    NativeToolCallDelta,
    _sanitize_assistant_messages,
)
from core.agent.models import LLMConfig, ProviderProfile
from core.agent.native_agent import FinalAnswerEvent, NativeToolCallingAgent
from core.agent.protocols import (
    AnthropicMessagesModel,
    GoogleGenAIModel,
    OpenAIResponsesModel,
)
from core.agent.tool_base import BaseTool


def _sse_response(events: list[tuple[str, dict]]) -> httpx2.Response:
    chunks = []
    for name, payload in events:
        chunks.append(f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n")
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="".join(chunks),
    )


def test_resolve_api_protocol_matrix():
    assert resolve_api_protocol("anthropic", "claude-sonnet-4-20250514", "https://api.anthropic.com") == "anthropic-messages"
    assert resolve_api_protocol("custom", "claude-sonnet-4", "https://proxy.example/anthropic") == "anthropic-messages"
    assert resolve_api_protocol("custom", "claude-sonnet-4", "https://proxy.example/v1/messages") == "anthropic-messages"
    assert resolve_api_protocol("google", "gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta") == "google-generative-ai"
    assert resolve_api_protocol("gemini", "gemini-3-flash-preview") == "google-generative-ai"
    assert resolve_api_protocol("custom", "gpt-5", "https://api.openai.com/v1/responses") == "openai-responses"
    assert resolve_api_protocol("openai", "gpt-5", "https://api.openai.com/v1") == "openai-completions"
    assert resolve_api_protocol("openai", "gpt-5", "https://api.openai.com/v1", explicit_protocol="openai-responses") == "openai-responses"


def test_anthropic_messages_cache_thinking_and_signature_replay():
    seen_requests: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content),
            }
        )
        if len(seen_requests) == 1:
            return _sse_response(
                [
                    ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 100, "cache_read_input_tokens": 400, "cache_creation_input_tokens": 50}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan step 1"}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_abc123"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "redacted_thinking", "data": "opaque_blob"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                    ("content_block_start", {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tu_1", "name": "echo_tool"}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"text": "ok"}'}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 2}),
                    ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 25}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
            )
        return _sse_response(
            [
                ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 200}}}),
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "all good"}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 10}}),
                ("message_stop", {"type": "message_stop"}),
            ]
        )

    class EchoTool(BaseTool):
        name = "echo_tool"
        description = "echo"
        inputs = {"text": {"type": "string", "description": "text"}}

        def forward(self, text: str) -> str:
            return f"echo:{text}"

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        model = AnthropicMessagesModel(
            model_id="claude-sonnet-4-20250514",
            api_base="https://api.anthropic.com",
            api_key="sk-ant-test",
            reasoning_effort="medium",
            http_client=client,
        )
        agent = NativeToolCallingAgent(
            tools=[EchoTool()],
            model=model,
            instructions="sys prompt",
            stream_outputs=True,
        )
        events = list(agent.run("run echo", stream=True))
        final = next(e for e in events if isinstance(e, FinalAnswerEvent))
        assert final.content == "all good"
        assert agent.monitor.cached_input_tokens == 400

    req1 = seen_requests[0]
    assert req1["url"] == "https://api.anthropic.com/v1/messages"
    assert req1["headers"]["x-api-key"] == "sk-ant-test"
    assert req1["headers"]["anthropic-version"] == "2023-06-01"
    assert req1["headers"]["anthropic-beta"] == "interleaved-thinking-2025-05-14"
    assert req1["body"]["thinking"] == {"type": "enabled", "budget_tokens": 8192}
    assert req1["body"]["max_tokens"] >= 8192 + 4096
    assert "temperature" not in req1["body"]
    # 3 cache breakpoints: system, last tool, last user message.
    assert req1["body"]["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert req1["body"]["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert req1["body"]["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}

    # Step 2 replays signed thinking + redacted_thinking blocks verbatim.
    req2_assistant = next(m for m in seen_requests[1]["body"]["messages"] if m["role"] == "assistant")
    assert req2_assistant["content"][0] == {
        "type": "thinking",
        "thinking": "plan step 1",
        "signature": "sig_abc123",
    }
    assert req2_assistant["content"][1] == {"type": "redacted_thinking", "data": "opaque_blob"}
    assert req2_assistant["content"][2]["type"] == "tool_use"


def test_anthropic_adaptive_model_uses_output_config_effort():
    model = AnthropicMessagesModel(
        model_id="claude-opus-4-6",
        api_base="https://api.anthropic.com",
        api_key="sk-ant-test",
        reasoning_effort="high",
    )
    try:
        _url, headers, payload = model.build_request(
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "ping", "description": "d", "parameters": {"type": "object", "properties": {}}}}],
        )
        assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert payload["output_config"] == {"effort": "high"}
        assert "anthropic-beta" not in headers
    finally:
        model.close()


def test_google_genai_thinking_schema_and_thought_signature_replay():
    seen_requests: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content),
            }
        )
        return _sse_response(
            [
                (
                    "message",
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"thought": True, "text": "thinking..."},
                                        {
                                            "functionCall": {"id": "fc_1", "name": "ping", "args": {"a": 1}},
                                            "thoughtSignature": "tsig_xyz",
                                        },
                                    ]
                                }
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 500,
                            "candidatesTokenCount": 20,
                            "cachedContentTokenCount": 300,
                        },
                    },
                )
            ]
        )

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        model = GoogleGenAIModel(
            model_id="gemini-2.5-flash",
            api_base="https://generativelanguage.googleapis.com/v1beta",
            api_key="goog-test-key",
            reasoning_effort="low",
            http_client=client,
        )
        deltas = list(
            model.generate_native_stream(
                [
                    {"role": "system", "content": "sys"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "old_fc",
                                "type": "function",
                                "function": {"name": "ping", "arguments": "{}"},
                                "_provider_metadata": {"thought_signature": "prev_sig"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "old_fc", "content": '{"ok": true}'},
                    {"role": "tool", "tool_call_id": "old_fc2", "content": "plain"},
                    {"role": "user", "content": "next"},
                ],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "ping",
                            "description": "d",
                            "parameters": {
                                "$schema": "http://json-schema.org/draft-07/schema#",
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {"a": {"type": "integer"}},
                            },
                        },
                    }
                ],
            )
        )

    assert seen_requests[0]["url"].endswith("/models/gemini-2.5-flash:streamGenerateContent?alt=sse")
    assert seen_requests[0]["headers"]["x-goog-api-key"] == "goog-test-key"
    body = seen_requests[0]["body"]
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 1024, "includeThoughts": True}
    params = body["tools"][0]["functionDeclarations"][0]["parameters"]
    assert "$schema" not in params and "additionalProperties" not in params
    # Prior thoughtSignature replayed & consecutive tool responses merged.
    assert body["contents"][0]["parts"][0]["thoughtSignature"] == "prev_sig"
    assert len(body["contents"][1]["parts"]) == 2
    assert body["contents"][1]["parts"][0]["functionResponse"]["name"] == "ping"

    assert any(d.reasoning == "thinking..." for d in deltas)
    tc_delta = next(d.tool_calls[0] for d in deltas if d.tool_calls)
    assert tc_delta.provider_metadata == {"thought_signature": "tsig_xyz"}
    usage = next(d.token_usage for d in deltas if d.token_usage)
    assert usage.cached_input_tokens == 300


def test_openai_responses_encrypted_reasoning_replay():
    seen_requests: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(
            {
                "url": str(request.url),
                "body": json.loads(request.content),
            }
        )
        return _sse_response(
            [
                ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "delta": "sum-1"}),
                (
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": {"type": "function_call", "id": "fc_item_9", "call_id": "call_9", "name": "lookup"},
                    },
                ),
                ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"q":"x"}'}),
                ("response.output_item.done", {"type": "response.output_item.done", "output_index": 1, "item": {"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC"}}),
                ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hello"}),
                (
                    "response.completed",
                    {
                        "type": "response.completed",
                        "response": {
                            "usage": {
                                "input_tokens": 300,
                                "output_tokens": 30,
                                "input_tokens_details": {"cached_tokens": 120},
                            }
                        },
                    },
                ),
            ]
        )

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        model = OpenAIResponsesModel(
            model_id="gpt-5",
            api_base="https://api.openai.com/v1",
            api_key="sk-oa-test",
            reasoning_effort="high",
            prompt_cache_key="nova:b1",
            http_client=client,
        )
        deltas = list(
            model.generate_native_stream(
                [
                    {"role": "system", "content": "be concise"},
                    {
                        "role": "assistant",
                        "content": None,
                        "_provider_metadata": {
                            "openai_responses_reasoning": [{"type": "reasoning", "id": "rs_0", "encrypted_content": "PREV"}]
                        },
                        "tool_calls": [
                            {
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "prev_fn", "arguments": "{}"},
                                "_provider_metadata": {"openai_responses_item_id": "fc_item_0"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_0", "content": "ok"},
                    {"role": "user", "content": "continue"},
                ],
                tools=[{"type": "function", "function": {"name": "lookup", "description": "d", "parameters": {"type": "object", "properties": {}}}}],
            )
        )

    req = seen_requests[0]
    assert req["url"] == "https://api.openai.com/v1/responses"
    body = req["body"]
    assert body["instructions"] == "be concise"
    assert body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["prompt_cache_key"] == "nova:b1"
    assert body["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "temperature" not in body
    assert body["tools"][0]["name"] == "lookup"
    assert body["input"][0]["encrypted_content"] == "PREV"
    assert body["input"][1]["id"] == "fc_item_0"

    assert any(d.reasoning == "sum-1" for d in deltas)
    assert any(d.content == "hello" for d in deltas)
    completed = next(d for d in deltas if d.token_usage)
    assert completed.token_usage.cached_input_tokens == 120
    assert completed.provider_metadata == {
        "openai_responses_reasoning": [{"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC"}]
    }


def test_sanitize_assistant_messages_strips_provider_metadata_without_mutation():
    original = [
        {
            "role": "assistant",
            "content": "hi",
            "_provider_metadata": {"anthropic_thinking_blocks": [{"type": "thinking", "thinking": "x", "signature": "s"}]},
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "f", "arguments": "{}"},
                    "_provider_metadata": {"thought_signature": "sig"},
                }
            ],
        }
    ]
    cleaned = _sanitize_assistant_messages(original)
    assert "_provider_metadata" not in cleaned[0]
    assert "_provider_metadata" not in cleaned[0]["tool_calls"][0]
    # Original remains intact for native protocol replay.
    assert "_provider_metadata" in original[0]
    assert "_provider_metadata" in original[0]["tool_calls"][0]


def test_engine_dispatches_native_protocols_and_persists_api_protocol(tmp_path):
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    mgr.save_llm_config(
        LLMConfig(
            provider="anthropic",
            model_name="claude-sonnet-4-20250514",
            base_url="https://api.anthropic.com",
            api_key="sk-ant-test",
            api_protocol="anthropic-messages",
            provider_profiles={
                "anthropic": ProviderProfile(
                    model_name="claude-sonnet-4-20250514",
                    base_url="https://api.anthropic.com",
                    api_key="sk-ant-test",
                    api_protocol="anthropic-messages",
                )
            },
        )
    )
    loaded = mgr.get_llm_config()
    assert loaded.api_protocol == "anthropic-messages"
    assert loaded.provider_profiles["anthropic"].api_protocol == "anthropic-messages"

    engine = AgentEngine(mgr)
    m_ant = engine.create_model(loaded)
    assert isinstance(m_ant, AnthropicMessagesModel)
    m_ant.close()

    m_gem = engine.create_model(
        LLMConfig(
            provider="google",
            model_name="gemini-2.5-flash",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="goog-key",
        )
    )
    assert isinstance(m_gem, GoogleGenAIModel)
    m_gem.close()

    m_resp = engine.create_model(
        LLMConfig(
            provider="openai",
            model_name="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="oa-key",
            api_protocol="openai-responses",
        )
    )
    assert isinstance(m_resp, OpenAIResponsesModel)
    m_resp.close()
