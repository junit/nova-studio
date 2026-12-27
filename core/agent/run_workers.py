"""Background worker execution helpers extracted from ``core/agent/run_manager.py``."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager, suppress
from typing import Any, Dict, Iterator

from .command_lanes import LANE_INTERACTIVE, command_lane_scheduler
from .run_entity import AgentRun
from ..runtime_context import (
    AuthScope,
    runtime_agent_invocation,
    runtime_auth_scope,
    runtime_is_admin,
    runtime_is_operator,
    runtime_openapi_env_pins,
    runtime_root_bot_id,
    runtime_user_id,
)

logger = logging.getLogger(__name__)


def _run_lane_session_key(run: AgentRun) -> str:
    """Stable per-session mutex key shared across interactive worker runs."""
    return f"run:{run.issuer}:{run.tenant_id}:{run.user_id}:{run.bot_id}"


@contextmanager
def run_worker_context(
    run: AgentRun,
    *,
    extra_env_pins: dict[str, str] | None = None,
) -> Iterator[None]:
    """Bind per-run identity, RBAC, invocation metadata, and OpenAPI env pins."""
    token = runtime_user_id.set(run.user_id)
    scope_token = runtime_auth_scope.set(
        AuthScope(
            issuer=run.issuer,
            tenant_id=run.tenant_id,
            subject=run.user_id,
        )
    )
    admin_token = runtime_is_admin.set(run.is_admin)
    operator_token = runtime_is_operator.set(run.is_operator)
    invocation_token = runtime_agent_invocation.set((run.run_id, run.bot_id))
    root_bot_token = runtime_root_bot_id.set(run.bot_id)
    pins_snapshot: dict[str, str] = {}
    with suppress(Exception):
        from ..protocols import UnifiedCredentialVault

        pins_snapshot = UnifiedCredentialVault().snapshot_active_env_pins(
            runtime_auth_scope.get()
        )
    if extra_env_pins:
        pins_snapshot.update(extra_env_pins)
    openapi_pins_token = runtime_openapi_env_pins.set(pins_snapshot or None)
    try:
        yield
    finally:
        runtime_openapi_env_pins.reset(openapi_pins_token)
        runtime_root_bot_id.reset(root_bot_token)
        runtime_agent_invocation.reset(invocation_token)
        runtime_is_operator.reset(operator_token)
        runtime_is_admin.reset(admin_token)
        runtime_user_id.reset(token)
        runtime_auth_scope.reset(scope_token)


def execute_resumed_approval_worker(
    manager: Any,
    run: AgentRun,
    engine: Any,
    bot_manager: Any,
    record: Dict[str, Any],
    cloud_client_factory: Any = None,
) -> None:
    """Run deterministic approved cloud call first, then wake engine to continue."""
    from .durable_approvals import (
        SqliteDurableApprovalStore,
        execute_approved_cloud_action,
    )

    rec_svc = str(record.get("service") or "").strip().lower()
    rec_env = str(record.get("environment_id") or "").strip()
    extra_pins = {rec_svc: rec_env} if (rec_svc and rec_env) else None
    with run_worker_context(run, extra_env_pins=extra_pins):
        stream_gen = None
        store = SqliteDurableApprovalStore(run.db_path)
        stop_watcher = manager._start_remote_control_watcher(run)
        try:
            with command_lane_scheduler.acquire(
                LANE_INTERACTIVE,
                session_key=_run_lane_session_key(run),
                cancel_checker=lambda: run.is_stopped,
                timeout_seconds=120.0,
            ):
                if run.is_stopped:
                    store.mark_execution_result(
                        record["approval_id"],
                        status="CANCELLED",
                        execution_result={"ok": False, "error": "任务已被人工中止，未执行该已批准动作"},
                        resumed_run_id=run.run_id,
                    )
                    return
                run.dispatch_event("status", {"status": "executing", "step": 1})
                try:
                    exec_res = execute_approved_cloud_action(
                        record,
                        cloud_client_factory=cloud_client_factory,
                        db_path=run.db_path,
                        bot_manager=bot_manager,
                    )
                    store.mark_execution_result(
                        record["approval_id"],
                        status="EXECUTED" if exec_res.get("ok") else "FAILED",
                        execution_result=exec_res,
                        resumed_run_id=run.run_id,
                    )
                except Exception as exc:
                    exec_res = {"ok": False, "error": str(exc)}
                    store.mark_execution_result(
                        record["approval_id"],
                        status="FAILED",
                        execution_result=exec_res,
                        resumed_run_id=run.run_id,
                    )

                if engine is None:
                    run.dispatch_event(
                        "message",
                        {"content": f"已完成批准动作执行：{json.dumps(exec_res, ensure_ascii=False, default=str)}"},
                    )
                    run.dispatch_event("done", {"status": "done"})
                    return

                exec_json = json.dumps(exec_res, ensure_ascii=False, default=str)[:12000]
                continuation_prompt = (
                    f"【异步高危审批已获授权并完成确定性执行】\n"
                    f"- 审批单 ID：{record['approval_id']}\n"
                    f"- 原始任务目标：{record.get('original_prompt') or '执行高危云接口操作'}\n"
                    f"- 已执行接口：{record.get('api_id') or record.get('api_path')}（环境：{record.get('environment_id') or '默认环境'}）\n"
                    f"- 挂起前摘要：{record.get('context_summary') or '无'}\n"
                    f"- 真实执行结果 JSON：\n{exec_json}\n\n"
                    "请基于以上真实执行结果向用户清晰总结已完成的操作结果与影响，若原任务还有后续只读核查步骤请继续完成；切勿重复调用同一已执行的高危写接口。"
                )
                stream_gen = engine.run_agent_stream(
                    run.bot_id,
                    continuation_prompt,
                    skip_user_append=True,
                    stop_checker=lambda: run.is_stopped,
                    approval_requester=run.request_approval,
                    question_requester=run.request_question,
                    execution_controller=run.set_execution_terminator,
                    commit_guard=run.commit_guard,
                    run_id=run.run_id,
                    steer_drainer=run.drain_steers,
                    follow_up_drainer=run.drain_follow_ups,
                )
                for event_obj in stream_gen:
                    if run.is_stopped:
                        break
                    evt_name = event_obj.get("event", "message")
                    run.dispatch_event(evt_name, event_obj.get("data", {}))
                    if evt_name in ("done", "error"):
                        break
        except Exception as e:
            if not run.is_stopped:
                run.dispatch_event("error", {"error": str(e)})
                run.dispatch_event("done", {"status": "error"})
        finally:
            close_stream = getattr(stream_gen, "close", None)
            if close_stream:
                try:
                    close_stream()
                except Exception:
                    logger.exception(
                        "Resumed approval cleanup failed for %s", run.run_id
                    )
            with run._lock:
                needs_done = run.status == "running"
            if needs_done:
                run.dispatch_event("done", {"status": "done"})
            stop_watcher()
            with manager._lock:
                run_key = run.conversation_key
                if manager.active_bot_runs.get(run_key) == run.run_id:
                    manager.active_bot_runs.pop(run_key, None)
                manager._evict_stale_runs_unlocked()


def execute_run_worker(manager: Any, run: AgentRun, engine: Any, bot_manager: Any) -> None:
    """后台独立工作线程：执行 agent_engine 并持续分发事件"""
    del bot_manager
    with run_worker_context(run):
        stream_gen = None
        stop_watcher = manager._start_remote_control_watcher(run)
        try:
            with command_lane_scheduler.acquire(
                LANE_INTERACTIVE,
                session_key=_run_lane_session_key(run),
                cancel_checker=lambda: run.is_stopped,
                timeout_seconds=120.0,
            ):
                stream_gen = engine.run_agent_stream(
                    run.bot_id, run.user_message, attachments=run.attachments,
                    skip_user_append=run.skip_user_append,
                    stop_checker=lambda: run.is_stopped,
                    approval_requester=run.request_approval,
                    question_requester=run.request_question,
                    execution_controller=run.set_execution_terminator,
                    commit_guard=run.commit_guard,
                    run_id=run.run_id,
                    steer_drainer=run.drain_steers,
                    follow_up_drainer=run.drain_follow_ups,
                    read_only_mode=bool(getattr(run, "read_only_mode", False)),
                    pinned_mcp_ids=list(getattr(run, "pinned_mcp_ids", None) or []),
                    pinned_skill_ids=list(getattr(run, "pinned_skill_ids", None) or []),
                    selected_shared_kb_ids=getattr(run, "selected_shared_kb_ids", None),
                    include_private_kb=bool(getattr(run, "include_private_kb", True)),
                    llm_override=getattr(run, "llm_override", None),
                    **({"resume_checkpoint": run.resume_checkpoint} if getattr(run, "resume_checkpoint", None) else {}),
                    **({"command": run.command} if run.command else {}),
                    **({"question_followup": run.question_followup} if run.question_followup else {}),
                )
                for event_obj in stream_gen:
                    if run.is_stopped:
                        break
                    evt_name = event_obj.get("event", "message")
                    run.dispatch_event(evt_name, event_obj.get("data", {}))
                    if evt_name in ("done", "error"):
                        break
        except Exception as e:
            if not run.is_stopped:
                run.dispatch_event("error", {"error": str(e)})
                run.dispatch_event("done", {"status": "error"})
        finally:
            close_stream = getattr(stream_gen, "close", None)
            if close_stream:
                try:
                    close_stream()
                except Exception:
                    logger.exception("Agent stream cleanup failed for %s", run.run_id)
            with run._lock:
                needs_done = run.status == "running"
            if needs_done:
                run.dispatch_event("done", {"status": "done"})
            stop_watcher()
            with manager._lock:
                run_key = run.conversation_key
                if manager.active_bot_runs.get(run_key) == run.run_id:
                    manager.active_bot_runs.pop(run_key, None)
                manager._evict_stale_runs_unlocked()
