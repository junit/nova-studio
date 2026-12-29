"""Authenticated HTTP & WebSocket routes for interactive sandbox PTY terminals and /work sync."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from contextlib import suppress
from typing import Any, Literal
from urllib.parse import urlsplit

import anyio
import websockets
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from core.agent.agent_workspace import AgentWorkspaceService
from core.agent.capabilities import _scope_capability_snapshot_for_bot, load_capability_snapshot
from core.agent.sandbox import (
    CodingRepoSnapshotStore,
    SandboxTerminalTicketStore,
    SandboxUnavailableError,
    create_sandbox_executor,
    effective_sandbox_config,
    ensure_remote_terminal_session,
    fetch_remote_sandbox_coding_diff,
    fetch_remote_sandbox_work_manifest,
    inspect_container_coding_diff,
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
    auto_sync_standard_areas_from_container,
    collect_host_workspace_payloads,
    compute_workspace_sync_status,
    is_sandbox_auto_sync_work_enabled,
    list_container_work_manifest,
    pull_files_from_container,
    push_files_to_container,
)
from core.agent.workspace_snapshot import WorkspaceSnapshotStore
from core.agent.tenant_governance import (
    TenantQuotaExceededError,
    check_and_reserve_sandbox_quota,
    release_sandbox_quota_lease,
    resolve_effective_read_only,
)
from core.auth import CurrentUser, current_user
from core.persistence import SqliteAuditStore
from core.runtime_context import AuthScope, runtime_auth_scope

from . import agent_dependencies
from .agent_dependencies import require_bot_access

logger = logging.getLogger("tim.agent.sandbox.terminal")

router = APIRouter()


def _remote_ws_connect(url: str, **kwargs: Any):
    return websockets.connect(url, **kwargs)


class TerminalTicketPayload(BaseModel):
    sync_workspace: bool = True
    read_only: bool = False
    template: Literal["analytics", "coding"] | None = None


class WorkspacePushPayload(BaseModel):
    prune_writable_areas: bool = False
    ensure: bool = True


class WorkspacePullPayload(BaseModel):
    read_only: bool = False


class CodingExportPatchPayload(BaseModel):
    patch_name: str = "changes.patch"
    include_untracked: bool = True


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


def _resolve_sandbox_cfg(
    bot_id: str | None = None,
    *,
    session_override: str | None = None,
) -> Any:
    mgr = agent_dependencies.bot_manager
    eff_template: str | None = None
    if bot_id and hasattr(mgr, "get_bot"):
        from core.agent.sandbox import resolve_bot_sandbox_template

        bot = mgr.get_bot(bot_id)
        if bot is not None and getattr(mgr, "settings_store", None) is not None:
            try:
                snapshot = load_capability_snapshot(mgr)
                scoped = _scope_capability_snapshot_for_bot(snapshot, bot)
                eff_template = resolve_bot_sandbox_template(
                    bot,
                    scoped,
                    kind="agent",
                    session_override=session_override,
                )
            except Exception as exc:
                logger.warning("Failed to resolve sandbox template for %s: %s", bot_id, exc)
                eff_template = "analytics"
    cfg, _rt = effective_sandbox_config(getattr(mgr, "settings_store", None), template=eff_template)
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


def _read_only_lock_state(user: CurrentUser, bot_id: str | None = None) -> dict[str, Any]:
    db_path = _db_path()
    if not db_path:
        ro = not bool(user.is_operator)
        return {
            "effective_read_only": ro,
            "source": "user_role" if ro else "none",
            "locked": False,
            "locked_by": "",
            "locked_by_admin": False,
            "can_unlock": not ro,
            "reason": "当前账号仅具备只读权限" if ro else "",
            "updated_at": 0.0,
        }
    return resolve_effective_read_only(
        db_path=db_path,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        bot_id=str(bot_id or ""),
        owner_subject=user.subject,
        is_operator=bool(user.is_operator),
        is_admin=bool(user.is_admin),
    )


def _is_forced_read_only(user: CurrentUser, bot_id: str | None = None) -> bool:
    return bool(_read_only_lock_state(user, bot_id).get("effective_read_only"))


def _is_files_capability_enabled(bot_id: str) -> bool:
    mgr = agent_dependencies.bot_manager
    if not hasattr(mgr, "settings_store") or getattr(mgr, "settings_store", None) is None:
        return True
    bot = mgr.get_bot(bot_id) if hasattr(mgr, "get_bot") else None
    if bot is None:
        return True
    try:
        snapshot = load_capability_snapshot(mgr)
        scoped = _scope_capability_snapshot_for_bot(snapshot, bot)
        return bool(scoped.enabled("files", "agent"))
    except Exception as exc:
        logger.warning("Failed to evaluate files capability for %s: %s", bot_id, exc)
        return False


def _auto_sync_standard_work_for_scope(
    *,
    bot_id: str,
    sandbox_key: str,
    subject: str,
    issuer: str = "",
    tenant_id: str = "",
    cfg: Any | None = None,
    executor: Any | None = None,
    snapshot_kind: str = "sandbox_auto_sync",
    label: str = "沙箱 /work 自动增量同步",
) -> int:
    if not is_sandbox_auto_sync_work_enabled() or not _is_files_capability_enabled(bot_id):
        return 0
    active_cfg = cfg if cfg is not None else _resolve_sandbox_cfg()
    mgr = agent_dependencies.bot_manager
    if not hasattr(mgr, "get_workspace_dir") or not hasattr(mgr, "get_shadow_git_dir"):
        return 0
    ws_svc = _build_workspace_service(
        bot_id,
        subject=subject,
        issuer=issuer,
        tenant_id=tenant_id,
    )
    db_path = _db_path()
    snapshot_store = WorkspaceSnapshotStore(db_path) if db_path else None
    work_tree = mgr.get_workspace_dir(bot_id, user_id=subject)
    git_dir = mgr.get_shadow_git_dir(bot_id, user_id=subject)

    if active_cfg.backend == "remote":
        def _fetch_remote_manifest() -> dict[str, Any]:
            return fetch_remote_sandbox_work_manifest(active_cfg, sandbox_key)

        def _pull_remote_paths(paths: list[str]) -> dict[str, Any]:
            return pull_remote_sandbox_work(active_cfg, sandbox_key, only_paths=paths)

        res = auto_sync_standard_areas_from_container(
            ws_svc,
            snapshot_store,
            bot_id=bot_id,
            work_tree=work_tree,
            git_dir=git_dir,
            fetch_manifest_fn=_fetch_remote_manifest,
            pull_paths_fn=_pull_remote_paths,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=subject,
            snapshot_kind=snapshot_kind,
            label=label,
        )
        return len(res.get("synced_files") or [])

    target_exec = executor if executor is not None else persistent_sandbox_pool.get_executor(sandbox_key)
    container_name = str(getattr(target_exec, "container_name", "") or "") if target_exec is not None else ""
    if not container_name:
        return 0
    docker_bin = getattr(target_exec, "docker_bin", None) or shutil.which("docker")
    if not docker_bin:
        return 0
    docker_env = getattr(target_exec, "docker_env", None)

    res = auto_sync_standard_areas_from_container(
        ws_svc,
        snapshot_store,
        bot_id=bot_id,
        work_tree=work_tree,
        git_dir=git_dir,
        fetch_manifest_fn=lambda: list_container_work_manifest(docker_bin, container_name, env=docker_env),
        pull_paths_fn=lambda paths: pull_files_from_container(
            docker_bin,
            container_name,
            only_paths=paths,
            env=docker_env,
        ),
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=subject,
        snapshot_kind=snapshot_kind,
        label=label,
    )
    return len(res.get("synced_files") or [])


def _push_workspace_into_sandbox(
    bot_id: str,
    user: CurrentUser,
    sandbox_key: str,
    cfg: Any,
    *,
    prune_writable_areas: bool = False,
    ensure: bool = True,
    ensure_standard_dirs: bool = False,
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
            ensure_standard_dirs=ensure_standard_dirs,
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
            ensure_standard_dirs=ensure_standard_dirs,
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
    cfg = _resolve_sandbox_cfg(bot_id)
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
        "template": str(getattr(cfg, "template", "analytics") or "analytics"),
        "session_key": sandbox_key,
        "container_active": container_active,
        "pty_active": pty_active,
        "workspace_file_count": workspace_file_count,
        "forced_read_only": _is_forced_read_only(user, bot_id),
        "read_only_lock": _read_only_lock_state(user, bot_id),
        "files_enabled": _is_files_capability_enabled(bot_id),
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
    cfg = _resolve_sandbox_cfg(bot_id, session_override=body.template)
    sandbox_key = _sandbox_session_key(bot_id, user)
    lock_state = _read_only_lock_state(user, bot_id)
    forced_ro = bool(lock_state.get("effective_read_only"))
    effective_ro = forced_ro or bool(body.read_only)
    files_enabled = _is_files_capability_enabled(bot_id)

    try:
        check_and_reserve_sandbox_quota(
            db_path=db_path,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            session_key=sandbox_key,
            bot_id=bot_id,
            owner_subject=user.subject,
            template=str(getattr(cfg, "template", "analytics") or "analytics"),
        )
    except TenantQuotaExceededError as exc:
        raise HTTPException(status_code=429, detail=exc.detail) from exc
    except Exception:
        pass

    created = False
    _executor: Any = None
    try:
        if cfg.backend == "remote":
            ensured = ensure_remote_terminal_session(
                cfg,
                sandbox_key,
                template=getattr(cfg, "template", "analytics"),
            )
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

    if cfg.backend == "docker" and not effective_ro and files_enabled:
        _evict_subject = user.subject
        _evict_issuer = user.issuer
        _evict_tenant = user.tenant_id

        def _evict_sync_cb(evicted_key: str, evicted_exec: Any) -> None:
            _auto_sync_standard_work_for_scope(
                bot_id=bot_id,
                sandbox_key=evicted_key,
                subject=_evict_subject,
                issuer=_evict_issuer,
                tenant_id=_evict_tenant,
                cfg=cfg,
                executor=evicted_exec,
                snapshot_kind="sandbox_evict_sync",
                label="沙箱回收前自动保底同步",
            )

        persistent_sandbox_pool.set_on_before_evict(sandbox_key, _evict_sync_cb)

    workspace_synced_count = 0
    if created and body.sync_workspace and not forced_ro and files_enabled:
        try:
            sync_res = _push_workspace_into_sandbox(
                bot_id,
                user,
                sandbox_key,
                cfg,
                prune_writable_areas=False,
                ensure=False,
                ensure_standard_dirs=True,
            )
            workspace_synced_count = int(sync_res.get("pushed_count") or 0)
        except Exception as exc:
            logger.debug("Initial workspace push for PTY skipped (%s): %s", sandbox_key, exc)

    if created and cfg.backend == "docker" and _executor is not None and db_path:
        with suppress(Exception):
            CodingRepoSnapshotStore(db_path).restore_pending_to_executor(
                _executor,
                bot_id=bot_id,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                owner_subject=user.subject,
            )

    ticket, expires_at = SandboxTerminalTicketStore(db_path).issue_ticket(
        bot_id=bot_id,
        sandbox_key=sandbox_key,
        subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        read_only=effective_ro,
    )
    _append_audit(
        action="agent.sandbox.terminal_open",
        bot_id=bot_id,
        user=user,
        metadata={
            "backend": cfg.backend,
            "created": created,
            "read_only": effective_ro,
            "forced_read_only": forced_ro,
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
        "read_only": effective_ro,
        "forced_read_only": forced_ro,
        "read_only_lock": lock_state,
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
    ticket_subject = str(consumed["subject"])
    ticket_issuer = str(consumed.get("issuer") or "")
    ticket_tenant = str(consumed.get("tenant_id") or "")
    is_read_only = bool(consumed.get("read_only"))
    read_only_notice = json.dumps(
        {
            "type": "error",
            "code": "read_only",
            "error": "当前处于只读终端模式，已禁止向容器写入输入",
        },
        ensure_ascii=False,
    )
    scope_token = runtime_auth_scope.set(
        AuthScope(issuer=ticket_issuer, tenant_id=ticket_tenant, subject=ticket_subject)
    )
    try:
        cfg = _resolve_sandbox_cfg(bot_id)
    finally:
        runtime_auth_scope.reset(scope_token)

    if cfg.backend == "remote":
        try:
            remote_url, headers = await asyncio.to_thread(
                resolve_remote_terminal_ws_url,
                cfg,
                sandbox_key,
                rows=rows,
                cols=cols,
                read_only=is_read_only,
                template=getattr(cfg, "template", None),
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
            if not is_read_only:
                with anyio.CancelScope(shield=True), suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.to_thread(
                            _auto_sync_standard_work_for_scope,
                            bot_id=bot_id,
                            sandbox_key=sandbox_key,
                            subject=ticket_subject,
                            issuer=ticket_issuer,
                            tenant_id=ticket_tenant,
                            cfg=cfg,
                            snapshot_kind="sandbox_auto_sync",
                            label="终端断开自动增量同步",
                        ),
                        timeout=10.0,
                    )
            with suppress(Exception):
                await websocket.close()
        return

    # Local Docker backend
    existing_exec = persistent_sandbox_pool.get_executor(sandbox_key)
    if existing_exec is not None and getattr(existing_exec, "container_name", ""):
        container_name = str(existing_exec.container_name)
        executor = existing_exec
    else:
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
        if not is_read_only:
            with anyio.CancelScope(shield=True), suppress(Exception):
                await asyncio.wait_for(
                    asyncio.to_thread(
                        _auto_sync_standard_work_for_scope,
                        bot_id=bot_id,
                        sandbox_key=sandbox_key,
                        subject=ticket_subject,
                        issuer=ticket_issuer,
                        tenant_id=ticket_tenant,
                        cfg=cfg,
                        executor=executor,
                        snapshot_kind="sandbox_auto_sync",
                        label="终端断开自动增量同步",
                    ),
                    timeout=10.0,
                )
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
    if _is_forced_read_only(user, bot_id):
        raise HTTPException(status_code=403, detail="当前处于只读安全模式或无权重置沙箱容器")
    sandbox_key = _sandbox_session_key(bot_id, user)
    engine = agent_dependencies.agent_engine
    if hasattr(engine, "clear_sandbox"):
        engine.clear_sandbox(bot_id, user.subject)
    else:
        persistent_sandbox_pool.close_session(sandbox_key)
    db_path = _db_path()
    if db_path:
        with suppress(Exception):
            release_sandbox_quota_lease(
                db_path=db_path,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                session_key=sandbox_key,
            )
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
    empty_status = {
        "success": True,
        "container_active": False,
        "unsynced_count": 0,
        "unsynced_files": [],
        "auto_sync_files": [],
        "manual_only_files": [],
        "host_only_count": 0,
        "host_only_files": [],
    }
    try:
        if cfg.backend == "remote":
            manifest = fetch_remote_sandbox_work_manifest(cfg, sandbox_key)
            manifest_files = list(manifest.get("files") or [])
        else:
            executor = persistent_sandbox_pool.get_executor(sandbox_key)
            container_name = str(getattr(executor, "container_name", "") or "") if executor else ""
            if not container_name:
                return empty_status
            docker_bin = getattr(executor, "docker_bin", None) or shutil.which("docker")
            if not docker_bin:
                return {**empty_status, "container_active": True}
            manifest = list_container_work_manifest(
                docker_bin,
                container_name,
                env=getattr(executor, "docker_env", None),
            )
            manifest_files = list(manifest.get("files") or [])
    except FileNotFoundError:
        return empty_status
    except Exception as exc:
        logger.debug("Sandbox workspace status check skipped (%s): %s", sandbox_key, exc)
        return empty_status

    ws_svc = _build_workspace_service(
        bot_id,
        subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    status_diff = compute_workspace_sync_status(ws_svc, manifest_files)
    unsynced = status_diff["unsynced_files"]
    auto_sync_files = status_diff["auto_sync_files"]
    manual_only_files = status_diff["manual_only_files"]
    host_only_files = status_diff["host_only_files"]
    return {
        "success": True,
        "container_active": True,
        "unsynced_count": len(unsynced),
        "unsynced_files": unsynced[:50],
        "auto_sync_files": auto_sync_files[:50],
        "manual_only_files": manual_only_files[:50],
        "host_only_count": len(host_only_files),
        "host_only_files": host_only_files[:50],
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
    if _is_forced_read_only(user, bot_id):
        raise HTTPException(status_code=403, detail="当前处于只读安全模式，禁止向沙箱推送工作区")
    if not _is_files_capability_enabled(bot_id):
        raise HTTPException(status_code=403, detail="当前智能体未启用文件能力，禁止推送工作区")
    body = payload or WorkspacePushPayload()
    cfg = _resolve_sandbox_cfg(bot_id)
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
    if _is_forced_read_only(user, bot_id) or body.read_only:
        raise HTTPException(status_code=403, detail="当前处于只读安全模式，禁止从沙箱写回工作区")
    if not _is_files_capability_enabled(bot_id):
        raise HTTPException(status_code=403, detail="当前智能体未启用文件能力，禁止从沙箱写回工作区")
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


def _fetch_coding_diff_for_bot(
    bot_id: str,
    user: CurrentUser,
    *,
    action: str = "diff",
    path: str = "",
    stat_only: bool = False,
    include_untracked: bool = True,
) -> tuple[bool, dict[str, Any]]:
    cfg = _resolve_sandbox_cfg(bot_id)
    sandbox_key = _sandbox_session_key(bot_id, user)
    if cfg.backend == "remote":
        try:
            data = fetch_remote_sandbox_coding_diff(
                cfg,
                sandbox_key,
                action=action,
                path=path,
                stat_only=stat_only,
                include_untracked=include_untracked,
            )
            return True, data
        except FileNotFoundError:
            return False, {}
    executor = persistent_sandbox_pool.get_executor(sandbox_key)
    container_name = str(getattr(executor, "container_name", "") or "") if executor else ""
    if not container_name:
        return False, {}
    docker_bin = getattr(executor, "docker_bin", None) or shutil.which("docker")
    if not docker_bin:
        return False, {}
    data = inspect_container_coding_diff(
        docker_bin,
        container_name,
        env=getattr(executor, "docker_env", None),
        action=action,
        path=path,
        stat_only=stat_only,
        include_untracked=include_untracked,
    )
    return True, data


@router.get(
    "/bots/{bot_id}/sandbox/coding/diff",
    dependencies=[Depends(require_bot_access)],
)
def get_sandbox_coding_diff(
    bot_id: str,
    path: str = Query(default=""),
    stat_only: bool = Query(default=False),
    include_untracked: bool = Query(default=True),
    user: CurrentUser = Depends(current_user),
):
    """Non-blocking inspection of /work/repo git status & unified diff without spawning a container."""
    empty: dict[str, Any] = {
        "success": True,
        "container_active": False,
        "is_git_repo": False,
        "branch": "",
        "head_short": "",
        "clean": True,
        "staged": [],
        "modified": [],
        "untracked": [],
        "deleted": [],
        "files_changed": [],
        "stats": "",
        "diff": "",
        "truncated": False,
    }
    try:
        active, data = _fetch_coding_diff_for_bot(
            bot_id,
            user,
            action="diff",
            path=path,
            stat_only=stat_only,
            include_untracked=include_untracked,
        )
    except Exception as exc:
        logger.debug("Sandbox coding diff skipped (%s): %s", bot_id, exc)
        return empty
    if not active:
        return empty
    return {
        "success": True,
        "container_active": True,
        "is_git_repo": bool(data.get("is_git_repo")),
        "branch": str(data.get("branch") or ""),
        "head_short": str(data.get("head_short") or ""),
        "clean": bool(data.get("clean", not data.get("files_changed"))),
        "staged": list(data.get("staged") or []),
        "modified": list(data.get("modified") or []),
        "untracked": list(data.get("untracked") or []),
        "deleted": list(data.get("deleted") or []),
        "files_changed": list(data.get("files_changed") or []),
        "stats": str(data.get("stats") or ""),
        "diff": str(data.get("diff") or ""),
        "truncated": bool(data.get("truncated")),
        "note": str(data.get("note") or ""),
    }


@router.post(
    "/bots/{bot_id}/sandbox/coding/export-patch",
    dependencies=[Depends(require_bot_access)],
)
def export_sandbox_coding_patch(
    bot_id: str,
    payload: CodingExportPatchPayload | None = None,
    user: CurrentUser = Depends(current_user),
):
    """Export unified .patch text from active container /work/repo (operator-only)."""
    if _is_forced_read_only(user, bot_id):
        raise HTTPException(status_code=403, detail="当前处于只读安全模式，禁止导出代码补丁")
    body = payload or CodingExportPatchPayload()
    try:
        active, data = _fetch_coding_diff_for_bot(
            bot_id,
            user,
            action="export_patch",
            include_untracked=bool(body.include_untracked),
        )
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"导出代码补丁失败: {exc}") from exc
    if not active:
        raise HTTPException(status_code=404, detail="沙箱容器尚未启动或已回收")
    patch_text = str(data.get("patch_text") or data.get("diff") or "")
    if not patch_text.strip():
        raise HTTPException(status_code=400, detail="当前 /work/repo 没有可导出的代码变更")
    raw_name = os.path.basename(str(body.patch_name or "").replace("\\", "/")).strip()
    if not raw_name:
        raw_name = f"{bot_id}-changes.patch"
    if not raw_name.lower().endswith(".patch"):
        raw_name = f"{raw_name}.patch"
    size_bytes = len(patch_text.encode("utf-8"))
    _append_audit(
        action="agent.sandbox.coding_export_patch",
        bot_id=bot_id,
        user=user,
        metadata={
            "filename": raw_name,
            "size_bytes": size_bytes,
            "files_count": len(data.get("files_changed") or []),
        },
    )
    return {
        "success": True,
        "filename": raw_name,
        "patch_text": patch_text,
        "files_changed": list(data.get("files_changed") or []),
        "stats": str(data.get("stats") or ""),
        "size_bytes": size_bytes,
        "truncated": bool(data.get("truncated")),
    }


__all__ = ["router"]
