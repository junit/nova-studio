"""Tests for P0 agent hardening: secret redaction, prefix cache stability,
oversized output spill + paged read, sandbox hints, compactor anchors + cooldown,
approval denial breaker, and LLM failover chain.
"""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

import httpx2
import pytest
from smolagents import Tool

from core.agent.bot_manager import BotManager
from core.agent.engine import AgentEngine, _close_model_client
from core.agent.execution_guard import ApprovalDenialBreaker
from core.agent.executor_runtime import KillablePythonExecutor
from core.agent.memory import HierarchicalMemoryManager
from core.agent.memory_compactor import (
    CompactionFailureCooldown,
    compact_deterministic,
    compact_with_llm,
    extract_hard_anchors,
)
from core.agent.model_streaming import (
    FallbackModelProxy,
    NativeModelResponse,
    NativeStreamDelta,
    NativeToolCall,
    is_failover_eligible_error,
)
from core.agent.models import LLMConfig
from core.agent.native_agent import (
    NativeToolCallingAgent,
    RunPythonTool,
    ToolCallResult,
)
from core.agent.secret_redaction import redact_secrets, redact_structured
from core.agent.tool_cloud import CloudCallTool
from core.agent.tools import ReadFileTool, _register_tool_deps
from core.runtime_context import runtime_is_operator


def test_secret_redaction_masks_credentials_without_corrupting_business_ids():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAxyz123456\n-----END RSA PRIVATE KEY-----"
    sample = (
        f"key=AKIDabcdefghijklmnop1234 sk-proj-abcdef1234567890abcdef "
        f"token=ghp_1234567890abcdefghij123456 "
        f"Authorization: Bearer abcdefghijklmnop123456 "
        f"https://alice:s3cr3tpass@internal.example.com/api?usersig=VerySecretSig12345&room=1 "
        f'{{"secret_key": "MySuperSecretKey998877", "group": "@TGS#2XYZ1234", "AppId": 1400123456}} '
        f"RequestId=123e4567-e89b-12d3-a456-426614174000 "
        f"masked=[redacted] {pem}"
    )
    redacted = redact_secrets(sample)
    assert "AKIDabcdefghijklmnop1234" not in redacted
    assert "sk-proj-abcdef1234567890abcdef" not in redacted
    assert "ghp_1234567890abcdefghij123456" not in redacted
    assert "abcdefghijklmnop123456" not in redacted
    assert "s3cr3tpass" not in redacted
    assert "VerySecretSig12345" not in redacted
    assert "MySuperSecretKey998877" not in redacted
    assert "MIIEowIBAAKCAQEAxyz123456" not in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted
    assert "[REDACTED_SECRET]" in redacted
    assert "[REDACTED_TOKEN]" in redacted
    # Preserve legitimate business identifiers & placeholders.
    assert "@TGS#2XYZ1234" in redacted
    assert "1400123456" in redacted
    assert "123e4567-e89b-12d3-a456-426614174000" in redacted
    assert "masked=[redacted]" in redacted

    data_url = "data:image/png;base64,sk-should-not-corrupt-binary-payload-1234567890123456"
    structured = redact_structured({"img": data_url, "cfg": {"api_key": "sk-live-12345678901234567890"}})
    assert structured["img"] == data_url
    assert "12345678901234567890" not in structured["cfg"]["api_key"]


def test_bot_manager_redacts_memories_and_guidelines(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "agent_data"))
    bot = manager.create_bot("sec_bot", name="SecurityBot", service_scope="none")
    mem = manager.save_memory(
        bot.id,
        "auth_note",
        "Use sk-ant-secretvalue123456789012345 and keep group @TGS#9988AABB",
    )
    assert "secretvalue" not in mem.content
    assert "[REDACTED_SECRET]" in mem.content
    assert "@TGS#9988AABB" in mem.content

    guideline = manager.add_learned_guideline(
        bot.id,
        "Never embed Bearer SuperSecretTokenValue99887766 in prompts",
        reason="Leaked https://user:Pass123456@host.example.com previously",
    )
    assert guideline is not None
    assert "SuperSecretTokenValue99887766" not in guideline.instruction
    assert "Pass123456" not in guideline.reason

    updated = manager.replace_learned_guideline(
        bot.id,
        guideline.id,
        "Always check group @TGS#1122CCDD without password=TopSecretValue9999",
        reason="Audit fix",
        expected_instruction=guideline.instruction,
    )
    assert updated is not None
    assert "TopSecretValue9999" not in updated.instruction
    assert "@TGS#1122CCDD" in updated.instruction


def test_prefix_cache_tool_schemas_invariant_when_sandbox_state_changes():
    class _DummyTool(Tool):
        name = "cloud_call"
        description = "Call cloud API"
        inputs = {"action": {"type": "string", "description": "Action"}}
        output_type = "string"

        def forward(self, action: str) -> str:
            return action

    agent = NativeToolCallingAgent(
        tools=[_DummyTool()],
        model=SimpleNamespace(),
        instructions="Static system prompt",
        executor=SimpleNamespace(additional_functions={}),
        volatile_context="动态运行时变量: x=1",
    )
    before = json.dumps(agent._build_tool_schemas(), ensure_ascii=False, sort_keys=True)
    agent.state["stream_rows"] = [{"id": 1}, {"id": 2}]
    agent.state["summary_count"] = 42
    after = json.dumps(agent._build_tool_schemas(), ensure_ascii=False, sort_keys=True)
    assert before == after

    wire_msgs = agent.write_memory_to_messages("检查当前状态")
    assert wire_msgs[0] == {"role": "system", "content": "Static system prompt"}
    assert "动态运行时变量" not in wire_msgs[0]["content"]
    assert "动态运行时变量" in wire_msgs[-1]["content"]


def test_oversized_tool_output_spills_sanitized_and_reads_with_offset(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "bot_data"))
    bot = manager.create_bot("spill_bot", name="SpillBot", service_scope="none")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    session_files = SimpleNamespace(work_dir=str(work_dir))

    big_payload = (
        "HEADER_START "
        + "SECRET_LINE api_key=VerySensitiveKey123456 "
        + ("MIDDLE_CHUNK_LINE\n" * 60)
        + " FOOTER_END"
    )

    class _BigTool(Tool):
        name = "big_dump"
        description = "Returns huge text"
        inputs = {}
        output_type = "string"

        def forward(self) -> str:
            return big_payload

    class _ScriptedModel:
        def __init__(self):
            self.calls = 0

        def generate_native(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return NativeModelResponse(
                    tool_calls=[NativeToolCall(id="c1", name="big_dump", arguments="{}")]
                )
            return NativeModelResponse(content="done")

    agent = NativeToolCallingAgent(
        tools=[_BigTool()],
        model=_ScriptedModel(),
        max_print_outputs_length=400,
        spill_dir=str(work_dir),
    )
    events = list(agent.run("dump", stream=True))
    tool_events = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(tool_events) == 1
    out = tool_events[0].output
    assert "HEADER_START" in out
    assert "FOOTER_END" in out
    assert "read_file(" in out
    spilled_files = list(work_dir.glob("tool_output_s1_big_dump_*.txt"))
    assert len(spilled_files) == 1
    spilled_path = spilled_files[0]
    mode = stat.S_IMODE(os.stat(spilled_path).st_mode)
    assert mode == 0o600
    raw_disk = spilled_path.read_text(encoding="utf-8")
    assert "VerySensitiveKey123456" not in raw_disk
    assert "[REDACTED]" in raw_disk

    reader = ReadFileTool(bot.id, manager)
    _register_tool_deps(reader, generated_files=session_files)
    page1 = reader.forward(spilled_path.name, max_chars=80, offset=0)
    assert "HEADER_START" in page1
    assert "offset=80" in page1
    page2 = reader.forward(spilled_path.name, max_chars=200, offset=80)
    assert "MIDDLE_CHUNK_LINE" in page2
    assert "文件不存在" in reader.forward("../etc/passwd", max_chars=80, offset=0)
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")
    assert "文件不存在" in reader.forward(str(outside), max_chars=80, offset=0)


def test_run_python_failure_hints_and_single_spill(tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    executor = KillablePythonExecutor(additional_authorized_imports=["json", "re"])
    agent = NativeToolCallingAgent(
        tools=[],
        model=SimpleNamespace(),
        additional_authorized_imports=["json", "re"],
        max_print_outputs_length=400,
        executor=executor,
        spill_dir=str(work_dir),
    )
    py_tool = RunPythonTool(agent)
    try:
        with pytest.raises(Exception) as exc_import:
            py_tool.forward("import os\nprint(os.getcwd())")
        assert "【纠错提示】" in str(exc_import.value)

        with pytest.raises(Exception) as exc_type:
            py_tool.forward("res = 'plain string'\nprint(res.get('ok'))")
        assert "dict/list" in str(exc_type.value)

        with pytest.raises(Exception) as exc_syntax:
            py_tool.forward("```python\nfinal_answer('hi')\n```\n(")
        assert "Markdown" in str(exc_syntax.value)

        large_out = py_tool.forward("print('X' * 1000)")
        assert "read_file(" in large_out
        assert len(list(work_dir.glob("tool_output_*.txt"))) == 1
    finally:
        executor.close()


def test_compactor_preserves_hard_anchors_and_cooldown_backs_off():
    messages = [
        {
            "id": "m1",
            "role": "user",
            "content": "排查直播流 StreamName=live_10086 在 RequestId=123e4567-e89b-12d3-a456-426614174000 报 FailedOperation.InvalidStream 且含 sk-test-SecretKey1234567890123456",
        },
        {
            "id": "m2",
            "role": "assistant",
            "content": "已生成报告 report_20261218.pdf，URL https://console.example.com/live/detail?token=HiddenToken123456",
        },
    ]
    anchors = extract_hard_anchors(messages)
    joined = " | ".join(anchors)
    assert "FailedOperation.InvalidStream" in joined
    assert "123e4567-e89b-12d3-a456-426614174000" in joined
    assert "StreamName=live_10086" in joined
    assert "report_20261218.pdf" in joined
    assert "SecretKey1234567890123456" not in joined
    assert "HiddenToken123456" not in joined

    det = compact_deterministic(messages, total_compacted=2)
    assert "SecretKey1234567890123456" not in det["summary"]
    assert "HiddenToken123456" not in det["summary"]
    assert "123e4567-e89b-12d3-a456-426614174000" in det["summary"]

    def _fake_summary_model(msgs):
        assert "SecretKey1234567890123456" not in json.dumps(msgs, ensure_ascii=False)
        return json.dumps(
            {
                "goals": ["排查直播流"],
                "decisions": [],
                "completed_actions": ["已生成报告"],
                "open_items": [],
                "key_entities": {"groups": [], "apis": [], "identifiers": []},
            },
            ensure_ascii=False,
        )

    llm_compacted = compact_with_llm(_fake_summary_model, messages, None, 2)
    assert "FailedOperation.InvalidStream" in llm_compacted["summary"]

    now = [100.0]
    cd = CompactionFailureCooldown(clock=lambda: now[0])
    scope = ("bot1", "", "", "u1")
    assert cd.is_in_cooldown(scope) is False
    assert cd.record_failure(scope) == 60.0
    assert cd.is_in_cooldown(scope) is True
    now[0] += 61.0
    assert cd.is_in_cooldown(scope) is False
    assert cd.record_failure(scope) == 300.0
    assert cd.record_failure(scope) == 900.0
    cd.record_success(scope)
    assert cd.is_in_cooldown(scope) is False


def test_memory_manager_summary_model_falls_back_to_primary_model(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "m_data"))
    bot = manager.create_bot("compact_fb_bot", name="CompactFallbackBot", service_scope="none")
    history = [
        {"id": "1", "role": "user", "content": "排查直播状态"},
        {"id": "2", "role": "assistant", "content": "已核查推流域名"},
        {"id": "3", "role": "user", "content": "继续导出报表"},
        {"id": "4", "role": "assistant", "content": "已生成 stream_audit.csv"},
    ]
    calls = {"summary": 0, "fallback": 0}

    def bad_summary_factory():
        calls["summary"] += 1

        def _fail(_msgs):
            raise RuntimeError("summary endpoint unavailable")

        return _fail

    def good_primary_factory():
        calls["fallback"] += 1

        def _ok(_msgs):
            return json.dumps(
                {
                    "goals": ["排查直播状态并导出报表"],
                    "decisions": [],
                    "completed_actions": ["生成 stream_audit.csv"],
                    "open_items": [],
                    "key_entities": {"groups": [], "apis": [], "identifiers": []},
                },
                ensure_ascii=False,
            )

        return _ok

    from core.agent.memory_compactor import compaction_cooldown, compaction_scheduler

    compaction_cooldown.reset()
    mm = HierarchicalMemoryManager()
    mm.on_turn_completed(
        bot_id=bot.id,
        bot_dir=manager._runtime_dir(bot.id),
        all_history=history,
        saved_state={},
        max_context_turns=2,
        manager=manager,
        summary_model_factory=bad_summary_factory,
        fallback_model_factory=good_primary_factory,
    )
    # Wait for background scheduler executor to finish queued task.
    compaction_scheduler._executor.submit(lambda: None).result(timeout=5)
    import time

    for _ in range(50):
        saved = mm.get_session_summary(manager._runtime_dir(bot.id), bot_id=bot.id, manager=manager)
        if saved and saved.get("mode") == "llm":
            break
        time.sleep(0.05)
    assert calls["summary"] == 1
    assert calls["fallback"] == 1
    saved = mm.get_session_summary(manager._runtime_dir(bot.id), bot_id=bot.id, manager=manager)
    assert saved is not None
    assert saved["mode"] == "llm"
    assert "stream_audit.csv" in saved["summary"]


def test_approval_denial_breaker_counts_denials_ignores_suspended_and_resets():
    breaker = ApprovalDenialBreaker(limit=3)
    prompts = 0

    def fake_requester(req):
        nonlocal prompts
        prompts += 1
        return req.get("_mock_decision", "reject")

    guarded = breaker.wrap_requester(fake_requester)
    assert guarded({"_mock_decision": "reject"}) == "reject"
    assert guarded({"_mock_decision": "suspended"}) == "suspended"  # Must not count!
    assert guarded({"_mock_decision": "approve"}) == "approve"  # Resets count!
    assert breaker.count == 0

    assert guarded({"_mock_decision": "reject"}) == "reject"
    assert guarded({"_mock_decision": "timeout"}) == "timeout"
    assert guarded({"_mock_decision": "denied"}) == "denied"
    assert breaker.tripped is True
    assert prompts == 6

    # 4th denial attempt after trip must short-circuit without prompting user.
    assert guarded({"_mock_decision": "approve"}) == "circuit_broken"
    assert prompts == 6
    assert breaker.hard_stopped is True

    # Verify CloudCallTool handles circuit_broken cleanly under operator scope.
    tool = CloudCallTool(approval_requester=guarded)
    token = runtime_is_operator.set(True)
    try:
        res = tool.forward("destroy_group", {"GroupId": "@TGS#TEST1"}, service="im")
    finally:
        runtime_is_operator.reset(token)
    assert res["ActionStatus"] == "CANCELLED"
    assert res["CircuitBreakerTripped"] is True


def test_fallback_model_proxy_failover_and_guardrails():
    assert is_failover_eligible_error(httpx2.ReadTimeout("timed out")) is True
    err_429 = RuntimeError("rate limit")
    err_429.status_code = 429  # type: ignore[attr-defined]
    assert is_failover_eligible_error(err_429) is True
    err_400 = RuntimeError("bad request")
    err_400.status_code = 400  # type: ignore[attr-defined]
    assert is_failover_eligible_error(err_400) is False
    assert is_failover_eligible_error(RuntimeError("模型请求已取消")) is False

    # Case 1: Fail before any visible output -> failover and stick to healthy backup.
    primary_calls = {"n": 0, "closed": False, "cancelled": False}
    backup_calls = {"n": 0, "closed": False, "cancelled": False}

    class _PrimaryFailBeforeOutput:
        model_id = "primary-m"
        _owns_client = True

        def __init__(self):
            self.client = SimpleNamespace(close=lambda: primary_calls.__setitem__("closed", True))

        def cancel(self):
            primary_calls["cancelled"] = True

        def generate_native_stream(self, messages, **kwargs):
            primary_calls["n"] += 1
            exc = RuntimeError("rate limit exceeded")
            exc.status_code = 429  # type: ignore[attr-defined]
            raise exc
            yield  # pragma: no cover

    class _BackupHealthy:
        model_id = "backup-m"
        _owns_client = True

        def __init__(self):
            self.client = SimpleNamespace(close=lambda: backup_calls.__setitem__("closed", True))

        def cancel(self):
            backup_calls["cancelled"] = True

        def generate_native_stream(self, messages, **kwargs):
            backup_calls["n"] += 1
            yield NativeStreamDelta(content="ok from backup")

    proxy = FallbackModelProxy(_PrimaryFailBeforeOutput(), [("backup-m", _BackupHealthy)])
    deltas_step1 = list(proxy.generate_native_stream([{"role": "user", "content": "hi"}]))
    assert any("backup-m" in d.reasoning for d in deltas_step1)
    assert any(d.content == "ok from backup" for d in deltas_step1)
    assert proxy.model_id == "backup-m"

    # Sticky in next step: primary should NOT be retried once failed over.
    deltas_step2 = list(proxy.generate_native_stream([{"role": "user", "content": "next"}]))
    assert any(d.content == "ok from backup" for d in deltas_step2)
    assert primary_calls["n"] == 1
    assert backup_calls["n"] == 2

    proxy.cancel()
    assert primary_calls["cancelled"] is True
    assert backup_calls["cancelled"] is True
    _close_model_client(proxy)
    assert primary_calls["closed"] is True
    assert backup_calls["closed"] is True

    # Case 2: Fail AFTER visible content started -> must NOT switch mid-answer.
    class _PartialThenFail:
        model_id = "partial-m"

        def generate_native_stream(self, messages, **kwargs):
            yield NativeStreamDelta(content="partial ")
            exc = RuntimeError("upstream reset")
            exc.status_code = 503  # type: ignore[attr-defined]
            raise exc

    proxy_partial = FallbackModelProxy(_PartialThenFail(), [("backup-m", _BackupHealthy)])
    with pytest.raises(RuntimeError, match="upstream reset"):
        list(proxy_partial.generate_native_stream([{"role": "user", "content": "hi"}]))


def test_engine_cross_provider_override_drops_inherited_fallbacks(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "cfg_data"))
    manager.save_llm_config(
        LLMConfig(
            provider="deepseek",
            model_name="deepseek-chat",
            fallback_models=["deepseek-reasoner"],
        )
    )
    bot_same = manager.create_bot("same_prov_bot", name="SameProvider", service_scope="none")
    eff_same = AgentEngine(manager).get_effective_llm_config(bot_same)
    assert eff_same.fallback_models == ["deepseek-reasoner"]

    bot_diff = manager.create_bot(
        "other_prov_bot",
        name="OtherProvider",
        service_scope="none",
        model_override={"provider": "openai", "model_name": "gpt-4o", "api_key": "sk-test"},
    )
    eff_diff = AgentEngine(manager).get_effective_llm_config(bot_diff)
    assert eff_diff.fallback_models == []


def test_agent_config_api_persists_fallback_models(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apis import agent_dependencies, agent_runtime_routes
    from core.auth import CurrentUser, require_admin

    isolated_manager = BotManager(data_dir=str(tmp_path / "api_cfg_data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", isolated_manager)

    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        subject="admin", roles=frozenset({"admin"})
    )
    client = TestClient(app)
    res = client.post(
        "/api/agent/config",
        json={
            "provider": "deepseek",
            "model_name": "deepseek-chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "sk-test-1234",
            "fallback_models": ["deepseek-chat", " deepseek-reasoner ", "qwen-plus", "deepseek-reasoner"],
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert body["config"]["fallback_models"] == ["deepseek-reasoner", "qwen-plus"]
    assert isolated_manager.get_llm_config().fallback_models == ["deepseek-reasoner", "qwen-plus"]
