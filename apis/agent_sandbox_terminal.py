"""Authenticated HTTP & WebSocket routes for interactive sandbox PTY terminals and /work sync."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

import websockets
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from core.agent.agent_workspace import AgentWorkspaceService
from core.agent.sandbox import (
    SandboxTerminalTicketStore,
    SandboxUnavailableError,
    create_sandbox_executor,
    effective_sandbox_config,
    ensure_remote_terminal_session,
    fetch_remote_sandbox_work_manifest,
    persistent_sandbox_pool,
    pull_remote_sandbox_work,
    push_remote_sandbox_work,
    resolve_remote_terminal_ws_url,
    sandbox_config_fingerprint,
    sandbox_pty_manager,
    serve_pty_websocket,
)
from core.agent.sandbox.pty_manager import DEFAULT_PTY_COLS, DEFAULT_PTY_ROWS
from core.agent.sandbox.work_sync import (
    apply_container_files_to_host_workspace,
    collect_host_workspace_payloads,
    compute_unsynced_work_files,
    list_container_work_manifest,
    pull_files_from_container,
    push_files_to_container,
)
from core.agent.workspace_snapshot import WorkspaceSnapshotStore
from core.auth import CurrentUser, current_user
from core.persistence import SqliteAuditStore

from . import agent_dependencies
from .agent_dependencies import require_bot_access

logger = logging.getLogger("tim.agent.sandbox.terminal")

router = APIRouter()


def _remote_ws_connect(url: str, **kwargs: Any):
    return websockets.connect(url, **kwargs)


class TerminalTicketPayload(BaseModel):
    sync_workspace: bool = True
    read_only: bool = False


class WorkspacePushPayload(BaseModel):
    prune_writable_areas: bool = False
    ensure: bool = True


class WorkspacePullPayload(BaseModel):
    read_only: bool = False


def _request_origin_parts(ws: WebSocket) -> tuple[str, str]:
    forwarded_proto = (ws.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto or ws.url.scheme.lower()
    if scheme == "wss":
        scheme = "https"
    elif scheme == "ws":
        scheme = "http"
    host = (
        ws.headers.get("x-forwarded-host")
        or ws.headers.get("host")
        or ws.url.netloc
        or ""
    ).split(",", 1)[0].strip().lower()
    return scheme, host


def _allowed_ws_origins(ws: WebSocket) -> set[str]:
    scheme, host = _request_origin_parts(ws)
    allowed: set[str] = set()
    if scheme and host:
        allowed.add(f"{scheme}://{host}")
    raw = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    for item in raw.split(","):
        val = item.strip().rstrip("/").lower()
        if val:
            allowed.add(val)
    return allowed


def _is_ws_origin_allowed(ws: WebSocket) -> bool:
    origin = (ws.headers.get("origin") or "").strip()
    if not origin:
        return True
    parsed = urlsplit(origin.rstrip("/").lower())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return f"{parsed.scheme}://{parsed.netloc}" in _allowed_ws_origins(ws)


def _db_path() -> str | None:
    mgr = agent_dependencies.bot_manager
    raw = getattr(getattr(mgr, "metadata_store", None), "path", None)
    return raw if isinstance(raw, str) and raw.strip() else None


def _resolve_sandbox_cfg() -> Any:
    mgr = agent_dependencies.bot_manager
    cfg, _rt = effective_sandbox_config(getattr(mgr, "settings_store", None))
    return cfg


def _sandbox_session_key(bot_id: str, user: CurrentUser) -> str:
    engine = agent_dependencies.agent_engine
    if hasattr(engine, "get_sandbox_session_key"):
        return engine.get_sandbox_session_key(
            bot_id,
            user_id=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    return f"{bot_id}:{user.subject}"


def _build_workspace_service(
    bot_id: str,
    *,
    subject: str,
    issuer: str = "",
    tenant_id: str = "",
) -> AgentWorkspaceService:
    mgr = agent_dependencies.bot_manager
    work_dir = mgr.get_workspace_dir(bot_id, user_id=subject)
    return AgentWorkspaceService(
        work_dir,
        db_path=_db_path(),
        bot_id=bot_id,
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=subject,
    )


def _append_audit(
    *,
    action: str,
    bot_id: str,
    user: CurrentUser,
    outcome: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    db_path = _db_path()
    if not db_path:
        return
    with suppress(Exception):
        SqliteAuditStore(db_path).append(
            action=action,
            resource_type="sandbox_terminal",
            resource_id=bot_id,
            outcome=outcome,
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            metadata=metadata or {},
        )


def _ensure_local_container(sandbox_key: str, cfg: Any) -> tuple[str, bool, Any]:
    fp = sandbox_config_fingerprint(cfg)
    return persistent_sandbox_pool.ensure_container(
        sandbox_key,
        fingerprint=fp,
        factory=lambda: create_sandbox_executor(config=cfg),
    )


def _push_workspace_into_sandbox(
    bot_id: str,
    user: CurrentUser,
    sandbox_key: str,
    cfg: Any,
    *,
    prune_writable_areas: bool = False,
    ensure: bool = True,
) -> dict[str, Any]:
    ws_svc = _build_workspace_service(
        bot_id,
        subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    payloads, host_skipped = collect_host_workspace_payloads(ws_svc)
    if cfg.backend == "remote":
        res = push_remote_sandbox_work(
            cfg,
            sandbox_key,
            payloads,
            prune_writable_areas=prune_writable_areas,
            ensure=ensure,
        )
    else:
        if ensure:
            container_name, _created, executor = _ensure_local_container(sandbox_key, cfg)
        else:
            executor = persistent_sandbox_pool.get_executor(sandbox_key)
            container_name = str(getattr(executor, "container_name", "") or "") if executor else ""
            if not container_name:
                raise FileNotFoundError("沙箱容器尚未启动")
        docker_bin = getattr(executor, "docker_bin", None) or shutil.which("docker")
        if not docker_bin:
            raise SandboxUnavailableError("未安装 Docker 客户端")
        env = getattr(executor, "docker_env", None)
        res = push_files_to_container(
            docker_bin,
            container_name,
            payloads,
            env=env,
            prune_writable_areas=prune_writable_areas,
        )
    skipped = [*host_skipped, *(res.get("skipped") or [])]
    return {
        "pushed_count": int(res.get("pushed_count") or len(res.get("pushed") or [])),
        "pushed": list(res.get("pushed") or []),
        "pruned": list(res.get("pruned") or []),
        "skipped": skipped,
    }


@router.get(
    "/bots/{bot_id}/sandbox/terminal/status",
    dependencies=[Depends(require_bot_access)],
)
def get_sandbox_terminal_status(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    cfg = _resolve_sandbox_cfg()
    sandbox_key = _sandbox_session_key(bot_id, user)
    container_active = False
    pty_active = False
    if cfg.backend == "docker":
        executor = persistent_sandbox_pool.get_executor(sandbox_key)
        if executor is not None:
            container_active = bool(getattr(executor, "container_name", None))
        pty_active = sandbox_pty_manager.get_session(sandbox_key) is not None
    workspace_file_count = 0
    with suppress(Exception):
        ws_svc = _build_workspace_service(
            bot_id,
            subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
        workspace_file_count = len(ws_svc.list_files())
    return {
        "success": True,
        "enabled": True,
        "backend": cfg.backend,
        "session_key": sandbox_key,
        "container_active": container_active,
        "pty_active": pty_active,
        "workspace_file_count": workspace_file_count,
    }


@router.post(
    "/bots/{bot_id}/sandbox/terminal/ticket",
    dependencies=[Depends(require_bot_access)],
)
def issue_sandbox_terminal_ticket(
    bot_id: str,
    payload: TerminalTicketPayload | None = None,
    user: CurrentUser = Depends(current_user),
):
    body = payload or TerminalTicketPayload()
    db_path = _db_path()
    if not db_path:
        raise HTTPException(status_code=503, detail="当前环境未启用持久化存储，无法签发终端票据")
    cfg = _resolve_sandbox_cfg()
    sandbox_key = _sandbox_session_key(bot_id, user)

    created = False
    try:
        if cfg.backend == "remote":
            ensured = ensure_remote_terminal_session(cfg, sandbox_key)
            created = bool(ensured.get("created"))
        elif cfg.backend == "docker":
            _cname, created, _executor = _ensure_local_container(sandbox_key, cfg)
        else:
            raise HTTPException(status_code=503, detail=f"不支持的沙箱后端: {cfg.backend}")
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"启动沙箱容器失败: {exc}") from exc

    workspace_synced_count = 0
    if created and body.sync_workspace:
        try:
            sync_res = _push_workspace_into_sandbox(
                bot_id,
                user,
                sandbox_key,
                cfg,
                prune_writable_areas=False,
                ensure=False,
            )
            workspace_synced_count = int(sync_res.get("pushed_count") or 0)
        except Exception as exc:
            logger.debug("Initial workspace push for PTY skipped (%s): %s", sandbox_key, exc)

    ticket, expires_at = SandboxTerminalTicketStore(db_path).issue_ticket(
        bot_id=bot_id,
        sandbox_key=sandbox_key,
        subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        read_only=bool(body.read_only),
    )
    _append_audit(
        action="agent.sandbox.terminal_open",
        bot_id=bot_id,
        user=user,
        metadata={
            "backend": cfg.backend,
            "created": created,
            "workspace_synced_count": workspace_synced_count,
        },
    )
    return {
        "success": True,
        "ticket": ticket,
        "expires_at": expires_at,
        "ws_url": f"/api/agent/bots/{bot_id}/sandbox/terminal/ws",
        "backend": cfg.backend,
        "session_key": sandbox_key,
        "created": created,
        "workspace_synced_count": workspace_synced_count,
    }


@router.websocket("/bots/{bot_id}/sandbox/terminal/ws")
async def sandbox_terminal_websocket(
    websocket: WebSocket,
    bot_id: str,
    ticket: str = Query(default=""),
    rows: int = Query(default=DEFAULT_PTY_ROWS),
    cols: int = Query(default=DEFAULT_PTY_COLS),
) -> None:
    if not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008, reason="Forbidden origin")
        return
    db_path = _db_path()
    if not db_path:
        await websocket.close(code=1011, reason="Storage unavailable")
        return
    consumed = await asyncio.to_thread(
        SandboxTerminalTicketStore(db_path).consume_ticket,
        ticket,
        bot_id=bot_id,
    )
    if consumed is None:
        await websocket.close(code=1008, reason="Invalid or expired ticket")
        return

    sandbox_key = str(consumed["sandbox_key"])
    is_read_only = bool(consumed.get("read_only"))
    read_only_notice = json.dumps(
        {
            "type": "error",
            "code": "read_only",
            "error": "当前处于只读终端模式，已禁止向容器写入输入",
        },
        ensure_ascii=False,
    )
    cfg = _resolve_sandbox_cfg()

    if cfg.backend == "remote":
        try:
            remote_url, headers = await asyncio.to_thread(
                resolve_remote_terminal_ws_url,
                cfg,
                sandbox_key,
                rows=rows,
                cols=cols,
                read_only=is_read_only,
            )
        except SandboxUnavailableError as exc:
            await websocket.close(code=1011, reason=str(exc)[:120])
            return
        await websocket.accept()
        try:
            async with _remote_ws_connect(
                remote_url,
                additional_headers=headers or None,
                open_timeout=15.0,
                max_size=2 * 1024 * 1024,
            ) as upstream:
                async def _client_to_upstream() -> None:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            return
                        if msg.get("bytes") is not None:
                            if is_read_only:
                                await websocket.send_text(read_only_notice)
                                continue
                            await upstream.send(bytes(msg["bytes"]))
                        elif msg.get("text") is not None:
                            raw_text = str(msg["text"])
                            if is_read_only:
                                try:
                                    ctrl = json.loads(raw_text)
                                except ValueError:
                                    await websocket.send_text(read_only_notice)
                                    continue
                                if (
                                    not isinstance(ctrl, dict)
                                    or str(ctrl.get("type") or "").strip().lower() not in {"resize", "ping"}
                                ):
                                    await websocket.send_text(read_only_notice)
                                    continue
                            await upstream.send(raw_text)

                async def _upstream_to_client() -> None:
                    async for frame in upstream:
                        if isinstance(frame, (bytes, bytearray)):
                            await websocket.send_bytes(bytes(frame))
                        else:
                            await websocket.send_text(str(frame))

                t1 = asyncio.create_task(_client_to_upstream())
                t2 = asyncio.create_task(_upstream_to_client())
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                for task in (*done, *pending):
                    with suppress(asyncio.CancelledError, WebSocketDisconnect, Exception):
                        await task
        except Exception as exc:
            with suppress(Exception):
                await websocket.send_text(
                    json.dumps({"type": "error", "error": str(exc)}, ensure_ascii=False)
                )
        finally:
            with suppress(Exception):
                await websocket.close()
        return

    # Local Docker backend
    try:
        container_name, _created, executor = await asyncio.to_thread(
            _ensure_local_container,
            sandbox_key,
            cfg,
        )
    except Exception as exc:
        await websocket.close(code=1011, reason=str(exc)[:120])
        return

    if not persistent_sandbox_pool.pin_pty(sandbox_key):
        await websocket.close(code=1011, reason="Sandbox container unavailable")
        return

    try:
        docker_bin = getattr(executor, "docker_bin", None) or shutil.which("docker") or "docker"
        docker_env = getattr(executor, "docker_env", None)
        try:
            pty_session, reattached = await asyncio.to_thread(
                sandbox_pty_manager.ensure_session,
                sandbox_key,
                container_name,
                docker_bin=docker_bin,
                rows=rows,
                cols=cols,
                env=docker_env,
            )
        except Exception as exc:
            await websocket.close(code=1013, reason=str(exc)[:120])
            return
        await websocket.accept()
        await serve_pty_websocket(
            websocket,
            pty_session,
            reattached=reattached,
            read_only=is_read_only,
            extra_ready={"backend": "docker"},
        )
    finally:
        persistent_sandbox_pool.unpin_pty(sandbox_key)
        with suppress(Exception):
            await websocket.close()


@router.post(
    "/bots/{bot_id}/sandbox/terminal/reset",
    dependencies=[Depends(require_bot_access)],
)
def reset_sandbox_terminal(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    engine = agent_dependencies.agent_engine
    if hasattr(engine, "clear_sandbox"):
        engine.clear_sandbox(bot_id, user.subject)
    else:
        sandbox_key = _sandbox_session_key(bot_id, user)
        persistent_sandbox_pool.close_session(sandbox_key)
    _append_audit(
        action="agent.sandbox.terminal_reset",
        bot_id=bot_id,
        user=user,
    )
    return {"success": True}


@router.get(
    "/bots/{bot_id}/sandbox/workspace/status",
    dependencies=[Depends(require_bot_access)],
)
def get_sandbox_workspace_status(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """Compare container /work sha256 manifest against host workspace without booting a container."""
    cfg = _resolve_sandbox_cfg()
    sandbox_key = _sandbox_session_key(bot_id, user)
    manifest_files: list[dict[str, Any]]
    try:
        if cfg.backend == "remote":
            manifest = fetch_remote_sandbox_work_manifest(cfg, sandbox_key)
            manifest_files = list(manifest.get("files") or [])
        else:
            executor = persistent_sandbox_pool.get_executor(sandbox_key)
            container_name = str(getattr(executor, "container_name", "") or "") if executor else ""
            if not container_name:
                return {
                    "success": True,
                    "container_active": False,
                    "unsynced_count": 0,
                    "unsynced_files": [],
                }
            docker_bin = getattr(executor, "docker_bin", None) or shutil.which("docker")
            if not docker_bin:
                return {
                    "success": True,
                    "container_active": True,
                    "unsynced_count": 0,
                    "unsynced_files": [],
                }
            manifest = list_container_work_manifest(
                docker_bin,
                container_name,
                env=getattr(executor, "docker_env", None),
            )
            manifest_files = list(manifest.get("files") or [])
    except FileNotFoundError:
        return {
            "success": True,
            "container_active": False,
            "unsynced_count": 0,
            "unsynced_files": [],
        }
    except Exception as exc:
        logger.debug("Sandbox workspace status check skipped (%s): %s", sandbox_key, exc)
        return {
            "success": True,
            "container_active": False,
            "unsynced_count": 0,
            "unsynced_files": [],
        }

    ws_svc = _build_workspace_service(
        bot_id,
        subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    unsynced = compute_unsynced_work_files(ws_svc, manifest_files)
    return {
        "success": True,
        "container_active": True,
        "unsynced_count": len(unsynced),
        "unsynced_files": unsynced[:50],
    }


@router.post(
    "/bots/{bot_id}/sandbox/workspace/push",
    dependencies=[Depends(require_bot_access)],
)
def push_workspace_to_sandbox(
    bot_id: str,
    payload: WorkspacePushPayload | None = None,
    user: CurrentUser = Depends(current_user),
):
    body = payload or WorkspacePushPayload()
    cfg = _resolve_sandbox_cfg()
    sandbox_key = _sandbox_session_key(bot_id, user)
    try:
        res = _push_workspace_into_sandbox(
            bot_id,
            user,
            sandbox_key,
            cfg,
            prune_writable_areas=bool(body.prune_writable_areas),
            ensure=bool(body.ensure),
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"推送工作区到沙箱失败: {exc}") from exc
    _append_audit(
        action="agent.sandbox.workspace_push",
        bot_id=bot_id,
        user=user,
        metadata={
            "pushed_count": res["pushed_count"],
            "prune_writable_areas": bool(body.prune_writable_areas),
        },
    )
    return {"success": True, **res}


@router.post(
    "/bots/{bot_id}/sandbox/workspace/pull",
    dependencies=[Depends(require_bot_access)],
)
def pull_workspace_from_sandbox(
    bot_id: str,
    payload: WorkspacePullPayload | None = None,
    user: CurrentUser = Depends(current_user),
):
    body = payload or WorkspacePullPayload()
    if body.read_only:
        raise HTTPException(status_code=403, detail="当前处于只读安全模式，禁止从沙箱写回工作区")
    cfg = _resolve_sandbox_cfg()
    sandbox_key = _sandbox_session_key(bot_id, user)
    try:
        if cfg.backend == "remote":
            pulled = pull_remote_sandbox_work(cfg, sandbox_key)
        else:
            executor = persistent_sandbox_pool.get_executor(sandbox_key)
            container_name = str(getattr(executor, "container_name", "") or "") if executor else ""
            if not container_name:
                raise FileNotFoundError("沙箱容器尚未启动或已回收")
            docker_bin = getattr(executor, "docker_bin", None) or shutil.which("docker")
            if not docker_bin:
                raise SandboxUnavailableError("未安装 Docker 客户端")
            env = getattr(executor, "docker_env", None)
            pulled = pull_files_from_container(docker_bin, container_name, env=env)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"从沙箱拉取工作区失败: {exc}") from exc

    db_path = _db_path()
    mgr = agent_dependencies.bot_manager
    work_tree = mgr.get_workspace_dir(bot_id, user_id=user.subject)
    git_dir = mgr.get_shadow_git_dir(bot_id, user_id=user.subject)
    ws_svc = _build_workspace_service(
        bot_id,
        subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    snapshot_store = WorkspaceSnapshotStore(db_path) if db_path else None
    applied = apply_container_files_to_host_workspace(
        ws_svc,
        snapshot_store,
        bot_id=bot_id,
        work_tree=work_tree,
        git_dir=git_dir,
        files=list(pulled.get("files") or []),
        skipped_from_container=list(pulled.get("skipped") or []),
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    _append_audit(
        action="agent.sandbox.workspace_pull",
        bot_id=bot_id,
        user=user,
        metadata={
            "synced_count": len(applied["synced_files"]),
            "unchanged_count": applied["unchanged_count"],
            "snapshot_id": applied["snapshot_id"],
        },
    )
    return {"success": True, **applied}


__all__ = ["router"]
