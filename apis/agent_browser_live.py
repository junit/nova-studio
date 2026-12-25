"""Authenticated host-side noVNC HTTP & WebSocket RFB proxy with server-enforced takeover lock."""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import struct
import time
from contextlib import suppress
from urllib.parse import quote, urlsplit

import httpx2
import websockets
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel

from core.agent.browser.live_registry import browser_live_registry
from core.agent.browser.policy import BrowserAccessError
from core.agent.browser.quarantine import build_clamav_scanner
from core.agent.browser.session import (
    BrowserSessionManager,
    DEFAULT_BROWSER_IDLE_TTL_SECONDS,
    persistent_browser_sessions,
)
from core.agent.capabilities import _scope_capability_snapshot_for_bot, load_capability_snapshot
from core.agent.sandbox.protocol import SandboxUnavailableError
from core.agent.sandbox.settings import effective_browser_container_config, resolve_effective_browser_idle_ttl
from core.auth import CurrentUser, current_user
from core.network_settings import proxy_fake_ip_allowed

from . import agent_dependencies
from .agent_dependencies import require_bot_access

logger = logging.getLogger("tim.agent.browser.live")

router = APIRouter()

COOKIE_NAME = "nova_browser_live_ticket"
MAX_NOVNC_ASSET_BYTES = 2 * 1024 * 1024
MAX_RFB_BUFFER_BYTES = 2 * 1024 * 1024
MAX_RFB_CUT_TEXT_BYTES = 1024 * 1024

_NOVNC_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}

_HTML_EXTENSIONS = frozenset({".html"})
_BLOCKED_WHEN_READ_ONLY_TYPES = frozenset({4, 5, 6, 251, 255})


class TakeoverPayload(BaseModel):
    active: bool


class StartLiveBrowserPayload(BaseModel):
    url: str = ""
    takeover: bool = True


def _is_https_request(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if forwarded:
        return forwarded == "https"
    return request.url.scheme.lower() == "https"


def _request_origin_parts(request_or_ws: Request | WebSocket) -> tuple[str, str]:
    forwarded_proto = (request_or_ws.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto or request_or_ws.url.scheme.lower()
    if scheme == "wss":
        scheme = "https"
    elif scheme == "ws":
        scheme = "http"
    host = (
        request_or_ws.headers.get("x-forwarded-host")
        or request_or_ws.headers.get("host")
        or request_or_ws.url.netloc
        or ""
    ).split(",", 1)[0].strip().lower()
    return scheme, host


def _allowed_ws_origins(websocket: WebSocket) -> set[str]:
    scheme, host = _request_origin_parts(websocket)
    allowed: set[str] = set()
    if scheme and host:
        allowed.add(f"{scheme}://{host}")
    raw = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    for item in raw.split(","):
        val = item.strip().rstrip("/").lower()
        if val:
            allowed.add(val)
    return allowed


def _is_ws_origin_allowed(websocket: WebSocket, *, has_query_ticket: bool) -> bool:
    origin = (websocket.headers.get("origin") or "").strip()
    if not origin:
        return True
    normalized = origin.rstrip("/").lower()
    # Opaque-origin <iframe sandbox="allow-scripts"> sends Origin: null.
    # Permit it ONLY when the caller presented an explicit query ticket.
    if normalized == "null":
        return has_query_ticket
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return f"{parsed.scheme}://{parsed.netloc}" in _allowed_ws_origins(websocket)


class _RfbClientFramer:
    """Stateful RFB 3.x client-to-server byte-stream framer enforcing read-only mode."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._state = "version"

    def feed(self, chunk: bytes, *, allow_input: bool) -> tuple[list[bytes], bool, bool]:
        """Feed client bytes and return (frames_to_forward, protocol_violation, saw_input)."""
        if not chunk:
            return [], False, False
        if len(self._buf) + len(chunk) > MAX_RFB_BUFFER_BYTES:
            return [], True, False
        self._buf.extend(chunk)
        out: list[bytes] = []
        saw_input = False

        while self._buf:
            if self._state == "version":
                if len(self._buf) < 12:
                    break
                frame = bytes(self._buf[:12])
                if not frame.startswith(b"RFB "):
                    return [], True, False
                del self._buf[:12]
                out.append(frame)
                self._state = "security_choice"
                continue

            if self._state == "security_choice":
                sec_type = self._buf[0]
                del self._buf[:1]
                out.append(bytes([sec_type]))
                if sec_type == 1:
                    self._state = "client_init"
                elif sec_type == 2:
                    self._state = "vnc_auth"
                else:
                    if not allow_input:
                        return [], True, False
                    self._state = "passthrough"
                continue

            if self._state == "vnc_auth":
                if len(self._buf) < 16:
                    break
                frame = bytes(self._buf[:16])
                del self._buf[:16]
                out.append(frame)
                self._state = "client_init"
                continue

            if self._state == "client_init":
                frame = bytes(self._buf[:1])
                del self._buf[:1]
                out.append(frame)
                self._state = "normal"
                continue

            if self._state == "passthrough":
                if not allow_input:
                    return [], True, False
                out.append(bytes(self._buf))
                self._buf.clear()
                saw_input = True
                break

            # Normal RFB client-to-server message loop
            msg_type = self._buf[0]
            msg_len: int | None
            if msg_type == 0:
                msg_len = 20  # SetPixelFormat
            elif msg_type == 2:
                if len(self._buf) < 4:
                    break
                num_encodings = struct.unpack_from("!H", self._buf, 2)[0]
                if num_encodings > 512:
                    return [], True, False
                msg_len = 4 + 4 * num_encodings  # SetEncodings
            elif msg_type == 3:
                msg_len = 10  # FramebufferUpdateRequest
            elif msg_type == 4:
                msg_len = 8  # KeyEvent
            elif msg_type == 5:
                msg_len = 6  # PointerEvent
            elif msg_type == 6:
                if len(self._buf) < 8:
                    break
                raw_len = struct.unpack_from("!i", self._buf, 4)[0]
                # Extended Clipboard (TigerVNC / noVNC) uses negative signed int32 length;
                # payload size is abs(raw_len) bytes.
                text_len = -raw_len if raw_len < 0 else raw_len
                if text_len > MAX_RFB_CUT_TEXT_BYTES:
                    return [], True, False
                msg_len = 8 + text_len  # ClientCutText / Extended ClientCutText
            elif msg_type == 150:
                msg_len = 10  # EnableContinuousUpdates
            elif msg_type == 248:
                if len(self._buf) < 9:
                    break
                fence_len = self._buf[8]
                msg_len = 9 + fence_len  # Client Fence
            elif msg_type == 251:
                if len(self._buf) < 8:
                    break
                num_screens = self._buf[7]
                msg_len = 8 + 16 * num_screens  # SetDesktopSize
            elif msg_type == 255:
                if len(self._buf) < 2:
                    break
                sub_type = self._buf[1]
                if sub_type == 0:
                    msg_len = 12  # QEMU ExtendedKeyEvent
                elif allow_input:
                    out.append(bytes(self._buf))
                    self._buf.clear()
                    saw_input = True
                    break
                else:
                    return [], True, False
            else:
                if allow_input:
                    # During active takeover, forward unrecognized extension frames.
                    out.append(bytes(self._buf))
                    self._buf.clear()
                    saw_input = True
                    break
                # Fail-closed on unknown/malformed RFB opcodes while read-only.
                return [], True, False

            if len(self._buf) < msg_len:
                break
            frame = bytes(self._buf[:msg_len])
            del self._buf[:msg_len]
            if not allow_input and msg_type in _BLOCKED_WHEN_READ_ONLY_TYPES:
                continue
            if msg_type in {4, 5, 6, 255}:
                saw_input = True
            out.append(frame)

        return out, False, saw_input


def _safe_asset_path(raw_path: str) -> str:
    value = str(raw_path or "").strip()
    if not value or "\x00" in value or value.startswith("/"):
        return "vnc_lite.html"
    normalized = posixpath.normpath(value)
    if normalized.startswith("..") or "/../" in f"/{normalized}/":
        raise HTTPException(status_code=400, detail="非法的静态资源路径")
    return normalized


@router.get("/bots/{bot_id}/browser/live", dependencies=[Depends(require_bot_access)])
def get_live_browser_status(
    bot_id: str,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """查询当前用户在指定智能体下是否存在活跃的可视浏览器桌面会话。"""
    response.headers["Cache-Control"] = "no-store"
    session = browser_live_registry.get_for_bot(
        bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if session is None:
        return {
            "active": False,
            "session_id": "",
            "takeover_active": False,
            "url": "",
            "title": "",
            "idle_remaining_seconds": None,
        }
    if persistent_browser_sessions.is_session_alive(session.session_id) is False:
        browser_live_registry.unregister(session.session_id)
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
        "session_id": session.session_id,
        "takeover_active": bool(session.takeover_active),
        "url": session.current_url,
        "title": session.current_title,
        "idle_remaining_seconds": persistent_browser_sessions.get_idle_remaining_seconds(session.session_id),
    }


@router.post(
    "/bots/{bot_id}/browser/live/start",
    dependencies=[Depends(require_bot_access)],
)
def start_live_browser_session(
    bot_id: str,
    payload: StartLiveBrowserPayload,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """脱离对话手动启动（或复用）隔离浏览器可视桌面会话，默认进入人工操控模式。"""
    response.headers["Cache-Control"] = "no-store"
    manager = agent_dependencies.bot_manager
    bot = manager.get_bot(bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail="智能体不存在")

    snapshot = load_capability_snapshot(manager)
    scoped = _scope_capability_snapshot_for_bot(snapshot, bot)
    if not scoped.enabled("browser", "agent") or scoped.browser.mode == "disabled":
        raise HTTPException(
            status_code=400,
            detail="隔离浏览器沙箱尚未启用，请前往「系统配置 → 网络代理」开启并配置访问域名范围",
        )

    bcfg, rt = effective_browser_container_config(getattr(manager, "settings_store", None))
    if not bcfg.enable_live_desktop:
        raise HTTPException(
            status_code=400,
            detail="当前浏览器沙箱处于轻量无头模式，请在「系统配置 → 沙箱环境」切换为「完整可视桌面」后再启动",
        )

    eff_idle_ttl = resolve_effective_browser_idle_ttl(rt)
    session_ttl = (
        float(eff_idle_ttl)
        if eff_idle_ttl > 0
        else float(max(scoped.browser.max_session_seconds, DEFAULT_BROWSER_IDLE_TTL_SECONDS))
    )
    db_path = str(getattr(manager, "database_path", "") or "") or None
    allow_fake_ip = False
    with suppress(Exception):
        allow_fake_ip = bool(proxy_fake_ip_allowed(db_path))

    uploads_dir = manager._uploads_dir(bot_id)
    quarantine_dir = os.path.join(uploads_dir, ".browser_quarantine")
    scanner = build_clamav_scanner()
    policy_version = scoped.version
    audit_store = getattr(manager, "audit_store", None)

    def _audit_egress(entries: list[dict[str, object]]) -> None:
        if audit_store is None or not entries:
            return
        allowed_count = sum(1 for item in entries if item.get("allowed"))
        blocked_items = [item for item in entries if not item.get("allowed")]
        hosts = list(dict.fromkeys(str(item.get("host") or "") for item in entries if item.get("host")))[:20]
        blocked_samples = [
            {
                "host": str(item.get("host") or ""),
                "port": int(item.get("port") or 0) if item.get("port") is not None else 0,
                "reason": str(item.get("reason") or "")[:160],
            }
            for item in blocked_items[:20]
        ]
        summary = {
            "total_requests": len(entries),
            "allowed_count": allowed_count,
            "blocked_count": len(blocked_items),
            "hosts": hosts,
            "blocked_samples": blocked_samples,
            "policy_version": policy_version,
        }
        with suppress(Exception):
            audit_store.append(
                action="agent.browser.egress",
                resource_type="agent_bot",
                resource_id=bot_id,
                actor_subject=user.subject,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                outcome="SUCCESS",
                metadata=summary,
            )

    def _factory() -> BrowserSessionManager:
        return BrowserSessionManager(
            scoped.browser,
            quarantine_dir=quarantine_dir,
            container_config=bcfg,
            generated_files=None,
            scanner=scanner,
            audit_sink=_audit_egress,
            allow_proxy_fake_ip=allow_fake_ip,
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            persist_across_turns=True,
            idle_ttl_seconds=session_ttl,
        )

    session = persistent_browser_sessions.acquire_or_create(
        (user.issuer, user.tenant_id, user.subject, bot_id),
        policy=scoped.browser,
        container_config=bcfg,
        factory=_factory,
        idle_ttl_seconds=session_ttl,
    )
    session._audit_sink = _audit_egress
    session.allow_proxy_fake_ip = allow_fake_ip

    try:
        session.start_live_desktop(initial_url=(payload.url or "").strip())
    except BrowserAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if payload.takeover:
        browser_live_registry.set_takeover(
            session.session_id,
            True,
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )

    with suppress(Exception):
        agent_dependencies._write_agent_audit(
            user,
            action="agent.browser.manual_start",
            bot_id=bot_id,
            metadata={
                "session_id": session.session_id,
                "initial_url": (payload.url or "").strip()[:300],
                "takeover": bool(payload.takeover),
            },
        )

    live = browser_live_registry.get_for_owner(
        session.session_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {
        "active": True,
        "session_id": session.session_id,
        "takeover_active": bool(live.takeover_active if live else payload.takeover),
        "url": live.current_url if live else "",
        "title": live.current_title if live else "",
        "idle_remaining_seconds": persistent_browser_sessions.get_idle_remaining_seconds(session.session_id),
    }


@router.post(
    "/bots/{bot_id}/browser/live/{session_id}/ticket",
    dependencies=[Depends(require_bot_access)],
)
def issue_live_browser_ticket(
    bot_id: str,
    session_id: str,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """为活跃浏览器桌面会话签发短时单会话访问凭证（供 iframe 与 WebSocket 鉴权）。"""
    response.headers["Cache-Control"] = "no-store"
    session = browser_live_registry.get_for_owner(
        session_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if session is None:
        raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
    if persistent_browser_sessions.is_session_alive(session.session_id) is False:
        browser_live_registry.unregister(session.session_id)
        raise HTTPException(status_code=404, detail="当前浏览会话容器已退出或销毁")
    persistent_browser_sessions.touch_by_session_id(session.session_id)
    ticket = browser_live_registry.issue_ticket(
        session_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        ttl_seconds=300,
    )
    if not ticket:
        raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
    ws_path = (
        f"api/agent/bots/{quote(bot_id, safe='')}/browser/live/{quote(session_id, safe='')}/websockify"
        f"?ticket={quote(ticket, safe='')}"
    )
    viewer_url = (
        f"/api/agent/bots/{quote(bot_id, safe='')}/browser/live/{quote(session_id, safe='')}/novnc/vnc_lite.html"
        f"?ticket={quote(ticket, safe='')}&path={quote(ws_path, safe='/')}"
        f"&password={quote(session.vnc_password, safe='')}&scale=true&autoconnect=true"
    )
    return {
        "ticket": ticket,
        "session_id": session.session_id,
        "viewer_url": viewer_url,
        "takeover_active": bool(session.takeover_active),
        "url": session.current_url,
        "title": session.current_title,
    }


@router.post(
    "/bots/{bot_id}/browser/live/{session_id}/takeover",
    dependencies=[Depends(require_bot_access)],
)
def toggle_live_browser_takeover(
    bot_id: str,
    session_id: str,
    payload: TakeoverPayload,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """开启或释放人工接管操控锁：接管期间服务端放行键鼠输入并暂停 AI 浏览器工具。"""
    response.headers["Cache-Control"] = "no-store"
    session = browser_live_registry.set_takeover(
        session_id,
        bool(payload.active),
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if session is None:
        raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
    if persistent_browser_sessions.is_session_alive(session.session_id) is False:
        browser_live_registry.unregister(session.session_id)
        raise HTTPException(status_code=404, detail="当前浏览会话容器已退出或销毁")
    persistent_browser_sessions.touch_by_session_id(session.session_id)
    return {
        "active": True,
        "session_id": session.session_id,
        "takeover_active": bool(session.takeover_active),
        "url": session.current_url,
        "title": session.current_title,
    }


@router.post(
    "/bots/{bot_id}/browser/live/{session_id}/restart",
    dependencies=[Depends(require_bot_access)],
)
def restart_live_browser_window(
    bot_id: str,
    session_id: str,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """在保留容器和 VNC 连接的情况下重启内部 Chromium 窗口（解决关闭浏览器后黑屏问题）。"""
    response.headers["Cache-Control"] = "no-store"
    session = browser_live_registry.get_for_owner(
        session_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if session is None:
        raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
    if persistent_browser_sessions.is_session_alive(session.session_id) is False:
        browser_live_registry.unregister(session.session_id)
        raise HTTPException(status_code=404, detail="当前浏览会话容器已退出或销毁")
    try:
        result = persistent_browser_sessions.restart_by_session_id(
            session.session_id,
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"重启浏览器窗口失败: {exc}") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
    return {"success": True, "session_id": session.session_id, **result}


@router.delete(
    "/bots/{bot_id}/browser/live/{session_id}",
    dependencies=[Depends(require_bot_access)],
)
def close_live_browser_session(
    bot_id: str,
    session_id: str,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """主动关闭并销毁当前用户持有的隔离浏览器容器会话。"""
    response.headers["Cache-Control"] = "no-store"
    closed = persistent_browser_sessions.close_by_session_id(
        session_id,
        bot_id=bot_id,
        owner_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    if not closed:
        session = browser_live_registry.get_for_owner(
            session_id,
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
        if session is not None:
            browser_live_registry.unregister(session_id)
            closed = True
    return {"closed": bool(closed), "session_id": session_id}


def _allowed_novnc_csp_origins(request: Request) -> tuple[str, str, str]:
    """Build (origin_src, ws_src, frame_ancestors) supporting Vite dev proxy & CORS origins."""
    http_origins: list[str] = []

    def _add(origin: str) -> None:
        clean = str(origin or "").strip().rstrip("/").lower()
        if not clean:
            return
        parsed = urlsplit(clean)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            norm = f"{parsed.scheme}://{parsed.netloc}"
            if norm not in http_origins:
                http_origins.append(norm)

    scheme, host = _request_origin_parts(request)
    if scheme and host:
        _add(f"{scheme}://{host}")
    raw = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    for item in raw.split(","):
        _add(item)
    app_env = os.getenv("APP_ENV", "").strip().lower()
    if app_env not in {"prod", "production"}:
        for dev_origin in (
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ):
            _add(dev_origin)

    if not http_origins:
        return "http: https:", "ws: wss: http: https:", "'self'"

    ws_entries: list[str] = []
    for orig in http_origins:
        parsed = urlsplit(orig)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_entry = f"{ws_scheme}://{parsed.netloc}"
        if ws_entry not in ws_entries:
            ws_entries.append(ws_entry)
    origin_src = " ".join(http_origins)
    ws_src = " ".join([*ws_entries, *http_origins])
    frame_ancestors = f"'self' {origin_src}"
    return origin_src, ws_src, frame_ancestors


@router.get("/bots/{bot_id}/browser/live/{session_id}/novnc/{asset_path:path}")
def proxy_novnc_asset(
    bot_id: str,
    session_id: str,
    asset_path: str,
    request: Request,
    ticket: str | None = Query(default=None),
):
    """凭单会话短时 ticket/cookie 代理容器内 noVNC 静态资源（含严格类型白名单与 CSP）。"""
    safe_path = _safe_asset_path(asset_path)
    ext = posixpath.splitext(safe_path)[1].lower()
    media_type = _NOVNC_ASSET_CONTENT_TYPES.get(ext)
    if media_type is None:
        raise HTTPException(status_code=403, detail="不允许访问的 noVNC 资源类型")

    raw_ticket = (ticket or request.cookies.get(COOKIE_NAME) or "").strip()
    if ext in _HTML_EXTENSIONS:
        session = browser_live_registry.validate_ticket(raw_ticket, session_id=session_id, bot_id=bot_id)
    elif raw_ticket:
        session = browser_live_registry.validate_ticket(raw_ticket, session_id=session_id, bot_id=bot_id)
    else:
        # Opaque-origin <iframe sandbox="allow-scripts"> does not send cookies on static subresources.
        candidate = browser_live_registry.get(session_id)
        session = candidate if (candidate is not None and candidate.bot_id == bot_id) else None
    if session is None:
        raise HTTPException(status_code=401, detail="浏览桌面会话凭证无效或已过期")

    upstream_url = f"http://{session.upstream_host}:{session.upstream_port}/{safe_path}"
    chunks: list[bytes] = []
    total = 0
    try:
        with httpx2.Client(timeout=5.0, trust_env=False) as client:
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

    origin_src, ws_src, frame_ancestors = _allowed_novnc_csp_origins(request)
    csp = (
        f"default-src 'none'; "
        f"script-src {origin_src} 'unsafe-inline'; "
        f"style-src {origin_src} 'unsafe-inline'; "
        f"img-src {origin_src} data: blob:; "
        f"font-src {origin_src} data:; "
        f"connect-src {ws_src}; "
        f"base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors {frame_ancestors}"
    )
    headers = {
        "Content-Type": media_type,
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": csp,
    }
    if ext not in _HTML_EXTENSIONS:
        # Required so opaque-origin <iframe sandbox="allow-scripts"> (Origin: null)
        # can import noVNC ES module sub-scripts (<script type="module" crossorigin="anonymous">).
        headers["Access-Control-Allow-Origin"] = "*"
        headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    out = Response(
        content=b"".join(chunks),
        status_code=status_code,
        media_type=media_type.split(";", 1)[0].strip(),
        headers=headers,
    )
    if ticket:
        scope_path = f"/api/agent/bots/{quote(bot_id, safe='')}/browser/live/{quote(session_id, safe='')}"
        out.set_cookie(
            key=COOKIE_NAME,
            value=raw_ticket,
            max_age=300,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
            path=scope_path,
        )
    return out


@router.websocket("/bots/{bot_id}/browser/live/{session_id}/websockify")
async def proxy_novnc_websocket(
    websocket: WebSocket,
    bot_id: str,
    session_id: str,
):
    """鉴权转发 noVNC WebSocket 流量，未开启接管时在服务端按 RFB 帧边界阻断键鼠与剪贴板事件。"""
    query_ticket = (websocket.query_params.get("ticket") or "").strip()
    if not _is_ws_origin_allowed(websocket, has_query_ticket=bool(query_ticket)):
        await websocket.close(code=4403)
        return

    raw_ticket = (query_ticket or websocket.cookies.get(COOKIE_NAME) or "").strip()
    session = browser_live_registry.validate_ticket(raw_ticket, session_id=session_id, bot_id=bot_id)
    if session is None:
        await websocket.close(code=4401)
        return

    requested_protocols = websocket.headers.get("sec-websocket-protocol", "")
    subprotocol = "binary" if "binary" in [p.strip().lower() for p in requested_protocols.split(",")] else None
    await websocket.accept(subprotocol=subprotocol)

    upstream_url = f"ws://{session.upstream_host}:{session.upstream_port}/websockify"
    try:
        async with websockets.connect(
            upstream_url,
            subprotocols=["binary"],
            max_size=16 * 1024 * 1024,
            open_timeout=5.0,
        ) as upstream:
            async def _upstream_to_client() -> None:
                async for msg in upstream:
                    if isinstance(msg, (bytes, bytearray)):
                        await websocket.send_bytes(bytes(msg))
                    else:
                        await websocket.send_text(str(msg))

            async def _client_to_upstream() -> None:
                framer = _RfbClientFramer()
                last_touch = time.monotonic()
                while True:
                    packet = await websocket.receive()
                    if packet.get("type") == "websocket.disconnect":
                        break
                    raw = packet.get("bytes")
                    if raw is None:
                        text = packet.get("text")
                        if text is not None and session.takeover_active:
                            await upstream.send(text)
                        continue
                    allow_input = bool(session.takeover_active)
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
                            persistent_browser_sessions.touch_by_session_id(session_id)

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
        logger.debug("noVNC websocket proxy closed (%s): %s", session_id, exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


__all__ = ["router"]
