"""Post-run persistence, compaction, evolution, tracing, and exception handling.

Extracted from ``AgentEngine._run_agent_stream`` in ``core/agent/engine.py``.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from ..runtime_context import runtime_auth_scope, runtime_user_id
from .context_runtime import AUTO_COMPACT_TOKEN_RATIO, prune_sandbox_state
from .model_factory import close_model_client

logger = logging.getLogger("tim.agent.engine")

_RESERVED_SANDBOX_VARS = frozenset(
    {
        "open",
        "render_chart",
        "save_file",
        "publish_file",
        "create_pdf_report",
        "OUTPUT_DIR",
        "WORKSPACE_DIR",
        "cloud_client",
        "tim_client",
        "get_usersig",
        "final_answer",
    }
)


def persist_sandbox_state(
    engine: Any,
    *,
    bot_id: str,
    agent: Any,
    snapshot: Any,
    capabilities: Any,
) -> None:
    """Persist user-defined sandbox variables for cross-turn reuse."""
    raw_state: dict[str, Any] = {}
    if isinstance(getattr(agent, "state", None), dict):
        raw_state.update(agent.state)
    if hasattr(agent, "python_executor") and isinstance(
        getattr(agent.python_executor, "state", None), dict
    ):
        raw_state.update(agent.python_executor.state)
    if not raw_state:
        return
    persistent_vars: dict[str, Any] = {}
    for k, v in raw_state.items():
        if (
            k in snapshot.reserved_state_names
            or k in capabilities.scope
            or k.startswith("_")
            or k in _RESERVED_SANDBOX_VARS
        ):
            continue
        if callable(v):
            continue
        persistent_vars[k] = v
    engine._remember_sandbox(
        engine._sandbox_key(bot_id),
        prune_sandbox_state(persistent_vars),
    )


def run_post_turn_memory_compaction(
    engine: Any,
    *,
    bot_id: str,
    llm_cfg: Any,
    model: Any,
    agent: Any,
    hierarchical_ctx: Any,
    use_sandbox: bool,
    effective_context_turns: int,
    context_ratio: float,
) -> None:
    """Update calibrated token scale and trigger post-turn memory maintenance."""
    from .memory import memory_manager

    summary_factory = (
        (lambda: engine.create_summary_model(llm_cfg))
        if (getattr(llm_cfg, "api_key", "") and getattr(model, "_owns_client", False))
        else None
    )
    summary_fallback_factory = (
        (
            lambda: engine.create_summary_model(
                llm_cfg.model_copy(update={"summary_model_name": ""})
            )
        )
        if (
            summary_factory is not None
            and (getattr(llm_cfg, "summary_model_name", "") or "").strip()
        )
        else None
    )
    calibrator = getattr(agent, "_token_calibrator", None)
    if calibrator is not None and getattr(calibrator, "estimated_sum", 0.0) >= 256:
        memory_manager.save_calibrated_token_scale(
            bot_id,
            engine.manager._runtime_dir(bot_id),
            float(calibrator.scale),
            manager=engine.manager,
            topic_id=getattr(hierarchical_ctx, "active_topic_id", None) if hierarchical_ctx else None,
        )
    memory_manager.on_turn_completed(
        bot_id=bot_id,
        bot_dir=engine.manager._runtime_dir(bot_id),
        all_history=engine.manager.get_history(bot_id, limit=500),
        saved_state=engine._get_sandbox(engine._sandbox_key(bot_id)) if use_sandbox else {},
        max_context_turns=effective_context_turns,
        manager=engine.manager,
        summary_model_factory=summary_factory,
        fallback_model_factory=summary_fallback_factory,
        force_compact=bool(
            context_ratio >= AUTO_COMPACT_TOKEN_RATIO
            or int(getattr(agent, "_overflow_compaction_level", 0) or 0) > 0
        ),
    )


def schedule_after_turn_evolution(
    engine: Any,
    *,
    bot_id: str,
    hierarchical_ctx: Any,
    user_message: str,
    final_answer: str,
    llm_cfg: Any,
    accumulated_tool_calls: list[dict[str, Any]],
    accumulated_code_blocks: list[dict[str, Any]],
) -> None:
    """Schedule background skill distillation and evolution analysis after a turn."""
    from .evolution import (
        MIN_EVOLUTION_TOOL_CALLS,
        EvolutionStore,
        after_turn_scheduler,
        analyze_turn_for_evolution,
    )

    db_path_evo = getattr(getattr(engine.manager, "metadata_store", None), "path", None)
    if not db_path_evo or len(accumulated_tool_calls) < MIN_EVOLUTION_TOOL_CALLS:
        return
    evo_scope = runtime_auth_scope.get()
    evo_user = runtime_user_id.get()
    evo_topic = getattr(hierarchical_ctx, "active_topic_id", None) if hierarchical_ctx else ""
    evo_calls = list(accumulated_tool_calls)
    evo_blocks = list(accumulated_code_blocks)
    evo_prompt = user_message
    evo_answer = final_answer
    evo_llm_cfg = llm_cfg
    evo_high_risk = engine.manager.get_high_risk_keywords()
    evo_key = (evo_scope.issuer, evo_scope.tenant_id, evo_user, bot_id, str(evo_topic or ""))

    def _run_after_turn_evo() -> None:
        from .evolution import build_sandbox_eval_replay_fn, build_structural_eval_replay_fn
        from .skill_distill import refine_skill_draft_with_llm

        bot_eval_cases: list[dict[str, Any]] = []
        try:
            from .eval_store import EvalStore

            raw_cases = EvalStore(db_path_evo).list_cases(
                limit=50,
                owner_id=evo_user,
                issuer=evo_scope.issuer,
                tenant_id=evo_scope.tenant_id,
            )
            bot_eval_cases = [
                c for c in raw_cases if str(c.get("bot_id") or "") == bot_id
            ][:20]
        except Exception as eval_exc:
            logger.debug("EvalStore lookup skipped for after-turn evolution: %s", eval_exc)

        use_sandbox_eval = (
            os.getenv("NOVA_STUDIO_SKILL_SANDBOX_EVAL_ENABLED", "true").lower() == "true"
        )
        def _build_checked_bundle(draft: Mapping[str, Any]) -> dict[str, Any]:
            import ast as _ast
            from .skill_security_scan import scan_script_skill

            code_text = str(draft.get("python_code") or draft.get("code") or "")
            ast_err: str | None = None
            try:
                _ast.parse(code_text)
            except SyntaxError as exc:
                ast_err = f"SyntaxError: {exc.msg} (line {exc.lineno or 1})"
            scan = scan_script_skill(code_text, high_risk_keywords=evo_high_risk)
            return {
                "draft": draft,
                "ast_error": ast_err,
                "security_scan": scan.to_dict(),
            }

        replay_fn = (
            (
                lambda case, draft: (
                    build_sandbox_eval_replay_fn(
                        _build_checked_bundle(draft),
                        timeout_seconds=10.0,
                        fallback_tool_calls=evo_calls,
                        fallback_assistant_content=evo_answer,
                    )(case, draft)
                    if use_sandbox_eval
                    else build_structural_eval_replay_fn(
                        _build_checked_bundle(draft),
                        tool_calls=evo_calls,
                        assistant_content=evo_answer,
                    )(case, draft)
                )
            )
            if bot_eval_cases
            else None
        )

        llm_refiner_cb = None
        if (
            getattr(evo_llm_cfg, "api_key", "")
            and os.getenv("NOVA_STUDIO_SKILL_LLM_DISTILL_ENABLED", "true").lower() == "true"
        ):
            def _llm_refine(bundle: Mapping[str, Any]) -> dict[str, Any]:
                summary_model = engine.create_summary_model(evo_llm_cfg)
                try:
                    def _call_summary(prompt_text: str) -> str:
                        msg = [{"role": "user", "content": prompt_text}]
                        if hasattr(summary_model, "generate"):
                            resp = summary_model.generate(msg)
                        elif callable(summary_model):
                            resp = summary_model(msg)
                        else:
                            return ""
                        content = getattr(resp, "content", resp)
                        return str(content or "")

                    return refine_skill_draft_with_llm(
                        bundle,
                        llm_call=_call_summary,
                        user_prompt=evo_prompt,
                        assistant_content=evo_answer,
                        high_risk_keywords=evo_high_risk,
                    )
                finally:
                    close_model_client(summary_model)

            llm_refiner_cb = _llm_refine

        analyze_turn_for_evolution(
            store=EvolutionStore(db_path_evo),
            bot_id=bot_id,
            topic_id=evo_topic,
            user_prompt=evo_prompt,
            assistant_content=evo_answer,
            tool_calls=evo_calls,
            code_blocks=evo_blocks,
            existing_skills=engine.manager.list_script_skills(bot_id),
            high_risk_keywords=evo_high_risk,
            eval_cases=bot_eval_cases,
            replay_fn=replay_fn,
            llm_refiner=llm_refiner_cb,
            issuer=evo_scope.issuer,
            tenant_id=evo_scope.tenant_id,
            owner_subject=evo_user,
        )

    after_turn_scheduler.schedule(evo_key, _run_after_turn_evo)


def finalize_checkpoint_and_trace(
    engine: Any,
    *,
    bot: Any,
    bot_id: str,
    run_id: str | None,
    ckpt_db_path: str | None,
    llm_cfg: Any,
    run_status: str,
    run_started_at_ns: int,
    user_message: str,
    final_answer: str,
    metrics: dict[str, Any],
    accumulated_tool_spans: list[dict[str, Any]],
    read_only_mode: bool,
    citations_collector: list[Any],
    accumulated_browser_events: list[dict[str, Any]],
    rag_traces_collector: list[dict[str, Any]] | None = None,
) -> None:
    """Finalize checkpoint status and emit the run trace."""
    if run_status == "success" and ckpt_db_path and run_id:
        with suppress(Exception):
            from .checkpoint_store import StepCheckpointStore

            StepCheckpointStore(ckpt_db_path).mark_run_completed(str(run_id))
    elif run_status in {"guard_stopped", "max_steps_reached"} and ckpt_db_path and run_id:
        with suppress(Exception):
            from .checkpoint_store import ResumeAction, StepCheckpointStore

            end_scope = runtime_auth_scope.get()
            StepCheckpointStore(ckpt_db_path).annotate_failure_route(
                str(run_id),
                resume_action=(
                    ResumeAction.HANDOFF
                    if run_status == "guard_stopped"
                    else ResumeAction.ON_FIX
                ),
                issuer=end_scope.issuer,
                tenant_id=end_scope.tenant_id,
                owner_subject=runtime_user_id.get(),
            )
    try:
        from .tracing import RunTracePayload, emit_run_trace

        emit_run_trace(
            RunTracePayload(
                run_id=run_id or f"run-{bot_id}-{int(time.time() * 1000)}",
                bot_id=bot_id,
                bot_name=str(getattr(bot, "name", "") or bot_id),
                user_id=str(runtime_user_id.get() or ""),
                model=str(llm_cfg.model_name or ""),
                provider=str(getattr(llm_cfg, "provider", "") or ""),
                status=run_status,
                started_at_ns=run_started_at_ns,
                ended_at_ns=time.time_ns(),
                input_preview=str(user_message or ""),
                output_preview=str(final_answer or ""),
                metrics=metrics,
                tool_spans=accumulated_tool_spans,
                rag_traces=list(rag_traces_collector or []),
                read_only_mode=bool(read_only_mode),
                citation_count=len(citations_collector),
                browser_event_count=len(accumulated_browser_events),
            ),
            settings_store=getattr(engine.manager, "settings_store", None),
        )
    except Exception:
        pass


def handle_run_exception(
    engine: Any,
    *,
    exc: BaseException,
    bot: Any,
    bot_id: str,
    run_id: str | None,
    ckpt_db_path: str | None,
    llm_cfg: Any,
    run_started_at_ns: int,
    user_message: str,
    accumulated_tool_spans: list[dict[str, Any]],
    read_only_mode: bool,
    citations_collector: list[Any],
    accumulated_browser_events: list[dict[str, Any]],
    skip_history_persist: bool,
    stop_checker: Any,
    commit_guard: Any,
    rag_traces_collector: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Handle an uncaught run exception; returns an error SSE event or ``None`` if stopped."""
    err_text = f"智能体执行遇到异常: {exc!s}"
    logger.exception("Agent run error: %s", err_text)
    try:
        from .tracing import RunTracePayload, emit_run_trace

        emit_run_trace(
            RunTracePayload(
                run_id=run_id or f"run-{bot_id}-{int(time.time() * 1000)}",
                bot_id=bot_id,
                bot_name=str(getattr(bot, "name", "") or bot_id),
                user_id=str(runtime_user_id.get() or ""),
                model=str(getattr(llm_cfg, "model_name", "") or ""),
                provider=str(getattr(llm_cfg, "provider", "") or ""),
                status="error",
                started_at_ns=run_started_at_ns,
                ended_at_ns=time.time_ns(),
                input_preview=str(user_message or ""),
                output_preview="",
                tool_spans=accumulated_tool_spans,
                rag_traces=list(rag_traces_collector or []),
                read_only_mode=bool(read_only_mode),
                citation_count=len(citations_collector),
                browser_event_count=len(accumulated_browser_events),
                error=err_text,
            ),
            settings_store=getattr(engine.manager, "settings_store", None),
        )
    except Exception:
        pass
    if ckpt_db_path and run_id and not skip_history_persist:
        with suppress(Exception):
            from .auto_resume_scheduler import auto_resume_scheduler
            from .checkpoint_store import (
                MAX_AUTO_RESUME_ATTEMPTS,
                ResumeAction,
                StepCheckpointStore,
                classify_resume_action,
            )

            err_scope = runtime_auth_scope.get()
            err_user = runtime_user_id.get()
            ckpt_store = StepCheckpointStore(ckpt_db_path)
            latest_ckpt = ckpt_store.get_latest(
                str(run_id),
                issuer=err_scope.issuer,
                tenant_id=err_scope.tenant_id,
                owner_subject=err_user,
            )
            if latest_ckpt is not None and latest_ckpt.get("status") == "active":
                decision = classify_resume_action(
                    exc,
                    boundary_kind=str(latest_ckpt.get("boundary_kind") or ""),
                )
                prior_attempts = int((latest_ckpt.get("state") or {}).get("auto_resume_attempts") or 0)
                effective_action = (
                    ResumeAction.HANDOFF
                    if (
                        decision.action in {ResumeAction.AUTO_AT, ResumeAction.REPAIR_THEN_CONTINUE}
                        and prior_attempts >= MAX_AUTO_RESUME_ATTEMPTS
                    )
                    else decision.action
                )
                annotated = ckpt_store.annotate_failure_route(
                    str(run_id),
                    resume_action=effective_action,
                    retry_after=decision.retry_after_seconds,
                    issuer=err_scope.issuer,
                    tenant_id=err_scope.tenant_id,
                    owner_subject=err_user,
                )
                if (
                    annotated is not None
                    and decision.safe_to_auto_resume
                    and effective_action in {ResumeAction.AUTO_AT, ResumeAction.REPAIR_THEN_CONTINUE}
                ):
                    from .run_manager import agent_run_manager as _arm

                    auto_resume_scheduler.schedule_for_checkpoint(
                        ckpt_db_path,
                        annotated,
                        bot_manager=engine.manager,
                        engine=engine,
                        run_manager=_arm,
                    )
    if not skip_history_persist:
        with engine.manager._history_storage_lock(bot_id), commit_guard() as can_commit:
            if not can_commit or (stop_checker and stop_checker()):
                if stop_checker and stop_checker() and ckpt_db_path and run_id:
                    with suppress(Exception):
                        from .checkpoint_store import ResumeAction, StepCheckpointStore

                        stop_scope = runtime_auth_scope.get()
                        StepCheckpointStore(ckpt_db_path).annotate_failure_route(
                            str(run_id),
                            resume_action=ResumeAction.ON_FIX,
                            issuer=stop_scope.issuer,
                            tenant_id=stop_scope.tenant_id,
                            owner_subject=runtime_user_id.get(),
                        )
                return None
            engine.manager.append_history(
                bot_id,
                "assistant",
                f"[异常] {err_text}",
                metadata={"run_id": run_id, "error": err_text} if run_id else {"error": err_text},
            )
    return {"event": "error", "data": {"error": err_text}}
