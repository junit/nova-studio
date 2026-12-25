from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from contextlib import suppress
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.agent.executor_runtime import _install_sandbox_scope
from core.agent.tools import (
    CallAgentTool,
    CloudCallTool,
    CreateBotTool,
    DeleteMemoryTool,
    EnhancePromptTool,
    ListAgentsTool,
    ListScriptSkillsTool,
    ReadFileTool,
    RecallMemoryTool,
    RunScriptSkillTool,
    SaveMemoryTool,
    SaveScriptSkillTool,
    SearchKnowledgeTool,
    _validate_skill_ast,
    build_sandbox_scope,
)
from core.agent.risk import is_high_risk_api, matching_confirmation_paths
from core.runtime_context import runtime_is_operator
from core.tim_client import TimClient


def test_model_scope_does_not_contain_raw_clients():
    client = TimClient(config={"sdkappid": 1, "secret_key": "secret"})
    scope = build_sandbox_scope(
        CloudCallTool(),
        cloud_client=SimpleNamespace(config={"tc_secret_key": "secret"}),
        tim_client=client,
    )
    assert "cloud_client" not in scope
    assert "tim_client" not in scope
    assert callable(scope["cloud_call"])

    from core.agent.sandbox import DockerSandboxExecutor

    agent = SimpleNamespace(python_executor=DockerSandboxExecutor(timeout_seconds=5.0), state={})
    _install_sandbox_scope(agent, {"tim_client": client, "cloud_call": lambda *_args: {"ok": True}})
    assert "tim_client" not in agent.state


def test_tool_instances_do_not_expose_credential_dependencies():
    """Tool objects run on the host and enter containers only as RPC proxies."""
    cloud = SimpleNamespace(config={"tc_secret_id": "redacted", "tc_secret_key": "redacted"})
    tim = TimClient(config={"sdkappid": 1, "secret_key": "redacted"})
    tool = CloudCallTool(cloud_client=cloud, tim_client=tim)

    assert not hasattr(tool, "cloud_client")
    assert not hasattr(tool, "tim_client")
    assert not hasattr(tool, "approval_requester")
    assert not hasattr(tool, "bot_manager")

    skill_tool = RunScriptSkillTool("bot", object(), tim, cloud_client=cloud)
    assert not hasattr(skill_tool, "cloud_client")
    assert not hasattr(skill_tool, "tim_client")

    from core.agent.sandbox import DockerSandboxExecutor

    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        executor.send_tools({"cloud_call": tool})
        with pytest.raises(Exception, match="AttributeError|cloud_client"):
            executor("cloud_call.cloud_client.config")
    finally:
        executor.close()


def test_container_executor_terminates_timed_out_code_and_preserves_state_boundary():
    """Timed-out container is killed immediately and replaced cleanly on next step."""
    import time

    from core.agent.sandbox import DockerSandboxExecutor, ExecutionTimeoutError

    executor = DockerSandboxExecutor(timeout_seconds=0.8)
    try:
        executor.send_tools({})
        started = time.monotonic()
        with pytest.raises(ExecutionTimeoutError):
            executor('import time\ntime.sleep(3.0)\nlate_marker = "mutated"')
        elapsed = time.monotonic() - started
        assert elapsed < 3.0
        assert executor._process is None
        assert "late_marker" not in executor.state

        executor.send_tools({})
        result = executor("print(2 + 3)")
        assert result.logs.strip() == "5"
    finally:
        executor.close()


def test_container_executor_routes_approval_to_parent_without_early_rejection():
    import time

    from core.agent.sandbox import DockerSandboxExecutor

    seen: list[dict] = []
    executor = DockerSandboxExecutor(timeout_seconds=2.0)

    def approve(request):
        time.sleep(0.5)
        seen.append(request)
        return "approve"

    executor.additional_functions["ask_for_approval"] = executor.approval_requester(approve)
    try:
        executor.send_tools({})
        result = executor("print(ask_for_approval({'approval_id': 'approval-1'}))\nimport time\ntime.sleep(0.05)")
        assert result.logs.strip() == "approve"
        assert seen == [{"approval_id": "approval-1"}]
    finally:
        executor.close()


def test_container_executor_forwards_nested_orchestration_events():
    from core.agent.sandbox import DockerSandboxExecutor

    records: list[dict] = []
    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    executor.additional_functions["record_event"] = executor.orchestration_recorder(records.append)
    try:
        executor.send_tools({})
        executor("record_event({'target_bot_id': 'bot-2'})")
        assert records == [{"target_bot_id": "bot-2"}]
    finally:
        executor.close()


def test_container_executor_dispatches_parent_capabilities_without_pickling_tools():
    from core.agent.sandbox import DockerSandboxExecutor

    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    seen: list[dict] = []
    executor.additional_functions["ask_for_approval"] = executor.approval_requester(
        lambda request: seen.append(request) or "approve"
    )
    try:
        executor.send_tools({"echo": lambda value: {"value": value}})
        result = executor(
            "print(echo(7)['value'])\n"
            "print(ask_for_approval({'approval_id': 'rpc-1'}))"
        )
        assert result.logs.splitlines() == ["7", "approve"]
        assert seen == [{"approval_id": "rpc-1"}]
    finally:
        executor.close()


@pytest.mark.parametrize("legacy_mode", ["fork", "spawn", "nsjail", "local", "inprocess", "unknown"])
def test_executor_selection_fails_closed_for_legacy_and_unknown_modes(monkeypatch, legacy_mode):
    import core.agent.executor_runtime as executor_module
    from core.agent.sandbox import SandboxUnavailableError

    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", legacy_mode)
    with pytest.raises(SandboxUnavailableError):
        executor_module._create_code_executor([])


def test_docker_sandbox_backend_selection(monkeypatch):
    import core.agent.executor_runtime as executor_module
    from core.agent.sandbox import DockerSandboxExecutor

    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "docker")
    executor = executor_module._create_code_executor([])
    try:
        assert isinstance(executor, DockerSandboxExecutor)
    finally:
        executor.close()


def test_remote_sandbox_backend_selection(monkeypatch):
    import core.agent.executor_runtime as executor_module
    from core.agent.sandbox import RemoteSandboxExecutor

    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "remote")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_REMOTE_URL", "ws://127.0.0.1:9999/v1/sandbox/sessions")
    executor = executor_module._create_code_executor([])
    try:
        assert isinstance(executor, RemoteSandboxExecutor)
    finally:
        executor.close()


def test_container_rpc_proxies_do_not_expose_transport_internals():
    from core.agent.sandbox.worker import RpcFunctionProxy, RpcToolProxy

    class FakeChannel:
        def call(self, kind, name, args, kwargs):
            return {"kind": kind, "name": name, "args": args, "kwargs": kwargs}

    tool = RpcToolProxy(FakeChannel(), "cloud_call")
    assert tool("live/Describe", {})["name"] == "cloud_call"
    with pytest.raises(AttributeError):
        _ = tool._channel

    function = RpcFunctionProxy(FakeChannel(), "save_file")
    assert function("report.csv")["kind"] == "function_call"
    with pytest.raises(AttributeError):
        _ = function._channel


def test_agent_run_stop_invokes_process_executor_terminator():
    from core.agent.run_manager import AgentRun

    run = AgentRun("run-stop", "bot-stop", "stop test")
    terminated: list[bool] = []
    run.set_execution_terminator(lambda: terminated.append(True))
    run.request_stop()
    assert terminated == [True]
    assert run.status == "stopped"


def test_all_stateful_tools_hide_manager_engine_and_recursion_state():
    """Tools must expose capabilities only through RPC proxies inside the container."""
    from core.agent.sandbox import DockerSandboxExecutor

    manager = SimpleNamespace()
    engine = SimpleNamespace(
        cloud_client=SimpleNamespace(config={"tc_secret_key": "redacted-cloud"}),
        tim_client=SimpleNamespace(config={"secret_key": "redacted-tim"}),
    )
    tools = {
        "enhance_self_prompt": EnhancePromptTool("bot", manager),
        "save_memory": SaveMemoryTool("bot", manager),
        "recall_memory": RecallMemoryTool("bot", manager),
        "delete_memory": DeleteMemoryTool("bot", manager),
        "save_script_skill": SaveScriptSkillTool("bot", manager),
        "list_script_skills": ListScriptSkillsTool("bot", manager),
        "create_bot": CreateBotTool(manager),
        "list_agents": ListAgentsTool(manager),
        "call_agent": CallAgentTool("bot", manager, engine=engine, call_chain=["bot", "child"]),
        "read_file": ReadFileTool("bot", manager),
        "search_knowledge": SearchKnowledgeTool("bot", rag_mgr=SimpleNamespace()),
        "run_script_skill": RunScriptSkillTool("bot", manager, TimClient(), cloud_client=engine.cloud_client),
    }

    for tool in tools.values():
        assert not hasattr(tool, "bot_manager")
    for name in ("enhance_self_prompt", "save_memory", "recall_memory", "delete_memory", "save_script_skill", "list_script_skills", "call_agent", "read_file", "search_knowledge", "run_script_skill"):
        assert not hasattr(tools[name], "bot_id")
    assert not hasattr(tools["call_agent"], "engine")
    assert not hasattr(tools["call_agent"], "call_chain")

    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        executor.send_tools(tools)
        probes = (
            ("call_agent.engine.cloud_client.config", "engine"),
            ("read_file.bot_manager.get_llm_config()", "bot_manager"),
            ("call_agent.call_chain.clear()", "call_chain"),
            ("call_agent.call_chain.append('forged')", "call_chain"),
        )
        for code, marker in probes:
            with pytest.raises(Exception, match=marker):
                executor(code)
    finally:
        executor.close()


def test_executor_transport_does_not_unpickle_messages(tmp_path):
    import pickle

    from core.agent.executor_transport import decode_message

    marker = tmp_path / "pickle-executed"

    class Evil:
        def __reduce__(self):
            return (open, (str(marker), "w"))

    payload = pickle.dumps(Evil())
    with pytest.raises(Exception):
        decode_message(payload, 8 * 1024 * 1024)
    assert not marker.exists()


def test_high_risk_alias_is_approved_after_registry_resolution():
    class FakeCloudClient:
        def __init__(self):
            self.calls = []

        def invoke_api(self, meta, payload):
            self.calls.append(meta.command)
            return {"ActionStatus": "OK"}

    approvals = []
    fake = FakeCloudClient()
    tool = CloudCallTool(
        cloud_client=fake,
        approval_requester=lambda request: (approvals.append(request), "approve")[1],
    )
    token = runtime_is_operator.set(True)
    try:
        result = tool.forward("tim_1624", {"GroupId": "@TGS#test"})
    finally:
        runtime_is_operator.reset(token)
    assert result["ActionStatus"] == "OK"
    assert fake.calls == ["destroy_group"]
    assert approvals and approvals[0]["canonical_action"] == "destroy_group"


def test_workbench_high_risk_alias_requires_confirmation(monkeypatch):
    import app as app_module

    meta = SimpleNamespace(
        api_id="group_destroy",
        command="destroy_group",
        action="destroy_group",
        name="解散群组",
        full_command="v4/group_open_http_svc/destroy_group",
        service_name="group_open_http_svc",
        build_payload=lambda payload: payload,
    )
    monkeypatch.setattr(app_module.registry, "get_api", lambda _name: meta)
    req = app_module.ApiInvokeRequest(payload={}, dry_run=False)
    with pytest.raises(HTTPException) as exc_info:
        app_module.invoke_single_api("tim_1624", req, app_module.CurrentUser("op", frozenset({"operator"})))
    assert exc_info.value.status_code == 428


def test_high_risk_confirmation_cannot_be_scoped_to_entire_service():
    """A service label must not approve every destructive action in it."""
    meta = SimpleNamespace(
        api_id="live_DeleteLiveDomain",
        command="DeleteLiveDomain",
        action="DeleteLiveDomain",
        name="DeleteLiveDomain",
        full_command="v4/live/DeleteLiveDomain",
        service_name="live",
    )
    identities = matching_confirmation_paths("DeleteLiveDomain", meta)
    assert "live" not in identities
    assert "live/deletelivedomain" in identities
    assert "v4/live/deletelivedomain" in identities


@pytest.mark.parametrize(
    "command",
    [
        "DeleteLiveDomain",
        "DeleteLiveTranscodeTemplate",
        "clear_group_msg",
        "group_msg_recall",
        "admin_msgwithdraw",
        "kick",
        "friend_delete_all",
        "destroy_official_account",
    ],
)
def test_destructive_catalog_commands_require_approval(command: str):
    meta = SimpleNamespace(
        api_id=f"live_{command}",
        command=command,
        action=command,
        name=command,
        service_name="live",
    )
    assert is_high_risk_api(meta.api_id, meta)


def test_unknown_destructive_action_fails_closed_for_agent_call():
    class FakeTc3:
        def __init__(self):
            self.calls = []

        def invoke(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return {"ActionStatus": "OK"}

    class FakeCloud:
        def __init__(self):
            self.tc3_client = FakeTc3()

    cloud = FakeCloud()
    tool = CloudCallTool(
        cloud_client=cloud,
        approval_requester=None,
    )
    token = runtime_is_operator.set(True)
    try:
        result = tool.forward("DeleteFutureLiveDomain", {"DomainName": "victim.example"})
    finally:
        runtime_is_operator.reset(token)
    assert result["ActionStatus"] == "CANCELLED"
    assert cloud.tc3_client.calls == []


def test_unknown_destructive_action_cannot_use_approved_fallback():
    """An approval callback cannot authorize an unregistered destructive path."""
    class FakeTc3:
        def __init__(self):
            self.calls = []

        def invoke(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return {"ActionStatus": "OK"}

    class FakeCloud:
        def __init__(self):
            self.tc3_client = FakeTc3()

    cloud = FakeCloud()
    tool = CloudCallTool(
        cloud_client=cloud,
        approval_requester=lambda _request: "approve",
    )
    token = runtime_is_operator.set(True)
    try:
        result = tool.forward("DeleteFutureLiveDomain", {"DomainName": "victim.example"})
    finally:
        runtime_is_operator.reset(token)
    assert result["ActionStatus"] == "CANCELLED"
    assert cloud.tc3_client.calls == []


def test_batch_json_rejects_scalar_rows():
    from app import _parse_batch_upload

    rows, error = _parse_batch_upload("rows.json", b"[1, 2]")
    assert rows == []
    assert error and "对象" in error



def test_linux_production_rejects_legacy_unconfined_spawn_env(monkeypatch):
    import core.agent.executor_runtime as executor_module
    from core.agent.sandbox import SandboxUnavailableError

    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "production")
    monkeypatch.setenv("NOVA_STUDIO_CODE_EXECUTOR_MODE", "fork")
    monkeypatch.setenv("NOVA_STUDIO_ALLOW_UNCONFINED_CODE_EXECUTOR", "true")
    with pytest.raises(SandboxUnavailableError, match="已移除"):
        executor_module._create_code_executor([])


def test_readonly_bandwidth_and_unban_apis_are_not_misclassified_as_high_risk():
    from core.registry import registry

    safe_names = [
        "live_DescribePushBandwidthAndFluxList",
        "live_DescribeBillBandwidthAndFluxList",
        "live_DescribeAreaBillBandwidthAndFluxList",
        "live_DescribeDeliverBandwidthList",
        "v4/group_open_http_svc/get_group_ban_member",
        "v4/group_open_http_svc/unban_group_member",
        "v4/im_cos_msg/allow_banned_object",
    ]
    for name in safe_names:
        meta = registry.get_api(name)
        assert is_high_risk_api(name, meta) is False, f"{name} should not require high-risk approval"

    # Synthetic camelCase read-only query mentioning Bandwidth must also remain safe.
    synthetic_query = SimpleNamespace(
        api_id="live_DescribeCustomBandwidthStats",
        command="DescribeCustomBandwidthStats",
        action="DescribeCustomBandwidthStats",
        service_name="live",
    )
    assert is_high_risk_api(synthetic_query.api_id, synthetic_query) is False

    # Actual destructive/banning endpoints remain high risk.
    for risky in (
        "v4/group_open_http_svc/ban_group_member",
        "live_DropLiveStream",
        "live_ForbidLiveStream",
        "v4/openim/admin_msgwithdraw",
    ):
        meta = registry.get_api(risky)
        assert is_high_risk_api(risky, meta) is True, f"{risky} must remain high-risk"
