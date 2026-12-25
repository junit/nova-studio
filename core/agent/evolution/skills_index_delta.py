"""Cache-preserving skills index delta hook (inspired by Hermes skills_index_delta.py).

Delivers mid-session ``+added / ~updated / -removed`` skill changes as a compact
one-shot trailing notice via ``on_round_start`` without rewriting the cached System Prompt.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..loop_hooks import AgentLoopHook, LoopHookContext


def _snapshot_skills(items: Sequence[Any] | None) -> dict[str, tuple[str, str]]:
    snap: dict[str, tuple[str, str]] = {}
    for raw in items or ():
        if isinstance(raw, Mapping):
            name = str(raw.get("name") or "").strip()
            desc = str(raw.get("description") or "").strip()[:80]
            rev = str(raw.get("revision") or raw.get("sha256") or raw.get("updated_at") or "")
        else:
            name = str(getattr(raw, "name", "") or "").strip()
            desc = str(getattr(raw, "description", "") or "").strip()[:80]
            rev = str(
                getattr(raw, "revision", "")
                or getattr(raw, "sha256", "")
                or getattr(raw, "updated_at", "")
                or ""
            )
        if name:
            snap[name] = (desc, rev)
    return snap


class SkillsIndexDeltaTracker(AgentLoopHook):
    """Emits one-shot trailing notices whenever script skills change mid-run."""

    def __init__(self, list_skills_fn: Callable[[], Sequence[Any]]) -> None:
        self._list_skills_fn = list_skills_fn
        self._baseline: dict[str, tuple[str, str]] | None = None

    def reset(self) -> None:
        self._baseline = None

    def on_round_start(self, ctx: LoopHookContext) -> str | None:
        del ctx
        curr = _snapshot_skills(self._list_skills_fn())
        if self._baseline is None:
            self._baseline = curr
            return None

        prev = self._baseline
        self._baseline = curr

        added = sorted(name for name in curr if name not in prev)
        removed = sorted(name for name in prev if name not in curr)
        updated = sorted(
            name
            for name in curr
            if name in prev and curr[name] != prev[name]
        )

        if not added and not removed and not updated:
            return None

        lines = ["技能目录已热更新（无需重置上下文前缀）："]
        if added:
            lines.append(f"+ 新增: {', '.join(added)}")
        if updated:
            lines.append(f"~ 更新: {', '.join(updated)}")
        if removed:
            lines.append(f"- 移除: {', '.join(removed)}")
        return "\n".join(lines)


__all__ = ["SkillsIndexDeltaTracker"]
