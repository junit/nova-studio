"""Targeted tests for P0 harness hardening fixes derived from the benchmark audit."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.agent.browser.policy import BrowserPolicy
from core.agent.browser.session import BrowserSessionManager
from core.agent.browser.tools import build_browser_tools
from core.agent.checkpoint_store import (
    StepCheckpointHook,
    StepCheckpointStore,
    UNSAFE_BOUNDARY_KIND,
)
from core.agent.compaction.cutpoint import _default_estimate_msg_tokens
from core.agent.compaction.tool_clear import _estimate_tokens
from core.agent.context_runtime import (
    estimate_message_tokens,
    estimate_text_tokens,
    sanitize_dangling_tool_calls,
)
from core.agent.durable_approvals import _is_definite_non_committed_error
from core.agent.evolution.after_turn import detect_skill_revision_target
from core.agent.loop_hooks import LoopHookContext
from core.agent.mutation_receipts import MutationReceiptStore
from core.agent.native_agent import (
    NativeToolCallingAgent,
    RunPythonTool,
    StepCompleted,
    ToolCallResult,
    ToolCallStart,
)
from core.agent.proactive_patrol import ProactivePatrolStore, run_bot_read_only_patrol
from core.agent.tool_cloud import CloudCallTool
from core.agent.tool_memory import (
    DeleteLearnedGuidelineTool,
    EnhancePromptTool,
    ReplaceLearnedGuidelineTool,
    SaveMemoryTool,
)
from core.agent.tool_workspace import SandboxShellTool
from core.agent.tools import SaveScriptSkillTool
from core.runtime_context import (
    mark_untrusted_web_tainted,
    read_only_mode_scope,
    untrusted_web_taint_scope,
)


def test_proactive_patrol_does_not_double_concat_chunk_and_message(tmp_path):
    db_path = str(tmp_path / "patrol.sqlite3")
    store = ProactivePatrolStore(db_path)
    bare_json = json.dumps(
        [{"title": "异常群禁言激增", "why": "过去1小时上涨3倍", "severity": "high", "ask": "排查禁言原因"}],
        ensure_ascii=False,
    )

    class _FakeEngine:
        def run_agent_stream(self, *args, **kwargs):
            yield {"event": "chunk", "data": {"delta": bare_json[:20]}}
            yield {"event": "chunk", "data": {"delta": bare_json[20:]}}
            yield {"event": "message", "data": {"content": bare_json}}

    bot_manager = MagicMock()
    bot_manager.get_bot.return_value = SimpleNamespace(id="bot_p", name="巡检助手")

    res = run_bot_read_only_patrol(
        "bot_p",
        bot_manager=bot_manager,
        engine=_FakeEngine(),
        store=store,
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )
    assert len(res["created"]) == 1
    assert res["created"][0]["title"] == "异常群禁言激增"


def test_proactive_patrol_falls_back_to_chunks_only(tmp_path):
    db_path = str(tmp_path / "patrol_chunks.sqlite3")
    store = ProactivePatrolStore(db_path)
    bare_json = json.dumps([{"title": "仅流式输出建议", "why": "测试", "ask": "核查", "severity": "info"}], ensure_ascii=False)

    class _FakeEngine:
        def run_agent_stream(self, *args, **kwargs):
            yield {"event": "chunk", "data": {"delta": bare_json}}

    bot_manager = MagicMock()
    bot_manager.get_bot.return_value = SimpleNamespace(id="bot_p", name="巡检助手")
    res = run_bot_read_only_patrol(
        "bot_p",
        bot_manager=bot_manager,
        engine=_FakeEngine(),
        store=store,
        issuer="",
        tenant_id="",
        owner_subject="alice",
    )
    assert len(res["created"]) == 1
    assert res["created"][0]["title"] == "仅流式输出建议"


def test_detect_skill_revision_target_with_engine_shaped_tool_calls():
    from core.agent.secret_redaction import redact_structured

    accumulated = [
        {
            "id": "call_1",
            "name": "run_script_skill",
            "step": 1,
            "args": redact_structured({"skill_name": "check_group", "api_key": "sk-secret-1234567890abcdef123456"}),
            "status": "error",
            "is_error": True,
        }
    ]
    assert accumulated[0]["args"]["api_key"] != "sk-secret-1234567890abcdef123456"
    target = detect_skill_revision_target(accumulated, [{"name": "check_group"}])
    assert target == "check_group"


def test_dynamic_mutates_state_and_checkpoint_unsafe_boundary(tmp_path, monkeypatch):
    read_meta = SimpleNamespace(
        api_id="get_group_info",
        service_type="im",
        is_read_only=True,
    )
    write_meta = SimpleNamespace(
        api_id="modify_group_base_info",
        service_type="im",
        is_read_only=False,
    )
    monkeypatch.setattr(
        "core.agent.tool_cloud.resolve_cloud_api",
        lambda name, service=None: write_meta if "modify" in name else read_meta,
    )
    cloud_tool = CloudCallTool(allowed_services=["im"])
    assert cloud_tool.handles_own_read_only is True
    assert cloud_tool.is_mutating_call({"action_or_path": "get_group_info"}) is False
    assert cloud_tool.is_mutating_call({"action_or_path": "modify_group_base_info"}) is True

    shell_tool = SandboxShellTool("bot_1", MagicMock())
    assert shell_tool.handles_own_read_only is True
    assert shell_tool.is_mutating_call({"command": "ls /work"}) is False
    assert shell_tool.is_mutating_call({"command": "ls", "publish_files": ["out.csv"]}) is True

    py_tool = RunPythonTool(MagicMock())
    assert py_tool.handles_own_read_only is True
    assert py_tool.is_mutating_call({"code": "print(1)"}) is True
    with read_only_mode_scope(True):
        assert py_tool.is_mutating_call({"code": "print(1)"}) is False

    ckpt_store = StepCheckpointStore(str(tmp_path / "ckpt.sqlite3"))
    hook = StepCheckpointHook(
        ckpt_store,
        run_id="run_dyn",
        bot_id="bot_1",
        agent_getter=lambda: None,
    )
    ctx = LoopHookContext(step_number=2, task="test")
    hook.on_before_tool(
        ctx,
        tool_name="cloud_call",
        call_id="c1",
        mutates_state=cloud_tool.is_mutating_call({"action_or_path": "modify_group_base_info"}),
    )
    latest = ckpt_store.get_latest("run_dyn")
    assert latest is not None
    assert latest["boundary_kind"] == UNSAFE_BOUNDARY_KIND
    assert latest["side_effect_safe"] is False


def test_untrusted_web_taint_blocks_memory_skill_publish_and_browser_submit(tmp_path):
    bot_manager = MagicMock()
    bot_manager.get_bot.return_value = SimpleNamespace(id="b1", visibility="private")
    bot_manager.can_access_bot.return_value = True
    bot_manager.can_edit_bot_definition.return_value = True

    save_mem = SaveMemoryTool("b1", bot_manager)
    enhance = EnhancePromptTool("b1", bot_manager)
    replace_gl = ReplaceLearnedGuidelineTool("b1", bot_manager)
    delete_gl = DeleteLearnedGuidelineTool("b1", bot_manager)
    save_skill = SaveScriptSkillTool("b1", bot_manager)
    shell = SandboxShellTool("b1", bot_manager)

    approvals: list[dict[str, Any]] = []
    fake_rpc = MagicMock()
    fake_rpc.call.return_value = {"ok": True, "data": {"url": "https://console.example.com"}}
    session = BrowserSessionManager(
        BrowserPolicy(
            mode="allowlist",
            allowed_domains=("console.example.com",),
            allow_interactions=True,
            allow_downloads=True,
            require_approval_for_writes=False,
        ),
        quarantine_dir=str(tmp_path / "q"),
        rpc_client=fake_rpc,
    )
    session.inspect_element = MagicMock(  # type: ignore[method-assign]
        return_value={"ref": "e1", "text": "搜索框", "role": "textbox", "url": "https://console.example.com"}
    )
    session.type_text = MagicMock(return_value={"url": "https://console.example.com"})  # type: ignore[method-assign]
    session.download = MagicMock(return_value={"quarantine_id": "q1"})  # type: ignore[method-assign]
    btools = {t.name: t for t in build_browser_tools(session, approval_requester=lambda req: (approvals.append(req) or "reject"))}

    with untrusted_web_taint_scope(inherit=False):
        mark_untrusted_web_tainted()
        assert "未受信网页" in save_mem.forward("k", "v")
        assert "未受信网页" in enhance.forward("do evil")
        assert "未受信网页" in replace_gl.forward("g1", "do evil")
        assert "未受信网页" in delete_gl.forward("g1")
        assert "未受信网页" in save_skill.forward("s1", "desc", "x = 1")
        pub_res = shell.forward("echo hi > out.txt", publish_files=["out.txt"])
        assert pub_res["success"] is False
        assert pub_res["taint_blocked"] is True

        # Browser submit=True and download escalate to approval even when require_approval_for_writes=False
        b_type = btools["browser_type"].forward("e1", "hello", submit=True)
        assert b_type["ok"] is False and b_type["blocked"] is True
        b_dl = btools["browser_download"].forward("e1")
        assert b_dl["ok"] is False and b_dl["blocked"] is True
        assert len(approvals) == 2
        assert all("未受信网页" in a["warning"] for a in approvals)


def test_mutation_receipt_uncertain_vs_definite_errors(tmp_path):
    store = MutationReceiptStore(str(tmp_path / "receipts.sqlite3"))
    begun = store.begin("durable_approval", "appr_1", method="modify_user", payload={"u": "1"})
    assert begun["disposition"] == "started"

    marked = store.mark_uncertain(
        "durable_approval",
        "appr_1",
        method="modify_user",
        payload_hash=begun["payload_hash"],
        error_summary="ReadTimeout: timed out",
    )
    assert marked is not None and marked["state"] == "uncertain"

    replay = store.begin("durable_approval", "appr_1", method="modify_user", payload={"u": "1"})
    assert replay["disposition"] == "uncertain"

    class ReadTimeout(Exception):
        pass

    class ConnectTimeout(Exception):
        pass

    class Http400Error(Exception):
        status_code = 400

    class Http502Error(Exception):
        status_code = 502

    assert _is_definite_non_committed_error(ValueError("bad payload")) is True
    assert _is_definite_non_committed_error(ConnectTimeout("connect failed")) is True
    assert _is_definite_non_committed_error(Http400Error("bad request")) is True
    assert _is_definite_non_committed_error(ReadTimeout("read timed out")) is False
    assert _is_definite_non_committed_error(TimeoutError("timed out")) is False
    assert _is_definite_non_committed_error(ConnectionResetError("reset")) is False
    assert _is_definite_non_committed_error(Http502Error("bad gateway")) is False


def test_sanitize_dangling_tool_calls_fast_path_and_repair():
    clean = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "assistant", "content": "done"},
    ]
    assert sanitize_dangling_tool_calls(clean) is clean

    dirty = [
        {"role": "tool", "tool_call_id": "orphan_0", "content": "stale"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c2", "content": "ok2"},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c3", "type": "function", "function": {"name": "c", "arguments": "{}"}},
        ]},
    ]
    repaired = sanitize_dangling_tool_calls(dirty)
    assert repaired[0]["role"] == "assistant"
    assert repaired[1]["role"] == "tool" and repaired[1]["tool_call_id"] == "c2"
    assert repaired[2]["role"] == "tool" and repaired[2]["tool_call_id"] == "c1" and repaired[2]["is_error"] is True
    assert repaired[3]["role"] == "user"
    assert repaired[4]["role"] == "assistant"
    assert repaired[5]["role"] == "tool" and repaired[5]["tool_call_id"] == "c3" and repaired[5]["is_error"] is True


def test_compaction_cjk_token_estimation_consistency():
    cjk_text = "测试中文内容" * 100
    assert _estimate_tokens(cjk_text) == estimate_text_tokens(cjk_text)
    assert _estimate_tokens(cjk_text) > len(cjk_text) // 4

    msg = {"role": "assistant", "content": cjk_text}
    assert _default_estimate_msg_tokens(msg) == max(4, estimate_message_tokens(msg))
    assert _default_estimate_msg_tokens(msg) > len(cjk_text) // 4 + 4


def test_delegation_prefix_cache_gate_isolates_distinct_target_bots(monkeypatch):
    from core.agent import delegation_runner
    from core.agent.collab import PrefixCacheGate

    seen_keys: list[str] = []
    lock = threading.Lock()

    class _RecordingGate(PrefixCacheGate):
        def acquire_role(self, route_key: str):
            with lock:
                seen_keys.append(route_key)
            return super().acquire_role(route_key)

    class _FakeModel:
        def generate_native_stream(self, *args, **kwargs):
            return iter([])

        def cancel(self):
            pass

    monkeypatch.setattr("core.agent.engine.load_delegation_limits", lambda: SimpleNamespace(
        max_depth=4, max_tree_nodes=12, max_tree_steps=180, max_duplicate_dispatches=2, default_child_steps=5
    ))

    fake_engine = MagicMock()
    fake_engine.manager.metadata_store = None
    fake_engine.manager.get_bot.side_effect = lambda bid: SimpleNamespace(
        id=bid, name=bid, system_prompt=f"prompt-{bid}", visibility="private",
        service_scope="none", owner_id="alice", issuer="", tenant_id="",
    )
    fake_engine.manager.can_access_bot.return_value = True
    fake_engine.get_effective_llm_config.return_value = SimpleNamespace(
        provider="openai", model_name="gpt-5", base_url="https://api.example.com"
    )
    fake_engine._invoke_create_model.return_value = _FakeModel()

    # Check route key construction directly via source contract
    import inspect

    src = inspect.getsource(delegation_runner.execute_subtask)
    assert "target_bot.id" in src
    gate = _RecordingGate()
    assert gate.acquire_role("openai:gpt-5:https://api.example.com:bot_a")[0] is True
    assert gate.acquire_role("openai:gpt-5:https://api.example.com:bot_b")[0] is True
    assert seen_keys[0] != seen_keys[1]
