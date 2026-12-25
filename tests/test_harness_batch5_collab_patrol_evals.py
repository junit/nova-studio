"""Tests for Batch 5 upgrades: 3-layer loop detection, subagent token/status/artifact
contract, proactive patrol anti-noise, and expanded 48-case golden eval suite.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock

from core.agent.execution_guard import RepeatedActionGuard
from core.agent.llm_types import TokenUsage
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.native_agent import FinalAnswerEvent, NativeToolCallingAgent
from core.agent.proactive_patrol import ProactivePatrolStore, parse_patrol_suggestions
from core.agent.tool_base import BaseTool
from evals.runner import run_offline_evals


def test_loop_guard_3layer_exact_ping_pong_similarity_and_progress():
    # Layer 1: exact repeat
    g1 = RepeatedActionGuard(limit=3)
    s_same = SimpleNamespace(action_signature="a", code_action=None, observations="same", error=None, is_final_answer=False)
    assert g1.observe(s_same) is False
    assert g1.observe(s_same) is False
    assert g1.observe(s_same) is True
    assert g1.last_trip_reason == "exact_repeat"

    # Layer 2: ping-pong A-B-A-B-A-B
    g2 = RepeatedActionGuard(limit=5, ping_pong_limit=3)
    sa = SimpleNamespace(action_signature="A", code_action=None, observations="1", error=None, is_final_answer=False)
    sb = SimpleNamespace(action_signature="B", code_action=None, observations="2", error=None, is_final_answer=False)
    for step in (sa, sb, sa, sb, sa):
        assert g2.observe(step) is False
    assert g2.observe(sb) is True
    assert g2.last_trip_reason == "ping_pong_cycle"

    # Layer 3: CJK high-similarity stagnation
    g3 = RepeatedActionGuard(limit=10, ping_pong_limit=5, similarity_threshold=0.80, similarity_limit=4)
    for i in range(1, 4):
        assert g3.observe(
            SimpleNamespace(
                action_signature="poll",
                code_action=None,
                observations=f"当前群聊状态仍然没有明显变化等待进一步处理批次{i}",
                error=None,
                is_final_answer=False,
            )
        ) is False
    assert g3.observe(
        SimpleNamespace(
            action_signature="poll",
            code_action=None,
            observations="当前群聊状态仍然没有明显变化等待进一步处理批次4",
            error=None,
            is_final_answer=False,
        )
    ) is True
    assert g3.last_trip_reason == "similarity_stagnation"

    # Genuine changing numeric observations must NOT trip
    g4 = RepeatedActionGuard(limit=3, ping_pong_limit=3, similarity_threshold=0.80, similarity_limit=4)
    for i in range(1, 8):
        assert g4.observe(
            SimpleNamespace(
                action_signature=None,
                code_action="counter += 1\nprint(counter)",
                observations=str(i),
                error=None,
                is_final_answer=False,
            )
        ) is False


class _EchoTool(BaseTool):
    name = "ping"
    description = "ping"
    inputs = {"msg": {"type": "string"}}
    output_type = "string"

    def forward(self, msg: str) -> str:
        return f"pong:{msg}"


def test_native_agent_token_budget_stops_cleanly():
    steps = [
        [
            NativeStreamDelta(
                tool_calls=[NativeToolCallDelta(index=0, id="c1", name="ping", arguments='{"msg":"1"}')],
                token_usage=TokenUsage(input_tokens=600, output_tokens=500),
            )
        ],
        [NativeStreamDelta(content="不应该执行到这里")],
    ]

    class _Model:
        model_id = "fake"

        def generate_native_stream(self, messages, *, tools=None, tool_choice="auto"):
            yield from steps.pop(0)

    agent = NativeToolCallingAgent(
        model=_Model(),
        tools=[_EchoTool()],
        max_steps=5,
        stream_outputs=True,
        max_total_tokens=1000,
    )
    events = list(agent._run_stream("test"))
    finals = [e for e in events if isinstance(e, FinalAnswerEvent)]
    assert len(finals) == 1
    assert finals[0].stop_reason == "token_budget_exceeded"
    assert agent.last_stop_reason == "token_budget_exceeded"
    assert finals[0].is_max_steps_reached is True


def test_delegation_runner_returns_status_token_usage_and_artifacts(monkeypatch):
    from core.agent import delegation_runner
    from core.agent.delegations import DelegationAdmission

    class _FakeAgent:
        def __init__(self, **kwargs):
            self.last_stop_reason = "repeated_action"
            self.monitor = SimpleNamespace(
                get_total_token_counts=lambda: TokenUsage(input_tokens=300, cached_input_tokens=100, output_tokens=50)
            )
            self._current_step_number = 3

        def run(self, task, **kwargs):
            return "已停止"

    class _FakeCapSession:
        def __init__(self, ctx, tools_builder=None):
            self.context = ctx
            self.tools = []
            self.scope = {}
            self.files = [{"name": "report.pdf", "path": "/work/report.pdf"}]

        def prompt_description(self):
            return ""

        def close(self):
            pass

    monkeypatch.setattr("core.agent.engine.NativeToolCallingAgent", _FakeAgent)
    monkeypatch.setattr("core.agent.engine.load_delegation_limits", lambda: SimpleNamespace(
        max_depth=4, max_tree_nodes=12, max_tree_steps=180, max_duplicate_dispatches=2, default_child_steps=5
    ))
    monkeypatch.setattr("core.agent.delegation_runner.CapabilitySession", _FakeCapSession)

    engine = MagicMock()
    engine.manager.metadata_store = None
    engine.manager.settings_store = MagicMock(get=MagicMock(return_value=None))
    engine.manager.get_bot.side_effect = lambda bid: SimpleNamespace(
        id=bid, name=bid, visibility="private", service_scope="none", owner_id="alice", issuer="", tenant_id=""
    )
    engine.manager.can_access_bot.return_value = True
    engine.get_effective_llm_config.return_value = SimpleNamespace(provider="openai", model_name="gpt-5", base_url="")
    engine._invoke_create_model.return_value = MagicMock(cancel=None)
    engine.assemble_system_prompt.return_value = "sys"

    with ExitStack() as resources:
        meta = delegation_runner.execute_subtask(
            engine,
            "bot_caller",
            "bot_target",
            "生成报告",
            resources=resources,
            isolated_session=True,
            token_budget=2000,
            return_meta=True,
        )
    assert meta["child_status"] == "loop_capped"
    assert meta["token_usage"] == {
        "input_tokens": 300,
        "cached_input_tokens": 100,
        "output_tokens": 50,
        "total_tokens": 350,
    }
    assert meta["artifacts"] == [{"name": "report.pdf", "path": "/work/report.pdf"}]


def test_proactive_patrol_structured_envelope_and_near_dedup(tmp_path):
    assert parse_patrol_suggestions('{"notify": false}') == []
    wrapped = parse_patrol_suggestions(
        '{"notify": true, "suggestions": [{"title": "接口超时升高", "why": "P99>3s", "ask": "排查接口", "severity": "warning"}]}'
    )
    assert len(wrapped) == 1
    assert wrapped[0]["title"] == "接口超时升高"

    store = ProactivePatrolStore(str(tmp_path / "patrol.sqlite3"))
    created = store.save_suggestions(
        "bot_1",
        [
            {"title": "线上群禁言异常波动告警", "why": "上升", "ask": "排查", "severity": "warning"},
            {"title": "线上群禁言异常波动告警通知", "why": "上升", "ask": "排查", "severity": "warning"},
            {"title": "直播推流码率下降明显", "why": "下降", "ask": "排查推流", "severity": "info"},
        ],
    )
    assert [c["title"] for c in created] == ["线上群禁言异常波动告警", "直播推流码率下降明显"]


def test_offline_golden_eval_suite_v2_passes_all_48_cases():
    report = run_offline_evals()
    assert report.version in {"evals-v2", "evals-v3"}
    assert report.total >= 48
    assert report.failed == 0, [r.to_dict() for r in report.results if not r.passed]
    assert report.overall_score == 1.0
