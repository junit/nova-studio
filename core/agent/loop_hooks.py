"""Explicit, fail-open lifecycle hooks for ``NativeToolCallingAgent``."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .model_streaming import check_model_cancellation

logger = logging.getLogger("tim.agent.loop_hooks")


@dataclass
class LoopHookContext:
    step_number: int
    task: str
    messages: list[dict[str, Any]] | None = None
    tool_schemas: list[dict[str, Any]] | None = None
    prefix_diverged_at: str | None = None
    step_event: Any = None
    final_content: str = ""
    stop_reason: str = ""


class AgentLoopHook:
    """Base class for non-invasive extensions around the agent tool loop."""

    def on_round_start(self, ctx: LoopHookContext) -> str | None:
        del ctx
        return None

    def on_before_llm(self, ctx: LoopHookContext) -> None:
        del ctx

    def on_before_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        mutates_state: bool = False,
    ) -> None:
        del ctx, tool_name, call_id, mutates_state

    def on_after_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        output: str,
        is_error: bool,
    ) -> None:
        del ctx, tool_name, call_id, output, is_error

    def on_step_completed(self, ctx: LoopHookContext) -> None:
        del ctx

    def on_before_final(self, ctx: LoopHookContext) -> str | None:
        del ctx
        return None

    def on_turn_end(self, ctx: LoopHookContext) -> None:
        del ctx


class LoopHookRunner:
    """Runs registered ``AgentLoopHook`` callbacks in order, failing open on errors."""

    def __init__(self, hooks: Sequence[AgentLoopHook] = ()) -> None:
        self._hooks: list[AgentLoopHook] = list(hooks or ())

    def __bool__(self) -> bool:
        return bool(self._hooks)

    def _safe_call(self, hook: AgentLoopHook, method: str, *args: Any, **kwargs: Any) -> Any:
        check_model_cancellation()
        try:
            return getattr(hook, method)(*args, **kwargs)
        except Exception as exc:
            check_model_cancellation()
            logger.warning(
                "Agent loop hook %s.%s failed (ignored): %s",
                type(hook).__name__,
                method,
                exc,
            )
            return None

    def on_round_start(self, ctx: LoopHookContext) -> list[str]:
        notices: list[str] = []
        for hook in self._hooks:
            out = self._safe_call(hook, "on_round_start", ctx)
            if isinstance(out, str) and out.strip():
                notices.append(out.strip())
        return notices

    def on_before_llm(self, ctx: LoopHookContext) -> None:
        for hook in self._hooks:
            self._safe_call(hook, "on_before_llm", ctx)

    def on_before_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        mutates_state: bool = False,
    ) -> None:
        for hook in self._hooks:
            self._safe_call(
                hook,
                "on_before_tool",
                ctx,
                tool_name=tool_name,
                call_id=call_id,
                mutates_state=mutates_state,
            )

    def on_after_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        output: str,
        is_error: bool,
    ) -> None:
        for hook in self._hooks:
            self._safe_call(
                hook,
                "on_after_tool",
                ctx,
                tool_name=tool_name,
                call_id=call_id,
                output=output,
                is_error=is_error,
            )

    def on_step_completed(self, ctx: LoopHookContext) -> None:
        for hook in self._hooks:
            self._safe_call(hook, "on_step_completed", ctx)

    def on_before_final(self, ctx: LoopHookContext) -> str | None:
        latest: str | None = None
        for hook in self._hooks:
            out = self._safe_call(hook, "on_before_final", ctx)
            if isinstance(out, str) and out.strip():
                latest = out.strip()
        return latest

    def on_turn_end(self, ctx: LoopHookContext) -> None:
        for hook in self._hooks:
            try:
                hook.on_turn_end(ctx)
            except Exception as exc:
                logger.warning(
                    "Agent loop hook %s.on_turn_end failed (ignored): %s",
                    type(hook).__name__,
                    exc,
                )


__all__ = [
    "AgentLoopHook",
    "LoopHookContext",
    "LoopHookRunner",
]
