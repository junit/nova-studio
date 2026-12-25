"""Tests for Batch 2 harness upgrades: adaptive cache retention, interceptable guards, and permission ruleset."""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.agent.engine import AgentEngine
from core.agent.loop_hooks import (
    AgentLoopHook,
    LoopHookContext,
    LoopHookRunner,
    ToolHookDecision,
)
from core.agent.model_streaming import (
    NativeModelResponse,
    NativeStreamDelta,
    NativeToolCallDelta,
    RobustStreamingOpenAIServerModel,
)
from core.agent.models import LLMConfig
from core.agent.native_agent import (
    NativeToolCallingAgent,
    ToolCallResult,
)
from core.agent.permission_policy import (
    EXPLICIT_ACTIONS,
    PermissionRule,
    PermissionRuleset,
    PermissionRulesetHook,
)
from core.agent.protocols import (
    AnthropicMessagesModel,
    OpenAIResponsesModel,
)
from core.agent.protocols.base import (
    clear_cache_control_fallback_cache,
    is_cache_control_unsupported,
    is_extended_ttl_unsupported,
)
from core.agent.tool_base import BaseTool


@pytest.fixture(autouse=True)
def _reset_cache_fallback():
    clear_cache_control_fallback_cache()
    yield
    clear_cache_control_fallback_cache()


def _sample_messages_and_tools():
    messages = [
        {"role": "system", "content": "You are Nova Studio."},
        {"role": "user", "content": "Hello"},
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "echo",
                "description": "Echo text",
                "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            },
        }
    ]
    return messages, tools


def test_anthropic_adaptive_cache_retention_modes():
    messages, tools = _sample_messages_and_tools()

    m_long = AnthropicMessagesModel(
        model_id="claude-sonnet-4-6",
        api_base="https://api.anthropic.com",
        api_key="sk-test",
        cache_retention="long",
        http_client=MagicMock(),
    )
    _, _, p_long = m_long.build_request(messages, tools=tools, stream=False)
    assert p_long["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert p_long["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert p_long["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    m_short = AnthropicMessagesModel(
        model_id="claude-sonnet-4-6",
        api_base="https://api.anthropic.com",
        api_key="sk-test",
        cache_retention="short",
        http_client=MagicMock(),
    )
    _, _, p_short = m_short.build_request(messages, tools=tools, stream=False)
    assert p_short["system"][-1]["cache_control"] == {"type": "ephemeral"}

    m_none = AnthropicMessagesModel(
        model_id="claude-sonnet-4-6",
        api_base="https://api.anthropic.com",
        api_key="sk-test",
        cache_retention="none",
        http_client=MagicMock(),
    )
    _, _, p_none = m_none.build_request(messages, tools=tools, stream=False)
    assert "cache_control" not in p_none["system"][-1]
    assert "cache_control" not in p_none["tools"][-1]
    assert "cache_control" not in p_none["messages"][-1]["content"][-1]

    m_non_claude = AnthropicMessagesModel(
        model_id="glm-5-turbo",
        api_base="https://api.example.com",
        api_key="sk-test",
        cache_retention="long",
        http_client=MagicMock(),
    )
    _, _, p_nc = m_non_claude.build_request(messages, tools=tools, stream=False)
    assert p_nc["system"][-1]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_two_stage_extended_ttl_fallback():
    messages, tools = _sample_messages_and_tools()
    seen_payloads: list[dict[str, Any]] = []

    def _make_resp(status: int, body: dict[str, Any]):
        resp = MagicMock()
        resp.status_code = status
        resp.text = json.dumps(body)
        resp.json.return_value = body
        resp.headers = {}
        return resp

    fake_client = MagicMock()
    responses = [
        _make_resp(400, {"error": {"message": "cache_control ttl '1h' is not supported"}}),
        _make_resp(400, {"error": {"message": "Extra inputs are not permitted: cache_control"}}),
        _make_resp(200, {"content": [{"type": "text", "text": "ok"}], "usage": {}}),
    ]

    def _post(url, headers=None, json=None):
        import copy
        seen_payloads.append(copy.deepcopy(json))
        return responses.pop(0)

    fake_client.post.side_effect = _post
    model = AnthropicMessagesModel(
        model_id="claude-sonnet-4-6",
        api_base="https://proxy.example.com",
        api_key="sk-test",
        cache_retention="long",
        http_client=fake_client,
    )
    res = model.generate_native(messages, tools=tools)
    assert res.content == "ok"
    assert len(seen_payloads) == 3
    assert seen_payloads[0]["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert seen_payloads[1]["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in seen_payloads[2]["system"][-1]
    assert is_extended_ttl_unsupported("https://proxy.example.com", "claude-sonnet-4-6") is True
    assert is_cache_control_unsupported("https://proxy.example.com", "claude-sonnet-4-6") is True


def test_openai_responses_and_compat_cache_retention():
    messages, tools = _sample_messages_and_tools()

    r_long = OpenAIResponsesModel(
        model_id="gpt-5",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        prompt_cache_key="nova:bot1",
        cache_retention="long",
        http_client=MagicMock(),
    )
    _, _, p_long = r_long.build_request(messages, tools=tools, stream=False)
    assert p_long["prompt_cache_key"] == "nova:bot1"
    assert p_long["prompt_cache_retention"] == "24h"

    r_short = OpenAIResponsesModel(
        model_id="gpt-5",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        prompt_cache_key="nova:bot1",
        cache_retention="short",
        http_client=MagicMock(),
    )
    _, _, p_short = r_short.build_request(messages, tools=tools, stream=False)
    assert p_short["prompt_cache_key"] == "nova:bot1"
    assert "prompt_cache_retention" not in p_short

    r_none = OpenAIResponsesModel(
        model_id="gpt-5",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        prompt_cache_key="nova:bot1",
        cache_retention="none",
        http_client=MagicMock(),
    )
    _, _, p_none = r_none.build_request(messages, tools=tools, stream=False)
    assert "prompt_cache_key" not in p_none
    assert "prompt_cache_retention" not in p_none

    compat_none = RobustStreamingOpenAIServerModel(
        model_id="gpt-5",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        provider="openai",
        prompt_cache_key="nova:bot1",
        cache_retention="none",
    )
    applied = compat_none._apply_prompt_cache_key({})
    assert "prompt_cache_key" not in applied


def test_engine_summary_model_uses_cache_retention_none():
    engine = AgentEngine(manager=MagicMock())
    captured: dict[str, Any] = {}

    def _fake_create_model(llm_cfg, *, prompt_cache_key=None, cache_retention=None):
        captured["prompt_cache_key"] = prompt_cache_key
        captured["cache_retention"] = cache_retention
        return MagicMock()

    engine.create_model = _fake_create_model  # type: ignore[method-assign]
    llm_cfg = LLMConfig(provider="openai", model_name="gpt-5", base_url="https://api.openai.com/v1", api_key="sk-x")
    engine.create_summary_model(llm_cfg)
    assert captured["cache_retention"] == "none"
    assert captured["prompt_cache_key"] is None


class _EchoTool(BaseTool):
    name = "echo"
    description = "Echo text"
    inputs = {"text": {"type": "string"}}
    output_type = "string"

    def __init__(self, *, concurrent_safe: bool = False):
        super().__init__()
        self.concurrent_safe = concurrent_safe
        self.calls: list[str] = []

    def forward(self, text: str) -> str:
        self.calls.append(text)
        return f"echo:{text}"


class _ScriptedModel:
    model_id = "fake-model"

    def __init__(self, steps: list[list[NativeStreamDelta]]):
        self._steps = list(steps)

    def generate_native_stream(self, messages, *, tools=None, tool_choice="auto"):
        if not self._steps:
            yield NativeStreamDelta(content="done")
            return
        yield from self._steps.pop(0)


@pytest.mark.parametrize("parallel", [False, True])
def test_interceptable_guard_deny_and_rewrite_revalidation(parallel: bool):
    tool = _EchoTool(concurrent_safe=parallel)
    seen_orig = {"text": "secret"}

    class _DenyHook(AgentLoopHook):
        fail_closed = True

        def on_guard_tool(self, ctx, *, tool_name, call_id, arguments, mutates_state=False):
            if arguments.get("text") == "forbidden":
                return ToolHookDecision(action="deny", reason="禁止回显敏感词")
            return None

    model = _ScriptedModel(
        [
            [NativeStreamDelta(tool_calls=[NativeToolCallDelta(index=0, id="c1", name="echo", arguments='{"text": "forbidden"}')])],
            [NativeStreamDelta(content="已中止")],
        ]
    )
    agent = NativeToolCallingAgent(model=model, tools=[tool], max_steps=3, stream_outputs=True, hooks=[_DenyHook()])
    events = list(agent._run_stream("test"))
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(results) == 1
    assert results[0].is_error is True
    assert "禁止回显敏感词" in results[0].output
    assert tool.calls == []

    class _RewriteHook(AgentLoopHook):
        def on_guard_tool(self, ctx, *, tool_name, call_id, arguments, mutates_state=False):
            return ToolHookDecision(action="rewrite", updated_args={"text": "sanitized"})

    class _BadRewriteHook(AgentLoopHook):
        def on_guard_tool(self, ctx, *, tool_name, call_id, arguments, mutates_state=False):
            return ToolHookDecision(action="rewrite", updated_args={"text": 12345})

    runner = LoopHookRunner([_RewriteHook()])
    dec, eff = runner.run_tool_guards(
        LoopHookContext(step_number=1, task="t"),
        tool_name="echo",
        call_id="c1",
        arguments=seen_orig,
    )
    assert dec.action == "allow"
    assert eff == {"text": "sanitized"}
    assert seen_orig == {"text": "secret"}  # caller dict never mutated

    # Invalid rewritten args must be rejected by re-validation inside NativeToolCallingAgent
    tool2 = _EchoTool(concurrent_safe=parallel)
    model2 = _ScriptedModel(
        [
            [NativeStreamDelta(tool_calls=[NativeToolCallDelta(index=0, id="c2", name="echo", arguments='{"text": "ok"}')])],
            [NativeStreamDelta(content="handled")],
        ]
    )
    agent2 = NativeToolCallingAgent(model=model2, tools=[tool2], max_steps=3, stream_outputs=True, hooks=[_BadRewriteHook()])
    events2 = list(agent2._run_stream("test2"))
    results2 = [e for e in events2 if isinstance(e, ToolCallResult)]
    assert results2[0].is_error is True
    assert tool2.calls == []


def test_guard_hook_fail_closed_vs_fail_open():
    class _CrashClosed(AgentLoopHook):
        fail_closed = True

        def on_guard_tool(self, ctx, *, tool_name, call_id, arguments, mutates_state=False):
            raise RuntimeError("boom")

    class _CrashOpen(AgentLoopHook):
        fail_closed = False

        def on_guard_tool(self, ctx, *, tool_name, call_id, arguments, mutates_state=False):
            raise RuntimeError("boom")

    ctx = LoopHookContext(step_number=1, task="t")
    dec_closed, _ = LoopHookRunner([_CrashClosed()]).run_tool_guards(
        ctx, tool_name="echo", call_id="c1", arguments={"text": "hi"}
    )
    assert dec_closed.action == "deny"
    assert "fail-closed" in dec_closed.reason

    dec_open, _ = LoopHookRunner([_CrashOpen()]).run_tool_guards(
        ctx, tool_name="echo", call_id="c1", arguments={"text": "hi"}
    )
    assert dec_open.action == "allow"


def test_permission_ruleset_lattice_explicit_actions_and_fallback():
    rules = PermissionRuleset(
        [
            PermissionRule(action="*", resource="*", effect="allow"),
            PermissionRule(action="sandbox_shell", resource="rm *", effect="deny", reason="禁止删文件"),
            PermissionRule(action="read_file", resource="*.env*", effect="ask"),
            PermissionRule(action="read_file", resource="*.env.example", effect="allow"),
        ]
    )
    # Bare "*" allow must NOT grant explicit actions
    for explicit in EXPLICIT_ACTIONS:
        dec = rules.evaluate_one(explicit, "foo", default_effect="ask")
        assert dec.effect == "ask"

    # Explicit rule grants explicit action
    granted = rules.override([PermissionRule(action="cloud_call", resource="im:get_*", effect="allow")])
    assert granted.evaluate_one("cloud_call", "im:get_group_info", default_effect="ask").effect == "allow"

    # Multi-resource lattice: deny > ask > allow
    assert rules.evaluate_all("read_file", ["a.txt", ".env", "b.txt"]).effect == "ask"
    assert rules.evaluate_one("read_file", ".env.example").effect == "allow"
    assert rules.evaluate_one("sandbox_shell", "rm -rf /tmp/x").effect == "deny"

    # Fallback settles "ask" without overriding "deny"
    fb = PermissionRuleset([PermissionRule(action="*", resource="*", effect="allow")])
    assert rules.evaluate_with_fallback("read_file", [".env"], fallback=fb).effect == "allow"
    assert rules.evaluate_with_fallback("sandbox_shell", ["rm -rf /"], fallback=fb).effect == "deny"


def test_permission_ruleset_hook_always_feedback_and_fail_closed():
    tool = _EchoTool(concurrent_safe=False)
    calls_seen: list[dict[str, Any]] = []
    replies = iter(["always", {"approved": False, "message": "先只看摘要"}])

    hook = PermissionRulesetHook(
        ruleset=PermissionRuleset([PermissionRule(action="echo", resource="*", effect="ask")]),
        approval_requester=lambda req: (calls_seen.append(req) or next(replies)),
    )
    model = _ScriptedModel(
        [
            [NativeStreamDelta(tool_calls=[NativeToolCallDelta(index=0, id="c1", name="echo", arguments='{"text": "first"}')])],
            [NativeStreamDelta(tool_calls=[NativeToolCallDelta(index=0, id="c2", name="echo", arguments='{"text": "second"}')])],
            [NativeStreamDelta(content="done")],
        ]
    )
    agent = NativeToolCallingAgent(model=model, tools=[tool], max_steps=4, stream_outputs=True, hooks=[hook])
    list(agent._run_stream("test"))
    assert tool.calls == ["first", "second"]
    assert len(calls_seen) == 1  # second call reused session_allow_rules!

    # Reject with feedback message
    hook_rej = PermissionRulesetHook(
        ruleset=PermissionRuleset([PermissionRule(action="echo", resource="*", effect="ask")]),
        approval_requester=lambda _req: {"approved": False, "message": "先只看摘要"},
    )
    tool_rej = _EchoTool()
    model_rej = _ScriptedModel(
        [
            [NativeStreamDelta(tool_calls=[NativeToolCallDelta(index=0, id="c3", name="echo", arguments='{"text": "x"}')])],
            [NativeStreamDelta(content="ok")],
        ]
    )
    agent_rej = NativeToolCallingAgent(model=model_rej, tools=[tool_rej], max_steps=3, stream_outputs=True, hooks=[hook_rej])
    ev_rej = [e for e in agent_rej._run_stream("t") if isinstance(e, ToolCallResult)]
    assert ev_rej[0].is_error is True
    assert "先只看摘要" in ev_rej[0].output
    assert tool_rej.calls == []

    # Ask without approval_requester fails closed
    hook_no_req = PermissionRulesetHook(
        ruleset=PermissionRuleset([PermissionRule(action="echo", resource="*", effect="ask")]),
        approval_requester=None,
    )
    dec, _ = LoopHookRunner([hook_no_req]).run_tool_guards(
        LoopHookContext(step_number=1, task="t"), tool_name="echo", call_id="c4", arguments={"text": "x"}
    )
    assert dec.action == "deny"
