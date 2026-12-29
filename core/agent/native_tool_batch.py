"""Tool-call batch execution helpers extracted from ``core/agent/native_agent.py``.

Supports non-blocking HITL suspend/resume at exact ``blocked_index`` across both
serial and parallel-safe batches, including edited-argument schema & explicit-deny
revalidation, persistent ``always`` grants, and OAuth anti-loop protection.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import queue
import threading
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

from ..runtime_context import (
    is_read_only_mode,
    runtime_preapproved_call_id,
    runtime_tool_call_id,
)
from .model_streaming import NativeToolCall, check_model_cancellation
from .native_events import (
    HITLSuspendException,
    ToolCallOutputDelta,
    ToolCallResult,
    ToolCallStart,
)
from .tool_dispatch import (
    TRUNCATED_ARGUMENTS_ERROR,
    _coerce_tool_arguments,
    _format_tool_display_code,
    _run_tool_call_in_worker,
    _serialize_tool_output,
    _strip_code_fences,
    partition_tool_call_batches,
    repair_tool_arguments_json_detail,
)

_OAUTH_STILL_MISSING_ERROR = (
    "MCP OAuth 回调完成后仍未获取到有效授权令牌，请检查扩展授权配置后重试。"
)


def _check_permission_explicit_deny(agent: Any, tool_name: str, arguments: Mapping[str, Any]) -> str | None:
    runner = getattr(agent, "_hook_runner", None)
    for hook in getattr(runner, "_hooks", ()) or ():
        checker = getattr(hook, "check_explicit_deny", None)
        if callable(checker):
            reason = checker(tool_name, arguments)
            if reason:
                return str(reason)
    return None


def _record_permission_always_allow(agent: Any, tool_name: str, arguments: Mapping[str, Any]) -> None:
    runner = getattr(agent, "_hook_runner", None)
    for hook in getattr(runner, "_hooks", ()) or ():
        recorder = getattr(hook, "record_always_allow_for_tool", None)
        if callable(recorder):
            recorder(tool_name, arguments)


def _build_suspend_payload(
    *,
    tc: NativeToolCall,
    global_idx: int,
    coerced: Mapping[str, Any] | None,
    request: Mapping[str, Any],
    boundary_kind: str | None = None,
) -> dict[str, Any]:
    req = dict(request or {})
    if not str(req.get("approval_id") or "").strip():
        req["approval_id"] = f"appr_{uuid.uuid4().hex}"
    req.setdefault("tool_name", tc.name)
    req.setdefault("arguments", dict(coerced or {}))
    if tc.name == "run_python":
        rerun_note = (
            "注意：该高危调用位于 Python 脚本块内部，批准后将重新执行当前脚本块，请确认脚本前半段不存在重复副作用。"
        )
        existing_warning = str(req.get("warning") or "").strip()
        if rerun_note not in existing_warning:
            req["warning"] = f"{existing_warning}\n{rerun_note}" if existing_warning else rerun_note
    kind = str(req.get("kind") or "").strip().lower()
    eff_boundary = boundary_kind or (
        "waiting_oauth" if kind == "mcp_oauth" else "waiting_approval"
    )
    return {
        "boundary_kind": eff_boundary,
        "blocked_index": int(global_idx),
        "blocked_call_id": str(tc.id),
        "blocked_tool_name": str(tc.name),
        "blocked_args": dict(coerced or {}),
        "request": req,
    }


def _build_guard_suspend_request(
    *,
    tc: NativeToolCall,
    coerced: Mapping[str, Any],
    guard_decision: Any,
) -> dict[str, Any]:
    existing = getattr(guard_decision, "approval_request", None)
    req = dict(existing) if isinstance(existing, Mapping) else {}
    if not str(req.get("approval_id") or "").strip():
        req["approval_id"] = f"appr_{uuid.uuid4().hex}"
    req.setdefault("kind", "permission_rule")
    req.setdefault("tool_name", tc.name)
    req.setdefault("arguments", dict(coerced or {}))
    req.setdefault("warning", str(getattr(guard_decision, "reason", "") or f"需要人工审批工具 '{tc.name}'"))
    req.setdefault("editable_args", True)
    return req


def execute_tool_batches(
    agent: Any,
    *,
    completed_calls: list[NativeToolCall],
    step_number: int,
    round_ctx: Any,
    out_state: dict[str, Any],
    resume_hitl: Mapping[str, Any] | None = None,
) -> Iterator[Any]:
    """Execute one step's tool calls (parallel-safe batching + sequential fallback).

    Populates ``out_state`` with ``tool_messages``, ``obs_parts``, ``step_error``,
    ``first_python_code``, and optional ``hitl_suspend`` while yielding live tool events.
    """
    tool_messages: list[dict[str, Any]] = out_state.setdefault("tool_messages", [])
    obs_parts: list[str] = out_state.setdefault("obs_parts", [])
    step_error: Exception | None = out_state.get("step_error")
    first_python_code: str | None = out_state.get("first_python_code")
    suspend_enabled = bool(getattr(agent, "_hitl_suspend_enabled", False))
    approved_decisions: dict[str, str] = getattr(agent, "_approved_call_decisions", {})
    oauth_resumed_ids: set[str] = getattr(agent, "_oauth_resumed_call_ids", set())

    resume_blocked_idx = -1
    resume_resolution: dict[str, Any] = {}
    resume_blocked_args: dict[str, Any] | None = None
    resume_boundary_kind = ""
    indexed_calls: list[tuple[int, NativeToolCall]] = list(enumerate(completed_calls))

    if isinstance(resume_hitl, Mapping):
        resume_blocked_idx = max(0, int(resume_hitl.get("blocked_index") or 0))
        resume_boundary_kind = str(resume_hitl.get("boundary_kind") or "")
        raw_completed = resume_hitl.get("completed_tool_messages") or []
        for tmsg in raw_completed:
            if isinstance(tmsg, Mapping):
                copy_msg = dict(tmsg)
                tool_messages.append(copy_msg)
                txt = str(copy_msg.get("content") or "")
                if txt:
                    obs_parts.append(txt)
        raw_res = resume_hitl.get("resolution")
        if isinstance(raw_res, Mapping):
            resume_resolution = dict(raw_res)
        raw_bargs = resume_hitl.get("blocked_args")
        if isinstance(raw_bargs, Mapping):
            resume_blocked_args = dict(raw_bargs)
        indexed_calls = indexed_calls[resume_blocked_idx:]

    def _emit_tool_result(
        tc: NativeToolCall,
        output_text: str,
        is_error: bool,
        err_obj: Exception | None = None,
    ) -> Iterator[Any]:
        nonlocal step_error
        if err_obj is not None:
            step_error = err_obj
        if tc.name == "update_plan" and not is_error:
            agent._restored_plan = []
        yield ToolCallResult(
            step=step_number,
            tool_name=tc.name,
            call_id=tc.id,
            output=output_text,
            is_error=is_error,
        )
        agent._hook_runner.on_after_tool(
            round_ctx,
            tool_name=tc.name,
            call_id=tc.id,
            output=output_text,
            is_error=is_error,
        )
        tool_messages.append(
            {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": output_text,
                **({"is_error": True} if is_error else {}),
            }
        )
        obs_parts.append(output_text)

    def _prepare_resumed_call(
        tc: NativeToolCall,
        parsed_args: dict[str, Any],
    ) -> tuple[Any | None, dict[str, Any] | None, str | None, Exception | None, str | None]:
        """Validate resolution for the blocked tool call.

        Returns ``(tool, coerced, error_output, error_exc, approved_decision)``.
        """
        if resume_boundary_kind == "waiting_human_help":
            q_resp = resume_hitl.get("question_response") if isinstance(resume_hitl, Mapping) else None
            if not isinstance(q_resp, Mapping):
                from .questions import build_tool_result

                cancelled_json = json.dumps(build_tool_result("cancelled"), ensure_ascii=False)
                return None, None, cancelled_json, None, None
            if tc.name not in agent.tools:
                msg = f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
                return None, None, msg, ValueError(msg), None
            tool = agent.tools[tc.name]
            agent._activate_tool(tc.name)
            effective_raw = dict(resume_blocked_args if resume_blocked_args is not None else parsed_args)
            try:
                coerced = _coerce_tool_arguments(tool, effective_raw)
            except Exception as exc:
                msg = f"恢复提问参数校验失败 ({type(exc).__name__}): {exc}"
                return None, None, msg, exc, None
            resolved_map = getattr(agent, "_resolved_question_responses", None)
            if isinstance(resolved_map, dict):
                saved_resp = dict(q_resp)
                orig_qid = str(resume_hitl.get("question_id") or "").strip()
                if orig_qid and not saved_resp.get("question_id"):
                    saved_resp["question_id"] = orig_qid
                resolved_map[tc.id] = saved_resp
            return tool, coerced, None, None, "approve"

        if resume_boundary_kind == "waiting_secure_form":
            f_resp = resume_hitl.get("secure_form_response") if isinstance(resume_hitl, Mapping) else None
            if not isinstance(f_resp, Mapping):
                from .secure_forms import build_secure_form_tool_result

                cancelled_json = json.dumps(build_secure_form_tool_result("cancelled"), ensure_ascii=False)
                return None, None, cancelled_json, None, None
            if tc.name not in agent.tools:
                msg = f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
                return None, None, msg, ValueError(msg), None
            tool = agent.tools[tc.name]
            agent._activate_tool(tc.name)
            effective_raw = dict(resume_blocked_args if resume_blocked_args is not None else parsed_args)
            try:
                coerced = _coerce_tool_arguments(tool, effective_raw)
            except Exception as exc:
                msg = f"恢复加密表单参数校验失败 ({type(exc).__name__}): {exc}"
                return None, None, msg, exc, None
            resolved_sf_map = getattr(agent, "_resolved_secure_form_responses", None)
            if isinstance(resolved_sf_map, dict):
                saved_sf = dict(f_resp)
                orig_fid = str(resume_hitl.get("form_id") or "").strip()
                if orig_fid and not saved_sf.get("form_id"):
                    saved_sf["form_id"] = orig_fid
                resolved_sf_map[tc.id] = saved_sf
            return tool, coerced, None, None, "approve"

        decision = str(resume_resolution.get("decision") or "").strip().lower()
        feedback = str(resume_resolution.get("feedback") or "").strip()
        if decision in {"reject", "cancelled", "expired"}:
            if decision == "expired":
                msg = f"工具 '{tc.name}' 的审批已过期，未执行该操作。"
            elif decision == "cancelled":
                msg = f"工具 '{tc.name}' 的审批已取消，未执行该操作。"
            elif feedback:
                msg = f"用户拒绝执行工具 '{tc.name}' 并反馈：{feedback}"
            else:
                msg = f"用户拒绝执行工具 '{tc.name}'。"
            return None, None, json.dumps({"ok": False, "blocked": True, "decision": decision, "error": msg}, ensure_ascii=False), PermissionError(msg), None

        if decision not in {"approve", "always"}:
            msg = f"工具 '{tc.name}' 缺少有效的审批决策（{decision or 'empty'}），未执行。"
            return None, None, msg, PermissionError(msg), None

        if tc.name not in agent.tools:
            msg = f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
            return None, None, msg, ValueError(msg), None

        tool = agent.tools[tc.name]
        agent._activate_tool(tc.name)
        modified_args = resume_resolution.get("modified_args")
        if modified_args is not None:
            if not isinstance(modified_args, Mapping):
                msg = f"审批改参校验失败：工具 '{tc.name}' 的 modified_args 必须是 JSON 对象，未执行。"
                return None, None, msg, ValueError(msg), None
            effective_raw = dict(modified_args)
        else:
            effective_raw = dict(resume_blocked_args if resume_blocked_args is not None else parsed_args)

        try:
            coerced = _coerce_tool_arguments(tool, effective_raw)
            if hasattr(tool, "_validate_inputs"):
                tool._validate_inputs(coerced)
        except Exception as exc:
            msg = f"审批改参校验失败 ({type(exc).__name__}): {exc}；未执行工具 '{tc.name}'。"
            return None, None, msg, exc, None

        deny_reason = _check_permission_explicit_deny(agent, tc.name, coerced)
        if deny_reason:
            msg = f"审批改参触发显式拒绝策略，未执行工具 '{tc.name}'：{deny_reason}"
            return (
                None,
                None,
                json.dumps({"ok": False, "blocked": True, "guard_action": "deny", "error": msg}, ensure_ascii=False),
                PermissionError(msg),
                None,
            )

        if decision == "always":
            _record_permission_always_allow(agent, tc.name, coerced)
        return tool, coerced, None, None, decision

    def _run_parallel_workers(
        prepared_items: list[tuple[int, NativeToolCall, Any | None, dict[str, Any] | None, str | None, Exception | None]],
        runnable_indices: list[int],
    ) -> dict[int, tuple[str, bool, Exception | None]]:
        worker_results: dict[int, tuple[str, bool, Exception | None]] = {}
        if not runnable_indices:
            return worker_results
        max_workers = min(len(runnable_indices), 6)
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        future_to_idx: dict[concurrent.futures.Future[Any], int] = {}
        try:
            for idx in runnable_indices:
                _gidx, tc, tool, coerced, _, _ = prepared_items[idx]
                ctx = contextvars.copy_context()
                fut = executor.submit(
                    ctx.run,
                    _run_tool_call_in_worker,
                    tool,
                    coerced or {},
                    tc.name,
                    step_number,
                    agent.max_print_outputs_length,
                    agent.spill_dir,
                    tc.id,
                )
                future_to_idx[fut] = idx

            pending = set(future_to_idx.keys())
            while pending:
                check_model_cancellation()
                done, pending = concurrent.futures.wait(pending, timeout=0.05)
                for fut in done:
                    worker_results[future_to_idx[fut]] = fut.result()
        except BaseException:
            for fut in future_to_idx:
                fut.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)
        return worker_results

    # Partition remaining calls into contiguous parallel-safe batches preserving call ordering.
    raw_calls = [tc for _gidx, tc in indexed_calls]
    raw_batches = partition_tool_call_batches(raw_calls, agent._is_call_concurrent_safe)
    cursor = 0
    batches: list[tuple[bool, list[tuple[int, NativeToolCall]]]] = []
    for is_safe, group in raw_batches:
        batches.append((is_safe, indexed_calls[cursor : cursor + len(group)]))
        cursor += len(group)

    for is_safe_batch, batch_items in batches:
        # Handle a resumed call at the head of a parallel batch sequentially if needed so
        # its approval/oauth context is scoped strictly to that call_id.
        if is_safe_batch and len(batch_items) >= 2 and not (
            resume_blocked_idx >= 0 and any(gidx == resume_blocked_idx for gidx, _ in batch_items)
        ):
            prepared: list[
                tuple[int, NativeToolCall, Any | None, dict[str, Any] | None, str | None, Exception | None]
            ] = []
            runnable_indices: list[int] = []
            deferred_suspend: dict[str, Any] | None = None

            for gidx, tc in batch_items:
                check_model_cancellation()
                parsed_args, repair_err, was_truncated = repair_tool_arguments_json_detail(tc.arguments)
                parse_error = f"工具 {tc.name} 的{repair_err}" if repair_err else None
                shown_args = {} if was_truncated else parsed_args

                display_code = _format_tool_display_code(tc.name, shown_args)
                yield ToolCallStart(
                    step=step_number,
                    tool_name=tc.name,
                    call_id=tc.id,
                    arguments=shown_args,
                    display_code=display_code,
                )

                if was_truncated:
                    prepared.append(
                        (gidx, tc, None, None, TRUNCATED_ARGUMENTS_ERROR, ValueError(TRUNCATED_ARGUMENTS_ERROR))
                    )
                    continue

                if parse_error:
                    prepared.append(
                        (gidx, tc, None, None, f"参数错误: {parse_error}。请检查参数格式后重试。", ValueError(parse_error))
                    )
                    continue

                tool = agent.tools[tc.name]
                agent._activate_tool(tc.name)
                try:
                    coerced = _coerce_tool_arguments(tool, parsed_args)
                    if hasattr(tool, "_validate_inputs"):
                        tool._validate_inputs(coerced)
                except Exception as exc:
                    prepared.append(
                        (gidx, tc, None, None, f"工具执行异常 ({type(exc).__name__}): {exc}", exc)
                    )
                    continue

                mutates = (
                    bool(tool.is_mutating_call(coerced))
                    if callable(getattr(tool, "is_mutating_call", None))
                    else bool(getattr(tool, "mutates_state", False))
                )
                guard_decision, guarded_args = agent._hook_runner.run_tool_guards(
                    round_ctx,
                    tool_name=tc.name,
                    call_id=tc.id,
                    arguments=coerced,
                    mutates_state=mutates,
                )
                if guard_decision.action == "ask" and suspend_enabled:
                    deferred_suspend = _build_suspend_payload(
                        tc=tc,
                        global_idx=gidx,
                        coerced=coerced,
                        request=_build_guard_suspend_request(
                            tc=tc, coerced=coerced, guard_decision=guard_decision
                        ),
                    )
                    break

                if guard_decision.action in {"deny", "ask"}:
                    block_reason = (
                        guard_decision.reason
                        or f"工具 '{tc.name}' 被安全守卫钩子拦截（{guard_decision.action}）"
                    )
                    blocked_payload = json.dumps(
                        {
                            "ok": False,
                            "blocked": True,
                            "guard_action": guard_decision.action,
                            "error": block_reason,
                        },
                        ensure_ascii=False,
                    )
                    prepared.append((gidx, tc, None, None, blocked_payload, PermissionError(block_reason)))
                    continue

                if guarded_args != coerced:
                    try:
                        if hasattr(tool, "_validate_inputs"):
                            tool._validate_inputs(guarded_args)
                        coerced = _coerce_tool_arguments(tool, guarded_args)
                    except Exception as exc:
                        prepared.append(
                            (
                                gidx,
                                tc,
                                None,
                                None,
                                f"工具执行异常 ({type(exc).__name__}): 守卫钩子改写后的参数校验失败: {exc}",
                                exc,
                            )
                        )
                        continue
                    mutates = (
                        bool(tool.is_mutating_call(coerced))
                        if callable(getattr(tool, "is_mutating_call", None))
                        else bool(getattr(tool, "mutates_state", False))
                    )
                runnable_indices.append(len(prepared))
                agent._hook_runner.on_before_tool(
                    round_ctx,
                    tool_name=tc.name,
                    call_id=tc.id,
                    mutates_state=mutates,
                )
                prepared.append((gidx, tc, tool, coerced, None, None))

            # Phase B: execute validated read-only calls preceding any suspend point.
            worker_results = _run_parallel_workers(prepared, runnable_indices)

            # Phase C: emit results in strict order; apply fair step batch budget
            # across non-error sibling outputs preceding any HITLSuspendException.
            step_budget_chars = int(
                getattr(agent, "step_output_budget_chars", 0)
                or max(
                    agent.max_print_outputs_length,
                    int(agent.max_print_outputs_length * 1.75),
                )
            )
            budget_targets: list[int] = []
            for idx, (_gidx, tc, _tool, _coerced, immediate_out, _immediate_err) in enumerate(prepared):
                if immediate_out is not None:
                    continue
                _out_txt, is_err, exc_obj = worker_results[idx]
                if isinstance(exc_obj, HITLSuspendException):
                    if not (suspend_enabled and not (exc_obj.boundary_kind == "waiting_oauth" and tc.id in oauth_resumed_ids)):
                        continue
                    break
                if not is_err:
                    budget_targets.append(idx)
            if len(budget_targets) >= 2 and step_budget_chars > 0:
                from .output_budget import apply_step_batch_output_budget

                raw_batch_outs = [worker_results[idx][0] for idx in budget_targets]
                if sum(len(s) for s in raw_batch_outs) > step_budget_chars:
                    fair_batch_outs = apply_step_batch_output_budget(
                        raw_batch_outs,
                        step_budget_chars=step_budget_chars,
                    )
                    for idx, new_out in zip(budget_targets, fair_batch_outs):
                        _old_out, is_err, exc_obj = worker_results[idx]
                        worker_results[idx] = (new_out, is_err, exc_obj)

            for idx, (gidx, tc, _tool, coerced, immediate_out, immediate_err) in enumerate(prepared):
                if immediate_out is not None:
                    yield from _emit_tool_result(tc, immediate_out, True, immediate_err)
                    continue
                output_text, is_error, exc_obj = worker_results[idx]
                if isinstance(exc_obj, HITLSuspendException) and suspend_enabled:
                    if exc_obj.boundary_kind == "waiting_oauth" and tc.id in oauth_resumed_ids:
                        yield from _emit_tool_result(
                            tc, _OAUTH_STILL_MISSING_ERROR, True, PermissionError(_OAUTH_STILL_MISSING_ERROR)
                        )
                        continue
                    out_state["hitl_suspend"] = _build_suspend_payload(
                        tc=tc,
                        global_idx=gidx,
                        coerced=coerced,
                        request=exc_obj.request,
                        boundary_kind=exc_obj.boundary_kind,
                    )
                    out_state["step_error"] = step_error
                    out_state["first_python_code"] = first_python_code
                    return
                if isinstance(exc_obj, HITLSuspendException):
                    output_text = f"工具执行异常 (HITLSuspendException): {exc_obj}"
                    is_error = True
                yield from _emit_tool_result(tc, output_text, is_error, exc_obj)

            if deferred_suspend is not None:
                out_state["hitl_suspend"] = deferred_suspend
                out_state["step_error"] = step_error
                out_state["first_python_code"] = first_python_code
                return
            continue

        for gidx, tc in batch_items:
            check_model_cancellation()
            parsed_args, repair_err, was_truncated = repair_tool_arguments_json_detail(tc.arguments)
            parse_error = f"工具 {tc.name} 的{repair_err}" if repair_err else None
            is_resumed_blocked = resume_blocked_idx >= 0 and gidx == resume_blocked_idx
            shown_args = (
                dict(resume_blocked_args)
                if is_resumed_blocked and resume_blocked_args is not None
                else ({} if was_truncated else parsed_args)
            )

            display_code = (
                _strip_code_fences(str(shown_args.get("code") or tc.arguments or ""))
                if tc.name == "run_python" and not was_truncated
                else _format_tool_display_code(tc.name, shown_args)
            )
            if tc.name == "run_python" and not was_truncated and first_python_code is None:
                first_python_code = display_code

            yield ToolCallStart(
                step=step_number,
                tool_name=tc.name,
                call_id=tc.id,
                arguments=shown_args,
                display_code=display_code,
            )

            is_error = False
            local_err: Exception | None = None
            output_text = ""

            if is_resumed_blocked:
                tool, coerced, err_out, err_exc, approved_dec = _prepare_resumed_call(tc, parsed_args)
                if err_out is not None:
                    yield from _emit_tool_result(tc, err_out, True, err_exc)
                    continue
                assert tool is not None and coerced is not None and approved_dec is not None
                _call_id_token = runtime_tool_call_id.set(str(tc.id or ""))
                _preapproved_token = runtime_preapproved_call_id.set(str(tc.id or ""))
                approved_decisions[tc.id] = approved_dec
                if resume_boundary_kind == "waiting_oauth":
                    oauth_resumed_ids.add(tc.id)
                try:
                    mutates = (
                        bool(tool.is_mutating_call(coerced))
                        if callable(getattr(tool, "is_mutating_call", None))
                        else bool(getattr(tool, "mutates_state", False))
                    )
                    handles_own_ro = bool(getattr(tool, "handles_own_read_only", False))
                    if is_read_only_mode() and mutates and not handles_own_ro:
                        raw_result = {
                            "ok": False,
                            "blocked": True,
                            "error": f"当前会话处于「只读安全模式」，已拦截写操作工具 '{tc.name}'。",
                        }
                    else:
                        agent._hook_runner.on_before_tool(
                            round_ctx,
                            tool_name=tc.name,
                            call_id=tc.id,
                            mutates_state=mutates,
                        )
                        raw_result = tool.forward(**coerced)
                    if tc.name == "run_python" and isinstance(raw_result, str) and len(raw_result) <= agent.max_print_outputs_length:
                        output_text = raw_result
                    else:
                        output_text = _serialize_tool_output(
                            raw_result,
                            agent.max_print_outputs_length,
                            spill_dir=agent.spill_dir,
                            step=step_number,
                            tool_name=tc.name,
                            tool=tool,
                        )
                except HITLSuspendException as susp_exc:
                    if susp_exc.boundary_kind == "waiting_oauth" and tc.id in oauth_resumed_ids:
                        is_error = True
                        local_err = PermissionError(_OAUTH_STILL_MISSING_ERROR)
                        output_text = _OAUTH_STILL_MISSING_ERROR
                    elif suspend_enabled:
                        out_state["hitl_suspend"] = _build_suspend_payload(
                            tc=tc,
                            global_idx=gidx,
                            coerced=coerced,
                            request=susp_exc.request,
                            boundary_kind=susp_exc.boundary_kind,
                        )
                        out_state["step_error"] = step_error
                        out_state["first_python_code"] = first_python_code
                        return
                    else:
                        is_error = True
                        local_err = susp_exc
                        output_text = f"工具执行异常 (HITLSuspendException): {susp_exc}"
                except Exception as exc:
                    check_model_cancellation()
                    is_error = True
                    local_err = exc
                    output_text = f"工具执行异常 ({type(exc).__name__}): {exc}"
                finally:
                    approved_decisions.pop(tc.id, None)
                    runtime_preapproved_call_id.reset(_preapproved_token)
                    runtime_tool_call_id.reset(_call_id_token)
                yield from _emit_tool_result(tc, output_text, is_error, local_err)
                continue

            if was_truncated:
                is_error = True
                local_err = ValueError(TRUNCATED_ARGUMENTS_ERROR)
                output_text = TRUNCATED_ARGUMENTS_ERROR
            elif parse_error:
                is_error = True
                local_err = ValueError(parse_error)
                output_text = f"参数错误: {parse_error}。请检查参数格式后重试。"
            elif tc.name not in agent.tools:
                is_error = True
                local_err = ValueError(f"未知工具: {tc.name}")
                output_text = (
                    f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
                    f"可用工具: {', '.join(agent.tools.keys())}"
                )
            else:
                tool = agent.tools[tc.name]
                agent._activate_tool(tc.name)
                coerced_for_suspend: dict[str, Any] = {}
                try:
                    coerced = _coerce_tool_arguments(tool, parsed_args)
                    coerced_for_suspend = dict(coerced)
                    if hasattr(tool, "_validate_inputs"):
                        tool._validate_inputs(coerced)
                    _call_id_token = runtime_tool_call_id.set(str(tc.id or ""))
                    try:
                        mutates = (
                            bool(tool.is_mutating_call(coerced))
                            if callable(getattr(tool, "is_mutating_call", None))
                            else bool(getattr(tool, "mutates_state", False))
                        )
                        guard_decision, guarded_args = agent._hook_runner.run_tool_guards(
                            round_ctx,
                            tool_name=tc.name,
                            call_id=tc.id,
                            arguments=coerced,
                            mutates_state=mutates,
                        )
                        if guard_decision.action == "ask" and suspend_enabled:
                            out_state["hitl_suspend"] = _build_suspend_payload(
                                tc=tc,
                                global_idx=gidx,
                                coerced=coerced,
                                request=_build_guard_suspend_request(
                                    tc=tc, coerced=coerced, guard_decision=guard_decision
                                ),
                            )
                            out_state["step_error"] = step_error
                            out_state["first_python_code"] = first_python_code
                            return
                        if guard_decision.action in {"deny", "ask"}:
                            is_error = True
                            block_reason = (
                                guard_decision.reason
                                or f"工具 '{tc.name}' 被安全守卫钩子拦截（{guard_decision.action}）"
                            )
                            local_err = PermissionError(block_reason)
                            raw_result = {
                                "ok": False,
                                "blocked": True,
                                "guard_action": guard_decision.action,
                                "error": block_reason,
                            }
                        else:
                            if guarded_args != coerced:
                                if hasattr(tool, "_validate_inputs"):
                                    tool._validate_inputs(guarded_args)
                                coerced = _coerce_tool_arguments(tool, guarded_args)
                                coerced_for_suspend = dict(coerced)
                                mutates = (
                                    bool(tool.is_mutating_call(coerced))
                                    if callable(getattr(tool, "is_mutating_call", None))
                                    else bool(getattr(tool, "mutates_state", False))
                                )
                            handles_own_ro = bool(getattr(tool, "handles_own_read_only", False))
                            if is_read_only_mode() and mutates and not handles_own_ro:
                                raw_result = {
                                    "ok": False,
                                    "blocked": True,
                                    "error": f"当前会话处于「只读安全模式」，已拦截写操作工具 '{tc.name}'。",
                                }
                            elif (
                                tc.name == "run_python"
                                and agent.stream_outputs
                                and hasattr(agent.python_executor, "stream_stdout")
                            ):
                                agent._hook_runner.on_before_tool(
                                    round_ctx,
                                    tool_name=tc.name,
                                    call_id=tc.id,
                                    mutates_state=mutates,
                                )
                                stdout_queue: queue.Queue[str | None] = queue.Queue()
                                result_holder: dict[str, Any] = {}
                                ctx = contextvars.copy_context()

                                def _run_python_worker() -> None:
                                    try:
                                        with agent.python_executor.stream_stdout(stdout_queue.put):
                                            result_holder["value"] = tool.forward(**coerced)
                                    except BaseException as worker_exc:
                                        result_holder["error"] = worker_exc
                                    finally:
                                        stdout_queue.put(None)

                                runner = threading.Thread(
                                    target=ctx.run, args=(_run_python_worker,), daemon=True
                                )
                                runner.start()
                                while True:
                                    check_model_cancellation()
                                    try:
                                        chunk = stdout_queue.get(timeout=0.05)
                                    except queue.Empty:
                                        if not runner.is_alive() and stdout_queue.empty():
                                            break
                                        continue
                                    if chunk is None:
                                        break
                                    if chunk:
                                        yield ToolCallOutputDelta(
                                            step=step_number,
                                            tool_name=tc.name,
                                            call_id=tc.id,
                                            delta=chunk,
                                        )
                                runner.join(timeout=1.0)
                                if "error" in result_holder:
                                    raise result_holder["error"]
                                raw_result = result_holder.get("value")
                            else:
                                agent._hook_runner.on_before_tool(
                                    round_ctx,
                                    tool_name=tc.name,
                                    call_id=tc.id,
                                    mutates_state=mutates,
                                )
                                raw_result = tool.forward(**coerced)
                    finally:
                        runtime_tool_call_id.reset(_call_id_token)
                    if tc.name == "run_python" and isinstance(raw_result, str) and len(raw_result) <= agent.max_print_outputs_length:
                        output_text = raw_result
                    else:
                        output_text = _serialize_tool_output(
                            raw_result,
                            agent.max_print_outputs_length,
                            spill_dir=agent.spill_dir,
                            step=step_number,
                            tool_name=tc.name,
                            tool=tool,
                        )
                except HITLSuspendException as susp_exc:
                    if susp_exc.boundary_kind == "waiting_oauth" and tc.id in oauth_resumed_ids:
                        is_error = True
                        local_err = PermissionError(_OAUTH_STILL_MISSING_ERROR)
                        output_text = _OAUTH_STILL_MISSING_ERROR
                    elif suspend_enabled:
                        out_state["hitl_suspend"] = _build_suspend_payload(
                            tc=tc,
                            global_idx=gidx,
                            coerced=coerced_for_suspend,
                            request=susp_exc.request,
                            boundary_kind=susp_exc.boundary_kind,
                        )
                        out_state["step_error"] = step_error
                        out_state["first_python_code"] = first_python_code
                        return
                    else:
                        is_error = True
                        local_err = susp_exc
                        output_text = f"工具执行异常 (HITLSuspendException): {susp_exc}"
                except Exception as exc:
                    check_model_cancellation()
                    is_error = True
                    local_err = exc
                    output_text = f"工具执行异常 ({type(exc).__name__}): {exc}"

            yield from _emit_tool_result(tc, output_text, is_error, local_err)

    out_state["step_error"] = step_error
    out_state["first_python_code"] = first_python_code
