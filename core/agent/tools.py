"""
智能体工具集定义：TIM 166 API 工具、提示词自我强化、记忆持久化、技能自沉淀与执行
"""

from __future__ import annotations

import ast
import json
import os
import re
import time
from contextlib import suppress
from typing import Any

from .tool_base import BaseTool as Tool

from ..runtime_context import (
    runtime_auth_scope,
    runtime_is_admin,
    runtime_is_operator,
    runtime_tool_call_id,
    runtime_user_id,
)
from ..tim_client import TimClient
from .bot_manager import BotIdConflict, BotManager, ResourceQuotaExceeded
from .permission_policy import is_approval_granted
from .sandbox import (
    SANDBOX_PREINSTALLED_PACKAGES,
    SandboxUnavailableError,
    create_sandbox_executor,
)
from .tool_cloud import (
    CloudCallTool,
    CloudCommonSpecsTool,
    CloudGetDocTool,
    CloudPreviewTool,
    CloudSearchApisTool,
    build_sandbox_scope,
)
from .tool_memory import (
    DeleteLearnedGuidelineTool,
    DeleteMemoryTool,
    EnhancePromptTool,
    ListLearnedGuidelinesTool,
    RecallMemoryTool,
    ReplaceLearnedGuidelineTool,
    SaveMemoryTool,
    SearchSessionsTool,
)
from .tool_runtime import (
    _TOOL_DEPS,
    _clear_tool_dep,
    _get_tool_dep,
    _register_tool_deps,
)
from .tool_table import QueryTableTool

DEFAULT_READ_FILE_CHARS = 4_000
MAX_READ_FILE_CHARS = 100_000

__all__ = [
    "_TOOL_DEPS",
    "_clear_tool_dep",
    "_get_tool_dep",
    "_register_tool_deps",
    "AskUserTool",
    "CallAgentTool",
    "CloudCallTool",
    "CloudCommonSpecsTool",
    "CloudGetDocTool",
    "CloudPreviewTool",
    "CloudSearchApisTool",
    "CreateBotTool",
    "DeleteLearnedGuidelineTool",
    "DeleteMemoryTool",
    "DeleteScriptSkillTool",
    "EnhancePromptTool",
    "ListAgentsTool",
    "ManageSubagentsTool",
    "ListFilesTool",
    "RequestSecureFormTool",
    "ListLearnedGuidelinesTool",
    "ListScriptSkillsTool",
    "MAX_READ_FILE_CHARS",
    "MAX_SKILL_CODE_BYTES",
    "PythonScriptRunner",
    "QueryTableTool",
    "ReadFileTool",
    "ReadScriptSkillTool",
    "RecallMemoryTool",
    "ReplaceLearnedGuidelineTool",
    "RunScriptSkillTool",
    "SaveMemoryTool",
    "SaveScriptSkillTool",
    "ScriptSkillRunner",
    "SearchKnowledgeTool",
    "SearchSessionsTool",
    "_SKILL_TIMEOUT_SECONDS",
    "_validate_skill_ast",
    "build_bot_tools",
    "build_sandbox_scope",
]

class SaveScriptSkillTool(Tool):
    name = "save_script_skill"
    mutates_state = True
    description = "将当前用户的 Python 脚本保存为脚本技能。保存会做静态检查，不代表业务验证通过；编辑时必须提供 expected_revision。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称，纯字母数字下划线，如 'batch_mute_group_members'"
        },
        "description": {
            "type": "string",
            "description": "技能的功能描述"
        },
        "python_code": {
            "type": "string",
            "description": "完整的 Python 脚本代码。脚本中可定义 def execute(tim_client, **kwargs) 函数或直接执行逻辑"
        },
        "input_schema": {
            "type": "object",
            "description": "技能入参对象；description-map 为说明字典，json-schema-2020-12 为强校验 JSON Schema。",
            "nullable": True
        },
        "schema_format": {
            "type": "string", "description": "description-map 或 json-schema-2020-12", "nullable": True,
        },
        "expected_revision": {
            "type": "integer", "description": "创建为 0；编辑为读取到的当前版本", "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def _can_edit_definition(self) -> bool:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        return bool(bot and bot_manager.can_access_bot(bot))

    def forward(self, name: str, description: str, python_code: str, input_schema: dict | None = None, schema_format: str | None = None, expected_revision: int | None = None) -> str:
        from ..runtime_context import is_read_only_mode, is_untrusted_web_tainted

        if is_read_only_mode():
            return "❌ 当前会话处于「只读安全模式」，已禁止保存脚本技能"
        if is_untrusted_web_tainted():
            approval_requester = _get_tool_dep(self, "approval_requester", None)
            if not callable(approval_requester):
                return (
                    "❌ 当前上下文包含未受信网页内容，已阻止静默保存脚本技能；"
                    "请在新对话中由用户明确确认后再保存。"
                )
            import uuid as _uuid

            decision = approval_requester(
                {
                    "approval_id": f"appr_{_uuid.uuid4().hex}",
                    "kind": "tainted_skill_save",
                    "api_path": "skill:save_script_skill",
                    "target_summary": [f"{name}: {str(description or '')[:120]}"],
                    "warning": "检测到未受信网页内容尝试保存脚本技能，请核对代码安全后再放行。",
                }
            )
            if not is_approval_granted(decision):
                return "❌ 未获人工批准，已阻止在未受信网页上下文下保存脚本技能"
        if not self._can_edit_definition():
            return "❌ 无权修改该智能体中的个人技能"
        if len(python_code.encode("utf-8")) > MAX_SKILL_CODE_BYTES:
            return "❌ 技能代码超过 64 KiB 限制"
        try:
            _validate_skill_ast(python_code)
        except (SyntaxError, ValueError) as exc:
            return f"❌ 技能代码预检失败: {exc}"
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        from .skill_security_scan import format_scan_report, scan_script_skill

        report = scan_script_skill(
            python_code,
            high_risk_keywords=bot_manager.get_high_risk_keywords() if bot_manager else None,
        )
        if report.verdict == "dangerous":
            return f"❌ 技能代码未通过静态安全扫描：{format_scan_report(report)}"
        try:
            skill = bot_manager.save_script_skill(bot_id, name, description, python_code, input_schema, schema_format=schema_format or "description-map", expected_revision=0 if expected_revision is None else expected_revision)
        except ValueError as exc:
            return f"❌ 技能保存失败: {exc}"
        if report.verdict == "caution":
            return (
                f"⚠️ 技能 [{skill.name}] 已保存，但因包含高危云操作已被标记为 pending_review（{report.summary}）。"
                "请管理员在审核面板复核后再正式启用。"
            )
        return f"⚡ 技能 [{skill.name}] 已成功保存到当前智能体的专属技能库！后续可通过 run_script_skill('{skill.name}') 直接调用。"


class ListScriptSkillsTool(Tool):
    name = "list_script_skills"
    concurrent_safe = True
    description = "查看当前智能体已沉淀的所有技能列表及入参规范。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skills = bot_manager.list_script_skills(bot_id)
        return [
            {
                "name": s.name,
                "description": s.description,
                "input_schema": s.input_schema,
                "schema_format": s.schema_format,
                "revision": s.revision,
                "validation_status": s.validation_status,
                "created_at": s.created_at
            }
            for s in skills
        ]


class ReadScriptSkillTool(Tool):
    name = "read_script_skill"
    concurrent_safe = True
    description = "读取当前智能体指定脚本技能的完整源码、入参规范和当前 revision，编辑前应先读取以避免盲目覆盖。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称，例如 'batch_mute_group_members'",
        }
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, name: str) -> dict:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skill = bot_manager.get_script_skill(bot_id, name)
        if skill is None:
            return {"success": False, "error": f"未找到脚本技能 [{name}]"}
        if skill.integrity_status != "verified":
            return {
                "success": False,
                "name": skill.name,
                "revision": skill.revision,
                "error": skill.integrity_error or "技能源码完整性校验失败",
            }
        return {
            "success": True,
            "name": skill.name,
            "description": skill.description,
            "python_code": skill.code,
            "input_schema": skill.input_schema,
            "schema_format": skill.schema_format,
            "revision": skill.revision,
            "validation_status": skill.validation_status,
            "created_at": skill.created_at,
            "integrity_status": skill.integrity_status,
        }


class DeleteScriptSkillTool(Tool):
    name = "delete_script_skill"
    mutates_state = True
    description = "删除当前智能体的脚本技能。先用 read_script_skill 读取当前 revision，再提交 expected_revision，避免误删并发更新后的技能。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称",
        },
        "expected_revision": {
            "type": "integer",
            "description": "read_script_skill 返回的当前 revision",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, name: str, expected_revision: int | None = None) -> dict:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return {"success": False, "error": "当前会话处于「只读安全模式」，已禁止删除脚本技能"}
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        skill = bot_manager.get_script_skill(bot_id, name)
        if skill is None:
            return {"success": False, "error": f"未找到脚本技能 [{name}]"}
        if expected_revision is None:
            return {
                "success": False,
                "requires_revision": True,
                "name": skill.name,
                "revision": skill.revision,
                "message": "请先确认该技能当前 revision，再提交 expected_revision",
            }
        try:
            removed = bot_manager.delete_script_skill(
                bot_id,
                name,
                expected_revision=expected_revision,
            )
        except ValueError as exc:
            return {"success": False, "error": str(exc), "name": skill.name}
        return {
            "success": removed,
            "name": skill.name,
            "revision": skill.revision,
            "message": "技能已删除" if removed else "技能未找到",
        }

_SKILL_TIMEOUT_SECONDS = 25.0
MAX_SKILL_CODE_BYTES = 64 * 1024
_SKILL_PACKAGES = SANDBOX_PREINSTALLED_PACKAGES


def _validate_skill_ast(code: str) -> None:
    """Syntax-check script skill code (isolation is enforced by the container sandbox)."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("技能代码不能为空")
    ast.parse(code)


class PythonScriptRunner:
    """Execute script skills inside the unified container/remote sandbox."""

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        tim_client: TimClient,
        cloud_client: Any | None = None,
        approval_requester: Any | None = None,
        capability_snapshot: Any | None = None,
    ):
        from ..cloud_client import UniversalCloudClient

        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            tim_client=tim_client,
            cloud_client=cloud_client if cloud_client is not None else UniversalCloudClient(),
            approval_requester=approval_requester,
            capability_snapshot=capability_snapshot,
        )

    def _run_isolated(
        self,
        skill_code: str,
        args: dict,
        caller_tool: CloudCallTool,
        capability_snapshot=None,
    ) -> dict:
        from .capabilities import CapabilityContext, CapabilitySession

        context = CapabilityContext(
            _get_tool_dep(self, "bot_id"),
            _get_tool_dep(self, "bot_manager"),
            _get_tool_dep(self, "tim_client"),
            cloud_client=_get_tool_dep(self, "cloud_client"),
            approval_requester=_get_tool_dep(self, "approval_requester"),
            kind=_get_tool_dep(self, "execution_context", "script_skill"),
            snapshot=capability_snapshot or _get_tool_dep(self, "capability_snapshot"),
        )

        def bind_skill_tools(*_args, **_kwargs):
            from .capabilities import build_capability_tools

            return [
                caller_tool if tool.name == "cloud_call" else tool
                for tool in build_capability_tools(context)
            ]

        with CapabilitySession(
            context,
            tools_builder=bind_skill_tools,
            shared_files=_get_tool_dep(self, "generated_files"),
        ) as session:
            session.scope.update(_get_tool_dep(self, "extra_scope", {}))
            first_file = len(session.files)
            result = self._run_script_skill_sandbox(skill_code, args, caller_tool, session)
            if result.get("success") and len(session.files) > first_file:
                result["files"] = list(session.files[first_file:])
            return result

    def _run_script_skill_sandbox(self, skill_code: str, args: dict, caller_tool: CloudCallTool, session) -> dict:
        functions = {name: value for name, value in session.scope.items() if callable(value)}
        constants = {name: value for name, value in session.scope.items() if not callable(value)}
        execution_guard = _get_tool_dep(self, "execution_guard")
        previous_approval_callback = _get_tool_dep(caller_tool, "approval_wait_callback")

        sandbox_cfg = None
        skill_timeout = _SKILL_TIMEOUT_SECONDS
        try:
            from .sandbox import DEFAULT_SKILL_TIMEOUT_SECONDS, effective_sandbox_config

            bot_mgr = _get_tool_dep(self, "bot_manager")
            sandbox_cfg, sandbox_rt = effective_sandbox_config(
                getattr(bot_mgr, "settings_store", None)
            )
            if _SKILL_TIMEOUT_SECONDS == DEFAULT_SKILL_TIMEOUT_SECONDS:
                skill_timeout = sandbox_rt.skill_timeout_seconds
        except SandboxUnavailableError as exc:
            return {"success": False, "error": str(exc)}
        except Exception:
            sandbox_cfg = None

        try:
            executor = create_sandbox_executor(
                timeout_seconds=skill_timeout,
                config=sandbox_cfg,
            )
        except SandboxUnavailableError as exc:
            return {"success": False, "error": str(exc)}

        def mark_approval_waiting(waiting: bool) -> None:
            wait_cb = getattr(executor, "_approval_wait_callback", None)
            if callable(wait_cb):
                with suppress(Exception):
                    wait_cb(waiting)

        executor.additional_functions.update(functions)
        executor.state.update(constants)
        _register_tool_deps(caller_tool, approval_wait_callback=mark_approval_waiting)
        try:
            executor.send_tools({})
            reply = executor.execute_skill(
                skill_code,
                args,
                timeout_seconds=skill_timeout,
                execution_guard=execution_guard,
            )
        except SandboxUnavailableError as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            err_text = str(exc)
            if "exceeded the maximum execution time" in err_text:
                return {
                    "success": False,
                    "error": f"执行技能超时，沙箱容器已终止（超过 {_SKILL_TIMEOUT_SECONDS:g} 秒限制）",
                }
            return {"success": False, "error": f"执行技能失败: {err_text}"}
        finally:
            if previous_approval_callback is None:
                _clear_tool_dep(caller_tool, "approval_wait_callback")
            else:
                _register_tool_deps(caller_tool, approval_wait_callback=previous_approval_callback)
            executor.close()

        if reply.get("ok"):
            return {"success": True, "result": reply.get("value")}
        return {"success": False, "error": f"执行技能失败: {reply.get('error', '未知错误')}"}



class ScriptSkillRunner(PythonScriptRunner):
    """Resolve and validate one scoped immutable script skill before execution."""

    def run(self, name: str, kwargs: Any | None = None, *, expected_revision: int | None = None) -> dict:
        if not runtime_is_operator.get():
            return {"success": False, "error": "当前用户缺少 operator 权限，禁止通过 Agent 运行技能"}
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        from .capabilities import CapabilityPolicyError, load_capability_snapshot
        try:
            snapshot = _get_tool_dep(self, "capability_snapshot") or load_capability_snapshot(bot_manager)
            snapshot.validate_scope(bot_manager)
            if not snapshot.enabled("script_skills"):
                return {"success": False, "error": "技能库能力已禁用"}
        except CapabilityPolicyError as exc:
            return {"success": False, "error": str(exc)}
        skill = bot_manager.get_script_skill(bot_id, name)
        if not skill:
            return {"error": f"未找到技能: {name}"}
        if expected_revision is not None and expected_revision != skill.revision:
            return {"success": False, "error": "脚本技能已更新，请重新载入后调试", "error_code": "revision_conflict"}
        if skill.integrity_status != "verified":
            return {
                "success": False,
                "error": (
                    "技能完整性校验失败："
                    f"{skill.integrity_error or skill.integrity_status}"
                ),
            }
        if getattr(skill, "validation_status", "") == "pending_review":
            return {
                "success": False,
                "error": "该脚本技能包含高危操作线索，当前处于待管理员审核（pending_review）状态，审核通过前禁止运行",
            }

        args = {} if kwargs is None else kwargs
        if isinstance(args, str):
            try:
                args = json.loads(args.strip())
            except Exception:
                try:
                    parsed = ast.literal_eval(args.strip())
                    args = parsed
                except Exception:
                    return {"success": False, "error": "技能参数必须是有效的 JSON 对象"}
        if not isinstance(args, dict):
            return {"success": False, "error": "技能参数必须是 JSON 对象"}

        from core.extensions.contracts import validate_arguments
        try:
            validate_arguments(skill.input_schema, skill.schema_format, args)
        except ValueError as exc:
            return {"success": False, "error": str(exc), "error_code": "invalid_arguments"}

        try:
            _validate_skill_ast(skill.code)
        except (SyntaxError, ValueError) as exc:
            return {"success": False, "error": f"安全拦截：{exc}"}
        except Exception as exc:
            return {"success": False, "error": f"技能代码语法解析失败: {exc}"}

        from .capabilities import _scope_capability_snapshot_for_bot, bot_allowed_services

        bot = bot_manager.get_bot(bot_id) if bot_manager is not None else None
        allowed_services = bot_allowed_services(bot) if bot is not None else None
        caller_tool = CloudCallTool(
            approval_requester=_get_tool_dep(self, "approval_requester"),
            bot_manager=bot_manager,
            tim_client=_get_tool_dep(self, "tim_client"),
            cloud_client=_get_tool_dep(self, "cloud_client"),
            allowed_services=allowed_services,
            allow_durable_approval=False,
        )

        def approved_call_guard():
            current = load_capability_snapshot(bot_manager)
            if bot is not None:
                current = _scope_capability_snapshot_for_bot(current, bot)
            current.validate_scope(bot_manager)
            if not current.enabled("script_skills") or not current.enabled("cloud", "script_skill"):
                raise PermissionError("技能库或云 API 能力已停用")
            if not bot_manager.get_script_skill(bot_id, name):
                raise PermissionError("脚本技能已删除")

        _register_tool_deps(caller_tool, execution_guard=approved_call_guard)
        try:
            return self._run_isolated(skill.code, args, caller_tool, snapshot)
        except (ValueError, RuntimeError) as exc:
            return {"success": False, "error": f"技能能力初始化失败: {exc}"}



class RunScriptSkillTool(ScriptSkillRunner, Tool):
    name = "run_script_skill"
    description = "运行当前智能体已沉淀的某个专属技能。"
    inputs = {
        "name": {
            "type": "string",
            "description": "技能名称"
        },
        "kwargs": {
            "type": "object",
            "description": "传递给该技能的入参字典",
            "nullable": True
        }
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager, tim_client: TimClient,
                 cloud_client: Any | None = None, approval_requester: Any | None = None,
                 capability_snapshot: Any | None = None):
        Tool.__init__(self)
        ScriptSkillRunner.__init__(self, bot_id, bot_manager, tim_client, cloud_client,
                                   approval_requester, capability_snapshot)

    def forward(self, name: str, kwargs: Any | None = None) -> dict:
        return self.run(name, kwargs)


class CreateBotTool(Tool):
    name = "create_bot"
    mutates_state = True
    description = (
        "【仅内建全能助手独享特权】创建并孵化新的专属智能体（支持轻量日常对话助手、单业务域助手或全量业务助手）。"
        "当用户要求创建、新增或孵化新的智能体时（如'帮我建一个社群风控官'、'建一个日常闲聊助手'、'建一个 CRM 订单助手'）调用此工具。"
    )
    inputs = {
        "name": {
            "type": "string",
            "description": "智能体名称，例如 '社群风控官', '日常闲聊助手', 'CRM 订单助手'",
        },
        "goal": {
            "type": "string",
            "description": "智能体的主要职责定位与应用场景",
            "nullable": True,
        },
        "service_scope": {
            "type": "string",
            "description": "可选能力范围：'auto'(按名称与目标自动判断)、'none'(轻量对话，免挂业务API与沙箱)、'all'(全量云与OpenAPI业务) 或指定 service_id（如 'live'、'im' 或已导入的 OpenAPI 服务标识）",
            "nullable": True,
        },
        "avatar": {
            "type": "string",
            "description": "智能体头像 Emoji，如 '🛡️', '💬', '📊', '⚡'。若不提供将自动推断",
            "nullable": True,
        },
        "base_prompt": {
            "type": "string",
            "description": "智能体角色设定提示词（聚焦身份定位、语气风格与核心目标，不要写死底层函数名）。若不提供将自动生成",
            "nullable": True,
        },
        "suggested_prompts": {
            "type": "array",
            "description": "可选：为新智能体预设的 3~4 条典型快捷指令",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_manager=bot_manager)

    def forward(
        self,
        name: str,
        goal: str | None = None,
        service_scope: str | None = None,
        avatar: str | None = None,
        base_prompt: str | None = None,
        suggested_prompts: list | None = None,
    ) -> dict:
        clean_name = name.strip()
        if not clean_name:
            return {"success": False, "error": "智能体名称不能为空"}

        bot_manager = _get_tool_dep(self, "bot_manager")
        profile = bot_manager.generate_bot_profile(
            clean_name,
            goal or "",
            service_scope=service_scope,
        )
        clean_name = name.strip()
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return {"success": False, "error": "当前会话处于「只读安全模式」，已禁止创建新智能体"}
        target_id = profile["id"]
        # 避免重名 ID 冲突
        if bot_manager.get_bot(target_id):
            target_id = f"{target_id}_{int(time.time()) % 1000}"

        target_avatar = avatar or profile.get("avatar", "🤖")
        target_desc = goal or profile.get("description", "")
        target_prompt = base_prompt or profile.get("base_prompt", "")
        target_suggested = suggested_prompts or profile.get("suggested_prompts", [])
        target_scope = profile.get("service_scope") or "all"

        # 清洗可能存在的 ChatMessage repr
        target_prompt = BotManager.clean_prompt_text(target_prompt)

        try:
            new_bot = bot_manager.create_bot(
                bot_id=target_id,
                name=clean_name,
                avatar=target_avatar,
                description=target_desc,
                base_prompt=target_prompt,
                suggested_prompts=target_suggested,
                service_scope=target_scope,
                owner_id=(None if runtime_user_id.get() == "local" and not runtime_auth_scope.get().issuer and not runtime_auth_scope.get().tenant_id else runtime_user_id.get()),
            )
        except BotIdConflict:
            return {
                "success": False,
                "error": "智能体 ID 已被其他并发请求占用，请重试生成或更换名称",
            }
        except ResourceQuotaExceeded as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "message": f"🎉 专属智能体【{new_bot.name}】创建成功！已成功入驻工作室，可随时在左侧切换或在对话中通过 @{new_bot.name} 进行协同调度。",
            "bot": {
                "id": new_bot.id,
                "name": new_bot.name,
                "avatar": new_bot.avatar,
                "description": new_bot.description,
                "service_scope": new_bot.service_scope,
                "suggested_prompts": new_bot.suggested_prompts,
            },
        }


class ListAgentsTool(Tool):
    name = "list_agents"
    concurrent_safe = True
    description = "查看当前工作室入驻的所有智能体清单（包含名称、ID、头像、职责定位与技能数），用于发现其他智能体以便进行协同指挥调度。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_manager=bot_manager)

    def forward(self) -> list:
        user_id = runtime_user_id.get()
        bot_manager = _get_tool_dep(self, "bot_manager")
        bots = [
            bot for bot in bot_manager.list_bots(user_id=user_id)
            if runtime_is_admin.get() or bot.get("visibility") == "public" or bot.get("owner_id") == user_id
        ]
        return [
            {
                "id": b["id"],
                "name": b.get("name", ""),
                "avatar": b.get("avatar", "🤖"),
                "description": b.get("description", ""),
                "script_skills_count": b.get("script_skills_count", 0),
                "mention_handle": f"@{b.get('name', '')}"
            }
            for b in bots
        ]


def _resolve_delegate_target_bot(
    bot_manager: BotManager,
    caller_bot_id: str,
    agent_name: str,
) -> tuple[Any | None, list[dict[str, Any]]]:
    """Resolve a target bot inside the caller's auth/visibility scope."""
    raw_name = (agent_name or "").strip()
    clean_name = re.sub(r"^[@#【\[\"'（(]+", "", raw_name)
    clean_name = re.sub(r"[@#】\]\"'）)]+$", "", clean_name).strip()

    id_match = re.search(r"[\(（]([a-zA-Z0-9_-]+)[\)）]", clean_name)
    explicit_id = id_match.group(1) if id_match else None
    if explicit_id:
        clean_name = re.sub(r"[\(（][a-zA-Z0-9_-]+[\)）]", "", clean_name).strip()

    all_bots = [
        bot for bot in bot_manager.list_bots(user_id=runtime_user_id.get())
        if runtime_is_admin.get() or bot.get("visibility") == "public" or bot.get("owner_id") == runtime_user_id.get()
    ]
    target_bot = None

    if explicit_id:
        cand = bot_manager.get_bot(explicit_id)
        active_scope = runtime_auth_scope.get()
        if (
            cand
            and BotManager.bot_scope_matches(
                cand,
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
            )
            and (
                runtime_is_admin.get()
                or cand.visibility == "public"
                or cand.owner_id == runtime_user_id.get()
            )
        ):
            target_bot = cand

    if not target_bot:
        for b in all_bots:
            b_id = b.get("id", "")
            b_name = b.get("name", "")
            if b_id == clean_name or b_name == clean_name or b_name.lower() == clean_name.lower():
                target_bot = bot_manager.get_bot(b_id)
                break

    if not target_bot and clean_name:
        for b in all_bots:
            b_id = b.get("id", "")
            b_name = b.get("name", "")
            if clean_name in b_name or b_name in clean_name or clean_name.lower() in b_id.lower():
                target_bot = bot_manager.get_bot(b_id)
                break

    if not target_bot and len(clean_name) >= 2:
        from .context_assembly import tokenize_for_relevance

        q_tokens = tokenize_for_relevance(clean_name)
        if q_tokens:
            best_bot = None
            best_score = 0.0
            for b in all_bots:
                if b.get("id") == caller_bot_id:
                    continue
                candidate_text = f"{b.get('id', '')} {b.get('name', '')} {b.get('description', '')}"
                overlap = q_tokens & tokenize_for_relevance(candidate_text)
                if not overlap or not any(len(tok) >= 2 for tok in overlap):
                    continue
                score = sum(2.0 if len(tok) >= 2 else 0.25 for tok in overlap)
                if score > best_score:
                    best_score = score
                    best_bot = b
            if best_bot and best_score >= 1.0:
                target_bot = bot_manager.get_bot(best_bot.get("id", ""))

    return target_bot, all_bots


def _call_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    import inspect as _inspect

    try:
        sig = _inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == _inspect.Parameter.VAR_KEYWORD or p.name == kwarg
        for p in sig.parameters.values()
    )


class DelegateBatchTool(Tool):
    name = "delegate_batch"
    concurrent_safe = False
    description = (
        "并发扇出多个相互独立的子助手任务（使用隔离会话避免串台，共享同路由前缀缓存）。"
        "每个任务需包含 agent_name 与 task，可选 output_schema（JSON Schema 对象）。"
    )
    inputs = {
        "tasks": {
            "type": "array",
            "description": "并发任务数组，每项为 {agent_name, task, output_schema?}。",
            "items": {"type": "object"},
        },
        "max_concurrency": {
            "type": "integer",
            "description": "最大并发数（1~6，默认 4）。",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        engine: Any | None = None,
        call_chain: list[str] | None = None,
        approval_requester: Any | None = None,
        orchestration_recorder: Any | None = None,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            engine=engine,
            call_chain=tuple(call_chain or (bot_id,)),
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
        )

    def forward(self, tasks: list[dict[str, Any]], max_concurrency: int | None = 4) -> str:
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        engine = _get_tool_dep(self, "engine")
        call_chain = _get_tool_dep(self, "call_chain", ())
        approval_requester = _get_tool_dep(self, "approval_requester")
        orchestration_recorder = _get_tool_dep(self, "orchestration_recorder")

        if not engine or not hasattr(engine, "execute_subtask_batch"):
            return json.dumps({"ok": False, "error": "系统执行引擎不支持并发委派。"}, ensure_ascii=False)
        if not isinstance(tasks, list) or not tasks:
            return json.dumps({"ok": False, "error": "tasks 不能为空数组。"}, ensure_ascii=False)

        resolved_tasks: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for idx, raw_item in enumerate(tasks):
            if not isinstance(raw_item, dict):
                errors.append({"index": idx, "status": "error", "error": "任务项必须是对象"})
                continue
            agent_name = str(raw_item.get("agent_name") or "").strip()
            task_text = str(raw_item.get("task") or "").strip()
            target_bot, _all_bots = _resolve_delegate_target_bot(bot_manager, bot_id, agent_name)
            if not target_bot:
                errors.append({"index": idx, "agent_name": agent_name, "status": "error", "error": f"未找到智能体「{agent_name}」"})
                continue
            if target_bot.id == bot_id:
                errors.append({"index": idx, "agent_name": agent_name, "status": "error", "error": "不支持并发委派给自己"})
                continue
            entry: dict[str, Any] = {
                "target_bot_id": target_bot.id,
                "agent_name": target_bot.name,
                "task": task_text,
            }
            if isinstance(raw_item.get("output_schema"), dict):
                entry["output_schema"] = raw_item["output_schema"]
            resolved_tasks.append(entry)

        snapshot = _get_tool_dep(self, "capability_snapshot")
        results = (
            engine.execute_subtask_batch(
                caller_bot_id=bot_id,
                tasks=resolved_tasks,
                call_chain=list(call_chain),
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
                capability_snapshot=snapshot,
                max_concurrency=max(1, min(6, int(max_concurrency or 4))),
            )
            if resolved_tasks
            else []
        )
        return json.dumps({"ok": True, "results": [*results, *errors]}, ensure_ascii=False, indent=2)


class SpawnSubagentTool(Tool):
    name = "spawn_subagent"
    concurrent_safe = True
    description = (
        "派发一个隔离的子智能体任务：既可指定已注册智能体（agent_name），"
        "也可免注册按角色与指令临时派生子助手（role_name + instructions，默认只读且权限绝不超过主助手）。"
        "支持 background=true 后台异步运行并在完成后通知父会话，之后可用 check_subagent 查询/等待/取消。"
    )
    inputs = {
        "task": {"type": "string", "description": "要派发给子智能体的具体任务描述。"},
        "agent_name": {"type": "string", "description": "可选：已注册的目标智能体名称或 ID。", "nullable": True},
        "role_name": {"type": "string", "description": "可选：免注册临时子角色名称。", "nullable": True},
        "instructions": {"type": "string", "description": "可选：临时子角色的系统提示词/行为约束。", "nullable": True},
        "background": {"type": "boolean", "description": "是否后台异步执行（默认 false）。", "nullable": True},
        "read_only": {"type": "boolean", "description": "临时子角色是否强制只读（默认 true）。", "nullable": True},
        "service_scope": {"type": "string", "description": "可选：收窄临时子角色的服务作用域（不可越权放大）。", "nullable": True},
        "max_steps": {"type": "integer", "description": "可选：临时子角色最大执行步数。", "nullable": True},
        "token_budget": {"type": "integer", "description": "可选：子任务 token 预算上限。", "nullable": True},
        "output_schema": {"type": "object", "description": "可选：结构化 JSON 输出校验 Schema。", "nullable": True},
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        engine: Any | None = None,
        call_chain: list[str] | None = None,
        approval_requester: Any | None = None,
        orchestration_recorder: Any | None = None,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            engine=engine,
            call_chain=tuple(call_chain or (bot_id,)),
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
        )

    def forward(
        self,
        task: str,
        agent_name: str | None = None,
        role_name: str | None = None,
        instructions: str | None = None,
        background: bool | None = False,
        read_only: bool | None = True,
        service_scope: str | None = None,
        max_steps: int | None = None,
        token_budget: int | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> str:
        from ..runtime_context import (
            runtime_agent_invocation,
            runtime_auth_scope,
            runtime_user_id,
        )

        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        engine = _get_tool_dep(self, "engine")
        call_chain = list(_get_tool_dep(self, "call_chain", ()))
        approval_requester = _get_tool_dep(self, "approval_requester")
        orchestration_recorder = _get_tool_dep(self, "orchestration_recorder")
        snapshot = _get_tool_dep(self, "capability_snapshot")

        if not engine or not hasattr(engine, "execute_subtask"):
            return json.dumps({"ok": False, "error": "系统执行引擎不支持子智能体派生。"}, ensure_ascii=False)

        clean_agent = str(agent_name or "").strip()
        clean_role = str(role_name or "").strip()
        clean_instr = str(instructions or "").strip()
        ephemeral_spec: dict[str, Any] | None = None
        target_bot_id = ""
        if clean_agent:
            target_bot, _ = _resolve_delegate_target_bot(bot_manager, bot_id, clean_agent)
            if not target_bot:
                return json.dumps({"ok": False, "error": f"未找到智能体「{clean_agent}」。"}, ensure_ascii=False)
            if target_bot.id == bot_id:
                return json.dumps({"ok": False, "error": "不支持委派给自己。"}, ensure_ascii=False)
            target_bot_id = target_bot.id
        elif clean_role or clean_instr:
            ephemeral_spec = {
                "role_name": clean_role or "临时子助手",
                "instructions": clean_instr,
                "read_only": True if read_only is None else bool(read_only),
                **({"service_scope": str(service_scope).strip()} if service_scope else {}),
                **({"max_steps": int(max_steps)} if max_steps is not None else {}),
            }
        else:
            return json.dumps(
                {"ok": False, "error": "请提供 agent_name（已注册助手）或 role_name/instructions（临时子角色）。"},
                ensure_ascii=False,
            )

        schema = output_schema if isinstance(output_schema, dict) else None
        budget = max(0, int(token_budget or 0))
        if bool(background):
            from .collab import background_subagent_manager

            db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            if not db_path:
                return json.dumps({"ok": False, "error": "当前环境未启用持久化存储，无法启动后台子任务。"}, ensure_ascii=False)
            scope = runtime_auth_scope.get()
            user_id = runtime_user_id.get()
            inv = runtime_agent_invocation.get()
            parent_run_id = inv[0] if inv else ""
            job = background_subagent_manager.spawn(
                db_path=db_path,
                engine=engine,
                caller_bot_id=bot_id,
                target_bot_id=target_bot_id,
                ephemeral_spec=ephemeral_spec,
                task=str(task or "").strip(),
                call_chain=call_chain,
                capability_snapshot=snapshot,
                output_schema=schema,
                token_budget=budget,
                notify_on_complete=True,
                approval_requester=approval_requester,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
                parent_run_id=parent_run_id,
            )
            return json.dumps({"ok": True, "mode": "background", "job": job}, ensure_ascii=False, indent=2)

        try:
            meta = engine.execute_subtask(
                caller_bot_id=bot_id,
                target_bot_id=target_bot_id or "ephemeral",
                task=str(task or "").strip(),
                call_chain=call_chain,
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
                capability_snapshot=snapshot,
                isolated_session=True,
                output_schema=schema,
                token_budget=budget,
                ephemeral_spec=ephemeral_spec,
                return_meta=True,
            )
            if isinstance(meta, dict):
                return json.dumps({"ok": True, "mode": "sync", **meta}, ensure_ascii=False, indent=2)
            return json.dumps({"ok": True, "mode": "sync", "result": str(meta)}, ensure_ascii=False, indent=2)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


class CheckSubagentTool(Tool):
    name = "check_subagent"
    concurrent_safe = True
    description = "查询、列举、等待、实时纠偏（steer）或取消由 spawn_subagent(background=true) 启动的后台子智能体任务。"
    inputs = {
        "action": {
            "type": "string",
            "description": "操作类型：status（查单个）| list（列举全部）| wait（短暂等待完成）| steer（运行中注入补充/纠偏指令）| cancel（取消）。",
            "nullable": True,
        },
        "job_id": {"type": "string", "description": "后台子任务 job_id（action 非 list 时必填）。", "nullable": True},
        "message": {"type": "string", "description": "action=steer 时要注入给子任务的补充或纠偏指令。", "nullable": True},
        "timeout_seconds": {"type": "integer", "description": "wait 超时秒数（1~60，默认 20）。", "nullable": True},
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        action: str | None = "status",
        job_id: str | None = None,
        message: str | None = None,
        timeout_seconds: int | None = 20,
    ) -> str:
        from ..runtime_context import runtime_auth_scope, runtime_user_id
        from .collab import background_subagent_manager

        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
        if not db_path:
            return json.dumps({"ok": False, "error": "当前环境未启用持久化存储。"}, ensure_ascii=False)

        scope = runtime_auth_scope.get()
        user_id = runtime_user_id.get()
        act = str(action or "status").strip().lower()
        jid = str(job_id or "").strip()

        if act == "list":
            jobs = background_subagent_manager.list_jobs(
                db_path,
                parent_bot_id=bot_id,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )
            return json.dumps({"ok": True, "jobs": jobs}, ensure_ascii=False, indent=2)

        if not jid:
            return json.dumps({"ok": False, "error": f"action={act} 需要提供 job_id。"}, ensure_ascii=False)

        if act == "steer":
            steer_msg = str(message or "").strip()
            if not steer_msg:
                return json.dumps({"ok": False, "error": "action=steer 需要提供非空 message。"}, ensure_ascii=False)
            existing = background_subagent_manager.get_job(
                db_path,
                jid,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )
            if existing is None or existing.get("parent_bot_id") != bot_id:
                return json.dumps({"ok": False, "error": f"未找到后台子任务: {jid}"}, ensure_ascii=False)
            ok = background_subagent_manager.steer_job(
                db_path,
                jid,
                steer_msg,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )
            return json.dumps({"ok": ok, "job_id": jid, "steered": ok}, ensure_ascii=False)

        if act == "cancel":
            existing = background_subagent_manager.get_job(
                db_path,
                jid,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )
            if existing is None or existing.get("parent_bot_id") != bot_id:
                return json.dumps({"ok": False, "error": f"未找到后台子任务: {jid}"}, ensure_ascii=False)
            ok = background_subagent_manager.cancel_job(
                db_path,
                jid,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )
            return json.dumps({"ok": ok, "job_id": jid, "cancelled": ok}, ensure_ascii=False)

        if act == "wait":
            secs = max(1, min(60, int(timeout_seconds or 20)))
            job = background_subagent_manager.wait_for_job(
                db_path,
                jid,
                timeout_seconds=secs,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )
        else:
            job = background_subagent_manager.get_job(
                db_path,
                jid,
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=user_id,
            )

        if job is None or job.get("parent_bot_id") != bot_id:
            return json.dumps({"ok": False, "error": f"未找到后台子任务: {jid}"}, ensure_ascii=False)
        return json.dumps({"ok": True, "job": job}, ensure_ascii=False, indent=2)


class FollowupDelegationTool(Tool):
    name = "followup_delegation"
    concurrent_safe = False
    description = "对已完成的隔离委派会话（delegation_id）继续追问或补充指令，复用子助手上下文。"
    inputs = {
        "delegation_id": {
            "type": "string",
            "description": "之前 call_agent / delegate_batch 返回的 delegation_id。",
        },
        "message": {
            "type": "string",
            "description": "要向该子助手追问或补充的内容。",
        },
        "output_schema": {
            "type": "object",
            "description": "可选的结构化 JSON 输出约束。",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        engine: Any | None = None,
        call_chain: list[str] | None = None,
        approval_requester: Any | None = None,
        orchestration_recorder: Any | None = None,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            engine=engine,
            call_chain=tuple(call_chain or (bot_id,)),
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
        )

    def forward(
        self,
        delegation_id: str,
        message: str,
        output_schema: dict[str, Any] | None = None,
    ) -> str:
        bot_id = _get_tool_dep(self, "bot_id")
        engine = _get_tool_dep(self, "engine")
        call_chain = _get_tool_dep(self, "call_chain", ())
        approval_requester = _get_tool_dep(self, "approval_requester")
        orchestration_recorder = _get_tool_dep(self, "orchestration_recorder")
        snapshot = _get_tool_dep(self, "capability_snapshot")
        if not engine or not hasattr(engine, "followup_delegation"):
            return json.dumps({"ok": False, "error": "系统执行引擎不支持委派续聊。"}, ensure_ascii=False)
        try:
            meta = engine.followup_delegation(
                caller_bot_id=bot_id,
                delegation_id=str(delegation_id or "").strip(),
                message=str(message or "").strip(),
                call_chain=list(call_chain),
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
                capability_snapshot=snapshot,
                output_schema=output_schema if isinstance(output_schema, dict) else None,
            )
            return json.dumps({"ok": True, **(meta if isinstance(meta, dict) else {"result": str(meta)})}, ensure_ascii=False, indent=2)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


class ManageSubagentsTool(Tool):
    name = "manage_subagents"
    concurrent_safe = True
    description = (
        "统一查询与控制团队协同伙伴及后台子智能体任务。"
        "支持 action=list_agents（查看可协同智能体名单）|"
        "list_jobs（列举后台任务）| status（查单个任务）| wait（短暂等待完成）| cancel（取消后台任务）。"
    )
    inputs = {
        "action": {
            "type": "string",
            "description": "操作类型：list_agents | list_jobs | status | wait | cancel（默认 list_agents）。",
            "nullable": True,
        },
        "job_id": {
            "type": "string",
            "description": "后台子任务 job_id（action 为 status / wait / cancel 时必填）。",
            "nullable": True,
        },
        "timeout_seconds": {
            "type": "integer",
            "description": "wait 超时秒数（1~60，默认 20）。",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        action: str | None = "list_agents",
        job_id: str | None = None,
        timeout_seconds: int | None = 20,
    ) -> str:
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        act = str(action or "list_agents").strip().lower()
        if act == "list_agents":
            agents = ListAgentsTool(bot_manager).forward()
            return json.dumps(
                {"ok": True, "action": "list_agents", "agents": agents},
                ensure_ascii=False,
                indent=2,
            )
        check_action = "list" if act == "list_jobs" else act
        if check_action not in {"list", "status", "wait", "cancel"}:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"未知 action '{act}'，可选值：list_agents | list_jobs | status | wait | cancel。",
                },
                ensure_ascii=False,
            )
        return CheckSubagentTool(bot_id, bot_manager).forward(
            action=check_action,
            job_id=job_id,
            timeout_seconds=timeout_seconds,
        )


class CallAgentTool(Tool):
    name = "call_agent"
    concurrent_safe = True
    description = (
        "统一智能体协同调度入口：可委派已注册伙伴（agent_name），"
        "也可按角色临时派生只读子助手（role_name + instructions，权限绝不超过主助手），"
        "支持同一步并行扇出、mode='background' 后台异步执行（完成后自动通知主会话，用 manage_subagents 查看/取消），"
        "以及传 delegation_id 对已完成委派会话续聊追问。"
    )
    inputs = {
        "task": {
            "type": "string",
            "description": "派发给目标智能体/临时子角色的任务描述，或 delegation_id 续聊追问内容。",
        },
        "agent_name": {
            "type": "string",
            "description": "可选：已注册的目标智能体名称或 ID（如 '社群风控官'、'@IM巡检官'）。",
            "nullable": True,
        },
        "mode": {
            "type": "string",
            "description": "可选：执行模式 'sync'（默认，同步/同一步并行）或 'background'（后台异步）。",
            "nullable": True,
        },
        "delegation_id": {
            "type": "string",
            "description": "可选：传入此前返回的 delegation_id 直接续聊追问，复用子助手上下文。",
            "nullable": True,
        },
        "role_name": {
            "type": "string",
            "description": "可选：免注册临时子角色名称。",
            "nullable": True,
        },
        "instructions": {
            "type": "string",
            "description": "可选：临时子角色的系统提示词/行为约束。",
            "nullable": True,
        },
        "read_only": {
            "type": "boolean",
            "description": "可选：临时子角色是否强制只读（默认 true）。",
            "nullable": True,
        },
        "service_scope": {
            "type": "string",
            "description": "可选：收窄临时子角色的服务作用域（不可越权放大）。",
            "nullable": True,
        },
        "max_steps": {
            "type": "integer",
            "description": "可选：临时子角色最大执行步数。",
            "nullable": True,
        },
        "token_budget": {
            "type": "integer",
            "description": "可选：子任务 token 预算上限。",
            "nullable": True,
        },
        "output_schema": {
            "type": "object",
            "description": "可选的结构化 JSON 输出约束（JSON Schema 对象），校验失败时自动单次纠错。",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        bot_manager: BotManager,
        engine: Any | None = None,
        call_chain: list[str] | None = None,
        approval_requester: Any | None = None,
        orchestration_recorder: Any | None = None,
    ):
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            engine=engine,
            call_chain=tuple(call_chain or (bot_id,)),
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
        )

    def forward(
        self,
        agent_name: str | None = None,
        task: str = "",
        output_schema: dict[str, Any] | None = None,
        *,
        mode: str | None = "sync",
        delegation_id: str | None = None,
        role_name: str | None = None,
        instructions: str | None = None,
        read_only: bool | None = True,
        service_scope: str | None = None,
        max_steps: int | None = None,
        token_budget: int | None = None,
    ) -> str:
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        engine = _get_tool_dep(self, "engine")
        call_chain = _get_tool_dep(self, "call_chain", ())
        approval_requester = _get_tool_dep(self, "approval_requester")
        orchestration_recorder = _get_tool_dep(self, "orchestration_recorder")
        snapshot = _get_tool_dep(self, "capability_snapshot")

        clean_delegation_id = str(delegation_id or "").strip()
        if clean_delegation_id:
            if not engine or not hasattr(engine, "followup_delegation"):
                return json.dumps({"ok": False, "error": "系统执行引擎不支持委派续聊。"}, ensure_ascii=False)
            try:
                meta = engine.followup_delegation(
                    caller_bot_id=bot_id,
                    delegation_id=clean_delegation_id,
                    message=str(task or "").strip(),
                    call_chain=list(call_chain),
                    approval_requester=approval_requester,
                    orchestration_recorder=orchestration_recorder,
                    capability_snapshot=snapshot,
                    output_schema=output_schema if isinstance(output_schema, dict) else None,
                )
                return json.dumps(
                    {"ok": True, "mode": "followup", **(meta if isinstance(meta, dict) else {"result": str(meta)})},
                    ensure_ascii=False,
                    indent=2,
                )
            except Exception as exc:
                return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        norm_mode = str(mode or "sync").strip().lower()
        clean_agent = str(agent_name or "").strip()
        clean_role = str(role_name or "").strip()
        clean_instr = str(instructions or "").strip()
        use_spawn_path = norm_mode == "background" or (not clean_agent and bool(clean_role or clean_instr))

        if use_spawn_path:
            spawn = SpawnSubagentTool(
                bot_id=bot_id,
                bot_manager=bot_manager,
                engine=engine,
                call_chain=list(call_chain),
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
            )
            if snapshot is not None:
                _register_tool_deps(spawn, capability_snapshot=snapshot)
            return spawn.forward(
                task=task,
                agent_name=clean_agent or None,
                role_name=clean_role or None,
                instructions=clean_instr or None,
                background=(norm_mode == "background"),
                read_only=read_only,
                service_scope=service_scope,
                max_steps=max_steps,
                token_budget=token_budget,
                output_schema=output_schema,
            )

        if not clean_agent:
            return "❌ 请提供 agent_name（已注册助手）、role_name/instructions（临时子角色）或 delegation_id（续聊）。"

        target_bot, all_bots = _resolve_delegate_target_bot(bot_manager, bot_id, clean_agent)

        if not target_bot:
            available = ", ".join([f"【{b.get('name', '')}】" for b in all_bots])
            return f"❌ 未能通过「{clean_agent}」识别到对应智能体。当前团队入驻的智能体伙伴有：{available}。请告知目标智能体名称。"

        if target_bot.id == bot_id:
            return f"⚠️ 智能体「{target_bot.name}」即为当前智能体自身，无需通过 call_agent 自调用，请直接在当前流程中执行该任务。"

        if not engine:
            return f"⚠️ 系统执行引擎未就绪，无法派发给智能体【{target_bot.name}】。"

        t0 = time.time()
        caller_bot = bot_manager.get_bot(bot_id)
        caller_name = caller_bot.name if caller_bot else bot_id

        try:
            extra_kwargs: dict[str, Any] = {}
            if snapshot is not None:
                extra_kwargs["capability_snapshot"] = snapshot
            exec_fn = engine.execute_subtask
            if _call_accepts_kwarg(exec_fn, "isolated_session"):
                extra_kwargs["isolated_session"] = True
            if isinstance(output_schema, dict) and _call_accepts_kwarg(exec_fn, "output_schema"):
                extra_kwargs["output_schema"] = output_schema
            budget = max(0, int(token_budget or 0))
            if budget > 0 and _call_accepts_kwarg(exec_fn, "token_budget"):
                extra_kwargs["token_budget"] = budget
            wants_meta = _call_accepts_kwarg(exec_fn, "return_meta")
            if wants_meta:
                extra_kwargs["return_meta"] = True
            raw_result = exec_fn(
                caller_bot_id=bot_id,
                target_bot_id=target_bot.id,
                task=task,
                call_chain=list(call_chain),
                approval_requester=approval_requester,
                orchestration_recorder=orchestration_recorder,
                **extra_kwargs,
            )
            delegation_id = ""
            if isinstance(raw_result, dict):
                delegation_id = str(raw_result.get("delegation_id") or "")
                result = str(raw_result.get("result") or "")
            else:
                result = str(raw_result or "")
            elapsed = round(time.time() - t0, 2)
            preview = result.strip()
            if len(preview) > 160:
                preview = preview[:160] + "..."

            orchestration_id = runtime_tool_call_id.get() or ""
            record = {
                **({"orchestration_id": orchestration_id} if orchestration_id else {}),
                "caller_bot_id": bot_id,
                "caller_bot_name": caller_name,
                "target_bot_id": target_bot.id,
                "target_bot_name": target_bot.name,
                "target_avatar": target_bot.avatar or "🤖",
                "task": task,
                "status": "success",
                "result_preview": preview,
                "elapsed_seconds": elapsed,
                "timestamp": time.strftime("%H:%M:%S"),
                "owner_id": runtime_user_id.get()
            }
            if orchestration_recorder:
                orchestration_recorder(record)
            elif hasattr(engine, "record_orchestration"):
                engine.record_orchestration(record)

            meta_hint = f" (delegation_id={delegation_id})" if delegation_id else ""
            return (
                f"🤖【{target_bot.name}】{meta_hint}执行与协同反馈：\n\n"
                f"{result.strip()}\n"
            )
        except Exception as e:
            elapsed = round(time.time() - t0, 2)
            err_msg = str(e)
            orchestration_id = runtime_tool_call_id.get() or ""
            record = {
                **({"orchestration_id": orchestration_id} if orchestration_id else {}),
                "caller_bot_id": bot_id,
                "caller_bot_name": caller_name,
                "target_bot_id": target_bot.id,
                "target_bot_name": target_bot.name,
                "target_avatar": target_bot.avatar or "🤖",
                "task": task,
                "status": "error",
                "result_preview": f"异常: {err_msg}",
                "elapsed_seconds": elapsed,
                "timestamp": time.strftime("%H:%M:%S"),
                "owner_id": runtime_user_id.get()
            }
            if orchestration_recorder:
                orchestration_recorder(record)
            elif hasattr(engine, "record_orchestration"):
                engine.record_orchestration(record)

            return f"❌ 调度智能体【{target_bot.name}】执行子任务时发生异常: {err_msg}"


class ReadFileTool(Tool):
    name = "read_file"
    concurrent_safe = True
    description = "读取当前智能体产出物目录、已上传附件或超长输出临时溢出文件（支持 offset 分页读取）。只接受作用域内文件名或安全路径。"
    inputs = {
        "file_path": {
            "type": "string",
            "description": "当前智能体作用域内的文件名或安全路径"
        },
        "max_chars": {
            "type": "integer",
            "description": "最大读取字符数，默认 4000",
            "nullable": True
        },
        "offset": {
            "type": "integer",
            "description": "可选：文本/日志/溢出文件的起始字符偏移量（0 起始），用于分页阅读超长内容，默认 0",
            "nullable": True
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str | None = None, bot_manager: BotManager | None = None):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    @staticmethod
    def _is_inside_root(root: str, candidate: str) -> bool:
        try:
            return os.path.commonpath([root, candidate]) == root
        except ValueError:
            return False

    def _resolve_readable_path(self, file_path: str) -> str | None:
        """只解析当前智能体已登记的文件或当前会话临时工作区文件，拒绝宿主机路径与目录遍历。"""
        bot_id = _get_tool_dep(self, "bot_id")
        bot_manager = _get_tool_dep(self, "bot_manager")
        if not bot_id or not bot_manager:
            return None
        raw = file_path.strip()
        basename = os.path.basename(raw)
        if not basename or basename in {".", ".."} or basename.startswith("."):
            return None

        # 1. Check current session scratch/spill directory first (non-symlink regular files only).
        generated_files = _get_tool_dep(self, "generated_files", None)
        work_dir = getattr(generated_files, "work_dir", None) if generated_files is not None else None
        if isinstance(work_dir, str) and work_dir and os.path.isdir(work_dir):
            work_root = os.path.realpath(work_dir)
            if os.path.isabs(raw):
                raw_norm = os.path.normpath(raw)
                candidate = os.path.realpath(raw)
                if (
                    not os.path.islink(raw_norm)
                    and not os.path.islink(candidate)
                    and self._is_inside_root(work_root, candidate)
                    and os.path.isfile(candidate)
                ):
                    return candidate
            elif "/" not in raw and "\\" not in raw and ".." not in raw:
                joined = os.path.join(work_root, basename)
                candidate = os.path.realpath(joined)
                if (
                    not os.path.islink(joined)
                    and not os.path.islink(candidate)
                    and self._is_inside_root(work_root, candidate)
                    and os.path.isfile(candidate)
                ):
                    return candidate

        # 2. Check persistent workspace paths (workspace://... or <area>/...).
        raw_norm_sep = raw.replace("\\", "/")
        top_seg = raw_norm_sep.split("/", 1)[0] if "/" in raw_norm_sep else ""
        from .agent_workspace import WORKSPACE_AREAS

        if (raw.lower().startswith("workspace://") or top_seg in WORKSPACE_AREAS) and hasattr(bot_manager, "get_workspace_dir"):
            from .tool_workspace import _build_workspace_service_for_tool

            try:
                svc = _build_workspace_service_for_tool(bot_id, bot_manager)
                _rel, abs_path = svc.resolve_local_path(raw)
                return abs_path
            except (FileNotFoundError, ValueError, PermissionError):
                return None

        uploads_dir = os.path.realpath(bot_manager._uploads_dir(bot_id))
        registered_names = {
            str(item["name"])
            for item in bot_manager.list_bot_files(bot_id)
            if item.get("name")
        }
        if basename in registered_names:
            if os.path.isabs(raw):
                candidate = os.path.realpath(raw)
                if self._is_inside_root(uploads_dir, candidate) and os.path.isfile(candidate):
                    return candidate
            direct = os.path.realpath(os.path.join(uploads_dir, basename))
            if self._is_inside_root(uploads_dir, direct) and os.path.isfile(direct):
                return direct

        # 3. Fallback: basename lookup inside persistent workspace/.
        if hasattr(bot_manager, "get_workspace_dir") and "/" not in raw_norm_sep and ".." not in raw_norm_sep:
            from .tool_workspace import _WORKSPACE_BASENAME_AREA_ORDER, _build_workspace_service_for_tool

            try:
                svc = _build_workspace_service_for_tool(bot_id, bot_manager)
                matches = [
                    item
                    for item in svc.list_files()
                    if os.path.basename(str(item.get("path") or "")) == raw
                ]
                if matches:
                    matches.sort(
                        key=lambda it: (
                            _WORKSPACE_BASENAME_AREA_ORDER.get(str(it.get("area") or ""), 99),
                            -float(it.get("updated_at") or 0.0),
                        )
                    )
                    _rel, abs_path = svc.resolve_local_path(str(matches[0]["path"]))
                    return abs_path
            except Exception:
                return None
        return None

    def forward(
        self,
        file_path: str,
        max_chars: int | None = 4000,
        offset: int | None = 0,
    ) -> str:
        if max_chars is None:
            limit = DEFAULT_READ_FILE_CHARS
        elif isinstance(max_chars, bool) or not isinstance(max_chars, int):
            return f"❌ max_chars 必须是 1 到 {MAX_READ_FILE_CHARS} 之间的整数"
        elif max_chars < 1 or max_chars > MAX_READ_FILE_CHARS:
            return f"❌ max_chars 必须是 1 到 {MAX_READ_FILE_CHARS} 之间的整数"
        else:
            limit = max_chars

        if offset is None:
            start_offset = 0
        elif isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return "❌ offset 必须是非负整数"
        else:
            start_offset = offset

        from .file_parser import (
            get_file_category_and_type,
            parse_file_summary,
            read_text_slice,
        )

        resolved_ws_path: str | None = None
        if isinstance(file_path, str) and file_path.strip().lower().startswith("workspace://"):
            from .tool_workspace import _build_workspace_service_for_tool

            try:
                svc = _build_workspace_service_for_tool(
                    _get_tool_dep(self, "bot_id"),
                    _get_tool_dep(self, "bot_manager"),
                )
                _rel, abs_path = svc.resolve_local_path(file_path.strip())
                _ws_cat, ws_ftype = get_file_category_and_type(os.path.basename(abs_path))
                if ws_ftype in ("docx", "pdf", "xlsx", "xls", "csv"):
                    resolved_ws_path = abs_path
                else:
                    res = svc.read_file(file_path.strip(), max_chars=limit, offset=start_offset)
                    content = str(res.get("content") or "")
                    if res.get("truncated"):
                        end_pos = int(res.get("offset") or 0) + len(content)
                        total = int(res.get("total_chars") or 0)
                        return (
                            f"{content}\n\n[... 工作区文件已读取第 {res.get('offset')}~{end_pos} 字符（共 {total} 字符），"
                            f"可传 offset={end_pos} 继续分页读取]"
                        )
                    return content
            except (FileNotFoundError, ValueError, PermissionError) as exc:
                return f"❌ 读取工作区文件失败: {exc}"

        if resolved_ws_path is None and isinstance(file_path, str) and file_path.strip().startswith("skill://"):
            skill_run = _get_tool_dep(self, "skill_package_run", None)
            if skill_run is None:
                return "❌ 当前会话未启用技能包能力，无法读取 skill:// 资源"
            try:
                res = skill_run.read_uri(file_path.strip())
                text = res.get("content") if isinstance(res, dict) else str(res)
                if not isinstance(text, str):
                    text = json.dumps(res, ensure_ascii=False, indent=2)
                chunk = text[start_offset : start_offset + limit]
                end_pos = start_offset + len(chunk)
                if end_pos < len(text):
                    return (
                        f"{chunk}\n\n[... 已读取第 {start_offset}~{end_pos} 字符（共 {len(text)} 字符），"
                        f"可传 offset={end_pos} 继续分页读取]"
                    )
                return chunk
            except (ValueError, PermissionError) as exc:
                return f"❌ 读取技能包资源失败: {exc}"

        path = resolved_ws_path if resolved_ws_path is not None else self._resolve_readable_path(file_path)
        if not path:
            return f"❌ 文件不存在: '{file_path}'"

        cat, ftype = get_file_category_and_type(os.path.basename(path))
        if ftype == "docx":
            try:
                from .file_parser import validate_zip_archive
                validate_zip_archive(path)
                import docx
                doc = docx.Document(path)
                paras = [p.text for p in doc.paragraphs if p.text]
                full_text = "\n\n".join(paras)
                total_len = len(full_text)
                if start_offset > 0:
                    chunk = full_text[start_offset : start_offset + limit]
                else:
                    chunk = full_text[:limit]
                end_pos = start_offset + len(chunk)
                if end_pos < total_len:
                    return (
                        f"{chunk}\n\n[... DOCX 已读取第 {start_offset}~{end_pos} 字符（共 {total_len} 字符），"
                        f"可传 offset={end_pos} 继续分页读取]"
                    )
                return chunk or ("已到文档末尾。" if start_offset > 0 and total_len > 0 else "文档内容为空。")
            except Exception as e:
                return f"读取 DOCX 失败: {e!s}"
        elif ftype == "pdf":
            try:
                from .file_parser import MAX_PDF_FILE_BYTES, MAX_PDF_PAGES
                if os.path.getsize(path) > MAX_PDF_FILE_BYTES:
                    return (
                        "读取 PDF 失败: PDF 文件超过 "
                        f"{MAX_PDF_FILE_BYTES // (1024 * 1024)} MiB 限制"
                    )
                import pypdf
                reader = pypdf.PdfReader(path)
                if len(reader.pages) > MAX_PDF_PAGES:
                    return f"读取 PDF 失败: PDF 页数超过 {MAX_PDF_PAGES} 页限制"
                pages_text = []
                total_chars = 0
                collect_cap = start_offset + limit
                for page in reader.pages:
                    page_text = page.extract_text() or ""
                    if not page_text:
                        continue
                    remaining = collect_cap - total_chars
                    if remaining <= 0:
                        break
                    pages_text.append(page_text[:remaining])
                    total_chars += min(len(page_text), remaining)
                full_text = "\n\n".join(pages_text)
                chunk = full_text[start_offset : start_offset + limit] if start_offset > 0 else full_text[:limit]
                if total_chars >= collect_cap:
                    end_pos = start_offset + len(chunk)
                    return (
                        f"{chunk}\n\n[... PDF 已读取第 {start_offset}~{end_pos} 字符，"
                        f"可传 offset={end_pos} 继续读取]"
                    )
                return chunk or ("已到文档末尾。" if start_offset > 0 else "PDF 内容为空或仅包含扫描图片。")
            except Exception as e:
                return f"读取 PDF 失败: {e!s}"
        elif ftype in ("xlsx", "xls", "csv"):
            summary_info = parse_file_summary(path, os.path.basename(path))
            return summary_info.get("summary", "")

        text, total_chars = read_text_slice(path, offset=start_offset, max_chars=limit)
        if not text:
            return "已到达文件末尾（无更多内容）。" if start_offset > 0 and total_chars > 0 else "文件内容为空。"
        end_pos = start_offset + len(text)
        if end_pos < total_chars:
            return (
                f"{text}\n\n[... 已读取第 {start_offset}~{end_pos} 字符（总长 {total_chars} 字符），"
                f"可用 read_file(file_path=\"{os.path.basename(path)}\", offset={end_pos}, max_chars={limit}) 继续分页读取]"
            )
        return text


class ListFilesTool(Tool):
    name = "list_files"
    concurrent_safe = True
    description = "列出当前智能体作用域内可读取的上传文件和产出文件，仅返回文件名、大小、类型、时间与历史引用状态。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list[dict[str, Any]]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        files = bot_manager.list_bot_files(bot_id)
        result = [
            {
                key: item[key]
                for key in (
                    "name",
                    "original_name",
                    "size",
                    "size_formatted",
                    "category",
                    "type",
                    "created_at",
                    "is_referenced",
                )
                if key in item
            }
            for item in files
        ]
        try:
            from .tool_workspace import _build_workspace_service_for_tool

            ws_svc = _build_workspace_service_for_tool(bot_id, bot_manager)
            for item in ws_svc.list_files():
                result.append(
                    {
                        "name": item["uri"],
                        "original_name": item["path"],
                        "size": item["size_bytes"],
                        "category": f"workspace:{item['area']}",
                        "type": item["content_type"],
                        "created_at": item["updated_at"],
                        "cloud_synced": item["cloud_synced"],
                    }
                )
        except Exception:
            pass
        return result


class SearchKnowledgeTool(Tool):
    name = "search_knowledge"
    concurrent_safe = True
    description = (
        "在当前智能体挂载的企业私有知识库、运维手册与业务规范中检索相关文档段落。"
        "当遇到腾讯云 IM 错误排查规范、特定内部群规、违规处置流程、网络故障排查 SOP 或私有配置要求时，调用此工具获取精准规范依据。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "检索关键词或问题描述，例如 '解散群规范', '错误码10007排查', '敏感词处置流程'"
        }
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        rag_mgr: Any | None = None,
        allow_private_knowledge: bool = True,
        selected_shared_kb_ids: list[str] | None = None,
        include_private_kb: bool = True,
        top_k: int = 4,
        min_score: float = 0.05,
    ):
        super().__init__()
        from .rag_manager import rag_manager
        _register_tool_deps(
            self,
            bot_id=bot_id,
            rag_mgr=rag_mgr or rag_manager,
            allow_private_knowledge=allow_private_knowledge,
            selected_shared_kb_ids=(
                list(selected_shared_kb_ids)
                if selected_shared_kb_ids is not None
                else None
            ),
            include_private_kb=bool(include_private_kb),
            top_k=max(1, min(20, int(top_k))),
            min_score=max(0.0, min(1.0, float(min_score))),
        )

    def forward(self, query: str) -> str:
        if not _get_tool_dep(self, "allow_private_knowledge", True):
            return "当前公共智能体不提供企业私有知识库检索。"
        bot_id = _get_tool_dep(self, "bot_id")
        rag_mgr = _get_tool_dep(self, "rag_mgr")
        selected_shared_kb_ids = _get_tool_dep(self, "selected_shared_kb_ids", None)
        include_private_kb = bool(_get_tool_dep(self, "include_private_kb", True))
        top_k = max(1, min(20, int(_get_tool_dep(self, "top_k", 4))))
        min_score = max(0.0, min(1.0, float(_get_tool_dep(self, "min_score", 0.05))))
        if not include_private_kb and selected_shared_kb_ids is not None and len(selected_shared_kb_ids) == 0:
            return "当前会话已临时关闭所有知识库检索（未选择私有库或共享库）。"
        results = rag_mgr.search(
            bot_id,
            query,
            top_k=top_k,
            min_score=min_score,
            shared_kb_ids=selected_shared_kb_ids,
            include_private=include_private_kb,
        )
        if not results:
            from .rag_query_rewrite import expand_query_locally

            expanded = expand_query_locally(query)
            if expanded:
                results = rag_mgr.search(
                    bot_id,
                    expanded,
                    top_k=top_k,
                    min_score=min_score,
                    shared_kb_ids=selected_shared_kb_ids,
                    include_private=include_private_kb,
                )
        if not results:
            return f"未在企业知识库中检索到与「{query}」相关的文档段落。请尝试更通用的关键词或查阅官方接口文档。"

        from ..runtime_context import record_citations, runtime_handle_registry

        record_citations(results)
        handle_reg = runtime_handle_registry.get()
        mode = results[0].get("retrieval_mode") or "bm25"
        scope_parts: list[str] = []
        if include_private_kb:
            scope_parts.append("本助手私有库")
        if selected_shared_kb_ids is None or len(selected_shared_kb_ids) > 0:
            scope_parts.append("本会话生效共享库")
        scope_label = " + ".join(scope_parts) or "知识库"
        lines = [
            f"🔍 在知识库（{scope_label}）中找到 {len(results)} 条相关依据（检索模式: {mode}，请在最终回答中用对应引用标注来源）：\n"
        ]
        from .output_budget import apply_fair_item_budgets

        raw_contents = [str(r.get("content") or "") for r in results]
        budgeted_contents = apply_fair_item_budgets(raw_contents, total_chars=12_000)

        for idx, (r, content_text) in enumerate(zip(results, budgeted_contents), 1):
            if r.get("kb_scope") == "shared":
                kb_name = str(r.get("kb_name") or "").strip()
                source_tag = f"共享库·{kb_name}" if kb_name else "共享库"
                if handle_reg is not None:
                    doc_handle = handle_reg.mint_doc(
                        doc_id=str(r.get("doc_id") or ""),
                        kb_scope="shared",
                        kb_id=str(r.get("kb_id") or ""),
                        doc_name=str(r.get("doc_name") or ""),
                    )
                    id_hint = f"doc_id=`{doc_handle}`"
                else:
                    id_hint = f"doc_id=`{r.get('doc_id')}`, kb_id=`{r.get('kb_id')}`"
            else:
                source_tag = "私有库"
                if handle_reg is not None:
                    doc_handle = handle_reg.mint_doc(
                        doc_id=str(r.get("doc_id") or ""),
                        kb_scope="private",
                        doc_name=str(r.get("doc_name") or ""),
                    )
                    id_hint = f"doc_id=`{doc_handle}`"
                else:
                    id_hint = f"doc_id=`{r.get('doc_id')}`"
            citation = r.get("citation") or f"[{r.get('doc_name')}#{r.get('chunk_index', 0)}]"
            exp_range = r.get("expanded_range")
            merged_indices = r.get("merged_chunk_indices")
            if isinstance(exp_range, list) and len(exp_range) == 2:
                range_hint = f", 片段 #{exp_range[0]}-#{exp_range[1]}"
            elif isinstance(merged_indices, list) and len(merged_indices) > 1:
                range_hint = f", 合并片段 #{merged_indices[0]}-#{merged_indices[-1]}"
            else:
                range_hint = f", 片段 #{r.get('chunk_index', 0)}"
            lines.append(
                f"【{idx}】({source_tag}) {citation} - {r.get('title')} "
                f"(相关度: {r.get('score')}, {id_hint}{range_hint}):"
            )
            if r.get("faq_direct_hit"):
                lines.append("【FAQ 高置信标准答案：请优先直接采用以下标准回答，勿随意改写关键结论】")
            lines.append(f"{content_text}\n")
        if handle_reg is not None:
            lines.append("提示：如需查看某篇命中文档的完整相邻章节，请直接传入上方返回的文档句柄，例如 `read_knowledge_doc(doc_id='doc_1', start_chunk=...)`。")
        else:
            lines.append("提示：如需查看某篇命中文档的完整相邻章节，可调用 `read_knowledge_doc(doc_id=..., kb_scope=..., kb_id=..., start_chunk=...)`。")
        return "\n".join(lines)


class ReadKnowledgeDocTool(Tool):
    name = "read_knowledge_doc"
    concurrent_safe = True
    description = (
        "按文档句柄或 ID 分段精读当前会话有权访问的知识库文档（私有库或已挂载/本会话选定的共享库）。"
        "当 `search_knowledge` 命中线索后需要阅读完整 SOP、排障步骤或代码样例时调用；在会话中请直接传入返回的文档句柄（如 `doc_1`）。"
    )
    inputs = {
        "doc_id": {
            "type": "string",
            "description": "`search_knowledge` 返回的文档句柄（如 `doc_1`）或文档 ID",
        },
        "kb_scope": {
            "type": "string",
            "description": "知识库来源：'private'（私有库，默认）或 'shared'（共享知识库）",
            "nullable": True,
        },
        "kb_id": {
            "type": "string",
            "description": "当 kb_scope='shared' 时必填，取自 `search_knowledge` 返回的 kb_id",
            "nullable": True,
        },
        "start_chunk": {
            "type": "integer",
            "description": "起始切片序号（从 0 开始，默认 0）",
            "nullable": True,
        },
        "max_chunks": {
            "type": "integer",
            "description": "最多连续读取切片数（1-12，默认 8）",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(
        self,
        bot_id: str,
        rag_mgr: Any | None = None,
        allow_private_knowledge: bool = True,
        selected_shared_kb_ids: list[str] | None = None,
        include_private_kb: bool = True,
    ):
        super().__init__()
        from .rag_manager import rag_manager

        _register_tool_deps(
            self,
            bot_id=bot_id,
            rag_mgr=rag_mgr or rag_manager,
            allow_private_knowledge=allow_private_knowledge,
            selected_shared_kb_ids=(
                list(selected_shared_kb_ids)
                if selected_shared_kb_ids is not None
                else None
            ),
            include_private_kb=bool(include_private_kb),
        )

    def forward(
        self,
        doc_id: str,
        kb_scope: str | None = "private",
        kb_id: str | None = None,
        start_chunk: int | None = 0,
        max_chunks: int | None = 8,
    ) -> str:
        clean_doc_id = str(doc_id or "").strip()
        if not clean_doc_id:
            return "❌ doc_id 不能为空。"
        norm_scope = str(kb_scope or "private").strip().lower()
        if norm_scope not in {"private", "shared"}:
            return "❌ kb_scope 仅支持 'private' 或 'shared'。"

        bot_id = _get_tool_dep(self, "bot_id")
        rag_mgr = _get_tool_dep(self, "rag_mgr")
        allow_private_knowledge = bool(_get_tool_dep(self, "allow_private_knowledge", True))
        selected_shared_kb_ids = _get_tool_dep(self, "selected_shared_kb_ids", None)
        include_private_kb = bool(_get_tool_dep(self, "include_private_kb", True))

        safe_start = max(0, int(start_chunk or 0))
        safe_limit = max(1, min(12, int(max_chunks or 8)))
        max_total_chars = 12_000

        detail: dict[str, Any] | None = None
        kb_name = "私有知识库"
        clean_kb_id = str(kb_id or "").strip()
        display_doc_id = clean_doc_id

        from ..runtime_context import runtime_handle_registry
        from .handle_registry import HandleResolutionError

        handle_reg = runtime_handle_registry.get()
        if handle_reg is not None:
            try:
                resolved_doc = handle_reg.resolve_doc(clean_doc_id)
            except HandleResolutionError as exc:
                return f"❌ {exc} 请先调用 `search_knowledge` 检索并传入返回的有效文档句柄（如 `doc_1`）。"
            clean_doc_id = resolved_doc["doc_id"]
            norm_scope = resolved_doc["kb_scope"]
            clean_kb_id = resolved_doc["kb_id"]
            display_doc_id = resolved_doc["handle"]

        if norm_scope == "private":
            if not allow_private_knowledge:
                return "❌ 当前公共智能体不提供企业私有知识库读取。"
            if not include_private_kb:
                return "❌ 当前会话已临时关闭私有知识库访问。"
            if not rag_mgr._bot_scope_matches_runtime(bot_id):
                return "❌ 当前认证范围无权访问该智能体的私有知识库。"
            detail = rag_mgr.get_document_detail(bot_id, clean_doc_id)
        else:
            if not clean_kb_id:
                return "❌ 读取共享知识库文档时必须提供 kb_id。"
            if not rag_mgr._bot_scope_matches_runtime(bot_id):
                return "❌ 当前认证范围无权访问该智能体的共享知识库。"
            from .shared_kb import SharedKnowledgeService

            scope = rag_mgr._metadata_scope(bot_id)
            shared_svc = SharedKnowledgeService(rag_mgr)
            tenant_kbs = shared_svc.list_kbs(
                issuer=scope.get("issuer"),
                tenant_id=scope.get("tenant_id"),
            )
            tenant_kb_map = {str(k["kb_id"]): k for k in tenant_kbs}
            if selected_shared_kb_ids is None:
                allowed_ids = set(
                    shared_svc.list_bot_linked_kb_ids(
                        bot_id,
                        issuer=scope.get("issuer"),
                        tenant_id=scope.get("tenant_id"),
                        owner_subject=scope.get("owner_subject", ""),
                    )
                ) & set(tenant_kb_map.keys())
            else:
                allowed_ids = set(selected_shared_kb_ids) & set(tenant_kb_map.keys())
            if clean_kb_id not in allowed_ids:
                return f"❌ 无权读取共享知识库 `{clean_kb_id}`（未挂载、未在本会话选定或不属于当前租户）。"
            kb_name = str(tenant_kb_map[clean_kb_id].get("name") or "共享知识库")
            detail = shared_svc.get_document_detail(
                clean_kb_id,
                clean_doc_id,
                issuer=scope.get("issuer"),
                tenant_id=scope.get("tenant_id"),
            )

        if not detail or not isinstance(detail.get("doc"), dict):
            return f"未找到文档 `{clean_doc_id}`。"
        doc = detail["doc"]
        if doc.get("enabled") is False:
            return f"文档《{doc.get('name') or clean_doc_id}》已停用或尚未完成索引，无法读取。"

        all_chunks = [
            c for c in (detail.get("chunks") or [])
            if isinstance(c, dict) and c.get("enabled") is not False
        ]
        all_chunks.sort(key=lambda c: int(c.get("chunk_index", 0) or 0))
        if not all_chunks:
            return f"文档《{doc.get('name') or clean_doc_id}》暂无可用切片。"

        window = [c for c in all_chunks if int(c.get("chunk_index", 0) or 0) >= safe_start][:safe_limit]
        if not window:
            max_idx = int(all_chunks[-1].get("chunk_index", 0) or 0)
            return f"起始序号 {safe_start} 超出文档范围（有效切片序号 0..{max_idx}）。"

        doc_name = str(doc.get("name") or clean_doc_id)
        total_chunks = len(all_chunks)
        rendered_parts: list[str] = []
        citation_items: list[dict[str, Any]] = []
        used_chars = 0
        truncated = False
        last_shown_idx = safe_start

        for c in window:
            c_idx = int(c.get("chunk_index", 0) or 0)
            c_title = str(c.get("title") or doc_name)
            c_text = str(c.get("content") or "").strip()
            citation = (
                f"[共享库:{kb_name}/{doc_name}#{c_idx}]"
                if norm_scope == "shared"
                else f"[{doc_name}#{c_idx}]"
            )
            block = f"### {citation} - {c_title}\n{c_text}\n"
            if rendered_parts and used_chars + len(block) > max_total_chars:
                truncated = True
                break
            if not rendered_parts and len(block) > max_total_chars:
                block = block[:max_total_chars] + "\n... [单段过长已截断]"
                truncated = True
            rendered_parts.append(block)
            used_chars += len(block)
            last_shown_idx = c_idx
            citation_items.append(
                {
                    "doc_id": clean_doc_id,
                    "doc_name": doc_name,
                    "chunk_index": c_idx,
                    "kb_scope": norm_scope,
                    "kb_id": clean_kb_id if norm_scope == "shared" else None,
                    "kb_name": kb_name,
                    "citation": citation,
                    "title": c_title,
                    "content": c_text,
                    "retrieval_mode": "read_doc",
                }
            )

        from ..runtime_context import record_citations

        record_citations(citation_items)
        source_tag = f"共享库·{kb_name}" if norm_scope == "shared" else "私有库"
        header = (
            f"📖 文档《{doc_name}》（{source_tag}, doc_id=`{display_doc_id}`, "
            f"本次读取 #{int(window[0].get('chunk_index', 0) or 0)}-#{last_shown_idx} / 共 {total_chunks} 个启用切片）：\n\n"
        )
        next_candidates = [c for c in all_chunks if int(c.get("chunk_index", 0) or 0) > last_shown_idx]
        footer = ""
        if truncated or next_candidates:
            next_start = int(next_candidates[0].get("chunk_index", last_shown_idx + 1) or (last_shown_idx + 1)) if next_candidates else last_shown_idx + 1
            if handle_reg is not None:
                footer = f"\n---\n后续还有内容，可继续调用 `read_knowledge_doc(doc_id='{display_doc_id}', start_chunk={next_start})`。"
            else:
                footer = f"\n---\n后续还有内容，可继续调用 `read_knowledge_doc(doc_id='{clean_doc_id}', kb_scope='{norm_scope}'{f', kb_id={clean_kb_id!r}' if norm_scope == 'shared' else ''}, start_chunk={next_start})`。"
        return header + "\n".join(rendered_parts) + footer


class AskUserTool(Tool):
    name = "ask_user"
    description = (
        "向发起本轮对话的用户提出 1-4 个选择题，并暂停执行直到用户作答（最长等待 5 分钟，每轮最多 3 次）。"
        "使用场景：缺少无法自行查询或合理假设的关键信息；存在多个合理方案且选错代价高；需要用户偏好；"
        "用户明确要求访谈、拷问方案或逐轮问答（包括技能包要求提问后等待回答）。"
        "访谈问题应通过此工具展示并等待回答，不要仅在最终回复里列出问卷。"
        "能通过工具、文档或稳妥默认值解决的问题不要问；不要用它确认高危操作（高危操作有独立审批）；"
        "绝不能用它收集密码、令牌、密钥等凭据。"
        "每题提供 2-4 个互斥且具体的选项，推荐项放在第一位并设 recommended=true；"
        "question 只写不带题号的简短题干，不要在题干中重复列出选项或选项说明。"
        "选项名称只放 options[].label，不带①②或1、2等序号；取舍说明只放 options[].description。"
        "界面会自动显示题号和独立选项。"
        "界面会自动提供“其他”自由输入，不要自行添加“其他”选项。"
        "返回 dict：status 为 answered、skipped、replied、timeout、cancelled 或 unavailable；"
        "answers 为 [{question_id, question, selected: [选项文字], other}]；text 为用户直接回复的文字；message 为后续处理建议。"
        "收到 skipped、timeout 或 unavailable 时，本次运行停止追问，未回答事项继续待确认；"
        "只能整理带有明确假设的草案，不能当作用户同意或定案。后续新运行补答后可继续访谈。"
    )
    inputs = {
        "questions": {
            "type": "array",
            "description": (
                "问题列表，每项为 {'question': 不含题号和选项列表的简短题干, 'header': 可选的不超过 12 字短标签, "
                "'options': [{'label': 选项文字, 'description': 可选的取舍说明, 'recommended': 可选布尔}], "
                "'multi_select': 可选布尔，默认单选}"
            ),
        }
    }
    output_type = "object"

    def __init__(self, question_requester: Any | None = None, interaction_recorder: Any | None = None):
        super().__init__()
        _register_tool_deps(
            self,
            question_requester=question_requester,
            interaction_recorder=interaction_recorder,
        )

    def forward(self, questions: Any) -> dict:
        from .questions import (
            DEFAULT_QUESTION_TIMEOUT_SECONDS,
            build_tool_result,
            new_question_set_id,
            normalize_questions,
        )

        if isinstance(questions, str):
            with suppress(ValueError):
                questions = json.loads(questions)
        # Malformed questions raise so the model sees the reason and can fix
        # the call; nothing is shown to the user in that case.
        normalized = normalize_questions(questions)
        requester = _get_tool_dep(self, "question_requester")
        if not requester:
            return build_tool_result("unavailable")
        question_id = new_question_set_id()
        response = requester({
            "question_id": question_id,
            "questions": normalized,
            "timeout_seconds": DEFAULT_QUESTION_TIMEOUT_SECONDS,
        }) or {}
        status = response.get("status") if isinstance(response, dict) else None
        if status not in {"answered", "skipped", "replied", "timeout", "cancelled", "unavailable"}:
            status = "unavailable"
        result = build_tool_result(
            status,
            answers=response.get("answers"),
            text=response.get("text"),
            message=response.get("message"),
        )
        recorder = _get_tool_dep(self, "interaction_recorder")
        if recorder and status != "unavailable":
            recorded_qid = (
                str(response.get("question_id") or "").strip()
                if isinstance(response, dict)
                else ""
            ) or question_id
            with suppress(Exception):
                recorder({
                    "kind": "question",
                    "question_id": recorded_qid,
                    "questions": normalized,
                    "status": status,
                    "answers": result["answers"],
                    "text": result["text"],
                    "resolved_at": time.time(),
                })
        return result


class RequestSecureFormTool(Tool):
    name = "request_secure_form"
    description = (
        "当需要用户填写 API Key、Token、密码、客户端密钥或技能环境变量等敏感凭据时，调用此工具挂起当前任务并展示加密表单。"
        "用户填写的明文值会直接加密写入系统凭据库，绝不会进入对话历史、检查点或大模型上下文；"
        "工具只会返回 saved_fields（已保存字段名）和 secret_refs（不透明引用 ID）。"
        "绝不要在普通聊天或 ask_user 中索要明文密码或密钥。"
        "target_kind 支持：'bot_secret'（当前智能体用户级加密密钥）、'skill_env'（需传 target_id 为技能资产 ID）、"
        "'mcp_secret'（需传 target_id 为当前用户的个人 MCP 连接 ID，字段名仅支持 token/api_key/client_secret 或 header.<Name>）。"
    )
    inputs = {
        "title": {
            "type": "string",
            "description": "加密表单标题（不超过 120 字）",
        },
        "target_kind": {
            "type": "string",
            "description": "存储目标类型：bot_secret / skill_env / mcp_secret",
        },
        "fields": {
            "type": "array",
            "description": (
                "1-8 个字段定义列表，每项为 {'name': 字段名, 'label': 展示标签, "
                "'description': 可选说明, 'placeholder': 可选占位提示, 'required': 可选布尔(默认 true), 'secret': 可选布尔(默认 true)}"
            ),
        },
        "target_id": {
            "type": "string",
            "nullable": True,
            "description": "目标资产 ID（skill_env 与 mcp_secret 必填；bot_secret 可留空默认当前智能体）",
        },
        "description": {
            "type": "string",
            "nullable": True,
            "description": "可选的表单说明（不超过 400 字）",
        },
    }
    output_type = "object"

    def __init__(self, secure_form_requester: Any | None = None, interaction_recorder: Any | None = None):
        super().__init__()
        _register_tool_deps(
            self,
            secure_form_requester=secure_form_requester,
            interaction_recorder=interaction_recorder,
        )

    def forward(
        self,
        title: str,
        target_kind: str,
        fields: Any,
        target_id: str | None = None,
        description: str | None = None,
    ) -> dict:
        from .secure_forms import (
            DEFAULT_SECURE_FORM_TIMEOUT_SECONDS,
            build_secure_form_tool_result,
            new_secure_form_id,
            normalize_secure_form,
        )

        if isinstance(fields, str):
            with suppress(ValueError):
                fields = json.loads(fields)
        spec = normalize_secure_form(
            title=title,
            target_kind=target_kind,
            target_id=target_id or "",
            description=description or "",
            fields=fields,
        )
        requester = _get_tool_dep(self, "secure_form_requester")
        if not requester:
            return build_secure_form_tool_result(
                "unavailable",
                target_kind=spec["target_kind"],
                target_id=spec["target_id"],
            )
        form_id = new_secure_form_id()
        response = requester({
            "form_id": form_id,
            **spec,
            "timeout_seconds": DEFAULT_SECURE_FORM_TIMEOUT_SECONDS,
        }) or {}
        status = response.get("status") if isinstance(response, dict) else None
        if status not in {"submitted", "cancelled", "expired", "unavailable"}:
            status = "unavailable"
        result = build_secure_form_tool_result(
            status,
            target_kind=str((response.get("target_kind") if isinstance(response, dict) else "") or spec["target_kind"]),
            target_id=str((response.get("target_id") if isinstance(response, dict) else "") or spec["target_id"]),
            saved_fields=response.get("saved_fields") if isinstance(response, dict) else None,
            secret_refs=response.get("secret_refs") if isinstance(response, dict) else None,
            message=response.get("message") if isinstance(response, dict) else None,
        )
        recorder = _get_tool_dep(self, "interaction_recorder")
        if recorder and status != "unavailable":
            recorded_fid = (
                str(response.get("form_id") or "").strip()
                if isinstance(response, dict)
                else ""
            ) or form_id
            with suppress(Exception):
                recorder({
                    "kind": "secure_form",
                    "form_id": recorded_fid,
                    "title": spec["title"],
                    "description": spec["description"],
                    "target_kind": result["target_kind"],
                    "target_id": result["target_id"],
                    "fields": spec["fields"],
                    "status": status,
                    "saved_fields": result["saved_fields"],
                    "resolved_at": time.time(),
                })
        return result


def build_bot_tools(
    bot_id: str,
    bot_manager: BotManager,
    tim_client: TimClient,
    engine: Any | None = None,
    call_chain: list[str] | None = None,
    approval_requester: Any | None = None,
    cloud_client: Any | None = None,
    orchestration_recorder: Any | None = None,
    include_knowledge_tool: bool = True,
    *,
    capability_snapshot=None,
    capability_context: str = "agent",
    question_requester: Any | None = None,
    secure_form_requester: Any | None = None,
    interaction_recorder: Any | None = None,
    plan_recorder: Any | None = None,
    sandbox_template: str | None = None,
) -> list[Tool]:
    """Compatibility entry point; registration and policy belong to the catalog."""
    from .capabilities import CapabilityContext, build_capability_tools

    return build_capability_tools(CapabilityContext(
        bot_id, bot_manager, tim_client, cloud_client=cloud_client, engine=engine,
        call_chain=call_chain, approval_requester=approval_requester,
        orchestration_recorder=orchestration_recorder,
        include_knowledge_tool=include_knowledge_tool,
        kind=capability_context, snapshot=capability_snapshot,
        question_requester=question_requester,
        secure_form_requester=secure_form_requester,
        interaction_recorder=interaction_recorder,
        plan_recorder=plan_recorder,
        sandbox_template=sandbox_template,
    ))
