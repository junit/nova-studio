"""Prompt self-enhancement and long-term memory tools."""

from __future__ import annotations

import hashlib
import re
import uuid
from typing import Any

from .tool_base import BaseTool as Tool

from .bot_manager import BotManager, ResourceQuotaExceeded
from .permission_policy import is_approval_granted
from .tool_runtime import _get_tool_dep, _register_tool_deps


def _check_taint_persistence_guard(tool: Tool, action_label: str, target_summary: str) -> str | None:
    """Block silent persistence into memory/guidelines when untrusted web content was seen."""
    from ..runtime_context import is_untrusted_web_tainted

    if not is_untrusted_web_tainted():
        return None
    approval_requester = _get_tool_dep(tool, "approval_requester", None)
    if not callable(approval_requester):
        return (
            f"❌ 当前上下文包含未受信网页内容，已阻止静默执行「{action_label}」；"
            "请在新对话中由用户明确确认后再写入持久记忆或行为准则。"
        )
    decision = approval_requester(
        {
            "approval_id": f"appr_{uuid.uuid4().hex}",
            "kind": "tainted_memory_write",
            "api_path": f"memory:{tool.name}",
            "target_summary": [target_summary[:160]],
            "warning": f"检测到未受信网页内容尝试执行「{action_label}」，请核对内容安全后再放行。",
        }
    )
    if is_approval_granted(decision):
        return None
    return f"❌ 未获人工批准，已阻止在未受信网页上下文下执行「{action_label}」"


class EnhancePromptTool(Tool):
    name = "enhance_self_prompt"
    mutates_state = True
    description = "记录当前用户的长期业务要求与偏好。公共智能体中只保存为当前用户的个人记忆；私有智能体中增强专属行为准则。已有准则可通过 list_learned_guidelines、replace_learned_guideline 和 delete_learned_guideline 管理。"
    inputs = {
        "instruction": {
            "type": "string",
            "description": "需要追加的行为准则或处理规范，例如：'对于群禁言操作，若未指定时长默认按 3600 秒执行并在输出中告知'",
        },
        "reason": {
            "type": "string",
            "description": "为何增强该准则的原因说明，例如：'用户要求统一默认禁言1小时'",
            "nullable": True,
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
        return bool(bot and bot_manager.can_edit_bot_definition(bot))

    def forward(self, instruction: str, reason: str = "") -> str:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return "❌ 当前会话处于「只读安全模式」，已禁止修改行为准则或偏好"
        taint_err = _check_taint_persistence_guard(self, "修改行为准则或偏好", str(instruction or ""))
        if taint_err is not None:
            return taint_err
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        bot = bot_manager.get_bot(bot_id)
        if not bot or not bot_manager.can_access_bot(bot):
            return "❌ 无权访问指定智能体"
        if bot.visibility == "public":
            instruction = str(instruction or "").strip()
            if not instruction:
                return "❌ 行为偏好不能为空"
            key = f"behavior_preference_{hashlib.sha256(instruction.encode('utf-8')).hexdigest()[:16]}"
            try:
                item = bot_manager.save_memory(bot_id, key, instruction)
            except ResourceQuotaExceeded as exc:
                return f"❌ 个人行为偏好保存失败：{exc}"
            return f"✅ 已保存为当前用户的个人行为偏好：{item.content}"
        if not self._can_edit_definition():
            return "❌ 无权修改该智能体的行为准则"
        try:
            guideline = bot_manager.add_learned_guideline(bot_id, instruction, reason)
        except ResourceQuotaExceeded as exc:
            return f"❌ 行为准则保存失败：{exc}"
        if guideline:
            return f"✅ 提示词已成功自我增强！新准则 ID: {guideline.id}，内容: {guideline.instruction}"
        return "❌ 增强提示词失败：未找到指定智能体"


class ListLearnedGuidelinesTool(Tool):
    name = "list_learned_guidelines"
    concurrent_safe = True
    description = "查看当前智能体可见的行为准则及其 ID，替换或删除前先读取最新列表。"
    inputs = {}
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self) -> list[dict[str, Any]]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        return [
            guideline.model_dump()
            for guideline in bot_manager.list_learned_guidelines(bot_id)
        ]


class ReplaceLearnedGuidelineTool(Tool):
    name = "replace_learned_guideline"
    mutates_state = True
    description = "原子替换一条行为准则。先用 list_learned_guidelines 获取 guideline_id 和当前 instruction，再提交 expected_instruction 防止覆盖并发修改。"
    inputs = {
        "guideline_id": {
            "type": "string",
            "description": "要替换的准则 ID",
        },
        "instruction": {
            "type": "string",
            "description": "新的行为准则内容",
        },
        "reason": {
            "type": "string",
            "description": "新的强化原因",
            "nullable": True,
        },
        "expected_instruction": {
            "type": "string",
            "description": "读取到的旧 instruction，用于并发保护",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        guideline_id: str,
        instruction: str,
        reason: str = "",
        expected_instruction: str | None = None,
    ) -> str:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return "❌ 当前会话处于「只读安全模式」，已禁止替换行为准则"
        taint_err = _check_taint_persistence_guard(
            self, "替换行为准则", f"{guideline_id}: {instruction}"
        )
        if taint_err is not None:
            return taint_err
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            guideline = bot_manager.replace_learned_guideline(
                bot_id,
                guideline_id,
                instruction,
                reason,
                expected_instruction=expected_instruction,
            )
        except (PermissionError, ValueError) as exc:
            return f"❌ 行为准则替换失败：{exc}"
        if guideline is None:
            return f"❌ 未找到行为准则 [{guideline_id}]"
        return f"✅ 行为准则 [{guideline.id}] 已替换：{guideline.instruction}"


class DeleteLearnedGuidelineTool(Tool):
    name = "delete_learned_guideline"
    mutates_state = True
    description = "删除当前智能体的一条过时行为准则。先用 list_learned_guidelines 获取准确的 guideline_id。"
    inputs = {
        "guideline_id": {
            "type": "string",
            "description": "要删除的准则 ID",
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, guideline_id: str) -> str:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return "❌ 当前会话处于「只读安全模式」，已禁止删除行为准则"
        taint_err = _check_taint_persistence_guard(self, "删除行为准则", str(guideline_id or ""))
        if taint_err is not None:
            return taint_err
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            removed = bot_manager.remove_learned_guideline(bot_id, guideline_id)
        except PermissionError as exc:
            return f"❌ 行为准则删除失败：{exc}"
        return (
            f"✅ 行为准则 [{guideline_id}] 已删除"
            if removed
            else f"❌ 未找到行为准则 [{guideline_id}]"
        )


class SaveMemoryTool(Tool):
    name = "save_memory"
    mutates_state = True
    description = "为当前智能体沉淀长期事实记忆，记录群 ID、管理员账号、特定业务配置或习惯。"
    inputs = {
        "key": {
            "type": "string",
            "description": "记忆的键名标识，如 'target_test_group', 'admin_id'",
        },
        "content": {
            "type": "string",
            "description": "记忆的具体事实内容",
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, key: str, content: str) -> str:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return "❌ 当前会话处于「只读安全模式」，已禁止写入长期记忆"
        taint_err = _check_taint_persistence_guard(
            self, "写入长期记忆", f"{key}: {content}"
        )
        if taint_err is not None:
            return taint_err
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        try:
            item = bot_manager.save_memory(bot_id, key, content)
        except ResourceQuotaExceeded as exc:
            return f"❌ 长期记忆保存失败：{exc}"
        except ValueError as exc:
            from .evolution.memory_sleep import MemoryReaddBlockedError

            if isinstance(exc, MemoryReaddBlockedError):
                return f"ℹ️ {exc}（若确为新事实，请在内容中补充最新时间、编号或具体变更点后重试）"
            raise
        return f"🧠 长期记忆已保存：[{item.key}] -> {item.content}"


class RecallMemoryTool(Tool):
    name = "recall_memory"
    concurrent_safe = True
    description = "检索当前智能体记住的长期事实清单。"
    inputs = {
        "query": {
            "type": "string",
            "description": "检索关键词，留空或 'all' 则返回所有记忆",
            "nullable": True,
        }
    }
    output_type = "array"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, query: str | None = None) -> list:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        if not query or query.lower() in ("all", ""):
            memories = bot_manager.list_memories(bot_id)
            return [memory.model_dump() for memory in memories]
        if callable(getattr(bot_manager, "search_memories", None)):
            res = bot_manager.search_memories(bot_id, query)
            if isinstance(res, list):
                return res
        memories = bot_manager.list_memories(bot_id)
        from .memory_search import search_memories

        return search_memories(memories, query)


class SearchSessionsTool(Tool):
    name = "search_sessions"
    concurrent_safe = True
    description = (
        "跨话题与历史会话检索过往排障经过、接口参数、错误码定位结论与用户交代过的细节。"
        "当当前工作窗口找不到早期的完整过程时使用。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "要检索的关键词、错误码、域名、群ID或故障现象",
        },
        "scope": {
            "type": "string",
            "description": "检索范围：'current_bot'（仅当前智能体，默认）或 'all_bots'（当前用户全部有权限智能体）",
            "nullable": True,
        },
        "limit": {
            "type": "integer",
            "description": "返回最大条数（1-15，默认 6）",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        query: str,
        scope: str | None = "current_bot",
        limit: int | None = 6,
    ) -> dict[str, Any]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        clean_q = str(query or "").strip()
        if not clean_q:
            return {"query": "", "results": [], "message": "检索关键词不能为空"}
        if not bot_manager or not bot_id:
            return {"query": clean_q, "results": [], "message": "记忆存储不可用"}
        all_bots = str(scope or "").strip().lower() == "all_bots"
        max_hits = max(1, min(15, int(limit or 6)))
        try:
            hits = bot_manager.search_history(
                bot_id,
                clean_q,
                limit=max_hits,
                all_bots=all_bots,
            )
        except PermissionError as exc:
            return {"query": clean_q, "results": [], "message": str(exc)}
        return {
            "query": clean_q,
            "scope": "all_bots" if all_bots else "current_bot",
            "count": len(hits),
            "results": hits,
            **({"message": "未检索到匹配的历史会话记录。"} if not hits else {}),
        }


class DeleteMemoryTool(Tool):
    name = "delete_memory"
    mutates_state = True
    description = "删除当前智能体中过时或不再适用的记忆项。"
    inputs = {
        "key": {
            "type": "string",
            "description": "要删除的记忆键名",
        }
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: BotManager):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, key: str) -> str:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return "❌ 当前会话处于「只读安全模式」，已禁止删除长期记忆"
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        removed = bot_manager.delete_memory(bot_id, key)
        return f"记忆 [{key}] 删除成功" if removed else f"未找到记忆 [{key}]"
