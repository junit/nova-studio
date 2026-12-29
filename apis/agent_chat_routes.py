"""智能体会话、流式运行和人机协同 REST 路由。"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from core.agent.bot_manager import RewindWorkspaceError
from core.agent.tenant_governance import (
    TenantQuotaExceededError,
    resolve_effective_read_only,
    set_session_read_only_lock,
)
from core.agent.checkpoint_store import (
    StepCheckpointStore,
    UncertainExecutionError,
    checkpoint_public_summary,
    checkpoint_to_approval_card,
    checkpoint_to_secure_form_card,
)
from core.agent.commands import command_catalog, resolve_command
from core.agent.questions import QuestionValidationError, resolve_question_followup
from core.agent.run_manager import MAX_EVENTS_PER_RUN, AgentRun
from core.agent.run_state_store import RUN_HEARTBEAT_TTL_SECONDS, AgentRunStateStore
from core.auth import CurrentUser, current_user, require_operator
from core.db_pubsub import CHANNEL_RUN_EVENTS, get_notification_hub
from core.extensions.store import (
    ExtensionConflict,
    ExtensionNotFound,
    ExtensionPermissionError,
)

from . import agent_dependencies
from .agent_dependencies import require_bot_access
from .agent_schemas import (
    ApprovalDecisionPayload,
    ChatPayload,
    CreateSnapshotPayload,
    DeleteTurnPayload,
    ForkBranchPayload,
    QuestionResponsePayload,
    RewindHistoryPayload,
    SecureFormSubmitPayload,
    SwitchBranchPayload,
    TruncateHistoryPayload,
    WorkspaceFileWriteRequest,
)


router = APIRouter()


def _stream_run_sse(run: AgentRun, request: Request | None = None):
    """为指定 AgentRun 构造线程安全的 SSE 流式响应。"""

    async def sse_event_generator():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(
            maxsize=MAX_EVENTS_PER_RUN
        )
        subscriber, snapshot = run.register_subscriber(queue, loop)
        idle_ticks = 0
        try:
            sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
            yield f"event: sync\ndata: {sync_payload}\n\n"

            if snapshot.get("status") in ("done", "error", "stopped"):
                event_name = "error" if snapshot.get("status") == "error" else "done"
                yield f"event: {event_name}\ndata: {sync_payload}\n\n"
                return

            terminal_events = {"done", "error", "stopped"}
            terminal_status = {"done", "error", "stopped"}

            def render_event(event_obj: dict) -> tuple[str, str]:
                event_name = event_obj.get("event", "message")
                data = json.dumps(event_obj.get("data", {}), ensure_ascii=False)
                return event_name, f"event: {event_name}\ndata: {data}\n\n"

            while True:
                try:
                    event_obj = await asyncio.wait_for(queue.get(), timeout=0.5)
                    idle_ticks = 0
                except TimeoutError:
                    if request is not None and await request.is_disconnected():
                        return
                    if run.status not in terminal_status:
                        idle_ticks += 1
                        if idle_ticks >= 2:
                            idle_ticks = 0
                            yield ": ping\n\n"
                        continue
                    snapshot = run.resync_subscriber(subscriber)
                    sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
                    yield f"event: sync\ndata: {sync_payload}\n\n"
                    event_name = "error" if snapshot["status"] == "error" else "done"
                    yield f"event: {event_name}\ndata: {sync_payload}\n\n"
                    return
                else:
                    if subscriber.needs_sync:
                        snapshot = run.resync_subscriber(subscriber)
                        sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
                        yield f"event: sync\ndata: {sync_payload}\n\n"
                        if snapshot["status"] in terminal_status:
                            event_name = "error" if snapshot["status"] == "error" else "done"
                            yield f"event: {event_name}\ndata: {sync_payload}\n\n"
                            return
                        continue
                    event_name, payload = render_event(event_obj)
                    yield payload
                    if event_name in terminal_events:
                        break
        finally:
            run.unregister_subscriber(subscriber)

    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _stream_remote_run_sse(
    run_id: str,
    db_path: str,
    request: Request | None = None,
):
    """通过共享数据库事件表 + PG LISTEN/NOTIFY 跨节点中继 SSE 会话流。"""

    async def remote_sse_generator():
        store = AgentRunStateStore(db_path)
        initial = await run_in_threadpool(store.get_run_row, run_id)
        if initial is None:
            return
        snapshot = dict(initial["snapshot"] or {})
        snapshot.setdefault("run_id", initial["run_id"])
        snapshot.setdefault("bot_id", initial["bot_id"])
        raw_snap_seq = snapshot.get("snapshot_seq")
        cursor_seq = int(raw_snap_seq) if raw_snap_seq is not None else int(initial["last_seq"] or 0)
        sync_payload = json.dumps({"run": snapshot}, ensure_ascii=False)
        yield f"event: sync\ndata: {sync_payload}\n\n"

        terminal_status = {"done", "error", "stopped"}
        terminal_events = {"done", "error", "stopped"}
        if initial["status"] in terminal_status:
            event_name = "error" if initial["status"] == "error" else "done"
            yield f"event: {event_name}\ndata: {sync_payload}\n\n"
            return

        loop = asyncio.get_running_loop()
        wake_event = asyncio.Event()

        def _notify_cb(_payload: dict) -> None:
            with_loop = loop
            try:
                with_loop.call_soon_threadsafe(wake_event.set)
            except RuntimeError:
                pass

        unsub = get_notification_hub(db_path).subscribe(
            CHANNEL_RUN_EVENTS,
            run_id,
            _notify_cb,
        )
        idle_ticks = 0
        try:
            while True:
                events = await run_in_threadpool(store.list_events_after, run_id, cursor_seq)
                if events:
                    idle_ticks = 0
                    saw_terminal = False
                    for evt in events:
                        cursor_seq = max(cursor_seq, int(evt["seq"]))
                        ename = str(evt["event"] or "message")
                        edata = json.dumps(evt.get("data") or {}, ensure_ascii=False)
                        yield f"event: {ename}\ndata: {edata}\n\n"
                        if ename in terminal_events:
                            saw_terminal = True
                            break
                    if saw_terminal:
                        break
                    continue

                if request is not None and await request.is_disconnected():
                    return

                row = await run_in_threadpool(store.get_run_row, run_id)
                if row is None:
                    return
                stale = (time.time() - float(row.get("heartbeat_at") or 0.0)) > RUN_HEARTBEAT_TTL_SECONDS
                if row["status"] in terminal_status or stale:
                    tail_events = await run_in_threadpool(store.list_events_after, run_id, cursor_seq)
                    for evt in tail_events:
                        cursor_seq = max(cursor_seq, int(evt["seq"]))
                        ename = str(evt["event"] or "message")
                        edata = json.dumps(evt.get("data") or {}, ensure_ascii=False)
                        yield f"event: {ename}\ndata: {edata}\n\n"
                        if ename in terminal_events:
                            return
                    final_snap = dict(row["snapshot"] or {})
                    if stale and final_snap.get("status") == "running":
                        await run_in_threadpool(agent_dependencies.agent_run_manager.reconcile_stale_runs)
                        final_snap["status"] = "error"
                        final_snap["error"] = "执行节点心跳超时，会话已中断"
                    final_payload = json.dumps({"run": final_snap}, ensure_ascii=False)
                    yield f"event: sync\ndata: {final_payload}\n\n"
                    final_evt = "error" if final_snap.get("status") == "error" else "done"
                    yield f"event: {final_evt}\ndata: {final_payload}\n\n"
                    return

                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=0.4)
                    wake_event.clear()
                except TimeoutError:
                    idle_ticks += 1
                    if idle_ticks >= 3:
                        idle_ticks = 0
                        yield ": ping\n\n"
        finally:
            unsub()

    return StreamingResponse(
        remote_sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/active-runs")
def list_all_active_runs(user: CurrentUser = Depends(current_user)):
    """查询当前用户活跃运行状态，管理员也只返回自己的运行状态。"""
    return {
        "active_runs": agent_dependencies.agent_run_manager.list_active_runs(
            user.subject,
            user.issuer,
            user.tenant_id,
            is_admin=user.is_admin,
        )
    }


@router.get(
    "/bots/{bot_id}/active-run",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_active_run(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """查询指定智能体当前是否有正在进行的会话任务。"""
    mgr = agent_dependencies.agent_run_manager
    if hasattr(mgr, "get_active_run_snapshot"):
        snap = mgr.get_active_run_snapshot(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        if not snap:
            return {"has_active_run": False, "run": None}
        return {"has_active_run": True, "run": snap}

    run = mgr.get_active_run(
        bot_id,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if not run:
        return {"has_active_run": False, "run": None}
    return {"has_active_run": True, "run": run.to_dict()}


def _resolve_chat_command(bot_id, message, selection=None, *, replay=False):
    try:
        return resolve_command(
            agent_dependencies.bot_manager,
            bot_id,
            message,
            selection,
            replay=replay,
        )
    except ExtensionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ExtensionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ExtensionPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get(
    "/bots/{bot_id}/commands",
    dependencies=[Depends(require_bot_access)],
)
def available_chat_commands(bot_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"commands": command_catalog(agent_dependencies.bot_manager, bot_id)}


def _optional_request(request: Request) -> Request:
    return request


def _invoke_stream_run_sse(run: AgentRun, request: Request | Any):
    req = request if isinstance(request, Request) else None
    try:
        sig = inspect.signature(_stream_run_sse)
        if "request" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        ):
            return _stream_run_sse(run, request=req)
    except (TypeError, ValueError):
        pass
    return _stream_run_sse(run)


@router.post(
    "/bots/{bot_id}/chat",
    dependencies=[Depends(require_bot_access)],
)
async def chat_with_bot_stream(
    bot_id: str,
    payload: ChatPayload,
    user: CurrentUser = Depends(current_user),
    request: Any = Depends(_optional_request),
):
    """与指定智能体进行流式对话。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    message = payload.message
    followup = None
    if payload.question_followup and payload.command:
        raise HTTPException(status_code=422, detail="补答使用原提问的命令，不能同时选择其他命令")
    command = None if payload.question_followup else _resolve_chat_command(
        bot_id,
        message,
        payload.command.model_dump() if payload.command else None,
    )

    raw_attachments = []
    for attachment in payload.attachments or []:
        item = attachment.model_dump()
        item["path"] = ""
        item["data_url"] = None
        item["meta"] = None
        raw_attachments.append(item)
    raw_attachments = raw_attachments or None

    def _prepare_and_start_run() -> AgentRun:
        nonlocal message, followup, command
        with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
            if payload.question_followup:
                if agent_dependencies.agent_run_manager.get_active_run(
                    bot_id,
                    user.subject,
                    user.issuer,
                    user.tenant_id,
                ):
                    raise HTTPException(status_code=409, detail="请等待当前运行结束后补答")
                try:
                    message, followup, recorded_command = resolve_question_followup(
                        agent_dependencies.bot_manager.get_history(
                            bot_id,
                            limit=1,
                            user_id=user.subject,
                        ),
                        payload.question_followup.model_dump(),
                    )
                except QuestionValidationError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from None
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from None
                command = (
                    _resolve_chat_command(
                        bot_id,
                        message,
                        recorded_command,
                        replay=True,
                    )
                    if recorded_command
                    else None
                )
            llm_override: dict[str, Any] = {}
            session_model_id = str(payload.session_model_id or "").strip()
            if session_model_id:
                from core.agent.model_registry import resolve_registered_model

                saved_cfg = agent_dependencies.bot_manager.get_llm_config()
                resolved_pair = resolve_registered_model(saved_cfg, session_model_id)
                if resolved_pair is None:
                    raise HTTPException(status_code=400, detail="指定的会话模型不存在")
                reg_model, _reg_channel = resolved_pair
                if not reg_model.enabled:
                    raise HTTPException(status_code=400, detail="指定的会话模型已停用")
                if reg_model.kind != "chat":
                    raise HTTPException(status_code=400, detail="仅支持切换为已启用的对话模型")
                llm_override["model_id"] = reg_model.id
            if payload.session_reasoning_effort:
                llm_override["reasoning_effort"] = payload.session_reasoning_effort

            return agent_dependencies.agent_run_manager.start_run(
                bot_id=bot_id,
                user_message=message,
                engine=agent_dependencies.agent_engine,
                bot_manager=agent_dependencies.bot_manager,
                client_msg_id=payload.client_msg_id,
                attachments=raw_attachments,
                user_id=user.subject,
                is_admin=user.is_admin,
                is_operator=user.is_operator,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                **({"command": command} if command else {}),
                **({"question_followup": followup} if followup else {}),
                read_only_mode=bool(payload.read_only_mode),
                browser_backend=str(getattr(payload, "browser_backend", "auto") or "auto"),
                pinned_mcp_ids=list(payload.pinned_mcp_ids or []),
                pinned_skill_ids=list(payload.pinned_skill_ids or []),
                selected_shared_kb_ids=(
                    list(payload.selected_shared_kb_ids)
                    if payload.selected_shared_kb_ids is not None
                    else None
                ),
                include_private_kb=bool(payload.include_private_kb),
                **({"llm_override": llm_override} if llm_override else {}),
            )

    try:
        run = await run_in_threadpool(_prepare_and_start_run)
    except TenantQuotaExceededError as exc:
        return JSONResponse(status_code=429, content=exc.to_payload())
    return _invoke_stream_run_sse(run, request)


@router.post(
    "/bots/{bot_id}/regenerate",
    dependencies=[Depends(require_bot_access)],
)
async def regenerate_bot_stream(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
    request: Any = Depends(_optional_request),
):
    """重新生成最后一条助手回复。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    def _prepare_and_regenerate_run() -> AgentRun:
        with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
            last_user = agent_dependencies.bot_manager.get_last_user_message(
                bot_id,
                user_id=user.subject,
            )
            if not last_user:
                raise HTTPException(status_code=400, detail="当前暂无用户历史消息，无法重新生成")

            recorded_command = last_user.get("metadata", {}).get("command")
            command = (
                _resolve_chat_command(
                    bot_id,
                    last_user.get("content", ""),
                    recorded_command,
                    replay=True,
                )
                if recorded_command
                else None
            )
            agent_dependencies.agent_run_manager.stop_run(
                bot_id,
                user.subject,
                user.issuer,
                user.tenant_id,
            )
            agent_dependencies.bot_manager.pop_last_assistant_message(
                bot_id,
                user_id=user.subject,
            )

            attachments = last_user.get("metadata", {}).get("attachments")
            return agent_dependencies.agent_run_manager.start_run(
                bot_id=bot_id,
                user_message=last_user.get("content", ""),
                engine=agent_dependencies.agent_engine,
                bot_manager=agent_dependencies.bot_manager,
                attachments=attachments,
                skip_user_append=True,
                user_id=user.subject,
                is_admin=user.is_admin,
                is_operator=user.is_operator,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                **({"command": command} if command else {}),
                **(
                    {"question_followup": last_user["metadata"]["question_followup"]}
                    if last_user.get("metadata", {}).get("question_followup")
                    else {}
                ),
            )

    try:
        run = await run_in_threadpool(_prepare_and_regenerate_run)
    except TenantQuotaExceededError as exc:
        return JSONResponse(status_code=429, content=exc.to_payload())
    return _invoke_stream_run_sse(run, request)


@router.post(
    "/bots/{bot_id}/truncate-history",
    dependencies=[Depends(require_bot_access)],
)
def truncate_bot_history(
    bot_id: str,
    payload: TruncateHistoryPayload,
    user: CurrentUser = Depends(current_user),
):
    """截断会话历史至指定消息 ID。"""
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        ok = agent_dependencies.bot_manager.truncate_history(
            bot_id,
            payload.message_id,
            user_id=user.subject,
        )
    if not ok:
        raise HTTPException(status_code=404, detail="未找到指定的消息 ID")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/rewind",
    dependencies=[Depends(require_bot_access)],
)
def rewind_bot_history(
    bot_id: str,
    payload: RewindHistoryPayload,
    user: CurrentUser = Depends(current_user),
):
    """回退会话至指定消息之前（或撤回最近 N 轮），并返回被撤回的提问以便重发。"""
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        try:
            result = agent_dependencies.bot_manager.rewind_history(
                bot_id,
                message_id=payload.message_id,
                turns=payload.turns,
                restore_workspace=payload.restore_workspace,
                strict_workspace=payload.strict_workspace,
                user_id=user.subject,
            )
        except RewindWorkspaceError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="没有可回退的会话记录或未找到指定消息")
    return {"success": True, **result}


@router.post(
    "/bots/{bot_id}/turns/delete",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_turn(
    bot_id: str,
    payload: DeleteTurnPayload,
    user: CurrentUser = Depends(current_user),
):
    """精准删除单轮问答（保留前后轮次），并清理过期摘要。"""
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        result = agent_dependencies.bot_manager.delete_history_turn(
            bot_id,
            payload.message_id,
            user_id=user.subject,
        )
    if result is None:
        raise HTTPException(status_code=404, detail="未找到指定的对话轮次")
    return {"success": True, **result}


@router.get(
    "/bots/{bot_id}/snapshots",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_snapshots(
    bot_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    user: CurrentUser = Depends(current_user),
):
    """列出当前智能体工作区的影子 Git 快照记录。"""
    from core.agent.workspace_snapshot import WorkspaceSnapshotStore

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        return {"success": True, "snapshots": []}
    snapshots = WorkspaceSnapshotStore(db_path).list_snapshots(
        bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        limit=limit,
    )
    return {"success": True, "snapshots": snapshots}


@router.post(
    "/bots/{bot_id}/snapshots",
    dependencies=[Depends(require_bot_access)],
)
def create_bot_snapshot(
    bot_id: str,
    payload: CreateSnapshotPayload | None = None,
    user: CurrentUser = Depends(current_user),
):
    """手动为当前智能体工作区创建影子 Git 快照。"""
    from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore

    if not ShadowGitRepo.is_available():
        raise HTTPException(status_code=503, detail="当前环境未安装 git，无法创建工作区快照")
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        raise HTTPException(status_code=503, detail="当前环境未启用持久化存储")
    work_tree = agent_dependencies.bot_manager.get_workspace_dir(bot_id, user_id=user.subject)
    git_dir = agent_dependencies.bot_manager.get_shadow_git_dir(bot_id, user_id=user.subject)
    snap = WorkspaceSnapshotStore(db_path).capture_snapshot(
        work_tree,
        git_dir,
        bot_id=bot_id,
        label=(payload.label if payload else "") or "手动快照",
        kind="manual",
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {"success": True, "snapshot": snap}


@router.get(
    "/bots/{bot_id}/snapshots/{snapshot_id}/diff",
    dependencies=[Depends(require_bot_access)],
)
def diff_bot_snapshot(
    bot_id: str,
    snapshot_id: str,
    compare_to: str | None = Query(default=None, max_length=128),
    user: CurrentUser = Depends(current_user),
):
    """比较指定工作区快照与当前工作区（或另一快照）的文件差异。"""
    from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore

    if not ShadowGitRepo.is_available():
        raise HTTPException(status_code=503, detail="当前环境未安装 git，无法计算快照差异")
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        raise HTTPException(status_code=404, detail="未找到指定的快照")
    work_tree = agent_dependencies.bot_manager.get_workspace_dir(bot_id, user_id=user.subject)
    git_dir = agent_dependencies.bot_manager.get_shadow_git_dir(bot_id, user_id=user.subject)
    try:
        diff = WorkspaceSnapshotStore(db_path).diff_snapshot(
            snapshot_id,
            work_tree,
            git_dir,
            compare_to_snapshot_id=compare_to,
            bot_id=bot_id,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return {"success": True, "diff": diff}


@router.post(
    "/bots/{bot_id}/snapshots/{snapshot_id}/revert",
    dependencies=[Depends(require_bot_access)],
)
def revert_bot_snapshot(
    bot_id: str,
    snapshot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """回退工作区到指定快照（自动保存回退前备份快照以便撤销）。"""
    from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore

    if not ShadowGitRepo.is_available():
        raise HTTPException(status_code=503, detail="当前环境未安装 git，无法回退工作区快照")
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        raise HTTPException(status_code=404, detail="未找到指定的快照")
    work_tree = agent_dependencies.bot_manager.get_workspace_dir(bot_id, user_id=user.subject)
    git_dir = agent_dependencies.bot_manager.get_shadow_git_dir(bot_id, user_id=user.subject)
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        try:
            result = WorkspaceSnapshotStore(db_path).revert_to_snapshot(
                snapshot_id,
                work_tree,
                git_dir,
                bot_id=bot_id,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                owner_subject=user.subject,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
    agent_dependencies._write_agent_audit(
        user,
        action="agent.workspace_snapshot.revert",
        bot_id=bot_id,
        metadata={"snapshot_id": snapshot_id},
    )
    return {"success": True, **result}


@router.get(
    "/bots/{bot_id}/subagents",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_subagents(
    bot_id: str,
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=30, ge=1, le=100),
    user: CurrentUser = Depends(current_user),
):
    """列出当前智能体派生的后台异步子智能体任务。"""
    from core.agent.collab import background_subagent_manager

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        return {"success": True, "jobs": []}
    jobs = background_subagent_manager.list_jobs(
        db_path,
        parent_bot_id=bot_id,
        status=status,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        limit=limit,
    )
    return {"success": True, "jobs": jobs}


@router.get(
    "/bots/{bot_id}/subagents/{job_id}",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_subagent(
    bot_id: str,
    job_id: str,
    user: CurrentUser = Depends(current_user),
):
    """查询单个后台异步子智能体任务详情与结果。"""
    from core.agent.collab import background_subagent_manager

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        raise HTTPException(status_code=404, detail="未找到指定的后台子任务")
    job = background_subagent_manager.get_job(
        db_path,
        job_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if job is None or job.get("parent_bot_id") != bot_id:
        raise HTTPException(status_code=404, detail="未找到指定的后台子任务")
    return {"success": True, "job": job}


class SubagentSteerPayload(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)


@router.post(
    "/bots/{bot_id}/subagents/{job_id}/steer",
    dependencies=[Depends(require_bot_access)],
)
def steer_bot_subagent(
    bot_id: str,
    job_id: str,
    payload: SubagentSteerPayload,
    user: CurrentUser = Depends(current_user),
):
    """向仍在排队或执行中的后台异步子智能体注入实时补充/纠偏指令（支持跨节点投递）。"""
    from core.agent.collab import background_subagent_manager

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        raise HTTPException(status_code=404, detail="未找到指定的后台子任务")
    job = background_subagent_manager.get_job(
        db_path,
        job_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if job is None or job.get("parent_bot_id") != bot_id:
        raise HTTPException(status_code=404, detail="未找到指定的后台子任务")
    ok = background_subagent_manager.steer_job(
        db_path,
        job_id,
        payload.message,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if not ok:
        raise HTTPException(status_code=409, detail="该后台子任务已结束，无法注入纠偏指令")
    return {"success": True, "job_id": job_id, "steered": True}


@router.post(
    "/bots/{bot_id}/subagents/{job_id}/cancel",
    dependencies=[Depends(require_bot_access)],
)
def cancel_bot_subagent(
    bot_id: str,
    job_id: str,
    user: CurrentUser = Depends(current_user),
):
    """取消仍在排队或执行中的后台异步子智能体任务。"""
    from core.agent.collab import background_subagent_manager

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        raise HTTPException(status_code=404, detail="未找到指定的后台子任务")
    job = background_subagent_manager.get_job(
        db_path,
        job_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if job is None or job.get("parent_bot_id") != bot_id:
        raise HTTPException(status_code=404, detail="未找到指定的后台子任务")
    ok = background_subagent_manager.cancel_job(
        db_path,
        job_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if not ok:
        raise HTTPException(status_code=409, detail="该后台子任务已结束，无法取消")
    return {"success": True, "job_id": job_id, "cancelled": True}


@router.get(
    "/bots/{bot_id}/branches",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_branches(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """列出当前智能体的所有非破坏性会话分支。"""
    branches = agent_dependencies.bot_manager.list_session_branches(
        bot_id,
        user_id=user.subject,
    )
    return {"success": True, "branches": branches}


@router.post(
    "/bots/{bot_id}/branches/fork",
    dependencies=[Depends(require_bot_access)],
)
def fork_bot_branch(
    bot_id: str,
    payload: ForkBranchPayload,
    user: CurrentUser = Depends(current_user),
):
    """从指定历史消息无损分叉出新分支（保留原分支完整历史）。"""
    from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore

    snap = None
    repo_snap = None
    workspace_tree_id = ""
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
        if payload.capture_workspace and db_path and ShadowGitRepo.is_available():
            work_tree = agent_dependencies.bot_manager.get_workspace_dir(bot_id, user_id=user.subject)
            git_dir = agent_dependencies.bot_manager.get_shadow_git_dir(bot_id, user_id=user.subject)
            snap = WorkspaceSnapshotStore(db_path).capture_snapshot(
                work_tree,
                git_dir,
                bot_id=bot_id,
                label=f"分支分叉快照 ({payload.name or payload.from_message_id})",
                kind="branch_fork",
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                owner_subject=user.subject,
            )
            if snap:
                workspace_tree_id = str(snap["tree_id"])
        if payload.capture_workspace and isinstance(db_path, str) and db_path.strip():
            with suppress(Exception):
                from core.agent.sandbox import CodingRepoSnapshotStore, persistent_sandbox_pool

                engine = agent_dependencies.agent_engine
                sb_key = (
                    engine.get_sandbox_session_key(
                        bot_id,
                        user_id=user.subject,
                        issuer=user.issuer,
                        tenant_id=user.tenant_id,
                    )
                    if hasattr(engine, "get_sandbox_session_key")
                    else f"{bot_id}:{user.subject}"
                )
                live_exec = persistent_sandbox_pool.get_executor(sb_key)
                if live_exec is not None:
                    repo_snap = CodingRepoSnapshotStore(db_path).capture_from_executor(
                        live_exec,
                        bot_id=bot_id,
                        kind="branch_fork",
                        label=f"分支分叉代码快照 ({payload.name or payload.from_message_id})",
                        issuer=user.issuer,
                        tenant_id=user.tenant_id,
                        owner_subject=user.subject,
                        deduplicate=False,
                    )
        try:
            branch = agent_dependencies.bot_manager.fork_session_branch(
                bot_id,
                payload.from_message_id,
                name=payload.name,
                workspace_tree_id=workspace_tree_id,
                include_target=payload.include_target,
                user_id=user.subject,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        if repo_snap is not None and isinstance(db_path, str) and db_path.strip():
            with suppress(Exception):
                from core.agent.sandbox import CodingRepoSnapshotStore

                repo_store = CodingRepoSnapshotStore(db_path)
                repo_store.attach_branch(
                    repo_snap["snapshot_id"],
                    str(branch["branch_id"]),
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                    owner_subject=user.subject,
                )
                repo_store.set_pending_restore(
                    bot_id,
                    repo_snap["snapshot_id"],
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                    owner_subject=user.subject,
                )
    return {"success": True, "branch": branch, "workspace_snapshot": snap, "repo_snapshot": repo_snap}


def _workspace_service_for_route(bot_id: str, user: CurrentUser):
    from core.agent.agent_workspace import AgentWorkspaceService

    mgr = agent_dependencies.bot_manager
    work_dir = mgr.get_workspace_dir(bot_id, user_id=user.subject)
    db_path = getattr(getattr(mgr, "metadata_store", None), "path", None)
    return AgentWorkspaceService(
        work_dir,
        db_path=db_path if isinstance(db_path, str) else None,
        bot_id=bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )


@router.get(
    "/bots/{bot_id}/workspace",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_workspace_files(
    bot_id: str,
    area: str | None = Query(default=None, max_length=32),
    user: CurrentUser = Depends(current_user),
):
    """列举当前智能体持久化工作区文件及存储后端状态（local/db/s3）。"""
    svc = _workspace_service_for_route(bot_id, user)
    return {
        "success": True,
        "files": svc.list_files(area=area),
        "storage": svc.storage_status(),
    }


@router.get(
    "/bots/{bot_id}/workspace/file",
    dependencies=[Depends(require_bot_access)],
)
def read_bot_workspace_file(
    bot_id: str,
    path: str = Query(..., min_length=1, max_length=512),
    max_chars: int = Query(default=20000, ge=1, le=100000),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = Depends(current_user),
):
    """读取工作区文件内容（云端后端下自动按需水合）。"""
    svc = _workspace_service_for_route(bot_id, user)
    try:
        file_obj = svc.read_file(path, max_chars=max_chars, offset=offset)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, "file": file_obj}


@router.put(
    "/bots/{bot_id}/workspace/file",
    dependencies=[Depends(require_bot_access)],
)
def write_bot_workspace_file(
    bot_id: str,
    payload: WorkspaceFileWriteRequest,
    user: CurrentUser = Depends(current_user),
):
    """写入或更新工作区文件（写穿同步至云端后端）。"""
    svc = _workspace_service_for_route(bot_id, user)
    try:
        file_obj = svc.write_file(payload.path, payload.content, default_area=payload.area or "notes")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, "file": file_obj}


@router.delete(
    "/bots/{bot_id}/workspace/file",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_workspace_file(
    bot_id: str,
    path: str = Query(..., min_length=1, max_length=512),
    user: CurrentUser = Depends(current_user),
):
    """删除工作区文件（禁止删除只读的 inputs/ 分区文件）。"""
    svc = _workspace_service_for_route(bot_id, user)
    try:
        deleted = svc.delete_file(path)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, "deleted": deleted, "path": path}


@router.post(
    "/bots/{bot_id}/workspace/sync",
    dependencies=[Depends(require_bot_access)],
)
def sync_bot_workspace(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """手动触发工作区与云端存储（DB / S3）的双向同步。"""
    svc = _workspace_service_for_route(bot_id, user)
    try:
        sync_res = svc.sync_with_cloud()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"云端工作区同步失败: {exc}") from None
    return {
        "success": True,
        "sync": sync_res,
        "storage": svc.storage_status(),
    }


@router.post(
    "/bots/{bot_id}/branches/{branch_id}/switch",
    dependencies=[Depends(require_bot_access)],
)
def switch_bot_branch(
    bot_id: str,
    branch_id: str,
    payload: SwitchBranchPayload | None = None,
    user: CurrentUser = Depends(current_user),
):
    """切换到指定会话分支（自动暂存当前分支历史，可选恢复关联工作区快照）。"""
    from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore

    restore_ws = bool(payload.restore_workspace) if payload else False
    restored_info = None
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
        work_tree = agent_dependencies.bot_manager.get_workspace_dir(bot_id, user_id=user.subject)
        git_dir = agent_dependencies.bot_manager.get_shadow_git_dir(bot_id, user_id=user.subject)
        current_tree_id = ""
        if ShadowGitRepo.is_available() and os.path.isdir(work_tree):
            try:
                cur_repo = ShadowGitRepo(work_tree, git_dir)
                current_tree_id = cur_repo.capture_tree()
                if db_path and current_tree_id:
                    WorkspaceSnapshotStore(db_path).sync_tree_to_cloud(
                        cur_repo,
                        current_tree_id,
                        bot_id=bot_id,
                        issuer=user.issuer,
                        tenant_id=user.tenant_id,
                        owner_subject=user.subject,
                    )
            except Exception:
                current_tree_id = ""
        if isinstance(db_path, str) and db_path.strip():
            with suppress(Exception):
                from core.agent.sandbox import CodingRepoSnapshotStore, persistent_sandbox_pool

                engine = agent_dependencies.agent_engine
                sb_key = (
                    engine.get_sandbox_session_key(
                        bot_id,
                        user_id=user.subject,
                        issuer=user.issuer,
                        tenant_id=user.tenant_id,
                    )
                    if hasattr(engine, "get_sandbox_session_key")
                    else f"{bot_id}:{user.subject}"
                )
                live_exec = persistent_sandbox_pool.get_executor(sb_key)
                if live_exec is not None:
                    cur_branches = agent_dependencies.bot_manager.list_session_branches(
                        bot_id, user_id=user.subject
                    )
                    cur_active = next((b for b in cur_branches if b.get("is_active")), None)
                    CodingRepoSnapshotStore(db_path).capture_from_executor(
                        live_exec,
                        bot_id=bot_id,
                        branch_id=str(cur_active["branch_id"]) if cur_active else "",
                        kind="pre_switch_backup",
                        label="切分支前代码快照",
                        issuer=user.issuer,
                        tenant_id=user.tenant_id,
                        owner_subject=user.subject,
                        deduplicate=True,
                    )
        try:
            branch = agent_dependencies.bot_manager.switch_session_branch(
                bot_id,
                branch_id,
                current_workspace_tree_id=current_tree_id,
                user_id=user.subject,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

        repo_snapshot_restored_id = None
        if restore_ws and isinstance(db_path, str) and db_path.strip():
            with suppress(Exception):
                from core.agent.sandbox import CodingRepoSnapshotStore

                rstore = CodingRepoSnapshotStore(db_path)
                target_repo_snap = rstore.find_latest_for_branch(
                    bot_id,
                    str(branch["branch_id"]),
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                    owner_subject=user.subject,
                )
                if target_repo_snap is not None:
                    repo_snapshot_restored_id = str(target_repo_snap["snapshot_id"])
                    rstore.set_pending_restore(
                        bot_id,
                        repo_snapshot_restored_id,
                        issuer=user.issuer,
                        tenant_id=user.tenant_id,
                        owner_subject=user.subject,
                    )

        target_tree_id = str(branch.get("workspace_tree_id") or "")
        if restore_ws and target_tree_id and ShadowGitRepo.is_available():
            if db_path:
                restored_info = WorkspaceSnapshotStore(db_path).restore_tree_by_id(
                    target_tree_id,
                    work_tree,
                    git_dir,
                    bot_id=bot_id,
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                    owner_subject=user.subject,
                    backup_label=f"切分支前备份（切换至 {branch['name']}）",
                    backup_kind="pre_switch_backup",
                )
            else:
                repo = ShadowGitRepo(work_tree, git_dir)
                restore_res = repo.restore_tree(target_tree_id)
                restored_info = {"backup_snapshot": None, "diff": restore_res["diff"]}
    resp_payload: dict[str, Any] = {"success": True, "branch": branch, "workspace_restored": restored_info}
    if repo_snapshot_restored_id:
        resp_payload["repo_snapshot_restored_id"] = repo_snapshot_restored_id
    return resp_payload


@router.delete(
    "/bots/{bot_id}/branches/{branch_id}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_branch(
    bot_id: str,
    branch_id: str,
    user: CurrentUser = Depends(current_user),
):
    """删除一个非激活状态的会话分支。"""
    try:
        deleted = agent_dependencies.bot_manager.delete_session_branch(
            bot_id,
            branch_id,
            user_id=user.subject,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到指定的会话分支")
    return {"success": True, "branch_id": branch_id}


@router.post(
    "/bots/{bot_id}/topics/new",
    dependencies=[Depends(require_bot_access)],
)
def start_new_bot_topic(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """开启新话题：停止运行中任务、插入话题分界线并隔离短期上下文与沙箱状态。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
        agent_dependencies.agent_run_manager.stop_run(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        marker = agent_dependencies.bot_manager.start_new_topic(
            bot_id,
            reason="manual",
            user_id=user.subject,
        )
        if hasattr(agent_dependencies.agent_engine, "clear_sandbox"):
            agent_dependencies.agent_engine.clear_sandbox(bot_id, user.subject)
    try:
        from core.agent.browser.remote_client import close_browser_sessions_for_bot

        close_browser_sessions_for_bot(
            bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except Exception:
        pass
    return {"success": True, "marker": marker}


@router.get(
    "/bots/{bot_id}/chat/stream",
    dependencies=[Depends(require_bot_access)],
)
async def resume_chat_stream(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
    request: Any = Depends(_optional_request),
):
    """断线恢复当前正在进行中的会话流（支持跨节点中继）。"""
    mgr = agent_dependencies.agent_run_manager
    run = mgr.get_active_run(
        bot_id,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if run:
        return _invoke_stream_run_sse(run, request)
    remote = (
        mgr.get_remote_active_run_info(
            bot_id,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        if hasattr(mgr, "get_remote_active_run_info")
        else None
    )
    if remote:
        return _stream_remote_run_sse(remote["run_id"], remote["db_path"], request)
    raise HTTPException(status_code=404, detail="当前无进行中的会话任务")


@router.get(
    "/bots/{bot_id}/checkpoints/latest",
    dependencies=[Depends(require_bot_access)],
)
def get_latest_bot_checkpoint(
    bot_id: str,
    run_id: str | None = Query(default=None, max_length=128),
    user: CurrentUser = Depends(current_user),
):
    """查询当前智能体最新可恢复的活跃步骤检查点元数据。"""
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if not db_path:
        return {"success": True, "checkpoint": None}
    row = StepCheckpointStore(db_path).get_latest_for_bot(
        bot_id,
        run_id=run_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        active_only=True,
    )
    return {
        "success": True,
        "checkpoint": checkpoint_public_summary(row) if row is not None else None,
    }


@router.post(
    "/bots/{bot_id}/runs/{run_id}/resume",
    dependencies=[Depends(require_bot_access)],
)
async def resume_bot_run_from_checkpoint(
    bot_id: str,
    run_id: str,
    user: CurrentUser = Depends(current_user),
    request: Any = Depends(_optional_request),
):
    """从安全活跃检查点原子认领并流式续跑已中断的任务。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    def _prepare_and_resume_run() -> AgentRun:
        db_path = getattr(
            getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
        )
        if not db_path:
            raise HTTPException(status_code=404, detail="当前环境未启用持久化检查点存储")
        store = StepCheckpointStore(db_path)
        with agent_dependencies.bot_manager._history_storage_lock(bot_id, user.subject):
            if agent_dependencies.agent_run_manager.get_active_run(
                bot_id,
                user.subject,
                user.issuer,
                user.tenant_id,
            ):
                raise HTTPException(status_code=409, detail="当前已有进行中的会话任务，请等待其结束后再续跑")

            ckpt = store.get_latest(
                run_id,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                owner_subject=user.subject,
            )
            if ckpt is None or str(ckpt.get("bot_id") or "") != bot_id:
                raise HTTPException(status_code=404, detail="未找到该运行对应的断点检查点")
            if ckpt.get("status") != "active":
                raise HTTPException(status_code=409, detail="该断点检查点已恢复、已完成或已失效")

            try:
                claimed = store.claim_for_resume(
                    str(ckpt["checkpoint_id"]),
                    expected_version=int(ckpt["version"]),
                )
            except UncertainExecutionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None

            if claimed is None:
                raise HTTPException(
                    status_code=409,
                    detail="该断点检查点已被恢复或已失效，请刷新后重试",
                )

            last_user = agent_dependencies.bot_manager.get_last_user_message(
                bot_id,
                user_id=user.subject,
            )
            resume_task = (
                str((claimed.get("state") or {}).get("task") or "").strip()
                or str((last_user or {}).get("content") or "").strip()
                or "继续完成上次中断的任务"
            )

            recent = agent_dependencies.bot_manager.get_history(
                bot_id,
                limit=1,
                user_id=user.subject,
            )
            if recent:
                tail = recent[-1]
                tail_meta = tail.get("metadata") if isinstance(tail.get("metadata"), dict) else {}
                if (
                    tail.get("role") == "assistant"
                    and str(tail_meta.get("run_id") or "") == run_id
                    and (tail_meta.get("interrupted") or tail_meta.get("error"))
                ):
                    agent_dependencies.bot_manager.pop_last_assistant_message(
                        bot_id,
                        user_id=user.subject,
                    )

            return agent_dependencies.agent_run_manager.start_run(
                bot_id=bot_id,
                user_message=resume_task,
                engine=agent_dependencies.agent_engine,
                bot_manager=agent_dependencies.bot_manager,
                skip_user_append=True,
                user_id=user.subject,
                is_admin=user.is_admin,
                is_operator=user.is_operator,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                resume_checkpoint=claimed,
            )

    try:
        run = await run_in_threadpool(_prepare_and_resume_run)
    except TenantQuotaExceededError as exc:
        return JSONResponse(status_code=429, content=exc.to_payload())
    return _invoke_stream_run_sse(run, request)


@router.post(
    "/bots/{bot_id}/stop",
    dependencies=[Depends(require_bot_access)],
)
def stop_bot_chat(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """中断当前正在执行的会话任务，并同步取消挂起中的待审批/待授权检查点。"""
    stopped = agent_dependencies.agent_run_manager.stop_run(
        bot_id,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    cancelled_hitl = 0
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if db_path:
        cancelled_hitl = StepCheckpointStore(db_path).cancel_active_hitl_for_bot(
            bot_id,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
        )
    return {
        "success": bool(stopped or cancelled_hitl > 0),
        "cancelled_approvals": cancelled_hitl,
    }


class SteerChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    mode: str = Field(default="steer")


@router.post(
    "/bots/{bot_id}/steer",
    dependencies=[Depends(require_bot_access)],
)
def steer_bot_chat(
    bot_id: str,
    req: SteerChatRequest,
    user: CurrentUser = Depends(current_user),
):
    """向当前运行中的会话任务注入补充/纠偏指令（mode=follow_up 时排队等待本轮完成后接续）。"""
    mode = str(req.mode or "steer").strip().lower()
    if mode == "follow_up":
        queued = agent_dependencies.agent_run_manager.follow_up_run(
            bot_id,
            req.message,
            user.subject,
            user.issuer,
            user.tenant_id,
        )
        if not queued:
            raise HTTPException(
                status_code=409,
                detail="当前无进行中的会话任务，无法排队后续指令",
            )
        return {"success": True, "queued": True, "mode": "follow_up"}
    queued = agent_dependencies.agent_run_manager.steer_run(
        bot_id,
        req.message,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if not queued:
        raise HTTPException(
            status_code=409,
            detail="当前无进行中的会话任务，无法注入补充指令",
        )
    return {"success": True, "queued": True, "mode": "steer"}


@router.post(
    "/bots/{bot_id}/follow-up",
    dependencies=[Depends(require_bot_access)],
)
def follow_up_bot_chat(
    bot_id: str,
    req: SteerChatRequest,
    user: CurrentUser = Depends(current_user),
):
    """向当前运行中的会话任务排队后续指令（等待本轮自然完成后按序执行）。"""
    queued = agent_dependencies.agent_run_manager.follow_up_run(
        bot_id,
        req.message,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if not queued:
        raise HTTPException(
            status_code=409,
            detail="当前无进行中的会话任务，无法排队后续指令",
        )
    return {"success": True, "queued": True, "mode": "follow_up"}


@router.get(
    "/bots/{bot_id}/approvals",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_approvals(
    bot_id: str,
    include_resolved: bool = False,
    user: CurrentUser = Depends(current_user),
):
    """列出当前用户在该智能体下的待审批/挂起高危审批与 OAuth 等待单（统一来自 agent_step_checkpoints）。"""
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if not db_path:
        return {"success": True, "approvals": []}
    rows = StepCheckpointStore(db_path).list_active_hitl_for_bot(
        bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        include_resolved=include_resolved,
    )
    return {
        "success": True,
        "approvals": [checkpoint_to_approval_card(row) for row in rows],
    }


@router.post(
    "/bots/{bot_id}/approvals/{approval_id}",
    dependencies=[
        Depends(require_bot_access),
        Depends(require_operator),
    ],
)
def resolve_bot_approval(
    bot_id: str,
    approval_id: str,
    payload: ApprovalDecisionPayload,
    user: CurrentUser = Depends(require_operator),
):
    """为高危操作或 MCP OAuth 提交人机协同授权决策（支持改参复验、CAS 防重放及统一检查点续跑）。"""
    ok = agent_dependencies.agent_run_manager.resolve_approval(
        bot_id,
        approval_id,
        payload.decision,
        user.subject,
        user.issuer,
        user.tenant_id,
    )
    if ok:
        return {
            "success": True,
            "approval_id": approval_id,
            "decision": payload.decision,
            "mode": "inline",
        }

    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if not db_path:
        raise HTTPException(status_code=404, detail="未找到对应的待审批操作")
    store = StepCheckpointStore(db_path)
    outcome, claimed = store.resolve_hitl_atomic(
        approval_id,
        bot_id=bot_id,
        decision=payload.decision,
        modified_args=payload.modified_args,
        feedback=payload.feedback,
        cancel_run=payload.cancel_run,
        decided_by=user.subject,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="未找到对应的待审批操作或已失效")
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="仅任务发起人可以审批该操作")
    if outcome == "expired":
        raise HTTPException(status_code=410, detail="该审批单已超过有效期，已自动失效")
    if outcome == "already_decided":
        raise HTTPException(status_code=409, detail="该审批单已完成决策，请勿重复提交")

    assert claimed is not None
    if outcome == "cancelled":
        agent_dependencies._write_agent_audit(
            user,
            action="agent.hitl_checkpoint.cancel",
            bot_id=bot_id,
            metadata={"approval_id": approval_id, "checkpoint_id": claimed.get("checkpoint_id")},
        )
        return {
            "success": True,
            "approval_id": approval_id,
            "decision": "reject",
            "mode": "checkpoint",
            "status": "CANCELLED",
        }

    resumed_run = agent_dependencies.agent_run_manager.resume_checkpoint_run(
        claimed,
        agent_dependencies.agent_engine,
        agent_dependencies.bot_manager,
        user_id=user.subject,
        is_admin=user.is_admin,
        is_operator=user.is_operator,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    agent_dependencies._write_agent_audit(
        user,
        action=f"agent.hitl_checkpoint.{payload.decision}",
        bot_id=bot_id,
        metadata={
            "approval_id": approval_id,
            "checkpoint_id": claimed.get("checkpoint_id"),
            "resumed_run_id": resumed_run.run_id,
            "args_modified": payload.modified_args is not None,
        },
    )
    return {
        "success": True,
        "approval_id": approval_id,
        "decision": payload.decision,
        "mode": "checkpoint",
        "status": "REJECTED" if payload.decision == "reject" else "APPROVED",
        "resumed_run_id": resumed_run.run_id,
    }


@router.post(
    "/bots/{bot_id}/questions/{question_id}",
    dependencies=[Depends(require_bot_access)],
)
def resolve_bot_question(
    bot_id: str,
    question_id: str,
    payload: QuestionResponsePayload,
    user: CurrentUser = Depends(current_user),
):
    """回答当前对话中的主动提问。"""
    try:
        outcome = agent_dependencies.agent_run_manager.resolve_question(
            bot_id,
            payload.run_id,
            question_id,
            payload.action,
            answers=[item.model_dump() for item in payload.answers],
            text=payload.text,
            user_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except QuestionValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if outcome == "not_found":
        db_path = getattr(
            getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
        )
        if db_path:
            try:
                ckpt_outcome, claimed = StepCheckpointStore(db_path).resolve_question_atomic(
                    question_id,
                    bot_id=bot_id,
                    action=payload.action,
                    answers=[item.model_dump() for item in payload.answers],
                    text=payload.text,
                    owner_subject=user.subject,
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                )
            except QuestionValidationError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            if ckpt_outcome == "forbidden":
                raise HTTPException(status_code=403, detail="只有发起本轮对话的用户可以回答该问题")
            if ckpt_outcome in {"conflict", "expired"}:
                raise HTTPException(status_code=409, detail="该问题已被回答、已超时或已取消")
            if ckpt_outcome == "resolved" and claimed is not None:
                resumed = agent_dependencies.agent_run_manager.resume_checkpoint_run(
                    claimed,
                    agent_dependencies.agent_engine,
                    agent_dependencies.bot_manager,
                    user_id=user.subject,
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                )
                return {
                    "success": True,
                    "question_id": question_id,
                    "action": payload.action,
                    "resumed_run_id": resumed.run_id,
                }
        raise HTTPException(status_code=404, detail="未找到进行中的对话，提问可能已结束")
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="只有发起本轮对话的用户可以回答该问题")
    if outcome == "conflict":
        raise HTTPException(status_code=409, detail="该问题已被回答、已超时或已取消")
    return {"success": True, "question_id": question_id, "action": payload.action}


@router.get(
    "/bots/{bot_id}/secure-forms",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_secure_forms(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """列出当前用户在该智能体下待填写的加密凭据表单（不含任何明文值）。"""
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if not db_path:
        return {"success": True, "secure_forms": []}
    rows = StepCheckpointStore(db_path).list_active_secure_forms_for_bot(
        bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {
        "success": True,
        "secure_forms": [checkpoint_to_secure_form_card(row) for row in rows],
    }


@router.post(
    "/bots/{bot_id}/secure-forms/{form_id}",
    dependencies=[Depends(require_bot_access)],
)
def submit_bot_secure_form(
    bot_id: str,
    form_id: str,
    payload: SecureFormSubmitPayload,
    user: CurrentUser = Depends(current_user),
):
    """加密提交（或取消）HITL 凭据表单，明文直写加密库不经过大模型，并恢复挂起检查点。"""
    from core.agent.secure_forms import (
        SecureFormValidationError,
        persist_secure_form_values,
    )
    from core.extensions.secrets import SecretConfigurationError
    from core.persistence import SqliteAuditStore

    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if not db_path:
        raise HTTPException(status_code=503, detail="持久化存储未就绪")

    def _save_values(target_kind: str, target_id: str, values: dict[str, str]) -> list[str]:
        return persist_secure_form_values(
            bot_manager=agent_dependencies.bot_manager,
            scope=user.auth_scope,
            bot_id=bot_id,
            target_kind=target_kind,
            target_id=target_id,
            values=values,
        )

    try:
        ckpt_outcome, claimed = StepCheckpointStore(db_path).resolve_secure_form_atomic(
            form_id,
            bot_id=bot_id,
            action=payload.action,
            values=payload.values,
            save_callback=_save_values,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except (SecureFormValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except (ExtensionPermissionError, PermissionError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ExtensionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except SecretConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None

    if ckpt_outcome == "not_found":
        raise HTTPException(status_code=404, detail="未找到对应的加密凭据表单")
    if ckpt_outcome == "forbidden":
        raise HTTPException(status_code=403, detail="只有发起本轮对话的用户可以提交该加密表单")
    if ckpt_outcome in {"conflict", "expired"}:
        raise HTTPException(status_code=409, detail="该加密表单已提交、已超时或已取消")
    if claimed is None:
        raise HTTPException(status_code=500, detail="加密表单恢复状态异常")

    pending = (
        (claimed.get("state") or {}).get("pending_hitl")
        if isinstance(claimed.get("state"), dict)
        else {}
    )
    f_resp = pending.get("secure_form_response") if isinstance(pending, dict) else {}
    saved_fields = list((f_resp or {}).get("saved_fields") or [])
    target_kind = str((f_resp or {}).get("target_kind") or "")
    target_id = str((f_resp or {}).get("target_id") or "")

    # Audit ONLY non-secret metadata — never include values.
    try:
        SqliteAuditStore(db_path).append(
            action=f"agent.secure_form.{payload.action}",
            resource_type="secure_form",
            resource_id=form_id,
            outcome="SUCCESS",
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            metadata={
                "bot_id": bot_id,
                "target_kind": target_kind,
                "target_id": target_id,
                "saved_fields": saved_fields,
            },
        )
    except Exception:
        pass

    resumed = agent_dependencies.agent_run_manager.resume_checkpoint_run(
        claimed,
        agent_dependencies.agent_engine,
        agent_dependencies.bot_manager,
        user_id=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {
        "success": True,
        "form_id": form_id,
        "action": payload.action,
        "saved_fields": saved_fields,
        "resumed_run_id": resumed.run_id,
    }


@router.get(
    "/bots/{bot_id}/secrets",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_secrets(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """列出当前用户在该智能体下保存的加密密钥字段名与更新时间（不含明文）。"""
    secrets_list = agent_dependencies.bot_manager.list_bot_secrets(
        bot_id,
        user_id=user.subject,
    )
    return {"success": True, "secrets": secrets_list}


@router.delete(
    "/bots/{bot_id}/secrets/{field_name}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_secret(
    bot_id: str,
    field_name: str,
    user: CurrentUser = Depends(current_user),
):
    """删除当前用户在该智能体下保存的指定加密密钥字段。"""
    from core.persistence import SqliteAuditStore

    deleted = agent_dependencies.bot_manager.delete_bot_secret(
        bot_id,
        field_name,
        user_id=user.subject,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到指定的加密密钥字段")
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    if db_path:
        try:
            SqliteAuditStore(db_path).append(
                action="agent.bot_secret.delete",
                resource_type="bot_secret",
                resource_id=f"{bot_id}:{field_name}",
                outcome="SUCCESS",
                actor_subject=user.subject,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                metadata={"bot_id": bot_id, "field_name": field_name},
            )
        except Exception:
            pass
    return {"success": True, "deleted": True, "field_name": field_name}


@router.get(
    "/bots/{bot_id}/history/search",
    dependencies=[Depends(require_bot_access)],
)
def search_bot_history(
    bot_id: str,
    q: str = Query(default="", max_length=500),
    limit: int = Query(default=10, ge=1, le=20),
    all_bots: bool = Query(default=False),
    user: CurrentUser = Depends(current_user),
):
    """跨会话检索当前或全部有权限智能体的历史对话片段（已自动脱敏）。"""
    clean_q = str(q or "").strip()
    if not clean_q:
        return {"query": "", "results": []}
    results = agent_dependencies.bot_manager.search_history(
        bot_id,
        clean_q,
        limit=limit,
        all_bots=all_bots,
        user_id=user.subject,
    )
    return {"query": clean_q, "all_bots": all_bots, "results": results}


class SessionReadOnlyLockPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    locked: bool
    reason: str = Field(default="", max_length=240)
    admin_lock: bool = False


@router.get(
    "/bots/{bot_id}/read-only-lock",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_read_only_lock(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    return resolve_effective_read_only(
        db_path=db_path if isinstance(db_path, str) and db_path.strip() else None,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        is_operator=user.is_operator,
        is_admin=user.is_admin,
    )


@router.put(
    "/bots/{bot_id}/read-only-lock",
    dependencies=[Depends(require_bot_access)],
)
def update_bot_read_only_lock(
    bot_id: str,
    payload: SessionReadOnlyLockPayload,
    user: CurrentUser = Depends(current_user),
):
    db_path = getattr(
        getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None
    )
    safe_db = db_path if isinstance(db_path, str) and db_path.strip() else None
    try:
        state = set_session_read_only_lock(
            db_path=safe_db,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            bot_id=bot_id,
            owner_subject=user.subject,
            locked=payload.locked,
            actor_subject=user.subject,
            actor_is_admin=user.is_admin,
            actor_is_operator=user.is_operator,
            reason=payload.reason,
            admin_lock=payload.admin_lock,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    with suppress(Exception):
        from core.persistence import SqliteAuditStore

        SqliteAuditStore(safe_db).append(
            action="agent.session.read_only_lock",
            resource_type="agent_session",
            resource_id=bot_id,
            outcome="SUCCESS",
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            metadata={
                "locked": payload.locked,
                "admin_lock": payload.admin_lock,
                "source": state.get("source"),
                "reason": payload.reason[:120],
            },
        )
    return {"success": True, **state}


__all__ = [
    "_resolve_chat_command",
    "_stream_run_sse",
    "available_chat_commands",
    "cancel_bot_subagent",
    "chat_with_bot_stream",
    "create_bot_snapshot",
    "delete_bot_branch",
    "delete_bot_secret",
    "diff_bot_snapshot",
    "fork_bot_branch",
    "get_bot_active_run",
    "get_bot_read_only_lock",
    "get_bot_subagent",
    "get_latest_bot_checkpoint",
    "list_all_active_runs",
    "list_bot_branches",
    "list_bot_secrets",
    "list_bot_secure_forms",
    "list_bot_snapshots",
    "list_bot_subagents",
    "regenerate_bot_stream",
    "resolve_bot_approval",
    "resolve_bot_question",
    "resume_bot_run_from_checkpoint",
    "resume_chat_stream",
    "revert_bot_snapshot",
    "search_bot_history",
    "stop_bot_chat",
    "submit_bot_secure_form",
    "switch_bot_branch",
    "truncate_bot_history",
    "update_bot_read_only_lock",
]
