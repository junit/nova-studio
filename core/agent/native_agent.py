"""Native OpenAI tool-calling agent runtime with sandboxed ``run_python`` execution."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from ..runtime_context import handle_registry_scope
from .handle_registry import SessionHandleRegistry
from .compaction import (
    FileOpsLedger,
    build_degraded_archive,
    check_summary_gaps,
    clear_old_tool_outputs,
    compute_summarizer_input_budget,
    extract_critical_identifiers,
    extract_file_ops_from_rounds,
    fit_summarizer_input,
    render_file_ops_xml,
    repair_summary_with_gaps,
    select_cut_point,
    split_turn_prefix,
)
from .execution_guard import RepeatedActionGuard
from .loop_hooks import AgentLoopHook, LoopHookContext, LoopHookRunner
from .prefix_divergence import PrefixDivergenceTracker
from .tool_dispatch import (
    TRUNCATED_ARGUMENTS_ERROR,
    _canonical_action_signature,
    _coerce_tool_arguments,
    _format_tool_display_code,
    _run_tool_call_in_worker,
    _spill_and_truncate_output,
    repair_tool_arguments_json,
)

from .context_runtime import (
    TokenCalibrator,
    build_native_history_messages,
    compute_intra_run_fold_char_cap,
    estimate_model_context_window,
    estimate_text_tokens,
    estimate_tools_tokens,
    fold_native_tool_rounds_with_watermark,
    is_context_overflow_error,
    response_hit_context_limit,
    sanitize_dangling_tool_calls,
)
from .model_parsing import strip_think_content
from .model_streaming import (
    NativeStreamDelta,
    NativeToolCall,
    _InlineThinkSplitter,
    check_model_cancellation,
    is_length_finish_reason,
)
from .multimodal import is_vision_unsupported_error

from .native_events import (
    AnswerDelta,
    AnswerStart,
    FinalAnswerEvent,
    FollowUpInjected,
    HITLSuspendException,
    ReasoningDelta,
    RunSuspendedEvent,
    SteerInjected,
    StepCompleted,
    ToolCallOutputDelta,
    ToolCallPreparing,
    ToolCallResult,
    ToolCallStart,
    _SimpleMemory,
    _SimpleMonitor,
)
from .native_tool_batch import execute_tool_batches
from .native_tools import (
    _CORE_TOOL_NAMES,
    NativeToolCallDeltaProxy,
    RunPythonTool,
    SearchToolsTool,
    _adapt_tool_call_deltas,
    _format_sandbox_signature_hints,
    _supports_kwarg,
    tool_to_openai_schema,
)

DEFAULT_DEFERRED_TOOL_THRESHOLD = 15
MAX_CONSECUTIVE_LENGTH_ROUNDS = 3

logger = logging.getLogger("tim.agent.native_agent")


class NativeToolCallingAgent:
    """OpenAI-compatible native tool-calling loop paired with container/remote PythonExecutor."""

    def __init__(
        self,
        tools: list[Any],
        model: Any,
        instructions: str = "",
        additional_authorized_imports: list[str] | None = None,
        max_print_outputs_length: int = 16000,
        max_steps: int = 15,
        stream_outputs: bool = False,
        executor: Any | None = None,
        final_answer_checks: list[Callable[..., Any]] | None = None,
        deferred_tool_threshold: int = DEFAULT_DEFERRED_TOOL_THRESHOLD,
        volatile_context: str = "",
        spill_dir: str | None = None,
        context_window: int | None = None,
        steer_drainer: Callable[[], list[str]] | None = None,
        max_steer_overruns: int = 1,
        follow_up_drainer: Callable[[], list[str]] | None = None,
        max_follow_up_overruns: int = 3,
        pre_compaction_flush: Callable[[int, list[dict[str, Any]], str], Any] | None = None,
        max_total_tokens: int = 0,
        initial_token_scale: float = 1.0,
        semantic_compactor: Callable[[list[dict[str, Any]]], str] | None = None,
        repeated_action_limit: int = 3,
        vision_bridge: Callable[[list[dict[str, Any]], str], tuple[str | None, str | None]] | None = None,
        hooks: list[AgentLoopHook] | None = None,
        checkpoint_saver: Callable[[dict[str, Any]], None] | None = None,
        initial_checkpoint: Mapping[str, Any] | None = None,
        hitl_suspend_enabled: bool = False,
        handle_registry: Any | None = None,
    ) -> None:
        self.model = model
        self.instructions = instructions or ""
        self.additional_authorized_imports = list(additional_authorized_imports or [])
        self.max_print_outputs_length = int(max_print_outputs_length or 16000)
        self.max_steps = max(1, int(max_steps or 1))
        self.stream_outputs = bool(stream_outputs)
        self.python_executor = executor
        self.final_answer_checks = list(final_answer_checks or [])
        self.deferred_tool_threshold = max(1, int(deferred_tool_threshold or DEFAULT_DEFERRED_TOOL_THRESHOLD))
        self.volatile_context = str(volatile_context or "").strip()
        self.spill_dir = str(spill_dir).strip() if spill_dir else None
        self.context_window = (
            int(context_window)
            if context_window
            else estimate_model_context_window(
                getattr(model, "model_id", None),
                getattr(model, "_provider", None),
                base_url=getattr(model, "api_base", None),
            )
        )
        safe_scale = float(initial_token_scale) if isinstance(initial_token_scale, (int, float)) and 0.3 <= float(initial_token_scale) <= 3.0 else 1.0
        self._token_calibrator = TokenCalibrator(scale=safe_scale)
        self._steer_drainer = steer_drainer
        self._max_steer_overruns = max(0, int(max_steer_overruns or 0))
        self._follow_up_drainer = follow_up_drainer
        self._max_follow_up_overruns = max(0, int(max_follow_up_overruns or 0))
        self._pre_compaction_flush = pre_compaction_flush
        self._compaction_epoch = 0
        self._max_total_tokens = max(0, int(max_total_tokens or 0))
        self.last_stop_reason: str = ""
        self._semantic_compactor = semantic_compactor
        self._repeated_action_limit = max(0, int(repeated_action_limit or 0))
        self._semantic_compacted_summary: str | None = None
        self._intra_run_compacted_summary: str | None = None
        self._intra_run_compacted_count = 0
        self._compaction_exhausted_at = 0
        self._context_rewrites = 0
        self._overflow_compaction_level = 0
        self._current_step_number = 0
        self._auto_resume_attempts = 0
        self._restored_plan: list[dict[str, str]] = []
        self._initial_state_vars: list[str] = []
        self._hitl_suspend_enabled = bool(hitl_suspend_enabled)
        self._approved_call_decisions: dict[str, str] = {}
        self._oauth_resumed_call_ids: set[str] = set()
        self._resolved_question_responses: dict[str, dict[str, Any]] = {}
        self._question_count: int = 0
        self._resolved_secure_form_responses: dict[str, dict[str, Any]] = {}
        self._secure_form_count: int = 0
        self._pending_hitl_resume: dict[str, Any] | None = None
        if isinstance(handle_registry, SessionHandleRegistry):
            self._handle_registry = handle_registry
        elif isinstance(initial_checkpoint, Mapping) and isinstance(initial_checkpoint.get("handles"), Mapping):
            self._handle_registry = SessionHandleRegistry.from_dict(initial_checkpoint.get("handles"))
        else:
            self._handle_registry = SessionHandleRegistry()

        self.state: dict[str, Any] = {}
        self.memory = _SimpleMemory()
        self.monitor = _SimpleMonitor()
        self.current_turn_images: list[dict[str, Any]] = []
        self.vision_fallback_notice: str = ""
        self.vision_bridge = vision_bridge
        self.vision_bridge_summary: str = ""

        self._sandbox_tools: dict[str, Any] = {}
        for tool in tools:
            tname = str(getattr(tool, "name", "") or "").strip()
            if not tname:
                continue
            if tname in self._sandbox_tools:
                logger.warning("Duplicate tool registration rejected (first-wins): %s", tname)
                continue
            self._sandbox_tools[tname] = tool
        self._sandbox_initialized = False
        self._activated_tools: set[str] = set()
        self._activated_tool_order: list[str] = []
        self._prefix_tracker = PrefixDivergenceTracker()
        self._hook_runner = LoopHookRunner(hooks or [])
        self._checkpoint_saver = checkpoint_saver
        self._initial_checkpoint = dict(initial_checkpoint) if isinstance(initial_checkpoint, Mapping) else None
        self._tool_clear_watermark: str | None = (
            str(self._initial_checkpoint.get("tool_clear_watermark")).strip() or None
            if self._initial_checkpoint and self._initial_checkpoint.get("tool_clear_watermark")
            else None
        )
        self._fold_watermark: str | None = (
            str(self._initial_checkpoint.get("fold_watermark")).strip() or None
            if self._initial_checkpoint and self._initial_checkpoint.get("fold_watermark")
            else None
        )
        self._file_ops_ledger: FileOpsLedger = FileOpsLedger.from_dict(
            self._initial_checkpoint.get("file_ops") if self._initial_checkpoint else None
        )
        self._mid_run_checkpoint_saved = False

        self.run_python_tool = RunPythonTool(self)
        self.tools: dict[str, Any] = {}
        if self.python_executor is not None:
            self.tools[self.run_python_tool.name] = self.run_python_tool
        for tname, tool in self._sandbox_tools.items():
            if tname in self.tools:
                logger.warning("Duplicate tool registration rejected (first-wins): %s", tname)
                continue
            self.tools[tname] = tool
        self.search_tools_tool: SearchToolsTool | None = None
        if len(self.tools) > self.deferred_tool_threshold and "search_tools" not in self.tools:
            self.search_tools_tool = SearchToolsTool(self)
            self.tools[self.search_tools_tool.name] = self.search_tools_tool
        self._builtin_tool_names: frozenset[str] = frozenset(self.tools.keys())
        self._initial_deferred_names: list[str] = sorted(
            name for name in self.tools if name not in _CORE_TOOL_NAMES
        )
        self._tool_schemas = [tool_to_openai_schema(tool) for tool in self.tools.values()]

    def _activate_tool(self, name: str) -> None:
        if name in _CORE_TOOL_NAMES or name not in self.tools:
            return
        if name not in self._activated_tools:
            self._activated_tools.add(name)
        if name not in self._activated_tool_order:
            self._activated_tool_order.append(name)

    def register_dynamic_tools(self, tools: list[Any], *, activate: bool = True) -> list[str]:
        """Register additional runtime tools (e.g. discovered MCP tools) with first-wins safety."""
        added: list[str] = []
        schema_changed = False
        for tool in tools:
            name = str(getattr(tool, "name", "") or "").strip()
            if not name or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name):
                continue
            if name in self.tools:
                existing = self.tools[name]
                existing_conn = str(
                    getattr(existing, "_extension_id", "")
                    or getattr(existing, "connection_id", "")
                    or ""
                ).strip()
                new_conn = str(
                    getattr(tool, "_extension_id", "")
                    or getattr(tool, "connection_id", "")
                    or ""
                ).strip()
                same_dynamic_tool = (
                    name not in self._builtin_tool_names
                    and (
                        tool is existing
                        or (existing_conn and new_conn and existing_conn == new_conn)
                    )
                )
                if same_dynamic_tool and activate:
                    self._activate_tool(name)
                    added.append(name)
                else:
                    logger.warning(
                        "Dynamic tool registration rejected (first-wins collision): %s",
                        name,
                    )
                continue
            self.tools[name] = tool
            schema_changed = True
            if activate:
                self._activate_tool(name)
            added.append(name)
        if schema_changed:
            self._tool_schemas = [tool_to_openai_schema(t) for t in self.tools.values()]
        return added

    def _describe_sandbox_symbols(self) -> tuple[list[str], list[str]]:
        funcs = {name for name in self._sandbox_tools if not name.startswith("_")}
        additional = getattr(self.python_executor, "additional_functions", None)
        if isinstance(additional, dict):
            funcs.update(name for name in additional if isinstance(name, str) and not name.startswith("_"))
        vars_ = sorted(
            name
            for name, val in self.state.items()
            if isinstance(name, str) and not name.startswith("_") and not callable(val)
        )
        return sorted(funcs), vars_

    def _build_tool_schemas(self) -> list[dict[str, Any]]:
        deferred_active = (
            self.search_tools_tool is not None
            and len(self.tools) > self.deferred_tool_threshold
        )
        core_ordered = [
            self.tools[name]
            for name in sorted(self.tools)
            if name in _CORE_TOOL_NAMES
        ]
        if deferred_active:
            ordered_names: list[str] = [
                name
                for name in self._activated_tool_order
                if name in self.tools and name not in _CORE_TOOL_NAMES and name in self._activated_tools
            ]
            ordered_set = set(ordered_names)
            for name in sorted(self._activated_tools):
                if name in self.tools and name not in _CORE_TOOL_NAMES and name not in ordered_set:
                    ordered_names.append(name)
                    ordered_set.add(name)
            dynamic_ordered = [self.tools[name] for name in ordered_names]
        else:
            dynamic_ordered = [
                self.tools[name]
                for name in sorted(self.tools)
                if name not in _CORE_TOOL_NAMES
            ]
        selected_tools = core_ordered + dynamic_ordered

        schemas = [tool_to_openai_schema(tool) for tool in selected_tools]
        funcs, _vars = self._describe_sandbox_symbols()
        for schema in schemas:
            fn = schema.get("function") or {}
            if fn.get("name") == self.run_python_tool.name:
                # Keep tool schemas invariant across turns so LLM prefix caching remains intact.
                # Dynamic sandbox variables are injected via the user turn (Layer 4) instead.
                extra_parts = []
                if funcs:
                    extra_parts.append(f"当前沙箱已预置函数：{', '.join(funcs)}")
                    sig_hints = _format_sandbox_signature_hints(funcs)
                    if sig_hints:
                        extra_parts.append(f"核心签名：{sig_hints}")
                extra_parts.append("沙箱不支持 dir()/globals()/locals()/vars()，请直接使用以上符号")
                fn["description"] = f"{fn.get('description', '')}\n{'；'.join(extra_parts)}。"
            elif deferred_active and self._initial_deferred_names and fn.get("name") == "search_tools":
                # Keep search_tools description frozen to the initial catalog so activating
                # deferred tools never mutates the leading tool schema prefix.
                preview = self._initial_deferred_names[:40]
                more = len(self._initial_deferred_names) - len(preview)
                suffix = f" 等共 {len(self._initial_deferred_names)} 项" if more > 0 else ""
                fn["description"] = (
                    f"{fn.get('description', '')}\n"
                    f"可按需展开的扩展工具（{len(self._initial_deferred_names)} 项）：{', '.join(preview)}{suffix}。"
                )
        return schemas

    def _ensure_sandbox_ready(self) -> None:
        if self.python_executor is None:
            return
        if not self._sandbox_initialized:
            if hasattr(self.python_executor, "send_tools"):
                self.python_executor.send_tools(dict(self._sandbox_tools))
            if hasattr(self.python_executor, "send_variables") and self.state:
                self.python_executor.send_variables(dict(self.state))
            self._sandbox_initialized = True

    def write_memory_to_messages(
        self,
        task_prompt: str,
        *,
        runtime_notice: str = "",
    ) -> list[dict[str, Any]]:
        """Assemble cache-stable system/history/user prefix plus folded tool rounds and trailing notices."""
        messages: list[dict[str, Any]] = []
        if self.instructions.strip():
            messages.append({"role": "system", "content": self.instructions})

        tool_rounds: list[dict[str, Any]] = []
        for step in self.memory.steps:
            if isinstance(step, dict) and "assistant_message" in step:
                tool_rounds.append(step)

        if tool_rounds:
            self._file_ops_ledger = extract_file_ops_from_rounds(
                tool_rounds,
                existing=self._file_ops_ledger,
            )

        for step in self.memory.steps:
            if isinstance(step, dict) and "assistant_message" in step:
                continue
            elif hasattr(step, "background_summary") and hasattr(step, "messages"):
                raw_history = getattr(step, "messages", None) or []
                bg_summary = getattr(step, "background_summary", "") or ""
                if self._overflow_compaction_level >= 2 and len(raw_history) > 2:
                    keep_budget = max(2000, int(self.context_window * 0.15))
                    cut = select_cut_point(raw_history, keep_recent_tokens=keep_budget)
                    compacted_slice = (
                        list(raw_history[: cut.cut_index])
                        if not cut.nothing_to_compact
                        else list(raw_history[:-2])
                    )
                    kept_history = (
                        list(raw_history[cut.cut_index :])
                        if not cut.nothing_to_compact
                        else list(raw_history[-2:])
                    )
                    if self._semantic_compacted_summary is None:
                        file_ops_block = render_file_ops_xml(self._file_ops_ledger)
                        source_ids = extract_critical_identifiers(compacted_slice)
                        if callable(self._pre_compaction_flush):
                            self._compaction_epoch += 1
                            try:
                                self._pre_compaction_flush(
                                    self._compaction_epoch,
                                    compacted_slice or list(raw_history[:-2]),
                                    file_ops_block,
                                )
                            except Exception as flush_exc:
                                logger.debug("Pre-compaction memory flush failed (ignored): %s", flush_exc)
                        if not cut.nothing_to_compact:
                            complete_history, turn_prefix = split_turn_prefix(raw_history, cut.cut_index)
                        else:
                            complete_history, turn_prefix = list(raw_history[:-2]), []
                        existing_summary_tokens = estimate_text_tokens(bg_summary) if bg_summary else 0
                        summarizer_budget = compute_summarizer_input_budget(
                            self.context_window,
                            existing_summary_tokens=existing_summary_tokens,
                        )
                        degraded = False
                        history_summary = ""
                        if complete_history:
                            fitted_history, omitted_history = fit_summarizer_input(
                                complete_history,
                                max_input_tokens=summarizer_budget,
                            )
                            if callable(self._semantic_compactor):
                                try:
                                    history_summary = (self._semantic_compactor(fitted_history) or "").strip()
                                except Exception as exc:
                                    logger.debug("Mid-run semantic compaction failed: %s", exc)
                                    history_summary = ""
                            if not history_summary:
                                degraded_payload = build_degraded_archive(
                                    fitted_history,
                                    file_ops_block=file_ops_block,
                                )
                                history_summary = str(degraded_payload.get("summary") or "")
                                degraded = True
                            if omitted_history > 0 and history_summary:
                                history_summary = (
                                    f"（较早 {omitted_history} 条消息因超出单次压缩窗口已省略，关键标识符与文件台账已保留）\n"
                                    + history_summary
                                )
                        elif not turn_prefix and (compacted_slice or cut.nothing_to_compact):
                            degraded_payload = build_degraded_archive(
                                compacted_slice or list(raw_history[:-2]),
                                file_ops_block=file_ops_block,
                            )
                            history_summary = str(degraded_payload.get("summary") or "")
                            degraded = True

                        if history_summary:
                            history_ids = (
                                extract_critical_identifiers(complete_history)
                                if complete_history
                                else source_ids
                            )
                            gap_report = check_summary_gaps(history_summary, history_ids)
                            history_summary = repair_summary_with_gaps(
                                history_summary,
                                gap_report,
                                file_ops_block=file_ops_block,
                            )
                        checkpoint_summary = history_summary

                        combined_summary = history_summary
                        if turn_prefix:
                            fitted_prefix, omitted_prefix = fit_summarizer_input(
                                turn_prefix,
                                max_input_tokens=max(1500, summarizer_budget // 3),
                            )
                            prefix_summary = ""
                            if callable(self._semantic_compactor):
                                try:
                                    prefix_summary = (self._semantic_compactor(fitted_prefix) or "").strip()
                                except Exception as exc:
                                    logger.debug("Split-turn prefix compaction failed: %s", exc)
                                    prefix_summary = ""
                            if not prefix_summary:
                                prefix_payload = build_degraded_archive(fitted_prefix)
                                prefix_summary = str(prefix_payload.get("summary") or "")
                                degraded = True
                            if omitted_prefix > 0 and prefix_summary:
                                prefix_summary = (
                                    f"（本轮更早 {omitted_prefix} 条前序消息已省略）\n"
                                    + prefix_summary
                                )
                            if prefix_summary:
                                combined_summary = (
                                    f"{combined_summary}\n\n【当前轮前序诉求与进展】\n{prefix_summary}".strip()
                                    if combined_summary
                                    else f"【当前轮前序诉求与进展】\n{prefix_summary}"
                                )
                        if turn_prefix and combined_summary:
                            combined_gap = check_summary_gaps(combined_summary, source_ids)
                            combined_summary = repair_summary_with_gaps(
                                combined_summary,
                                combined_gap,
                                file_ops_block=("" if history_summary else file_ops_block),
                            )
                        self._semantic_compacted_summary = combined_summary
                        if (
                            checkpoint_summary
                            and not self._mid_run_checkpoint_saved
                            and callable(self._checkpoint_saver)
                        ):
                            self._mid_run_checkpoint_saved = True
                            try:
                                self._checkpoint_saver(
                                    {
                                        "summary": checkpoint_summary,
                                        "file_ops": self._file_ops_ledger.to_dict(),
                                        "tool_clear_watermark": self._tool_clear_watermark,
                                        "fold_watermark": self._fold_watermark,
                                        "degraded": degraded,
                                        "split_turn": bool(turn_prefix or cut.split_turn),
                                        "updated_at": datetime.now(timezone.utc).isoformat(),
                                    }
                                )
                            except Exception as save_exc:
                                logger.debug("Failed to persist context checkpoint: %s", save_exc)
                    if self._semantic_compacted_summary:
                        bg_summary = (
                            f"{bg_summary}\n\n{self._semantic_compacted_summary}".strip()
                            if bg_summary
                            else self._semantic_compacted_summary
                        )
                    raw_history = kept_history
                messages.extend(
                    build_native_history_messages(
                        bg_summary,
                        raw_history,
                    )
                )

        effective_prompt = task_prompt
        if self.volatile_context:
            effective_prompt = f"{effective_prompt}\n\n{self.volatile_context}"
        if self._initial_state_vars and "当前沙箱已存变量" not in effective_prompt and "沙箱常驻运行时变量" not in effective_prompt:
            effective_prompt = (
                f"{effective_prompt}\n\n【当前沙箱已存变量】{', '.join(self._initial_state_vars)}"
            )
        if self.vision_bridge_summary:
            effective_prompt = (
                f"{effective_prompt}\n\n## 🖼️ VLM 旁路读图解析结果\n{self.vision_bridge_summary}"
            )
        if self.current_turn_images:
            user_content: Any = [{"type": "text", "text": effective_prompt}, *self.current_turn_images]
        else:
            user_content = effective_prompt
        messages.append({"role": "user", "content": user_content})

        active_tool_rounds = tool_rounds
        if self._overflow_compaction_level >= 2 and len(tool_rounds) > 3:
            older_rounds = tool_rounds[:-2]
            active_tool_rounds = tool_rounds[-2:]
            if self._intra_run_compacted_count < len(older_rounds):
                flat_older: list[dict[str, Any]] = []
                for rnd in older_rounds:
                    a_msg = rnd.get("assistant_message")
                    if isinstance(a_msg, Mapping):
                        content_txt = str(a_msg.get("content") or "").strip()
                        tc_names = [
                            str((tc.get("function") or {}).get("name") or "")
                            for tc in (a_msg.get("tool_calls") or [])
                            if isinstance(tc, Mapping)
                        ]
                        summary_line = content_txt or (
                            f"调用工具: {', '.join(n for n in tc_names if n)}" if tc_names else ""
                        )
                        if summary_line:
                            flat_older.append({"role": "assistant", "content": summary_line})
                    for tmsg in rnd.get("tool_messages") or []:
                        if isinstance(tmsg, Mapping):
                            tc_content = tmsg.get("content")
                            if isinstance(tc_content, str) and tc_content.strip():
                                flat_older.append({"role": "tool", "content": tc_content})
                    u_msg = rnd.get("user_message")
                    if isinstance(u_msg, Mapping) and str(u_msg.get("content") or "").strip():
                        flat_older.append({"role": "user", "content": str(u_msg.get("content"))})
                older_source_ids = extract_critical_identifiers(flat_older)
                older_file_ops = render_file_ops_xml(self._file_ops_ledger)
                older_budget = compute_summarizer_input_budget(self.context_window)
                fitted_older, omitted_older = fit_summarizer_input(
                    flat_older,
                    max_input_tokens=older_budget,
                )
                round_summary = ""
                if fitted_older and callable(self._semantic_compactor):
                    try:
                        round_summary = (self._semantic_compactor(fitted_older) or "").strip()
                    except Exception as exc:
                        logger.debug("Intra-run tool-rounds compaction failed: %s", exc)
                        round_summary = ""
                if not round_summary:
                    degraded_rounds = build_degraded_archive(
                        fitted_older,
                        file_ops_block=older_file_ops,
                    )
                    round_summary = str(degraded_rounds.get("summary") or "")
                else:
                    gap_report = check_summary_gaps(round_summary, older_source_ids)
                    round_summary = repair_summary_with_gaps(
                        round_summary,
                        gap_report,
                        file_ops_block=older_file_ops,
                    )
                if omitted_older > 0 and round_summary:
                    round_summary = (
                        f"（较早 {omitted_older} 条工具输出因超出单次压缩窗口已省略，关键标识符与文件台账已保留）\n"
                        + round_summary
                    )
                self._intra_run_compacted_summary = round_summary
                self._intra_run_compacted_count = len(older_rounds)

            if self._intra_run_compacted_summary:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"【本轮前 {self._intra_run_compacted_count} 步工具执行压缩摘要】\n"
                            f"{self._intra_run_compacted_summary}"
                        ),
                    }
                )

        clear_res = clear_old_tool_outputs(
            active_tool_rounds,
            existing_watermark=self._tool_clear_watermark,
            target_context_tokens=self.context_window,
            force=(self._overflow_compaction_level >= 1),
        )
        if clear_res.watermark_tool_call_id:
            self._tool_clear_watermark = clear_res.watermark_tool_call_id
        if clear_res.watermark_advanced:
            self._context_rewrites += 1

        fold_res = fold_native_tool_rounds_with_watermark(
            clear_res.rounds,
            aggressive=(self._overflow_compaction_level >= 1),
            max_total_chars=compute_intra_run_fold_char_cap(self.context_window),
            existing_watermark=self._fold_watermark,
            min_watermark=self._tool_clear_watermark,
        )
        if fold_res.watermark:
            self._fold_watermark = fold_res.watermark
        if fold_res.watermark_advanced:
            self._context_rewrites += 1
        folded_rounds = fold_res.messages
        messages.extend(folded_rounds)

        trailing_notices: list[str] = []
        if self._restored_plan:
            total = len(self._restored_plan)
            completed = sum(1 for item in self._restored_plan if item.get("status") == "completed")
            plan_lines = [f"【断点恢复任务清单（已完成 {completed}/{total}）】"]
            for item in self._restored_plan:
                plan_lines.append(f"- [{item.get('status', 'pending')}] {item.get('content', '')}")
            trailing_notices.append("\n".join(plan_lines))
        if self.vision_fallback_notice:
            trailing_notices.append(self.vision_fallback_notice)
        if self._overflow_compaction_level >= 1:
            trailing_notices.append(
                "上下文接近或超出模型窗口上限，已自动压缩较早步骤的原始输出，请基于保留的关键结论与最新观测继续完成任务。"
            )
        if runtime_notice.strip():
            trailing_notices.append(runtime_notice.strip())
        if trailing_notices:
            notice_block = "【运行时系统提示】\n" + "\n".join(trailing_notices)
            if not folded_rounds and isinstance(messages[-1].get("content"), str):
                messages[-1] = {
                    "role": "user",
                    "content": f"{messages[-1]['content']}\n\n{notice_block}",
                }
            else:
                messages.append({"role": "user", "content": notice_block})
        return sanitize_dangling_tool_calls(messages)

    def _is_call_concurrent_safe(self, tc: NativeToolCall) -> bool:
        tool = self.tools.get(tc.name)
        return bool(tool is not None and getattr(tool, "concurrent_safe", False))

    def _call_model_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | None = "auto",
        reasoning_effort: str | None = None,
    ) -> Iterator[NativeStreamDelta]:
        if self.stream_outputs and hasattr(self.model, "generate_native_stream"):
            target_fn = self.model.generate_native_stream
            extra = (
                {"reasoning_effort_override": reasoning_effort}
                if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
                else {}
            )
            yield from target_fn(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                **extra,
            )
            return

        if not self.stream_outputs and hasattr(self.model, "generate_native"):
            target_fn = self.model.generate_native
            extra = (
                {"reasoning_effort_override": reasoning_effort}
                if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
                else {}
            )
            resp = target_fn(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                **extra,
            )
            if resp.reasoning:
                yield NativeStreamDelta(reasoning=resp.reasoning)
            if resp.content:
                yield NativeStreamDelta(content=resp.content)
            if resp.tool_calls:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDeltaProxy(idx, tc)
                        for idx, tc in enumerate(resp.tool_calls)
                    ]
                )
            yield NativeStreamDelta(
                token_usage=resp.token_usage,
                finish_reason=getattr(resp, "finish_reason", None),
            )
            return

        # Fallback adapter for scripted mock models in tests.
        if self.stream_outputs and hasattr(self.model, "generate_stream"):
            target_fn = self.model.generate_stream
            extra = (
                {"reasoning_effort_override": reasoning_effort}
                if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
                else {}
            )
            splitter = _InlineThinkSplitter()
            for chunk in target_fn(
                messages,
                tools_to_call_from=list(self.tools.values()) if tools else None,
                **extra,
            ):
                usage = getattr(chunk, "token_usage", None)
                text = getattr(chunk, "content", None) or ""
                tc_deltas = getattr(chunk, "tool_calls", None)
                r_part, c_part = splitter.feed(text) if text else ("", "")
                converted_deltas = _adapt_tool_call_deltas(tc_deltas)
                if r_part or c_part or converted_deltas or usage:
                    yield NativeStreamDelta(
                        reasoning=r_part,
                        content=c_part,
                        tool_calls=converted_deltas,
                        token_usage=usage,
                    )
            rem_r, rem_c = splitter.flush()
            if rem_r or rem_c:
                yield NativeStreamDelta(reasoning=rem_r, content=rem_c)
            return

        target_fn = self.model.generate
        extra = (
            {"reasoning_effort_override": reasoning_effort}
            if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
            else {}
        )
        msg = target_fn(
            messages,
            tools_to_call_from=list(self.tools.values()) if tools else None,
            **extra,
        )
        raw_content = getattr(msg, "content", None) or ""
        splitter = _InlineThinkSplitter()
        r_part, c_part = splitter.feed(raw_content)
        rem_r, rem_c = splitter.flush()
        reasoning = r_part + rem_r
        content = c_part + rem_c
        raw_tcs = getattr(msg, "tool_calls", None) or []
        if reasoning:
            yield NativeStreamDelta(reasoning=reasoning)
        if content:
            yield NativeStreamDelta(content=content)
        if raw_tcs:
            from .model_streaming import NativeToolCallDelta

            yield NativeStreamDelta(
                tool_calls=[
                    NativeToolCallDelta(
                        index=idx,
                        id=str(
                            getattr(tc, "id", None)
                            or (tc.get("id") if isinstance(tc, dict) else None)
                            or f"call_{idx}_{uuid.uuid4().hex[:8]}"
                        ),
                        name=str(
                            getattr(getattr(tc, "function", None), "name", None)
                            or (tc.get("function", {}).get("name") if isinstance(tc, dict) else None)
                            or ""
                        ),
                        arguments=str(
                            getattr(getattr(tc, "function", None), "arguments", None)
                            or (
                                tc.get("function", {}).get("arguments")
                                if isinstance(tc, dict)
                                else None
                            )
                            or "{}"
                        ),
                    )
                    for idx, tc in enumerate(raw_tcs)
                ]
            )
        usage = getattr(msg, "token_usage", None)
        if usage:
            yield NativeStreamDelta(token_usage=usage)

    def _drain_steers(self) -> list[str]:
        if not callable(self._steer_drainer):
            return []
        try:
            raw = self._steer_drainer() or []
        except Exception as exc:
            logger.debug("Failed to drain steering messages: %s", exc)
            return []
        return [str(item).strip() for item in raw if str(item or "").strip()]

    def _drain_follow_ups(self) -> list[str]:
        if not callable(self._follow_up_drainer):
            return []
        try:
            raw = self._follow_up_drainer() or []
        except Exception as exc:
            logger.debug("Failed to drain follow-up messages: %s", exc)
            return []
        return [str(item).strip() for item in raw if str(item or "").strip()]

    def _seed_handles_from_context(self, task: str) -> None:
        reg = getattr(self, "_handle_registry", None)
        if reg is None:
            return
        reg.seed_urls_from_text(task)
        for step in getattr(getattr(self, "memory", None), "steps", None) or []:
            msgs = getattr(step, "messages", None)
            if not isinstance(msgs, list):
                continue
            for m in msgs:
                if not isinstance(m, Mapping) or m.get("role") != "user":
                    continue
                content = m.get("content")
                if isinstance(content, str):
                    reg.seed_urls_from_text(content)
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                            reg.seed_urls_from_text(part["text"])

    def _run_stream(self, task: str) -> Iterator[Any]:
        turn_state = {"final_content": "", "stop_reason": ""}
        self._seed_handles_from_context(task)
        try:
            with handle_registry_scope(self._handle_registry):
                yield from self._run_stream_body(task, turn_state)
        finally:
            self._hook_runner.on_turn_end(
                LoopHookContext(
                    step_number=self._current_step_number,
                    task=task,
                    final_content=turn_state["final_content"],
                    stop_reason=turn_state["stop_reason"],
                )
            )

    def _run_stream_body(self, task: str, turn_state: dict[str, str]) -> Iterator[Any]:
        emitted_any_answer = False
        _funcs, init_vars = self._describe_sandbox_symbols()
        self._initial_state_vars = init_vars
        repeated_guard = (
            RepeatedActionGuard(limit=self._repeated_action_limit)
            if self._repeated_action_limit > 0
            else None
        )

        step_number = max(0, int(self._current_step_number or 0))
        steer_overruns = 0
        follow_up_overruns = 0
        consecutive_length_rounds = 0

        if isinstance(self._pending_hitl_resume, dict):
            pending_hitl = self._pending_hitl_resume
            self._pending_hitl_resume = None
            resume_asst = pending_hitl.get("assistant_message")
            raw_tcs = (resume_asst.get("tool_calls") or []) if isinstance(resume_asst, Mapping) else []
            resumed_calls = [
                NativeToolCall(
                    id=str(tc.get("id") or f"call_{idx}"),
                    name=str((tc.get("function") or {}).get("name") or tc.get("name") or "").strip(),
                    arguments=str((tc.get("function") or {}).get("arguments") or tc.get("arguments") or "{}"),
                    provider_metadata=tc.get("_provider_metadata") if isinstance(tc.get("_provider_metadata"), dict) else None,
                )
                for idx, tc in enumerate(raw_tcs)
                if isinstance(tc, Mapping)
            ]
            if resumed_calls and isinstance(resume_asst, Mapping):
                resume_step = max(1, int(pending_hitl.get("step_number") or step_number or 1))
                self._current_step_number = resume_step
                step_number = resume_step
                resume_round_ctx = LoopHookContext(step_number=resume_step, task=task)
                resume_start = time.monotonic()
                resume_tool_messages: list[dict[str, Any]] = []
                resume_obs_parts: list[str] = []
                resume_batch_state: dict[str, Any] = {
                    "tool_messages": resume_tool_messages,
                    "obs_parts": resume_obs_parts,
                    "step_error": None,
                    "first_python_code": None,
                }
                yield from execute_tool_batches(
                    self,
                    completed_calls=resumed_calls,
                    step_number=resume_step,
                    round_ctx=resume_round_ctx,
                    out_state=resume_batch_state,
                    resume_hitl=pending_hitl,
                )
                if isinstance(resume_batch_state.get("hitl_suspend"), dict):
                    susp = resume_batch_state["hitl_suspend"]
                    turn_state["stop_reason"] = str(susp["boundary_kind"])
                    self.last_stop_reason = str(susp["boundary_kind"])
                    yield RunSuspendedEvent(
                        step_number=resume_step,
                        boundary_kind=str(susp["boundary_kind"]),
                        blocked_index=int(susp["blocked_index"]),
                        assistant_message=deepcopy(dict(resume_asst)),
                        completed_tool_messages=[dict(m) for m in resume_tool_messages],
                        blocked_call_id=str(susp["blocked_call_id"]),
                        blocked_tool_name=str(susp["blocked_tool_name"]),
                        blocked_args=dict(susp["blocked_args"]),
                        request=dict(susp["request"]),
                        observations="\n\n".join(resume_obs_parts).strip(),
                    )
                    return
                resume_tool_ms = int((time.monotonic() - resume_start) * 1000)
                self.memory.steps.append(
                    {
                        "step_number": resume_step,
                        "assistant_message": deepcopy(dict(resume_asst)),
                        "tool_messages": resume_tool_messages,
                    }
                )
                resumed_step_event = StepCompleted(
                    step_number=resume_step,
                    thought="",
                    action_signature=_canonical_action_signature(resumed_calls),
                    code_action=resume_batch_state.get("first_python_code"),
                    observations="\n\n".join(resume_obs_parts).strip(),
                    error=resume_batch_state.get("step_error"),
                    is_final_answer=False,
                    ttft_ms=None,
                    llm_ms=0,
                    tool_ms=resume_tool_ms,
                )
                resume_round_ctx.step_event = resumed_step_event
                self._hook_runner.on_step_completed(resume_round_ctx)
                yield resumed_step_event
                step_number = resume_step

        while step_number < self.max_steps + steer_overruns + follow_up_overruns:
            step_number += 1
            self._current_step_number = step_number
            check_model_cancellation()
            if self._max_total_tokens > 0 and step_number > 1:
                total_used = int(self.monitor.input_tokens or 0) + int(self.monitor.output_tokens or 0)
                if total_used >= self._max_total_tokens:
                    msg = (
                        f"本次执行已达到 Token 预算上限（已用 {total_used} / 上限 {self._max_total_tokens}），"
                        "已停止继续迭代并输出当前阶段结论。"
                    )
                    turn_state["final_content"] = msg
                    turn_state["stop_reason"] = "token_budget_exceeded"
                    self.last_stop_reason = "token_budget_exceeded"
                    yield FinalAnswerEvent(
                        content=msg,
                        streamed=False,
                        is_max_steps_reached=True,
                        stop_reason="token_budget_exceeded",
                    )
                    return
            round_ctx = LoopHookContext(step_number=step_number, task=task)
            round_notices = self._hook_runner.on_round_start(round_ctx)
            wire_messages = self.write_memory_to_messages(
                task,
                runtime_notice="\n".join(round_notices),
            )

            step_reasoning_parts: list[str] = []
            step_model_reasoning_parts: list[str] = []
            step_content_parts: list[str] = []
            step_provider_metadata: dict[str, Any] = {}
            pending_answer_chunks: list[str] = []
            pending_answer_chars = 0
            _answer_buffer_threshold = 160
            tool_acc: dict[int, dict[str, Any]] = {}
            streamed_this_step = False
            saw_tool_calls = False

            tool_schemas = self._build_tool_schemas()
            tool_tokens = estimate_tools_tokens(tool_schemas)
            threshold_85 = int(self.context_window * 0.85)
            tokens_now = self._token_calibrator.calibrated_tokens(wire_messages, tool_tokens)
            if len(self.memory.steps) > 0 and tokens_now > threshold_85:
                if self._overflow_compaction_level == 0:
                    self._overflow_compaction_level = 1
                    self._context_rewrites += 1
                    wire_messages = self.write_memory_to_messages(
                        task,
                        runtime_notice="\n".join(round_notices),
                    )
                    tokens_after_l1 = self._token_calibrator.calibrated_tokens(
                        wire_messages, tool_tokens
                    )
                else:
                    tokens_after_l1 = tokens_now
                if (
                    tokens_after_l1 > threshold_85
                    and self._overflow_compaction_level < 2
                    and len(wire_messages) > self._compaction_exhausted_at
                ):
                    prev_msg_count = len(wire_messages)
                    self._overflow_compaction_level = 2
                    self._context_rewrites += 1
                    wire_messages = self.write_memory_to_messages(
                        task,
                        runtime_notice="\n".join(round_notices),
                    )
                    tokens_after_l2 = self._token_calibrator.calibrated_tokens(
                        wire_messages, tool_tokens
                    )
                    if tokens_after_l2 >= tokens_after_l1:
                        self._compaction_exhausted_at = max(
                            prev_msg_count, len(wire_messages)
                        )

            prefix_div = self._prefix_tracker.observe(
                str(getattr(self.model, "model_id", "") or ""),
                tool_schemas,
                wire_messages,
            )
            round_ctx.messages = wire_messages
            round_ctx.tool_schemas = tool_schemas
            round_ctx.prefix_diverged_at = prefix_div.diverged_at
            self._hook_runner.on_before_llm(round_ctx)

            step_prompt_tokens = 0
            step_cached_tokens = 0
            step_output_tokens = 0
            step_finish_reason = ""
            step_llm_start = time.monotonic()
            first_token_at: float | None = None

            def _consume_step_stream(step_messages: list[dict[str, Any]]):
                nonlocal emitted_any_answer, streamed_this_step, saw_tool_calls
                nonlocal pending_answer_chars, step_prompt_tokens, step_cached_tokens
                nonlocal step_output_tokens, step_finish_reason, first_token_at
                last_prepare_emit = 0.0
                last_prepare_chars = 0
                for delta in self._call_model_stream(
                    step_messages,
                    tools=tool_schemas,
                    tool_choice="auto",
                ):
                    check_model_cancellation()
                    delta_finish = str(getattr(delta, "finish_reason", None) or "").strip()
                    if delta_finish:
                        step_finish_reason = delta_finish
                    if delta.token_usage:
                        self.monitor.record(delta.token_usage)
                        if delta.token_usage.input_tokens > 0:
                            step_prompt_tokens = max(
                                step_prompt_tokens,
                                int(delta.token_usage.input_tokens),
                            )
                        raw_cached = int(getattr(delta.token_usage, "cached_input_tokens", 0) or 0)
                        if raw_cached > 0:
                            step_cached_tokens = max(step_cached_tokens, raw_cached)
                        raw_out = int(getattr(delta.token_usage, "output_tokens", 0) or 0)
                        if raw_out > 0:
                            step_output_tokens = max(step_output_tokens, raw_out)
                    if first_token_at is None and (delta.reasoning or delta.content or delta.tool_calls):
                        first_token_at = time.monotonic()
                    provider_meta = getattr(delta, "provider_metadata", None)
                    if provider_meta:
                        for mk, mv in provider_meta.items():
                            if isinstance(mv, list) and isinstance(step_provider_metadata.get(mk), list):
                                step_provider_metadata[mk].extend(mv)
                            else:
                                step_provider_metadata[mk] = deepcopy(mv)
                    if delta.reasoning:
                        step_reasoning_parts.append(delta.reasoning)
                        step_model_reasoning_parts.append(delta.reasoning)
                        yield ReasoningDelta(delta=delta.reasoning)
                    if delta.tool_calls:
                        saw_tool_calls = True
                        if pending_answer_chunks:
                            preamble = "".join(pending_answer_chunks)
                            pending_answer_chunks.clear()
                            pending_answer_chars = 0
                            if preamble:
                                step_reasoning_parts.append(preamble)
                                yield ReasoningDelta(delta=preamble)
                        for tc_delta in delta.tool_calls:
                            entry = tool_acc.setdefault(
                                tc_delta.index,
                                {"id": "", "name": "", "arguments": "", "provider_metadata": {}},
                            )
                            if tc_delta.id:
                                entry["id"] = tc_delta.id
                            if tc_delta.name:
                                entry["name"] += tc_delta.name
                            if tc_delta.arguments:
                                entry["arguments"] += tc_delta.arguments
                            if tc_delta.provider_metadata:
                                entry["provider_metadata"].update(tc_delta.provider_metadata)
                        if self.stream_outputs:
                            total_arg_chars = sum(len(v["arguments"]) for v in tool_acc.values())
                            now_mono = time.monotonic()
                            if (
                                last_prepare_emit == 0.0
                                or (now_mono - last_prepare_emit) >= 3.0
                                or (total_arg_chars - last_prepare_chars) >= 2000
                            ):
                                active_name = next(
                                    (v["name"].strip() for v in reversed(list(tool_acc.values())) if v["name"].strip()),
                                    "",
                                )
                                last_prepare_emit = now_mono
                                last_prepare_chars = total_arg_chars
                                yield ToolCallPreparing(
                                    step=step_number,
                                    tool_name=active_name,
                                    arg_chars=total_arg_chars,
                                )
                    if delta.content:
                        step_content_parts.append(delta.content)
                        if self.stream_outputs and not saw_tool_calls:
                            if streamed_this_step:
                                yield AnswerDelta(delta=delta.content)
                            else:
                                pending_answer_chunks.append(delta.content)
                                pending_answer_chars += len(delta.content)
                                if pending_answer_chars > _answer_buffer_threshold:
                                    yield AnswerStart(reset=emitted_any_answer)
                                    emitted_any_answer = True
                                    streamed_this_step = True
                                    yield AnswerDelta(delta="".join(pending_answer_chunks))
                                    pending_answer_chunks.clear()
                                    pending_answer_chars = 0

            for _recovery_attempt in range(3):
                try:
                    yield from _consume_step_stream(wire_messages)
                    if (
                        not streamed_this_step
                        and not tool_acc
                        and self._overflow_compaction_level < 2
                        and response_hit_context_limit(
                            prompt_tokens=step_prompt_tokens,
                            output_tokens=step_output_tokens,
                            finish_reason=step_finish_reason,
                            context_window=self.context_window,
                        )
                    ):
                        self._overflow_compaction_level += 1
                        self._context_rewrites += 1
                        yield ReasoningDelta(
                            delta="⚠️ 检测到模型静默触发上下文窗口上限，已自动压缩历史观测并重试当前步骤。\n"
                        )
                        wire_messages = self.write_memory_to_messages(task)
                        pending_answer_chunks.clear()
                        pending_answer_chars = 0
                        step_reasoning_parts.clear()
                        step_model_reasoning_parts.clear()
                        step_content_parts.clear()
                        step_provider_metadata.clear()
                        saw_tool_calls = False
                        streamed_this_step = False
                        step_prompt_tokens = 0
                        step_output_tokens = 0
                        step_finish_reason = ""
                        continue
                    break
                except Exception as exc:
                    if (
                        step_number == 1
                        and self.current_turn_images
                        and not step_content_parts
                        and not tool_acc
                        and is_vision_unsupported_error(exc)
                    ):
                        pending_images = list(self.current_turn_images)
                        self.current_turn_images = []
                        if callable(self.vision_bridge):
                            yield ReasoningDelta(
                                delta="当前主模型不支持原生图片输入，正在调用 VLM 旁路模型解析图像...\n"
                            )
                            try:
                                vlm_desc, vlm_err = self.vision_bridge(pending_images, task)
                            except Exception as vlm_exc:
                                vlm_desc, vlm_err = None, str(vlm_exc)
                            if vlm_desc:
                                self.vision_bridge_summary = vlm_desc
                                self.vision_fallback_notice = (
                                    "主模型不支持原生视觉输入，已通过 VLM 旁路读图桥接提取图像内容并交由主模型继续推理。"
                                )
                            else:
                                self.vision_fallback_notice = (
                                    f"当前模型不支持原生图片视觉输入，且 VLM 旁路读图未成功（{vlm_err or '未配置'}），"
                                    "已降级为文本模式处理；可在模型配置中检查 VLM 旁路读图设置。"
                                )
                        else:
                            self.vision_fallback_notice = (
                                "当前模型不支持原生图片视觉输入，已自动降级为文本/OCR 摘要模式处理；"
                                "可在「模型配置 → 视觉旁路模型（VLM 读图桥接）」中启用旁路读图，或切换支持视觉的主模型。"
                            )
                        self._context_rewrites += 1
                        yield ReasoningDelta(delta=self.vision_fallback_notice + "\n")
                        wire_messages = self.write_memory_to_messages(task)
                        pending_answer_chunks.clear()
                        pending_answer_chars = 0
                        step_reasoning_parts.clear()
                        step_model_reasoning_parts.clear()
                        step_provider_metadata.clear()
                        saw_tool_calls = False
                        streamed_this_step = False
                        step_prompt_tokens = 0
                        step_finish_reason = ""
                        continue
                    if (
                        not step_content_parts
                        and not tool_acc
                        and is_context_overflow_error(exc)
                        and self._overflow_compaction_level < 2
                    ):
                        self._overflow_compaction_level += 1
                        self._context_rewrites += 1
                        yield ReasoningDelta(
                            delta="⚠️ 请求上下文超出模型窗口上限，已自动压缩历史观测并重试当前步骤。\n"
                        )
                        wire_messages = self.write_memory_to_messages(task)
                        pending_answer_chunks.clear()
                        pending_answer_chars = 0
                        step_reasoning_parts.clear()
                        step_model_reasoning_parts.clear()
                        step_provider_metadata.clear()
                        saw_tool_calls = False
                        streamed_this_step = False
                        step_prompt_tokens = 0
                        step_finish_reason = ""
                        continue
                    raise

            if step_prompt_tokens > 0:
                self._token_calibrator.observe(
                    wire_messages,
                    tool_tokens,
                    step_prompt_tokens,
                    self._context_rewrites,
                )

            step_reasoning = "".join(step_reasoning_parts).strip()
            step_content = strip_think_content("".join(step_content_parts)).strip()
            is_length_truncated = is_length_finish_reason(step_finish_reason)
            consecutive_length_rounds = (
                consecutive_length_rounds + 1 if is_length_truncated else 0
            )
            completed_calls = [
                NativeToolCall(
                    id=entry["id"] or f"call_{step_number}_{idx}_{uuid.uuid4().hex[:6]}",
                    name=entry["name"].strip(),
                    arguments=entry["arguments"] or "{}",
                    provider_metadata=entry.get("provider_metadata") or None,
                )
                for idx, (_, entry) in enumerate(sorted(tool_acc.items()))
                if entry["name"].strip()
            ]

            if pending_answer_chunks:
                buffered_text = "".join(pending_answer_chunks)
                pending_answer_chunks.clear()
                pending_answer_chars = 0
                if completed_calls:
                    step_reasoning_parts.append(buffered_text)
                    yield ReasoningDelta(delta=buffered_text)
                elif self.stream_outputs:
                    yield AnswerStart(reset=emitted_any_answer)
                    emitted_any_answer = True
                    streamed_this_step = True
                    yield AnswerDelta(delta=buffered_text)

            step_llm_ms = int((time.monotonic() - step_llm_start) * 1000)
            step_ttft_ms = (
                int((first_token_at - step_llm_start) * 1000)
                if first_token_at is not None
                else None
            )

            if completed_calls:
                step_tool_start = time.monotonic()
                model_reasoning = "".join(step_model_reasoning_parts).strip()
                assistant_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": step_content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": tc.arguments,
                            },
                            **({"_provider_metadata": tc.provider_metadata} if tc.provider_metadata else {}),
                        }
                        for tc in completed_calls
                    ],
                }
                if model_reasoning:
                    assistant_message["reasoning_content"] = model_reasoning
                if step_provider_metadata:
                    assistant_message["_provider_metadata"] = step_provider_metadata
                tool_messages: list[dict[str, Any]] = []
                obs_parts: list[str] = []
                step_error: Exception | None = None
                first_python_code: str | None = None

                batch_state: dict[str, Any] = {
                    "tool_messages": tool_messages,
                    "obs_parts": obs_parts,
                    "step_error": step_error,
                    "first_python_code": first_python_code,
                }
                if is_length_truncated:
                    trunc_err = ValueError(TRUNCATED_ARGUMENTS_ERROR)
                    step_error = trunc_err
                    for tc in completed_calls:
                        yield ToolCallStart(
                            step=step_number,
                            tool_name=tc.name,
                            call_id=tc.id,
                            arguments={},
                            display_code=_format_tool_display_code(tc.name, {}),
                        )
                        yield ToolCallResult(
                            step=step_number,
                            tool_name=tc.name,
                            call_id=tc.id,
                            output=TRUNCATED_ARGUMENTS_ERROR,
                            is_error=True,
                        )
                        self._hook_runner.on_after_tool(
                            round_ctx,
                            tool_name=tc.name,
                            call_id=tc.id,
                            output=TRUNCATED_ARGUMENTS_ERROR,
                            is_error=True,
                        )
                        tool_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": TRUNCATED_ARGUMENTS_ERROR,
                                "is_error": True,
                            }
                        )
                        obs_parts.append(TRUNCATED_ARGUMENTS_ERROR)
                else:
                    yield from execute_tool_batches(
                        self,
                        completed_calls=completed_calls,
                        step_number=step_number,
                        round_ctx=round_ctx,
                        out_state=batch_state,
                    )
                    if isinstance(batch_state.get("hitl_suspend"), dict):
                        susp = batch_state["hitl_suspend"]
                        turn_state["stop_reason"] = str(susp["boundary_kind"])
                        self.last_stop_reason = str(susp["boundary_kind"])
                        yield RunSuspendedEvent(
                            step_number=step_number,
                            boundary_kind=str(susp["boundary_kind"]),
                            blocked_index=int(susp["blocked_index"]),
                            assistant_message=deepcopy(assistant_message),
                            completed_tool_messages=[dict(m) for m in tool_messages],
                            blocked_call_id=str(susp["blocked_call_id"]),
                            blocked_tool_name=str(susp["blocked_tool_name"]),
                            blocked_args=dict(susp["blocked_args"]),
                            request=dict(susp["request"]),
                            thought=step_reasoning,
                            observations="\n\n".join(obs_parts).strip(),
                        )
                        return
                    step_error = batch_state["step_error"]
                    first_python_code = batch_state["first_python_code"]

                step_tool_ms = int((time.monotonic() - step_tool_start) * 1000)
                step_entry: dict[str, Any] = {
                    "step_number": step_number,
                    "assistant_message": assistant_message,
                    "tool_messages": tool_messages,
                }
                steers = self._drain_steers()
                if steers:
                    joined_steer = "\n".join(steers)
                    step_entry["user_message"] = {
                        "role": "user",
                        "content": (
                            f"【用户运行中补充指令】\n{joined_steer}\n"
                            "请结合上述最新补充指令调整接下来的执行计划。"
                        ),
                    }
                    if step_number >= self.max_steps and steer_overruns < self._max_steer_overruns:
                        steer_overruns += 1
                self.memory.steps.append(step_entry)
                combined_obs = "\n\n".join(obs_parts).strip()
                step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature=_canonical_action_signature(completed_calls),
                    code_action=first_python_code,
                    observations=combined_obs,
                    error=step_error,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=step_tool_ms,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield step_event
                if is_length_truncated and consecutive_length_rounds >= MAX_CONSECUTIVE_LENGTH_ROUNDS:
                    trunc_msg = (
                        f"本次执行已停止：模型连续 {consecutive_length_rounds} 轮在输出上限处被截断，"
                        "工具参数无法完整生成。为避免执行残缺操作已提前终止，请缩小单次任务范围或拆分指令后重试。"
                    )
                    turn_state["final_content"] = trunc_msg
                    turn_state["stop_reason"] = "length_truncated"
                    self.last_stop_reason = "length_truncated"
                    yield FinalAnswerEvent(
                        content=trunc_msg,
                        streamed=False,
                        is_max_steps_reached=False,
                        stop_reason="length_truncated",
                    )
                    return
                if repeated_guard is not None and repeated_guard.observe(step_event):
                    turn_state["final_content"] = (
                        "本次执行已停止：连续三步重复同一动作且结果没有变化，或持续遇到同一错误。"
                        "继续重试无法推进当前任务，因此已提前终止，未等待耗尽步数上限。"
                    )
                    turn_state["stop_reason"] = "repeated_action"
                    self.last_stop_reason = "repeated_action"
                    yield FinalAnswerEvent(
                        content=turn_state["final_content"],
                        streamed=False,
                        is_max_steps_reached=False,
                        stop_reason="repeated_action",
                    )
                    return
                if steers:
                    yield SteerInjected(step=step_number, message="\n".join(steers))
                continue

            # No tool calls: treat model content as a final natural-language answer.
            candidate = step_content
            if is_length_truncated and not candidate and consecutive_length_rounds >= MAX_CONSECUTIVE_LENGTH_ROUNDS:
                trunc_msg = (
                    f"本次执行已停止：模型连续 {consecutive_length_rounds} 轮在输出上限处被截断且未返回有效内容。"
                    "请缩小单次任务范围或拆分问题后重试。"
                )
                turn_state["final_content"] = trunc_msg
                turn_state["stop_reason"] = "length_truncated"
                self.last_stop_reason = "length_truncated"
                yield FinalAnswerEvent(
                    content=trunc_msg,
                    streamed=False,
                    is_max_steps_reached=False,
                    stop_reason="length_truncated",
                )
                return
            check_error: Exception | None = None
            for check in self.final_answer_checks:
                try:
                    ok = check(candidate, self.memory, agent=self)
                except Exception as exc:
                    check_error = exc
                    break
                if ok is False:
                    check_name = getattr(check, "__name__", "final_answer_check")
                    check_error = ValueError(f"Check {check_name} returned False")
                    break

            if check_error is not None:
                check_name = getattr(check, "__name__", "final_answer_check") if self.final_answer_checks else "check"
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": f"Check {check_name} failed: {check_error}\n请根据上述校验要求调用对应工具或修正最终答复。",
                        },
                    }
                )
                check_step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations="",
                    error=check_error,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=0,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = check_step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield check_step_event
                if repeated_guard is not None and repeated_guard.observe(check_step_event):
                    turn_state["final_content"] = (
                        "本次执行已停止：连续三步重复同一动作且结果没有变化，或持续遇到同一错误。"
                        "继续重试无法推进当前任务，因此已提前终止，未等待耗尽步数上限。"
                    )
                    turn_state["stop_reason"] = "repeated_action"
                    self.last_stop_reason = "repeated_action"
                    yield FinalAnswerEvent(
                        content=turn_state["final_content"],
                        streamed=False,
                        is_max_steps_reached=False,
                        stop_reason="repeated_action",
                    )
                    return
                continue

            steers = self._drain_steers()
            if steers and (step_number < self.max_steps or steer_overruns < self._max_steer_overruns):
                if step_number >= self.max_steps:
                    steer_overruns += 1
                joined_steer = "\n".join(steers)
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": (
                                f"【用户运行中补充指令】\n{joined_steer}\n"
                                "请基于以上最新补充指令修正或继续完善回复。"
                            ),
                        },
                    }
                )
                steer_step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations=candidate,
                    error=None,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=0,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = steer_step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield steer_step_event
                yield SteerInjected(step=step_number, message=joined_steer)
                emitted_any_answer = True
                continue

            follow_ups = self._drain_follow_ups()
            if follow_ups and (
                step_number < self.max_steps or follow_up_overruns < self._max_follow_up_overruns
            ):
                if step_number >= self.max_steps:
                    follow_up_overruns += 1
                joined_fu = "\n".join(follow_ups)
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": (
                                f"【用户排队后续指令】\n{joined_fu}\n"
                                "请基于上轮已完成的结论继续处理该后续指令。"
                            ),
                        },
                    }
                )
                fu_step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations=candidate,
                    error=None,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=0,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = fu_step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield fu_step_event
                yield FollowUpInjected(step=step_number, message=joined_fu)
                emitted_any_answer = True
                continue

            round_ctx.final_content = candidate
            revised_final = self._hook_runner.on_before_final(round_ctx)
            if revised_final is not None:
                candidate = revised_final
                round_ctx.final_content = candidate

            final_step_event = StepCompleted(
                step_number=step_number,
                thought=step_reasoning,
                action_signature="",
                code_action=None,
                observations=candidate,
                error=None,
                is_final_answer=True,
                ttft_ms=step_ttft_ms,
                llm_ms=step_llm_ms,
                tool_ms=0,
                prompt_tokens=step_prompt_tokens,
                cached_input_tokens=step_cached_tokens,
                output_tokens=step_output_tokens,
                prefix_diverged_at=prefix_div.diverged_at,
            )
            round_ctx.step_event = final_step_event
            self._hook_runner.on_step_completed(round_ctx)
            yield final_step_event
            turn_state["final_content"] = candidate
            self.last_stop_reason = ""
            yield FinalAnswerEvent(
                content=candidate,
                streamed=streamed_this_step,
                is_max_steps_reached=False,
            )
            return

        # Max steps reached: request one final tool-free summary directly in Markdown.
        check_model_cancellation()
        summary_instruction = {
            "role": "user",
            "content": (
                "已达到最大执行步数上限。请基于上面已执行工具收集到的全部数据和输出，"
                "直接用清晰专业的自然语言和 Markdown 向用户汇报结果与尚未完成的部分；"
                "不要再调用任何工具或输出可执行代码块。"
            ),
        }
        summary_messages = [*self.write_memory_to_messages(task), summary_instruction]
        summary_parts: list[str] = []
        streamed_summary = False
        for _summary_attempt in range(2):
            try:
                for delta in self._call_model_stream(
                    summary_messages,
                    tools=None,
                    tool_choice=None,
                    reasoning_effort="off",
                ):
                    check_model_cancellation()
                    if delta.token_usage:
                        self.monitor.record(delta.token_usage)
                    if delta.reasoning:
                        yield ReasoningDelta(delta=delta.reasoning)
                    if delta.content:
                        summary_parts.append(delta.content)
                        if self.stream_outputs:
                            if not streamed_summary:
                                yield AnswerStart(reset=emitted_any_answer)
                                emitted_any_answer = True
                                streamed_summary = True
                            yield AnswerDelta(delta=delta.content)
                break
            except Exception as exc:
                if (
                    not summary_parts
                    and _summary_attempt == 0
                    and is_context_overflow_error(exc)
                    and self._overflow_compaction_level < 2
                ):
                    self._overflow_compaction_level = 2
                    self._context_rewrites += 1
                    yield ReasoningDelta(
                        delta="⚠️ 汇总阶段上下文超出模型窗口上限，已深度压缩历史后重试。\n"
                    )
                    summary_messages = [*self.write_memory_to_messages(task), summary_instruction]
                    continue
                raise

        summary_text = strip_think_content("".join(summary_parts)).strip()
        final_ctx = LoopHookContext(step_number=self._current_step_number, task=task, final_content=summary_text, stop_reason="max_steps")
        revised_summary = self._hook_runner.on_before_final(final_ctx)
        if revised_summary is not None:
            summary_text = revised_summary
        turn_state["final_content"] = summary_text
        turn_state["stop_reason"] = "max_steps"
        self.last_stop_reason = "max_steps_reached"
        yield FinalAnswerEvent(
            content=summary_text,
            streamed=streamed_summary,
            is_max_steps_reached=True,
            stop_reason="max_steps_reached",
        )

    def run(
        self,
        task: str,
        *,
        stream: bool = False,
        reset: bool = True,
    ) -> Any:
        if reset:
            self.memory.reset()
            self.monitor.reset()
            self._prefix_tracker.reset()
            self._mid_run_checkpoint_saved = False
            self._semantic_compacted_summary = None
            self._intra_run_compacted_summary = None
            self._intra_run_compacted_count = 0
            self._compaction_exhausted_at = 0
            self._fold_watermark = None
            self._current_step_number = 0
            self._auto_resume_attempts = 0
            self._restored_plan = []
        if stream:
            return self._run_stream(task)
        final_text = ""
        for event in self._run_stream(task):
            if isinstance(event, FinalAnswerEvent):
                final_text = event.content
        return final_text or "任务已处理。"

    def hydrate_from_checkpoint(self, state: Mapping[str, Any]) -> None:
        """Restore replayable safe-boundary state from a persisted ``StepCheckpointStore`` row."""
        if not isinstance(state, Mapping):
            return
        steps = state.get("memory_steps")
        if isinstance(steps, list):
            prefix = [
                s
                for s in self.memory.steps
                if not (isinstance(s, dict) and "assistant_message" in s)
            ]
            self.memory.steps = prefix + [deepcopy(s) for s in steps if isinstance(s, dict)]
        activated = state.get("activated_tool_order")
        if isinstance(activated, list):
            for name in activated:
                self._activate_tool(str(name))
        wm = state.get("tool_clear_watermark")
        if isinstance(wm, str) and wm.strip():
            self._tool_clear_watermark = wm.strip()
        fold_wm = state.get("fold_watermark")
        if isinstance(fold_wm, str) and fold_wm.strip():
            self._fold_watermark = fold_wm.strip()
        file_ops = state.get("file_ops")
        if isinstance(file_ops, Mapping):
            self._file_ops_ledger = FileOpsLedger.from_dict(file_ops)
        step_num = state.get("step_number")
        if isinstance(step_num, int) and step_num >= 0:
            self._current_step_number = step_num
        if "auto_resume_attempts" in state:
            self._auto_resume_attempts = max(0, int(state.get("auto_resume_attempts") or 0))
        if "question_count" in state:
            self._question_count = max(0, int(state.get("question_count") or 0))
        if "secure_form_count" in state:
            self._secure_form_count = max(0, int(state.get("secure_form_count") or 0))
        if state.get("force_context_compaction"):
            self._overflow_compaction_level = max(
                int(getattr(self, "_overflow_compaction_level", 0) or 0),
                1,
            )
        plan_items = state.get("plan")
        if isinstance(plan_items, list):
            from .tool_plan import normalize_plan_todos

            self._restored_plan = normalize_plan_todos(plan_items)
        pending_hitl = state.get("pending_hitl")
        if isinstance(pending_hitl, Mapping) and isinstance(pending_hitl.get("assistant_message"), Mapping):
            self._pending_hitl_resume = deepcopy(dict(pending_hitl))
        handles = state.get("handles")
        if isinstance(handles, Mapping):
            self._handle_registry = SessionHandleRegistry.from_dict(handles)


__all__ = [
    "AnswerDelta",
    "AnswerStart",
    "DEFAULT_DEFERRED_TOOL_THRESHOLD",
    "FinalAnswerEvent",
    "FollowUpInjected",
    "HITLSuspendException",
    "MAX_CONSECUTIVE_LENGTH_ROUNDS",
    "RunSuspendedEvent",
    "NativeToolCallingAgent",
    "ReasoningDelta",
    "RunPythonTool",
    "SearchToolsTool",
    "SteerInjected",
    "StepCompleted",
    "ToolCallOutputDelta",
    "ToolCallPreparing",
    "ToolCallResult",
    "ToolCallStart",
    "tool_to_openai_schema",
]
