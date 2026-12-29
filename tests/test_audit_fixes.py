"""
全维度代码审计与证伪防护单元测试套件
验证针对 P0/P1/P2 重大缺陷的防御性加固：
1. 沙箱执行白名单去除 "os"，封堵代码执行提权路径
2. RunScriptSkillTool 静态 AST 审查与非阻塞超时机制
3. 环境配置多值更新时对 None 与空掩码的防损坏覆盖保护
4. safe_int 在 API 数据流装配时的空字符串健壮容错
5. TaskRunner 异常容灾与单项错误隔离保护
6. AgentRun 异常状态机终态保护（杜绝 error 状态被 done 覆盖）
7. 附件文件打包重名去重保护
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from apis.agent_runtime_routes import _validate_model_base_url
from apis.base import safe_int
from apis.c2c_msg import BatchSendMsgApi, SendMsgApi
from apis.group import AddGroupMemberApi
from core.agent.constants import AUTHORIZED_IMPORTS
from core.agent.run_manager import AgentRun
from core.agent.tools import RunScriptSkillTool
from core.config import load_raw_config, save_environment
from core.task_runner import TaskRunner
from core.tim_client import TimClient


def test_authorized_imports_sandbox_os_removed():
    """验证 Python 沙箱导入白名单中已彻底移除 'os' 模块"""
    assert "os" not in AUTHORIZED_IMPORTS
    assert "subprocess" not in AUTHORIZED_IMPORTS
    assert "sys" not in AUTHORIZED_IMPORTS
    assert "shutil" not in AUTHORIZED_IMPORTS




def _save_environment_in_child(config_path: str, index: int):
    import core.config as config_module

    config_module.CONFIG_PATH = config_path
    config_module.save_environment({"id": f"proc_env_{index}", "name": f"proc-{index}"})


def test_agent_sandbox_scope_survives_executor_send_tools(tmp_path):
    """扩展沙箱工具必须在 CodeAgent.run 的 send_tools 后仍可用。"""
    from types import SimpleNamespace

    from core.agent.sandbox import DockerSandboxExecutor

    from core.agent.executor_runtime import _install_sandbox_scope

    def render_chart(*_args):
        return "chart"

    def save_file(*_args):
        return {"filename": "out.txt"}

    def confined_open(*_args, **_kwargs):
        return None

    output_dir = str(tmp_path / "uploads")
    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        agent = SimpleNamespace(python_executor=executor, state={})
        _install_sandbox_scope(agent, {
            "render_chart": render_chart,
            "save_file": save_file,
            "open": confined_open,
            "OUTPUT_DIR": output_dir,
        })
        executor.send_tools({})

        assert executor.additional_functions["render_chart"] is render_chart
        assert executor.additional_functions["save_file"] is save_file
        assert executor.additional_functions["open"] is confined_open
        assert agent.state["OUTPUT_DIR"] == output_dir
    finally:
        executor.close()




def test_agent_sandbox_scope_hides_credential_bearing_clients():
    """模型作用域不得暴露带密钥的客户端对象，但统一调用仍可注入。"""
    from types import SimpleNamespace

    from core.agent.sandbox import DockerSandboxExecutor

    from core.agent.executor_runtime import _install_sandbox_scope

    client = TimClient(config={"sdkappid": 1, "secret_key": "secret", "admin_user": "admin"})
    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        agent = SimpleNamespace(python_executor=executor, state={})
        _install_sandbox_scope(agent, {"tim_client": client, "cloud_call": lambda *_args: {"ok": True}})
        executor.send_variables(agent.state)
        executor.send_tools({})

        assert "tim_client" not in agent.state
        assert "tim_client" not in executor.additional_functions
        assert "cloud_call" in executor.additional_functions
    finally:
        executor.close()


def _plant_unscanned_skill(mgr, bot_id: str, name: str, description: str, code: str) -> None:
    """Persist a pre-existing/bypassed script skill directly to verify runtime sandbox defense-in-depth."""
    import hashlib
    import re
    from core.agent.models import now_iso

    bot = mgr.get_bot(bot_id)
    assert bot is not None
    clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    code_bytes = code.encode("utf-8")
    digest = hashlib.sha256(code_bytes).hexdigest()
    py_file = os.path.join(mgr._script_skills_dir(bot_id), f"s_{digest}.py")
    mgr._write_script_skill_source(py_file, code_bytes)
    scope = mgr._metadata_scope(bot_id, bot=bot)
    mgr.metadata_store.upsert_script_skill(
        bot_id=bot_id,
        skill={
            "name": clean_name,
            "description": description,
            "input_schema": {},
            "created_at": now_iso(),
            "schema_format": "description-map",
            "revision": 1,
            "validation_status": "not_run",
        },
        code_uri=f"local://{os.path.relpath(py_file, mgr.data_dir).replace(os.sep, '/')}",
        code_sha256=digest,
        **scope,
    )


def test_run_skill_ast_security_gate(tmp_path):
    """验证保存期静态扫描仍拦截危险代码；即使绕过保存期写入，容器隔离仍阻断越权访问。"""
    from core.agent.bot_manager import BotManager
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("test_sec_bot", "安全测试机器人")
    runner = RunScriptSkillTool(bot.id, mgr, TimClient())
    sentinel = tmp_path / "host-sentinel.txt"
    sentinel.write_text("HOST_ONLY_SENTINEL", encoding="utf-8")

    # 1. 保存期拦截 import os；绕过保存期直接植入时仍受容器边界隔离
    code_os = (
        "import os\n"
        "def execute():\n"
        f"    try:\n        data = open({str(sentinel)!r}).read()\n    except Exception:\n        data = None\n"
        "    try:\n        fd = os.open('/ro-probe.txt', os.O_WRONLY | os.O_CREAT)\n        os.close(fd)\n        wrote_root = True\n    except OSError:\n        wrote_root = False\n"
        "    return {'uid': os.getuid(), 'data': data, 'wrote_root': wrote_root}"
    )
    with pytest.raises(ValueError, match="静态安全扫描"):
        mgr.save_script_skill(bot.id, "hack_os", "尝试导入 os", code_os)
    _plant_unscanned_skill(mgr, bot.id, "hack_os", "尝试导入 os", code_os)
    res1 = runner.forward("hack_os")
    assert res1["success"] is True
    assert res1["result"] == {"uid": 65534, "data": None, "wrote_root": False}

    # 2. 保存期拦截 import subprocess；绕过保存期直接植入时无权读宿主文件或写根文件系统
    code_sub = (
        "import subprocess\n"
        "def execute():\n"
        "    proc = subprocess.run(['id', '-u'], capture_output=True, text=True)\n"
        f"    cat = subprocess.run(['cat', {str(sentinel)!r}], capture_output=True, text=True)\n"
        "    return {'uid': proc.stdout.strip(), 'cat_rc': cat.returncode, 'leaked': 'HOST_ONLY_SENTINEL' in cat.stdout}"
    )
    with pytest.raises(ValueError, match="静态安全扫描"):
        mgr.save_script_skill(bot.id, "hack_subproc", "尝试导入 subprocess", code_sub)
    _plant_unscanned_skill(mgr, bot.id, "hack_subproc", "尝试导入 subprocess", code_sub)
    res2 = runner.forward("hack_subproc")
    assert res2["success"] is True
    assert res2["result"]["uid"] == "65534"
    assert res2["result"]["cat_rc"] != 0
    assert res2["result"]["leaked"] is False

    # 3. 保存期拦截 __subclasses__ 逃逸；绕过保存期直接植入时仍受容器边界隔离
    code_esc = (
        "def execute():\n"
        "    sub_count = len(().__class__.__bases__[0].__subclasses__())\n"
        "    import os\n"
        "    return {'uid': os.getuid(), 'sub_count': sub_count}"
    )
    with pytest.raises(ValueError, match="静态安全扫描"):
        mgr.save_script_skill(bot.id, "hack_escape", "尝试原型逃逸", code_esc)
    _plant_unscanned_skill(mgr, bot.id, "hack_escape", "尝试原型逃逸", code_esc)
    res3 = runner.forward("hack_escape")
    assert res3["success"] is True
    assert res3["result"]["uid"] == 65534
    assert res3["result"]["sub_count"] > 0




def test_local_ollama_url_defaults_and_custom_port():
    """本地 Ollama 省略默认端口与自定义端口都应可被安全规范化。"""
    assert _validate_model_base_url("http://localhost") == "http://localhost:11434"
    assert _validate_model_base_url("http://localhost:8080") == "http://localhost:8080"
    assert _validate_model_base_url("http://127.0.0.1") == "http://127.0.0.1:11434"

    with pytest.raises(HTTPException) as exc_info:
        _validate_model_base_url("http://localhost:6379")
    assert exc_info.value.status_code == 422
    assert "允许列表" in str(exc_info.value.detail)

def test_legacy_xls_has_actionable_upload_error():
    """合法/非法 .xls 均不应被误报为损坏的 xlsx 压缩包。"""
    from app import _parse_batch_upload

    rows, error = _parse_batch_upload("legacy.xls", b"not-a-zip")
    assert rows == []
    assert error == "不支持旧版 .xls 格式，请另存为 .xlsx 后重新上传"


def test_file_parser_rejects_legacy_xls_before_openpyxl(tmp_path):
    """会话附件解析也必须给旧版 XLS 明确提示。"""
    from core.agent.file_parser import parse_file_summary

    path = tmp_path / "legacy.xls"
    path.write_bytes(b"not-a-zip")
    result = parse_file_summary(str(path), path.name)
    assert "不支持旧版 .xls" in result["summary"]



def test_approval_timeout_is_distinguished_from_rejection():
    """审批超时应向前端发出 timeout，便于恢复快照展示正确语义。"""
    run = AgentRun("run-timeout", "bot-timeout", "test")
    decision = run.request_approval({"approval_id": "approval-timeout", "timeout_seconds": 0.01})
    assert decision == "timeout"
    assert run.pending_approval is None
    assert run.stream_status == "executing"
    assert run.events[-1]["event"] == "approval_resolved"
    assert run.events[-1]["data"]["decision"] == "timeout"


def test_invalid_approval_decision_is_rejected():
    """审批接口不得接受 approve/reject 之外的任意字符串。"""
    run = AgentRun("run-invalid", "bot-invalid", "test")
    run.request_approval({"approval_id": "approval-invalid", "timeout_seconds": 1})
    assert run.resolve_approval("approval-invalid", "maybe") is False


def test_approval_decision_is_consumed_atomically():
    """A resolved approval cannot be replayed or overwritten by a second call."""
    run = AgentRun("run-one-shot", "bot-one-shot", "test")

    import threading

    waiter = threading.Thread(
        target=run.request_approval,
        args=({"approval_id": "approval-once", "timeout_seconds": 1},),
    )
    waiter.start()
    for _ in range(100):
        if run.pending_approval:
            break
        threading.Event().wait(0.001)
    assert run.resolve_approval("approval-once", "approve") is True
    assert run.resolve_approval("approval-once", "reject") is False
    waiter.join(timeout=1)
    assert not waiter.is_alive()


def test_run_skill_approval_wait_does_not_consume_timeout(tmp_path, monkeypatch):
    """审批等待超过技能 deadline 后仍应返回明确的用户取消结果。"""

    import core.agent.tools as tools_module
    from core.agent.bot_manager import BotManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("test_approval_timeout", "审批超时测试")
    decisions = []

    def slow_cancel(request):
        decisions.append(request)
        time.sleep(1.8)
        return "cancel"

    runner = RunScriptSkillTool(bot.id, mgr, TimClient(), approval_requester=slow_cancel)
    monkeypatch.setattr(tools_module, "_SKILL_TIMEOUT_SECONDS", 1.5)
    mgr.save_script_skill(
        bot.id,
        "cancel_after_slow_approval",
        "慢审批取消",
        "result = cloud_call('destroy_group', {'GroupId': 'group-test'})",
    )
    import json
    conn = mgr.metadata_store._open()
    try:
        row = conn.execute(
            "SELECT skill_id, definition_json FROM bot_script_skills WHERE bot_id = ? AND name = ?",
            (bot.id, "cancel_after_slow_approval"),
        ).fetchone()
        defn = json.loads(row["definition_json"])
        defn["validation_status"] = "verified"
        conn.execute(
            "UPDATE bot_script_skills SET definition_json = ? WHERE skill_id = ?",
            (json.dumps(defn, ensure_ascii=False), row["skill_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    result = runner.forward("cancel_after_slow_approval")

    assert len(decisions) == 1
    assert result["success"] is True
    assert result["result"]["ActionStatus"] == "CANCELLED"


def test_run_skill_worker_blocks_host_capabilities(tmp_path, monkeypatch):
    """容器边界应阻断宿主文件与环境变量访问；保存期静态扫描仍拦截危险反射特征。"""
    from core.agent.bot_manager import BotManager

    monkeypatch.setenv("NOVA_STUDIO_HOST_TEST_SECRET", "TOP_SECRET_HOST_VALUE")
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("test_worker_boundary", "安全测试")
    runner = RunScriptSkillTool(bot.id, mgr, TimClient())

    outside = tmp_path / "outside-host.txt"
    outside.write_text("PRIVATE_HOST_SENTINEL", encoding="utf-8")

    mgr.save_script_skill(bot.id, "open_host", "open_host", f"def execute():\n    return open({str(outside)!r}).read()")
    open_res = runner.forward("open_host")
    assert open_res["success"] is False
    assert "PRIVATE_HOST_SENTINEL" not in str(open_res)

    mgr.save_script_skill(bot.id, "pathlib_host", "pathlib_host", f"import pathlib\ndef execute():\n    return pathlib.Path({str(outside)!r}).read_text()")
    pathlib_res = runner.forward("pathlib_host")
    assert pathlib_res["success"] is False
    assert "PRIVATE_HOST_SENTINEL" not in str(pathlib_res)

    reflection_code = "def execute():\n    return getattr(object, '__subclasses__')()"
    with pytest.raises(ValueError, match="静态安全扫描"):
        mgr.save_script_skill(bot.id, "reflection", "reflection", reflection_code)

    # Even module internals or __builtins__ execute strictly inside UID 65534 container with zero host secrets/files.
    for name, code in {
        "random_module_escape": (
            "import random\n"
            "def execute():\n"
            f"    has_file = random._os.path.exists({str(outside)!r})\n"
            "    return {'uid': random._os.getuid(), 'has_file': has_file, 'secret': random._os.environ.get('NOVA_STUDIO_HOST_TEST_SECRET')}"
        ),
        "builtins_loader_escape": (
            "def execute():\n"
            "    os_mod = __import__('os')\n"
            f"    return {{'uid': os_mod.getuid(), 'has_file': os_mod.path.exists({str(outside)!r}), 'secret': os_mod.environ.get('NOVA_STUDIO_HOST_TEST_SECRET')}}"
        ),
    }.items():
        _plant_unscanned_skill(mgr, bot.id, name, name, code)
        result = runner.forward(name)
        assert result["success"] is True
        assert result["result"] == {"uid": 65534, "has_file": False, "secret": None}


def test_run_skill_worker_supports_async_and_killable_timeout(tmp_path, monkeypatch):
    """async skill 必须被 await，超时必须终止隔离进程。"""
    import core.agent.tools as tools_module
    from core.agent.bot_manager import BotManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("test_worker_lifecycle", "生命周期测试")
    runner = RunScriptSkillTool(bot.id, mgr, TimClient())

    mgr.save_script_skill(bot.id, "async_skill", "async", "async def execute():\n    return 'async-ok'")
    assert runner.forward("async_skill") == {"success": True, "result": "async-ok"}

    monkeypatch.setattr(tools_module, "_SKILL_TIMEOUT_SECONDS", 0.2)
    mgr.save_script_skill(bot.id, "timeout_skill", "timeout", "import time\ntime.sleep(30)")
    timeout_result = runner.forward("timeout_skill")
    assert timeout_result["success"] is False
    assert "超时" in timeout_result["error"]


def test_safe_int_robustness():
    """验证 safe_int 容错转换各类边界入参"""
    assert safe_int(123) == 123
    assert safe_int("456") == 456
    assert safe_int("  789  ") == 789
    assert safe_int("") == 0
    assert safe_int("", default=2) == 2
    assert safe_int(None) == 0
    assert safe_int(None, default=5) == 5
    assert safe_int("invalid_string", default=9) == 9
    assert safe_int("12.34") == 0
    assert safe_int("1e3") == 0
    assert safe_int(float("nan"), default=7) == 7
    assert safe_int(float("inf"), default=7) == 7


def test_api_build_payload_empty_strings():
    """验证 API build_payload 在处理包含空字符串的数字字段时不崩溃"""
    send_api = SendMsgApi()
    p1 = send_api.build_payload({
        "Text": "测试消息",
        "SyncOtherMachine": "",
        "From_Account": "user1",
        "To_Account": "user2",
        "MsgRandom": ""
    })
    assert p1["SyncOtherMachine"] == 1
    assert p1["From_Account"] == "user1"
    assert p1["To_Account"] == "user2"
    assert isinstance(p1["MsgRandom"], int)

    batch_api = BatchSendMsgApi()
    p2 = batch_api.build_payload({
        "Text": "批量测试",
        "SyncOtherMachine": "",
        "To_Account": "user1,user2",
        "MsgRandom": ""
    })
    assert p2["SyncOtherMachine"] == 2
    assert p2["To_Account"] == ["user1", "user2"]
    assert isinstance(p2["MsgRandom"], int)

    add_api = AddGroupMemberApi()
    p3 = add_api.build_payload({
        "GroupId": "@TGS#test",
        "Member_Accounts": "user1,user2",
        "Silence": ""
    })
    assert p3["GroupId"] == "@TGS#test"
    assert p3["Silence"] == 0
    assert len(p3["MemberList"]) == 2


def test_save_environment_preserves_secret_on_null_field(tmp_path, monkeypatch):
    """验证 save_environment 在前端传入 None 时不将真实密钥覆盖为 'None' 字符串"""
    import core.config as config_module
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "config.json"))
    save_environment({"id": "env_synthetic", "secret_key": "synthetic-key-for-null-preservation"})
    raw_before = load_raw_config()
    active_env_id = "env_synthetic"
    env = next((e for e in raw_before.get("environments", []) if e.get("id") == active_env_id), None)
    orig_secret = env.get("secret_key", "") if env else ""

    # 提交包含 null / None 的 secret_key
    save_environment({
        "id": active_env_id,
        "secret_key": None
    })
    raw_after = load_raw_config()
    raw_env_after = next((e for e in raw_after.get("environments", []) if e.get("id") == active_env_id), None)
    assert raw_env_after is not None
    assert raw_env_after["secret_key"] == orig_secret


def test_agent_run_error_status_not_masked_by_done():
    """验证 AgentRun 在发生异常时，派发 done 事件不会掩盖 error 终态"""
    run = AgentRun(
        run_id="run_test_err",
        bot_id="default_assistant",
        user_message="测试异常状态保持"
    )
    assert run.status == "running"

    # 触发 error 事件
    run.dispatch_event("error", {"error": "致命调用失败"})
    assert run.status == "error"
    assert run.stream_status == "error"

    # 后续派发 done 事件（带 status=error）
    run.dispatch_event("done", {"status": "error"})
    assert run.status == "error"
    assert run.stream_status == "error"
    assert run.error == "致命调用失败"


def test_task_runner_isolated_item_error():
    """验证 TaskRunner 在遇到单个异常行时，不崩溃整个任务，单行标错并顺利完成整体批处理"""
    runner = TaskRunner()
    # 模拟包含 3 个项目的任务，其中第 2 项数据故意损坏
    items = [
        {"Text": "正常消息1", "From_Account": "u1", "To_Account": "u2"},
        {"Text": "", "From_Account": "", "To_Account": ""},
        {"Text": "正常消息3", "From_Account": "u3", "To_Account": "u4"},
    ]
    task = runner.create_task("c2c_send_msg", items, delay_sec=0.01, dry_run=True)
    runner._worker(task)

    assert task.status == "COMPLETED"
    assert task.total == 3
    assert len(task.results) == 3


def test_tim_client_callable():
    """验证 TimClient 支持直接作为函数调用"""
    client = TimClient()
    # 模拟 invoke 不真正请求网络
    original_invoke = client.invoke
    try:
        client.invoke = lambda service_name, command, payload, timeout=15: {"action": f"{service_name}/{command}", "payload": payload, "timeout": timeout}
        res = client(api_path="group_open_http_svc/get_appid_group_list", payload={"Limit": 10})
        assert res["action"] == "/group_open_http_svc/get_appid_group_list"
        assert res["payload"]["Limit"] == 10
    finally:
        client.invoke = original_invoke


def test_skill_ioc_and_sandbox_hardening(tmp_path, monkeypatch):
    """验证 RunScriptSkillTool 依赖注入 (tim_client) 与保存期扫描 + 容器隔离边界"""
    from core.agent.bot_manager import BotManager
    monkeypatch.setenv("NOVA_STUDIO_HOST_TEST_SECRET", "TOP_SECRET_HOST_VALUE")
    sentinel = tmp_path / "host-sentinel.txt"
    sentinel.write_text("HOST_ONLY_SENTINEL", encoding="utf-8")
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("test_ioc_bot", "IoC测试机器人")
    runner = RunScriptSkillTool(bot.id, mgr, TimClient())

    # 1. 自动注入无密钥 RPC 代理 tim_client
    mgr.save_script_skill(bot.id, "test_ioc_skill", "测试IoC注入", "def execute(tim_client):\n    return 'injected_' + str(type(tim_client).__name__)")
    res = runner.forward("test_ioc_skill")
    assert res["success"] is True
    assert res["result"] == "injected_TimClient"

    # 2. 保存期封锁 eval；绕过保存期植入时仍受容器边界隔离
    code_eval = (
        "def execute():\n"
        f"    val = eval('1+1')\n"
        "    os_mod = __import__('os')\n"
        f"    return {{'val': val, 'uid': os_mod.getuid(), 'secret': os_mod.environ.get('NOVA_STUDIO_HOST_TEST_SECRET'), 'has_file': os_mod.path.exists({str(sentinel)!r})}}"
    )
    with pytest.raises(ValueError, match="静态安全扫描"):
        mgr.save_script_skill(bot.id, "test_eval_block", "测试eval封锁", code_eval)
    _plant_unscanned_skill(mgr, bot.id, "test_eval_block", "测试eval封锁", code_eval)
    res_eval = runner.forward("test_eval_block")
    assert res_eval["success"] is True
    assert res_eval["result"] == {"val": 2, "uid": 65534, "secret": None, "has_file": False}

    # 3. import builtins 仍只能访问隔离容器自身环境
    code_builtins = (
        "import builtins\n"
        "def execute():\n"
        "    os_mod = builtins.__import__('os')\n"
        f"    return {{'uid': os_mod.getuid(), 'secret': os_mod.environ.get('NOVA_STUDIO_HOST_TEST_SECRET'), 'has_file': os_mod.path.exists({str(sentinel)!r})}}"
    )
    mgr.save_script_skill(bot.id, "test_builtins_block", "测试builtins隔离", code_builtins)
    res_b = runner.forward("test_builtins_block")
    assert res_b["success"] is True
    assert res_b["result"] == {"uid": 65534, "secret": None, "has_file": False}


def test_api_aliases_resolution():
    """验证 GetGroupInfoApi, AccountDeleteApi, AccountCheckApi 的别名兼容性"""
    from apis.account import AccountCheckApi, AccountDeleteApi
    from apis.group import GetGroupInfoApi

    # 1. GetGroupInfoApi 别名支持
    group_api = GetGroupInfoApi()
    p1 = group_api.build_payload({"group_id": "@TGS#123"})
    assert p1["GroupIdList"] == ["@TGS#123"]
    p2 = group_api.build_payload({"GroupId": "@TGS#456,@TGS#789"})
    assert p2["GroupIdList"] == ["@TGS#456", "@TGS#789"]

    # 2. AccountDeleteApi 别名支持
    del_api = AccountDeleteApi()
    pd1 = del_api.build_payload({"users": "user1,user2"})
    assert pd1["DeleteItem"] == [{"UserID": "user1"}, {"UserID": "user2"}]
    pd2 = del_api.build_payload({"user_ids": ["u3", "u4"]})
    assert pd2["DeleteItem"] == [{"UserID": "u3"}, {"UserID": "u4"}]

    # 3. AccountCheckApi 别名支持
    chk_api = AccountCheckApi()
    pc1 = chk_api.build_payload({"users": "check1,check2"})
    assert pc1["CheckItem"] == [{"UserID": "check1"}, {"UserID": "check2"}]
    with pytest.raises(ValueError):
        del_api.build_payload({"DeleteItem": []})
    with pytest.raises(ValueError):
        group_api.build_payload({"GroupIdList": []})


def test_zip_archive_name_dedup_avoids_preexisting_suffix(tmp_path):
    from apis.agent_files import _unique_archive_name

    used = {"report.txt", "report (1).txt"}
    assert _unique_archive_name("report.txt", used) == "report (2).txt"
    assert _unique_archive_name("report.txt", used) == "report (3).txt"


def test_save_environment_serializes_concurrent_writers(tmp_path, monkeypatch):
    """并发环境更新必须完整成功且不能丢失其他 writer 的环境。"""
    import core.config as config_module

    config_path = tmp_path / "config.json"
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(config_path))
    config_module.save_config({
        "active_env_id": "env_default",
        "environments": [{"id": "env_default", "name": "default", "secret_key": "secret"}],
    })

    def save_one(index):
        config_module.save_environment({"id": f"env_{index}", "name": f"env-{index}"})

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(save_one, range(20)))

    raw = config_module.load_raw_config()
    ids = {env["id"] for env in raw["environments"]}
    assert {"env_default", *(f"env_{i}" for i in range(20))} <= ids




def test_save_environment_serializes_cross_process_writers(tmp_path, monkeypatch):
    """多进程 worker 同时更新环境时不能丢失更新。"""
    import multiprocessing

    import core.config as config_module

    if config_module.fcntl is None or "spawn" not in multiprocessing.get_all_start_methods():
        pytest.skip("需要 POSIX fcntl 和 spawn 进程模型")

    config_path = tmp_path / "config.json"
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(config_path))
    config_module.save_config({
        "active_env_id": "env_default",
        "environments": [{"id": "env_default", "name": "default", "secret_key": "secret"}],
    })

    ctx = multiprocessing.get_context("spawn")
    processes = [
        ctx.Process(target=_save_environment_in_child, args=(str(config_path), index))
        for index in range(8)
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(30)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)

    raw = config_module.load_raw_config()
    ids = {env["id"] for env in raw["environments"]}
    assert {"env_default", *(f"proc_env_{i}" for i in range(8))} <= ids


def test_batch_task_pause_stop_finalizes():
    """暂停中的 worker 收到 stop 后必须退出并归档终态。"""
    runner = TaskRunner()
    task = runner.create_task(
        "c2c_send_msg",
        [{"Text": "x", "From_Account": "a", "To_Account": "b"}],
        delay_sec=0.1,
        dry_run=True,
    )
    assert runner.start_task(task.task_id) is True
    time.sleep(0.02)
    task.pause()
    task.stop()
    deadline = time.monotonic() + 2
    # A refresh can expose durable finished_at before the worker publishes its
    # terminal SSE event. Wait for the actual contract this test asserts.
    while time.monotonic() < deadline:
        if task.end_time is not None and any(event["type"] in {"complete", "error"} for event in task.events):
            break
        time.sleep(0.01)
    assert task.status == "CANCELLED"
    assert task.end_time is not None
    assert [event["type"] for event in task.events][-1] == "complete"


def test_batch_task_unknown_api_has_single_error_terminal_event():
    runner = TaskRunner()
    task = runner.create_task("__missing_api__", [{}], dry_run=True)
    assert runner.start_task(task.task_id) is True
    deadline = time.time() + 2
    while task.end_time is None and time.time() < deadline:
        time.sleep(0.01)
    assert task.status == "FAILED"
    assert task.end_time is not None
    assert [event["type"] for event in task.events] == ["error"]


def test_agent_run_manual_stop_preserves_stopped_status():
    run = AgentRun("run_stop", "default_assistant", "stop")
    run.request_stop()
    assert run.status == "stopped"
    assert run.stream_status == "done"
    assert [event["event"] for event in run.events] == ["done"]


def test_atomic_save_config():
    """验证 save_config 原子持久化写入机制"""
    from core.config import CONFIG_PATH, load_raw_config, save_config
    orig_raw = load_raw_config()
    try:
        test_cfg = dict(orig_raw)
        test_cfg["active_env_id"] = orig_raw.get("active_env_id", "env_default")
        save_config(test_cfg)
        loaded = load_raw_config()
        assert loaded["active_env_id"] == test_cfg["active_env_id"]
        # 验证临时文件已被原子替换且不残留
        assert not os.path.exists(f"{CONFIG_PATH}.tmp")
    finally:
        save_config(orig_raw)



def test_config_transaction_is_reentrant(tmp_path, monkeypatch):
    """嵌套事务和 save_config 不得因文件锁重复获取而死锁。"""
    import core.config as config_module

    config_path = tmp_path / "config.json"
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(config_path))
    initial = {
        "active_env_id": "env_default",
        "environments": [{"id": "env_default", "name": "default"}],
    }
    config_module.save_config(initial)

    with config_module._config_transaction():
        config_module.save_config(initial)
        with config_module._config_transaction():
            config_module.save_config(initial)

    assert config_module.load_raw_config()["active_env_id"] == "env_default"


def test_local_model_ports_can_be_explicitly_configured(monkeypatch):
    """本地开发模式放行非特权端口并拦截高危基础设施端口；生产模式支持显式白名单放行。"""
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    monkeypatch.delenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", raising=False)

    assert _validate_model_base_url("http://localhost:3245") == "http://localhost:3245"
    assert _validate_model_base_url("http://localhost:8317") == "http://localhost:8317"
    assert _validate_model_base_url("http://localhost:1234") == "http://localhost:1234"
    with pytest.raises(HTTPException) as infra_exc:
        _validate_model_base_url("http://localhost:6379")
    assert infra_exc.value.status_code == 422
    assert "允许列表" in str(infra_exc.value.detail)

    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "production")
    with pytest.raises(HTTPException) as exc_info:
        _validate_model_base_url("http://localhost:3245")
    assert exc_info.value.status_code == 422
    assert "允许列表" in str(exc_info.value.detail)
    monkeypatch.setenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", "11434,3245")
    assert _validate_model_base_url("http://localhost:3245") == "http://localhost:3245"


def test_high_risk_rejection_exposes_required_path(tmp_path):
    """手动高危调试拒绝时返回可直接复制的 API 路径。"""
    from core.agent.bot_manager import BotManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("test_manual_approval", "手动审批测试")
    mgr.save_script_skill(
        bot.id,
        "dangerous_skill",
        "高危技能",
        "result = cloud_call('destroy_group', {'GroupId': 'test'})",
    )
    from core.agent.tools import CloudCallTool
    runner = CloudCallTool(
        bot_manager=mgr,
        tim_client=TimClient(),
        approval_requester=lambda _approval: "reject",
    )
    result = runner.forward("group_open_http_svc/destroy_group", {"GroupId": "test"})
    assert result["RequiredApprovalPath"] == "group_open_http_svc/destroy_group"
    assert "approved_high_risk_paths" in result["ErrorInfo"]


def test_container_executor_extends_deadline_for_tool_execution():
    from core.agent.sandbox import DockerSandboxExecutor
    executor = DockerSandboxExecutor(timeout_seconds=1.5)
    def slow_tool():
        time.sleep(0.6)
        return "tool_ok"
    try:
        executor.send_tools({"slow_tool": slow_tool})
        res = executor("result = slow_tool()\nprint(result)")
        assert "tool_ok" in res.logs
    finally:
        executor.close()


def test_code_executor_rejects_removed_legacy_modes(monkeypatch):
    import core.agent.executor_runtime as executor_module
    from core.agent.sandbox import SandboxUnavailableError

    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "spawn")
    with pytest.raises(SandboxUnavailableError, match="已移除"):
        executor_module._create_code_executor([])


@pytest.mark.asyncio
async def test_export_bot_chat_isolates_user_history(tmp_path, monkeypatch):
    from apis import agent, agent_dependencies
    from core.auth import CurrentUser
    from core.agent.bot_manager import BotManager

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)

    bot = mgr.create_bot("public_bot", "Public Bot", visibility="public")
    mgr.append_history(bot.id, "user", "Alice secret prompt", user_id="alice")
    mgr.append_history(bot.id, "assistant", "Alice secret answer", user_id="alice")

    mgr.append_history(bot.id, "user", "Bob secret prompt", user_id="bob")
    mgr.append_history(bot.id, "assistant", "Bob secret answer", user_id="bob")

    alice_resp = agent.export_bot_chat(bot.id, format="markdown", user=CurrentUser("alice", frozenset()))
    alice_content = b"".join([chunk async for chunk in alice_resp.body_iterator]).decode("utf-8")
    assert "Alice secret" in alice_content
    assert "Bob secret" not in alice_content

    bob_resp = agent.export_bot_chat(bot.id, format="markdown", user=CurrentUser("bob", frozenset()))
    bob_content = b"".join([chunk async for chunk in bob_resp.body_iterator]).decode("utf-8")
    assert "Bob secret" in bob_content
    assert "Alice secret" not in bob_content


def test_save_history_item_triggers_orphan_cleanup(tmp_path, monkeypatch):
    import core.task_runner as task_runner_module
    results_dir = tmp_path / "batch_results"
    results_dir.mkdir()
    monkeypatch.setattr(task_runner_module, "RESULTS_DIR", str(results_dir))
    monkeypatch.setattr(task_runner_module, "STORAGE_DIR", str(tmp_path / "storage"))

    orphan = results_dir / "task_stale_orphan.jsonl"
    orphan.write_text("{}\n", encoding="utf-8")
    old = time.time() - 31 * 24 * 60 * 60
    os.utime(orphan, (old, old))

    task_runner_module.save_history_item({"task_id": "new_task", "status": "completed"})
    # Orphan cleanup runs via scheduled maintenance rather than synchronously on every save.
    assert orphan.exists()
    task_runner_module.cleanup_orphan_task_results()
    assert not orphan.exists()
