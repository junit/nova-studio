"""Tool-call batch execution helpers extracted from ``core/agent/native_agent.py``."""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import queue
import threading
from collections.abc import Iterator
from typing import Any

from ..runtime_context import is_read_only_mode, runtime_tool_call_id
from .model_streaming import NativeToolCall, check_model_cancellation
from .native_events import ToolCallOutputDelta, ToolCallResult, ToolCallStart
from .tool_dispatch import (
    _coerce_tool_arguments,
    _format_tool_display_code,
    _run_tool_call_in_worker,
    _serialize_tool_output,
    _strip_code_fences,
    partition_tool_call_batches,
    repair_tool_arguments_json,
)


def execute_tool_batches(
    agent: Any,
    *,
    completed_calls: list[NativeToolCall],
    step_number: int,
    round_ctx: Any,
    out_state: dict[str, Any],
) -> Iterator[Any]:
    """Execute one step's tool calls (parallel-safe batching + sequential fallback).

    Populates ``out_state`` with ``tool_messages``, ``obs_parts``, ``step_error``,
    and ``first_python_code`` while yielding live tool events.
    """
    tool_messages: list[dict[str, Any]] = out_state.setdefault("tool_messages", [])
    obs_parts: list[str] = out_state.setdefault("obs_parts", [])
    step_error: Exception | None = out_state.get("step_error")
    first_python_code: str | None = out_state.get("first_python_code")

    # Partition into contiguous parallel-safe batches while preserving call ordering.
    batches = partition_tool_call_batches(
        completed_calls, agent._is_call_concurrent_safe
    )

    for is_safe_batch, batch_calls in batches:
        if is_safe_batch and len(batch_calls) >= 2:
            # Phase A: parse, validate, activate, and announce on the main thread.
            prepared: list[
                tuple[
                    NativeToolCall,
                    Any | None,
                    dict[str, Any] | None,
                    str | None,
                    Exception | None,
                ]
            ] = []
            runnable_indices: list[int] = []
            for tc in batch_calls:
                check_model_cancellation()
                parsed_args, repair_err = repair_tool_arguments_json(tc.arguments)
                parse_error = f"工具 {tc.name} 的{repair_err}" if repair_err else None

                display_code = _format_tool_display_code(tc.name, parsed_args)
                yield ToolCallStart(
                    step=step_number,
                    tool_name=tc.name,
                    call_id=tc.id,
                    arguments=parsed_args,
                    display_code=display_code,
                )

                if parse_error:
                    prepared.append(
                        (
                            tc,
                            None,
                            None,
                            f"参数错误: {parse_error}。请检查参数格式后重试。",
                            ValueError(parse_error),
                        )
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
                        (
                            tc,
                            None,
                            None,
                            f"工具执行异常 ({type(exc).__name__}): {exc}",
                            exc,
                        )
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
                    prepared.append(
                        (
                            tc,
                            None,
                            None,
                            blocked_payload,
                            PermissionError(block_reason),
                        )
                    )
                    continue
                if guarded_args != coerced:
                    try:
                        if hasattr(tool, "_validate_inputs"):
                            tool._validate_inputs(guarded_args)
                        coerced = _coerce_tool_arguments(tool, guarded_args)
                    except Exception as exc:
                        prepared.append(
                            (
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
                prepared.append((tc, tool, coerced, None, None))

            # Phase B: execute validated read-only calls concurrently with ContextVar propagation.
            worker_results: dict[int, tuple[str, bool, Exception | None]] = {}
            if runnable_indices:
                max_workers = min(len(runnable_indices), 6)
                executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
                future_to_idx: dict[concurrent.futures.Future[Any], int] = {}
                try:
                    for idx in runnable_indices:
                        tc, tool, coerced, _, _ = prepared[idx]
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

            # Phase C: emit results and append tool_messages strictly in original order.
            for idx, (tc, _, _, immediate_out, immediate_err) in enumerate(prepared):
                if immediate_out is not None:
                    output_text = immediate_out
                    is_error = True
                    step_error = immediate_err
                else:
                    output_text, is_error, exc_obj = worker_results[idx]
                    if exc_obj is not None:
                        step_error = exc_obj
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
            continue

        for tc in batch_calls:
            check_model_cancellation()
            parsed_args, repair_err = repair_tool_arguments_json(tc.arguments)
            parse_error = f"工具 {tc.name} 的{repair_err}" if repair_err else None

            display_code = (
                _strip_code_fences(str(parsed_args.get("code") or tc.arguments or ""))
                if tc.name == "run_python"
                else _format_tool_display_code(tc.name, parsed_args)
            )
            if tc.name == "run_python" and first_python_code is None:
                first_python_code = display_code

            yield ToolCallStart(
                step=step_number,
                tool_name=tc.name,
                call_id=tc.id,
                arguments=parsed_args,
                display_code=display_code,
            )

            is_error = False
            if parse_error:
                is_error = True
                step_error = ValueError(parse_error)
                output_text = f"参数错误: {parse_error}。请检查参数格式后重试。"
            elif tc.name not in agent.tools:
                is_error = True
                step_error = ValueError(f"未知工具: {tc.name}")
                output_text = (
                    f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
                    f"可用工具: {', '.join(agent.tools.keys())}"
                )
            else:
                tool = agent.tools[tc.name]
                agent._activate_tool(tc.name)
                try:
                    coerced = _coerce_tool_arguments(tool, parsed_args)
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
                        if guard_decision.action in {"deny", "ask"}:
                            is_error = True
                            block_reason = (
                                guard_decision.reason
                                or f"工具 '{tc.name}' 被安全守卫钩子拦截（{guard_decision.action}）"
                            )
                            step_error = PermissionError(block_reason)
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
                        )
                except Exception as exc:
                    check_model_cancellation()
                    is_error = True
                    step_error = exc
                    output_text = f"工具执行异常 ({type(exc).__name__}): {exc}"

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

    out_state["step_error"] = step_error
    out_state["first_python_code"] = first_python_code
