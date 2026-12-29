"""Remote HTTP & WebSocket gateway for stateless multi-instance isolated browser sessions & noVNC."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import posixpath
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from typing import Any

import httpx2
import websockets
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from core.agent.sandbox.container_runtime import BrowserContainerConfig, load_browser_container_config
from core.agent.sandbox.protocol import SandboxUnavailableError
from .live_registry import BrowserLiveRegistry
from .policy import BrowserAccessError, BrowserPolicy
from .rfb import (
    HTML_EXTENSIONS,
    MAX_NOVNC_ASSET_BYTES,
    NOVNC_ASSET_CONTENT_TYPES,
    RfbClientFramer,
    safe_novnc_asset_path,
)
from .session import (
    BrowserSessionManager,
    DEFAULT_BROWSER_IDLE_TTL_SECONDS,
    PersistentBrowserSessionPool,
)

logger = logging.getLogger("tim.agent.browser.gateway")


def _is_bearer_authorized(headers: Mapping[str, str], auth_token: str | None) -> bool:
    if not auth_token:
        return True
    header = headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return False
    provided = header[7:].strip()
    return hmac.compare_digest(provided, auth_token)


class _AcquirePayload(BaseModel):
    bot_id: str = Field(min_length=1, max_length=128)
    owner_subject: str = Field(default="local", max_length=256)
    issuer: str = Field(default="", max_length=256)
    tenant_id: str = Field(default="", max_length=256)
    policy: dict[str, Any] = Field(default_factory=dict)
    container_overrides: dict[str, Any] = Field(default_factory=dict)
    idle_ttl_seconds: float | None = None
    allow_proxy_fake_ip: bool = False
    start_live_desktop: bool = False
    initial_url: str = ""
    takeover: bool = False
    shard_tag: str = Field(default="", max_length=16)


class _RpcPayload(BaseModel):
    bot_id: str = Field(min_length=1, max_length=128)
    owner_subject: str = Field(default="local", max_length=256)
    issuer: str = Field(default="", max_length=256)
    tenant_id: str = Field(default="", max_length=256)
    action: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)


class _OwnerPayload(BaseModel):
    bot_id: str = Field(min_length=1, max_length=128)
    owner_subject: str = Field(default="local", max_length=256)
    issuer: str = Field(default="", max_length=256)
    tenant_id: str = Field(default="", max_length=256)


class _TakeoverPayload(_OwnerPayload):
    active: bool


def _build_container_config(overrides: dict[str, Any]) -> BrowserContainerConfig:
    bcfg = load_browser_container_config()
    updates: dict[str, Any] = {}
    if "enable_live_desktop" in overrides and overrides["enable_live_desktop"] is not None:
        updates["enable_live_desktop"] = bool(overrides["enable_live_desktop"])
    if overrides.get("timezone"):
        updates["timezone"] = str(overrides["timezone"]).strip()[:64]
    if "warm_pool_size" in overrides and overrides["warm_pool_size"] is not None:
        try:
            updates["warm_pool_size"] = max(0, min(8, int(overrides["warm_pool_size"])))
        except (TypeError, ValueError):
            pass
    return replace(bcfg, **updates) if updates else bcfg


def _sanitize_shard_tag(raw: str | None) -> str:
    clean = str(raw or "").strip().lower()
    if len(clean) == 8 and all(ch in "0123456789abcdef" for ch in clean):
        return clean
    return ""


def _error_response(status_code: int, error_type: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "error_type": error_type, "detail": str(detail)},
    )


def create_browser_gateway_router(
    *,
    auth_token: str | None = None,
    pool: PersistentBrowserSessionPool | None = None,
    live_registry: BrowserLiveRegistry | None = None,
    session_factory: Callable[..., BrowserSessionManager] | None = None,
    novnc_http_client_factory: Callable[[], Any] | None = None,
    novnc_ws_connector: Callable[..., Any] | None = None,
    quarantine_root: str | None = None,
) -> APIRouter:
    """Create the /v1/browser router for mounting on nova_sandbox_gateway or a dedicated app."""
    registry = live_registry if live_registry is not None else BrowserLiveRegistry()
    session_pool = pool if pool is not None else PersistentBrowserSessionPool(live_registry=registry)
    eff_quarantine_root = quarantine_root or os.path.join(tempfile.gettempdir(), "nova-browser-gw-quarantine")
    router = APIRouter(prefix="/v1/browser", tags=["browser-gateway"])

    def _check_http_auth(headers: Mapping[str, str]) -> None:
        if not _is_bearer_authorized(headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")

    def _make_session(
        *,
        policy: BrowserPolicy,
        container_config: BrowserContainerConfig,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
        idle_ttl_seconds: float,
        allow_proxy_fake_ip: bool,
        session_id: str | None,
    ) -> BrowserSessionManager:
        qdir = os.path.join(eff_quarantine_root, bot_id)
        if session_factory is not None:
            return session_factory(
                policy=policy,
                quarantine_dir=qdir,
                container_config=container_config,
                allow_proxy_fake_ip=allow_proxy_fake_ip,
                bot_id=bot_id,
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
                persist_across_turns=True,
                idle_ttl_seconds=idle_ttl_seconds,
                live_registry=registry,
                session_pool=session_pool,
                session_id=session_id,
            )
        return BrowserSessionManager(
            policy,
            quarantine_dir=qdir,
            container_config=container_config,
            generated_files=None,
            allow_proxy_fake_ip=allow_proxy_fake_ip,
            bot_id=bot_id,
            owner_subject=owner_subject,
            issuer=issuer,
            tenant_id=tenant_id,
            persist_across_turns=True,
            idle_ttl_seconds=idle_ttl_seconds,
            live_registry=registry,
            session_pool=session_pool,
            session_id=session_id,
        )

    @router.get("/healthz")
    def browser_healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "active_sessions": int(session_pool.stats()["active_sessions"]),
        }

    @router.post("/sessions/acquire")
    def acquire_browser_session(payload: _AcquirePayload, request: Request):
        _check_http_auth(request.headers)
        try:
            policy = BrowserPolicy.model_validate(payload.policy or {})
        except Exception as exc:
            return _error_response(400, "BrowserAccessError", f"无效的浏览器策略: {exc}")
        bcfg = _build_container_config(payload.container_overrides or {})
        eff_ttl = float(
            payload.idle_ttl_seconds
            if payload.idle_ttl_seconds and payload.idle_ttl_seconds > 0
            else max(policy.max_session_seconds, DEFAULT_BROWSER_IDLE_TTL_SECONDS)
        )
        shard = _sanitize_shard_tag(payload.shard_tag)
        desired_sid = f"bsess_{shard}_{uuid.uuid4().hex[:12]}" if shard else None
        key = (payload.issuer, payload.tenant_id, payload.owner_subject, payload.bot_id)
        try:
            session = session_pool.acquire_or_create(
                key,
                policy=policy,
                container_config=bcfg,
                factory=lambda: _make_session(
                    policy=policy,
                    container_config=bcfg,
                    bot_id=payload.bot_id,
                    owner_subject=payload.owner_subject,
                    issuer=payload.issuer,
                    tenant_id=payload.tenant_id,
                    idle_ttl_seconds=eff_ttl,
                    allow_proxy_fake_ip=payload.allow_proxy_fake_ip,
                    session_id=desired_sid,
                ),
                idle_ttl_seconds=eff_ttl,
            )
            session.allow_proxy_fake_ip = bool(payload.allow_proxy_fake_ip)
            if payload.start_live_desktop:
                session.start_live_desktop(initial_url=(payload.initial_url or "").strip())
                if payload.takeover:
                    registry.set_takeover(
                        session.session_id,
                        True,
                        bot_id=payload.bot_id,
                        owner_subject=payload.owner_subject,
                        issuer=payload.issuer,
                        tenant_id=payload.tenant_id,
                    )
        except BrowserAccessError as exc:
            return _error_response(400, "BrowserAccessError", str(exc))
        except SandboxUnavailableError as exc:
            return _error_response(503, "SandboxUnavailableError", str(exc))

        live = registry.get_for_owner(
            session.session_id,
            bot_id=payload.bot_id,
            owner_subject=payload.owner_subject,
            issuer=payload.issuer,
            tenant_id=payload.tenant_id,
        )
        return {
            "active": True,
            "session_id": session.session_id,
            "live_desktop_ready": bool(session.live_desktop_ready),
            "takeover_active": bool(live.takeover_active if live else False),
            "url": live.current_url if live else "",
            "title": live.current_title if live else "",
            "idle_remaining_seconds": session_pool.get_idle_remaining_seconds(session.session_id),
            "audit_delta": session.consume_audit_delta(),
        }

    @router.post("/sessions/{session_id}/rpc")
    def browser_session_rpc(session_id: str, payload: _RpcPayload, request: Request):
        _check_http_auth(request.headers)
        session = session_pool.get_by_session_id(
            session_id,
            bot_id=payload.bot_id,
            owner_subject=payload.owner_subject,
            issuer=payload.issuer,
            tenant_id=payload.tenant_id,
        )
        if session is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        action = payload.action.strip()
        params = payload.params or {}
        try:
            if action == "open_url":
                data = session.open_url(str(params.get("url") or ""))
            elif action == "snapshot":
                data = session.snapshot(max_chars=int(params.get("max_chars") or 12000))
            elif action == "inspect_element":
                data = session.inspect_element(str(params.get("ref") or ""))
            elif action == "screenshot_raw":
                raw = session._call(
                    "screenshot",
                    {
                        "full_page": bool(params.get("full_page", False)),
                        "highlight_ref": params.get("highlight_ref"),
                    },
                )
                url = str(raw.get("url") or "")
                title = str(raw.get("title") or "")
                data = {
                    "url": url,
                    "title": title,
                    "content_b64": str(raw.get("content_b64") or ""),
                    **session._live_meta(url, title),
                }
            elif action == "click":
                data = session.click(str(params.get("ref") or ""))
            elif action == "type_text":
                data = session.type_text(
                    str(params.get("ref") or ""),
                    str(params.get("text") or ""),
                    submit=bool(params.get("submit", False)),
                )
            elif action == "press_key":
                data = session.press_key(
                    str(params.get("key") or ""),
                    ref=params.get("ref"),
                )
            elif action == "scroll":
                data = session.scroll(
                    direction=str(params.get("direction") or "down"),
                    amount=int(params.get("amount") or 600),
                    ref=params.get("ref"),
                )
            elif action == "hover":
                data = session.hover(str(params.get("ref") or ""))
            elif action == "select":
                data = session.select_option(
                    str(params.get("ref") or ""),
                    params.get("values") or [],
                )
            elif action == "navigate_history":
                data = session.navigate_history(str(params.get("action") or ""))
            elif action == "tabs":
                raw_tid = params.get("tab_id")
                data = session.manage_tabs(
                    str(params.get("action") or "list"),
                    scope=str(params.get("scope") or "task"),
                    tab_id=int(raw_tid) if raw_tid is not None else None,
                    url=str(params.get("url") or ""),
                    reason=str(params.get("reason") or ""),
                )
            elif action == "download_raw":
                raw = session._call(
                    "download",
                    {
                        "ref": str(params.get("ref") or "").strip(),
                        "max_bytes": session.policy.max_download_bytes,
                    },
                )
                data = {
                    "filename": str(raw.get("filename") or "download.bin"),
                    "source_url": str(raw.get("source_url") or ""),
                    "content_b64": str(raw.get("content_b64") or ""),
                }
            elif action == "console_logs":
                data = session.get_console_logs(
                    level=str(params.get("level") or "all"),
                    limit=int(params.get("limit") or 50),
                    clear=bool(params.get("clear", False)),
                )
            elif action == "network_logs":
                data = session.get_network_logs(
                    status=str(params.get("status") or "all"),
                    url_contains=str(params.get("url_contains") or ""),
                    resource_type=str(params.get("resource_type") or ""),
                    limit=int(params.get("limit") or 50),
                    clear=bool(params.get("clear", False)),
                )
            elif action == "set_waiting_for_help":
                session.set_waiting_for_help(bool(params.get("waiting", False)))
                data = {"waiting": bool(params.get("waiting", False))}
            elif action == "release_takeover":
                session.release_takeover_if_active()
                data = {"released": True}
            elif action == "touch":
                session.touch()
                data = {"touched": True}
            elif action == "detach_turn":
                session.detach_turn()
                data = {"detached": True}
            else:
                return _error_response(400, "BrowserAccessError", f"不支持的远程浏览器操作: {action}")
        except BrowserAccessError as exc:
            return _error_response(400, "BrowserAccessError", str(exc))
        except SandboxUnavailableError as exc:
            return _error_response(503, "SandboxUnavailableError", str(exc))

        return {
            "ok": True,
            "session_id": session.session_id,
            "live_desktop_ready": bool(session.live_desktop_ready),
            "data": data,
            "audit_delta": session.consume_audit_delta(),
        }

    @router.get("/sessions/status")
    def get_browser_session_status(
        request: Request,
        bot_id: str = Query(..., min_length=1, max_length=128),
        owner_subject: str = Query(default="local", max_length=256),
        issuer: str = Query(default="", max_length=256),
        tenant_id: str = Query(default="", max_length=256),
    ) -> dict[str, Any]:
        _check_http_auth(request.headers)
        live = registry.get_for_bot(
            bot_id,
            owner_subject=owner_subject,
            issuer=issuer,
            tenant_id=tenant_id,
        )
        if live is None:
            return {
                "active": False,
                "session_id": "",
                "takeover_active": False,
                "url": "",
                "title": "",
                "idle_remaining_seconds": None,
            }
        if session_pool.is_session_alive(live.session_id) is False:
            registry.unregister(live.session_id)
            return {
                "active": False,
                "session_id": "",
                "takeover_active": False,
                "url": "",
                "title": "",
                "idle_remaining_seconds": None,
            }
        return {
            "active": True,
            "session_id": live.session_id,
            "takeover_active": bool(live.takeover_active),
            "url": live.current_url,
            "title": live.current_title,
            "idle_remaining_seconds": session_pool.get_idle_remaining_seconds(live.session_id),
        }

    @router.post("/sessions/{session_id}/ticket")
    def issue_browser_ticket(session_id: str, payload: _OwnerPayload, request: Request) -> dict[str, Any]:
        _check_http_auth(request.headers)
        live = registry.get_for_owner(
            session_id,
            bot_id=payload.bot_id,
            owner_subject=payload.owner_subject,
            issuer=payload.issuer,
            tenant_id=payload.tenant_id,
        )
        if live is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        if session_pool.is_session_alive(live.session_id) is False:
            registry.unregister(live.session_id)
            raise HTTPException(status_code=404, detail="当前浏览会话容器已退出或销毁")
        session_pool.touch_by_session_id(live.session_id)
        ticket = registry.issue_ticket(
            session_id,
            bot_id=payload.bot_id,
            owner_subject=payload.owner_subject,
            issuer=payload.issuer,
            tenant_id=payload.tenant_id,
            ttl_seconds=300,
        )
        if not ticket:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        return {
            "ticket": ticket,
            "session_id": live.session_id,
            "vnc_password": live.vnc_password,
            "takeover_active": bool(live.takeover_active),
            "url": live.current_url,
            "title": live.current_title,
        }

    @router.post("/sessions/{session_id}/takeover")
    def toggle_browser_takeover(session_id: str, payload: _TakeoverPayload, request: Request) -> dict[str, Any]:
        _check_http_auth(request.headers)
        live = registry.set_takeover(
            session_id,
            bool(payload.active),
            bot_id=payload.bot_id,
            owner_subject=payload.owner_subject,
            issuer=payload.issuer,
            tenant_id=payload.tenant_id,
        )
        if live is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        if session_pool.is_session_alive(live.session_id) is False:
            registry.unregister(live.session_id)
            raise HTTPException(status_code=404, detail="当前浏览会话容器已退出或销毁")
        session_pool.touch_by_session_id(live.session_id)
        return {
            "active": True,
            "session_id": live.session_id,
            "takeover_active": bool(live.takeover_active),
            "url": live.current_url,
            "title": live.current_title,
        }

    @router.post("/sessions/{session_id}/restart")
    def restart_browser_window(session_id: str, payload: _OwnerPayload, request: Request) -> dict[str, Any]:
        _check_http_auth(request.headers)
        live = registry.get_for_owner(
            session_id,
            bot_id=payload.bot_id,
            owner_subject=payload.owner_subject,
            issuer=payload.issuer,
            tenant_id=payload.tenant_id,
        )
        if live is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        if session_pool.is_session_alive(live.session_id) is False:
            registry.unregister(live.session_id)
            raise HTTPException(status_code=404, detail="当前浏览会话容器已退出或销毁")
        try:
            result = session_pool.restart_by_session_id(
                live.session_id,
                bot_id=payload.bot_id,
                owner_subject=payload.owner_subject,
                issuer=payload.issuer,
                tenant_id=payload.tenant_id,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"重启浏览器窗口失败: {exc}") from exc
        if result is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        return {"success": True, "session_id": live.session_id, **result}

    @router.delete("/sessions/{session_id}")
    def delete_browser_session(
        session_id: str,
        request: Request,
        bot_id: str = Query(..., min_length=1, max_length=128),
        owner_subject: str = Query(default="local", max_length=256),
        issuer: str = Query(default="", max_length=256),
        tenant_id: str = Query(default="", max_length=256),
    ) -> dict[str, Any]:
        _check_http_auth(request.headers)
        closed = session_pool.close_by_session_id(
            session_id,
            bot_id=bot_id,
            owner_subject=owner_subject,
            issuer=issuer,
            tenant_id=tenant_id,
        )
        if not closed:
            live = registry.get_for_owner(
                session_id,
                bot_id=bot_id,
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
            )
            if live is not None:
                registry.unregister(session_id)
                closed = True
        return {"closed": bool(closed), "session_id": session_id}

    @router.delete("/sessions")
    def delete_browser_sessions_bulk(
        request: Request,
        bot_id: str | None = Query(default=None, max_length=128),
        owner_subject: str | None = Query(default=None, max_length=256),
        issuer: str | None = Query(default=None, max_length=256),
        tenant_id: str | None = Query(default=None, max_length=256),
    ) -> dict[str, Any]:
        _check_http_auth(request.headers)
        if bot_id:
            count = session_pool.close_for_bot(
                bot_id,
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
            )
        else:
            count = session_pool.close_all(issuer=issuer, tenant_id=tenant_id)
        return {"ok": True, "closed_count": int(count)}

    @router.get("/sessions/{session_id}/novnc/{asset_path:path}")
    def proxy_gateway_novnc_asset(
        session_id: str,
        asset_path: str,
        request: Request,
        bot_id: str = Query(..., min_length=1, max_length=128),
        ticket: str | None = Query(default=None),
    ) -> Response:
        _check_http_auth(request.headers)
        try:
            safe_path = safe_novnc_asset_path(asset_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        ext = posixpath.splitext(safe_path)[1].lower()
        media_type = NOVNC_ASSET_CONTENT_TYPES.get(ext)
        if media_type is None:
            raise HTTPException(status_code=403, detail="不允许访问的 noVNC 资源类型")

        raw_ticket = (ticket or "").strip()
        if ext in HTML_EXTENSIONS or raw_ticket:
            live = registry.validate_ticket(raw_ticket, session_id=session_id, bot_id=bot_id)
        else:
            candidate = registry.get(session_id)
            live = candidate if (candidate is not None and candidate.bot_id == bot_id) else None
        if live is None:
            raise HTTPException(status_code=401, detail="浏览桌面会话凭证无效或已过期")

        upstream_url = f"http://{live.upstream_host}:{live.upstream_port}/{safe_path}"
        chunks: list[bytes] = []
        total = 0
        try:
            client_cm = (
                novnc_http_client_factory()
                if novnc_http_client_factory is not None
                else httpx2.Client(timeout=5.0, trust_env=False)
            )
            with client_cm as client:
                with client.stream("GET", upstream_url) as upstream_resp:
                    status_code = upstream_resp.status_code
                    for chunk in upstream_resp.iter_bytes():
                        total += len(chunk)
                        if total > MAX_NOVNC_ASSET_BYTES:
                            raise HTTPException(status_code=502, detail="noVNC 静态资源超出大小上限")
                        chunks.append(chunk)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"无法连接浏览器桌面服务: {exc}") from exc

        return Response(
            content=b"".join(chunks),
            status_code=status_code,
            media_type=media_type.split(";", 1)[0].strip(),
            headers={"Content-Type": media_type, "Cache-Control": "no-store"},
        )

    @router.websocket("/sessions/{session_id}/websockify")
    async def proxy_gateway_novnc_websocket(websocket: WebSocket, session_id: str) -> None:
        if not _is_bearer_authorized(websocket.headers, auth_token):
            await websocket.close(code=1008, reason="Unauthorized")
            return
        bot_id = (websocket.query_params.get("bot_id") or "").strip()
        raw_ticket = (websocket.query_params.get("ticket") or "").strip()
        live = registry.validate_ticket(raw_ticket, session_id=session_id, bot_id=bot_id)
        if live is None:
            await websocket.close(code=4401)
            return

        requested_protocols = websocket.headers.get("sec-websocket-protocol", "")
        subprotocol = "binary" if "binary" in [p.strip().lower() for p in requested_protocols.split(",")] else None
        await websocket.accept(subprotocol=subprotocol)

        upstream_url = f"ws://{live.upstream_host}:{live.upstream_port}/websockify"
        try:
            conn_cm = (
                novnc_ws_connector(upstream_url)
                if novnc_ws_connector is not None
                else websockets.connect(
                    upstream_url,
                    subprotocols=["binary"],
                    max_size=16 * 1024 * 1024,
                    open_timeout=5.0,
                )
            )
            async with conn_cm as upstream:
                async def _upstream_to_client() -> None:
                    async for msg in upstream:
                        if isinstance(msg, (bytes, bytearray)):
                            await websocket.send_bytes(bytes(msg))
                        else:
                            await websocket.send_text(str(msg))

                async def _client_to_upstream() -> None:
                    framer = RfbClientFramer()
                    last_touch = time.monotonic()
                    while True:
                        packet = await websocket.receive()
                        if packet.get("type") == "websocket.disconnect":
                            break
                        raw = packet.get("bytes")
                        if raw is None:
                            text = packet.get("text")
                            if text is not None and live.takeover_active:
                                await upstream.send(text)
                            continue
                        allow_input = bool(live.takeover_active)
                        frames, violation, saw_input = framer.feed(raw, allow_input=allow_input)
                        if violation:
                            await websocket.close(code=4403)
                            break
                        for frame in frames:
                            await upstream.send(frame)
                        if allow_input and saw_input:
                            now = time.monotonic()
                            if now - last_touch >= 15.0:
                                last_touch = now
                                session_pool.touch_by_session_id(session_id)

                task_up = asyncio.create_task(_upstream_to_client())
                task_down = asyncio.create_task(_client_to_upstream())
                _done, pending = await asyncio.wait(
                    {task_up, task_down},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.debug("Gateway noVNC websocket proxy closed (%s): %s", session_id, exc)
        finally:
            with suppress(Exception):
                await websocket.close()

    return router


def create_browser_gateway_app(
    *,
    auth_token: str | None = None,
    pool: PersistentBrowserSessionPool | None = None,
    live_registry: BrowserLiveRegistry | None = None,
    session_factory: Callable[..., BrowserSessionManager] | None = None,
    novnc_http_client_factory: Callable[[], Any] | None = None,
    novnc_ws_connector: Callable[..., Any] | None = None,
) -> FastAPI:
    """Create a standalone FastAPI app hosting the remote browser gateway."""
    registry = live_registry if live_registry is not None else BrowserLiveRegistry()
    session_pool = pool if pool is not None else PersistentBrowserSessionPool(live_registry=registry)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            session_pool.close_all()

    app = FastAPI(title="Nova Studio Browser Gateway", version="1.0.0", lifespan=lifespan)
    app.include_router(
        create_browser_gateway_router(
            auth_token=auth_token,
            pool=session_pool,
            live_registry=registry,
            session_factory=session_factory,
            novnc_http_client_factory=novnc_http_client_factory,
            novnc_ws_connector=novnc_ws_connector,
        )
    )
    return app


__all__ = [
    "create_browser_gateway_app",
    "create_browser_gateway_router",
]
