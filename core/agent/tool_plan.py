"""Explicit task planning tool (`update_plan`) for multi-step agent runs."""

from __future__ import annotations

import threading
from typing import Any, Callable

from .tool_base import BaseTool as Tool
from .tool_runtime import _get_tool_dep, _register_tool_deps

MAX_PLAN_ITEMS = 20
MAX_PLAN_CONTENT_CHARS = 200
MAX_PLAN_NOTE_CHARS = 160
_VALID_PLAN_STATUSES = frozenset({"pending", "in_progress", "completed", "cancelled"})
_STATUS_ICON = {
    "pending": "○",
    "in_progress": "◐",
    "completed": "●",
    "cancelled": "✕",
}


def normalize_plan_todos(raw_todos: Any) -> list[dict[str, str]]:
    """Normalize and bound plan checklist items into a stable JSON-safe list."""
    if not isinstance(raw_todos, list):
        return []
    normalized: list[dict[str, str]] = []
    for idx, item in enumerate(raw_todos[:MAX_PLAN_ITEMS]):
        if isinstance(item, str):
            content = item.strip()[:MAX_PLAN_CONTENT_CHARS]
            if not content:
                continue
            normalized.append(
                {
                    "id": f"step-{idx + 1}",
                    "content": content,
                    "status": "pending",
                }
            )
            continue
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or item.get("title") or "").strip()[:MAX_PLAN_CONTENT_CHARS]
        if not content:
            continue
        raw_status = str(item.get("status") or "pending").strip().lower()
        status = raw_status if raw_status in _VALID_PLAN_STATUSES else "pending"
        raw_id = str(item.get("id") or "").strip()[:64] or f"step-{idx + 1}"
        entry: dict[str, str] = {
            "id": raw_id,
            "content": content,
            "status": status,
        }
        note = str(item.get("note") or "").strip()[:MAX_PLAN_NOTE_CHARS]
        if note:
            entry["note"] = note
        normalized.append(entry)
    return normalized


class UpdatePlanTool(Tool):
    """Create or update a live structured checklist for complex multi-step tasks."""

    name = "update_plan"
    concurrent_safe = False
    description = (
        "为复杂多步任务（>= 3 个独立步骤）创建或更新用户可见的任务清单，防止长链路执行漏项或跑偏。"
        "简单单步问答无需调用。请务必将 `update_plan` 与实际查询/执行工具放在同一轮并行调用"
        "（例如首轮同时调用 `update_plan` 与 `cloud_search_apis`/`run_python`），不要为了改状态单独空转一轮；"
        "所有数据齐备准备输出最终结论时，直接回答即可（系统会自动收尾进行中的计划项）。"
        "每次更新传入完整清单，建议同一时间只保留 1 个 in_progress 任务。"
    )
    inputs = {
        "todos": {
            "type": "array",
            "description": (
                "任务清单数组（最多 20 项），每项包含: "
                "id (可选字符串), content (必填简短描述), "
                "status (pending | in_progress | completed | cancelled), note (可选补充说明)"
            ),
        }
    }
    output_type = "string"

    def __init__(self, plan_recorder: Callable[[list[dict[str, str]]], None] | None = None) -> None:
        super().__init__()
        self._lock = threading.Lock()
        _register_tool_deps(self, plan_recorder=plan_recorder)

    def forward(self, todos: list[dict[str, Any]]) -> str:
        items = normalize_plan_todos(todos)
        if not items:
            return "⚠️ 任务清单为空，请传入至少 1 条包含 content 字段的任务项。"
        recorder = _get_tool_dep(self, "plan_recorder")
        if callable(recorder):
            with self._lock:
                recorder([dict(item) for item in items])

        total = len(items)
        completed = sum(1 for item in items if item["status"] == "completed")
        in_progress = sum(1 for item in items if item["status"] == "in_progress")
        lines = [f"📋 任务计划已更新（已完成 {completed}/{total}）"]
        for item in items:
            icon = _STATUS_ICON.get(item["status"], "○")
            suffix = f" — {item['note']}" if item.get("note") else ""
            lines.append(f"{icon} [{item['status']}] {item['content']}{suffix}")
        if in_progress > 1:
            lines.append("提示：当前有多个 in_progress 任务，建议尽量一次聚焦推进 1 项（并行调研除外）。")
        return "\n".join(lines)


__all__ = [
    "MAX_PLAN_ITEMS",
    "UpdatePlanTool",
    "normalize_plan_todos",
]
