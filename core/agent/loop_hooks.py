"""Explicit, fail-open lifecycle hooks for ``NativeToolCallingAgent``."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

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


@dataclass(frozen=True)
class ToolHookDecision:
    """Decision returned by intercepting ``AgentLoopHook.on_guard_tool`` hooks."""

    action: Literal["allow", "deny", "ask", "rewrite"] = "allow"
    reason: str = ""
    updated_args: dict[str, Any] | None = None
    hook_name: str = ""
    approval_request: dict[str, Any] | None = None


class AgentLoopHook:
    """Base class for extensions around the agent tool loop.

    Lifecycle observer methods are fail-open. ``on_guard_tool`` hooks can block
    (``deny`` / ``ask``) or return rewritten ``updated_args`` (``rewrite``), and
    hooks with ``fail_closed = True`` deny execution if they raise.
    """

    fail_closed: bool = False

    def on_round_start(self, ctx: LoopHookContext) -> str | None:
        del ctx
        return None

    def on_before_llm(self, ctx: LoopHookContext) -> None:
        del ctx

    def on_guard_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        arguments: Mapping[str, Any],
        mutates_state: bool = False,
    ) -> ToolHookDecision | None:
        del ctx, tool_name, call_id, arguments, mutates_state
        return None

    def run_tool_guards(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        arguments: Mapping[str, Any],
        mutates_state: bool = False,
    ) -> tuple[ToolHookDecision, dict[str, Any]]:
        """Execute intercepting ``on_guard_tool`` hooks in order.

        Returns ``(decision, effective_args)``. Caller dicts are never mutated
        in place; ``rewrite`` decisions replace ``effective_args`` with a copy
        so later guards inspect the rewritten arguments and the caller can
        re-run schema validation before invoking the tool.
        """
        current_args = deepcopy(dict(arguments or {}))
        for hook in self._hooks:
            check_model_cancellation()
            hook_name = type(hook).__name__
            is_fail_closed = bool(getattr(hook, "fail_closed", False))
            try:
                decision = hook.on_guard_tool(
                    ctx,
                    tool_name=tool_name,
                    call_id=call_id,
                    arguments=deepcopy(current_args),
                    mutates_state=mutates_state,
                )
            except Exception as exc:
                check_model_cancellation()
                if is_fail_closed:
                    logger.warning(
                        "Fail-closed guard hook %s.on_guard_tool raised on %s (denied): %s",
                        hook_name,
                        tool_name,
                        exc,
                    )
                    return (
                        ToolHookDecision(
                            action="deny",
                            reason=f"安全守卫钩子 {hook_name} 执行异常，已按 fail-closed 阻断：{exc}",
                            hook_name=hook_name,
                        ),
                        current_args,
                    )
                logger.warning(
                    "Agent loop guard hook %s.on_guard_tool failed (ignored): %s",
                    hook_name,
                    exc,
                )
                continue

            if decision is None or decision.action == "allow":
                continue
            if decision.action == "rewrite":
                if isinstance(decision.updated_args, Mapping):
                    current_args = deepcopy(dict(decision.updated_args))
                    continue
                if is_fail_closed:
                    return (
                        ToolHookDecision(
                            action="deny",
                            reason=f"安全守卫钩子 {hook_name} 返回了无效的 rewrite 参数，已按 fail-closed 阻断",
                            hook_name=hook_name,
                        ),
                        current_args,
                    )
                logger.warning(
                    "Agent loop guard hook %s returned invalid rewrite args (ignored)",
                    hook_name,
                )
                continue
            if decision.action in {"deny", "ask"}:
                return (
                    ToolHookDecision(
                        action=decision.action,
                        reason=decision.reason,
                        updated_args=None,
                        hook_name=decision.hook_name or hook_name,
                        approval_request=(
                            deepcopy(dict(decision.approval_request))
                            if isinstance(decision.approval_request, Mapping)
                            else None
                        ),
                    ),
                    current_args,
                )
        return ToolHookDecision(action="allow"), current_args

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

    def run_tool_guards(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        arguments: Mapping[str, Any],
        mutates_state: bool = False,
    ) -> tuple[ToolHookDecision, dict[str, Any]]:
        """Execute intercepting ``on_guard_tool`` hooks in order.

        Returns ``(decision, effective_args)``. Caller dicts are never mutated
        in place; ``rewrite`` decisions replace ``effective_args`` with a copy
        so later guards inspect the rewritten arguments and the caller can
        re-run schema validation before invoking the tool.
        """
        current_args = deepcopy(dict(arguments or {}))
        for hook in self._hooks:
            check_model_cancellation()
            hook_name = type(hook).__name__
            is_fail_closed = bool(getattr(hook, "fail_closed", False))
            try:
                decision = hook.on_guard_tool(
                    ctx,
                    tool_name=tool_name,
                    call_id=call_id,
                    arguments=deepcopy(current_args),
                    mutates_state=mutates_state,
                )
            except Exception as exc:
                check_model_cancellation()
                if is_fail_closed:
                    logger.warning(
                        "Fail-closed guard hook %s.on_guard_tool raised on %s (denied): %s",
                        hook_name,
                        tool_name,
                        exc,
                    )
                    return (
                        ToolHookDecision(
                            action="deny",
                            reason=f"安全守卫钩子 {hook_name} 执行异常，已按 fail-closed 阻断：{exc}",
                            hook_name=hook_name,
                        ),
                        current_args,
                    )
                logger.warning(
                    "Agent loop guard hook %s.on_guard_tool failed (ignored): %s",
                    hook_name,
                    exc,
                )
                continue

            if decision is None or decision.action == "allow":
                continue
            if decision.action == "rewrite":
                if isinstance(decision.updated_args, Mapping):
                    current_args = deepcopy(dict(decision.updated_args))
                    continue
                if is_fail_closed:
                    return (
                        ToolHookDecision(
                            action="deny",
                            reason=f"安全守卫钩子 {hook_name} 返回了无效的 rewrite 参数，已按 fail-closed 阻断",
                            hook_name=hook_name,
                        ),
                        current_args,
                    )
                logger.warning(
                    "Agent loop guard hook %s returned invalid rewrite args (ignored)",
                    hook_name,
                )
                continue
            if decision.action in {"deny", "ask"}:
                return (
                    ToolHookDecision(
                        action=decision.action,
                        reason=decision.reason,
                        updated_args=None,
                        hook_name=decision.hook_name or hook_name,
                        approval_request=(
                            deepcopy(dict(decision.approval_request))
                            if isinstance(decision.approval_request, Mapping)
                            else None
                        ),
                    ),
                    current_args,
                )
        return ToolHookDecision(action="allow"), current_args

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
    "ToolHookDecision",
]
