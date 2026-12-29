"""Authenticated host-side noVNC HTTP & WebSocket RFB proxy with server-enforced takeover lock."""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import re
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
from core.agent.browser.remote_client import (
    RemoteBrowserGatewayClient,
    is_remote_browser_enabled,
)
from core.agent.browser.rfb import (
    HTML_EXTENSIONS as _HTML_EXTENSIONS,
    MAX_NOVNC_ASSET_BYTES,
    MAX_RFB_CUT_TEXT_BYTES,
    NOVNC_ASSET_CONTENT_TYPES as _NOVNC_ASSET_CONTENT_TYPES,
    RfbClientFramer as _RfbClientFramer,
    safe_novnc_asset_path,
)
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

_NOVNC_CLEAN_STYLE = """<style id="nova-novnc-clean">
#top_bar, #sendCtrlAltDelButton { display: none !important; }
html, body {
  margin: 0 !important;
  padding: 0 !important;
  width: 100% !important;
  height: 100% !important;
  overflow: hidden !important;
  background: transparent !important;
}
#screen {
  position: fixed !important;
  inset: 0 !important;
  width: 100% !important;
  height: 100% !important;
  overflow: hidden !important;
  background: transparent !important;
}
#screen > div {
  overflow: hidden !important;
  background: transparent !important;
}
#screen canvas {
  display: block !important;
}
</style>"""

_HEAD_CLOSE_RE = re.compile(r"</head>", re.IGNORECASE)
_SCALE_ASSIGN_RE = re.compile(r"rfb\.scaleViewport\s*=\s*readQueryVariable\('scale',\s*false\);")


def _enhance_novnc_lite_html(raw_html: bytes) -> bytes:
    """Hide legacy noVNC chrome and remove dark letterboxing without distorting canvas coords."""
    text = raw_html.decode("utf-8", errors="replace")
    if "nova-novnc-clean" not in text and _HEAD_CLOSE_RE.search(text):
        text = _HEAD_CLOSE_RE.sub(lambda _m: f"{_NOVNC_CLEAN_STYLE}\n</head>", text, count=1)
    if _SCALE_ASSIGN_RE.search(text):
        text = _SCALE_ASSIGN_RE.sub(
            "rfb.scaleViewport = readQueryVariable('scale', true) !== 'false';\n"
            "        rfb.background = 'transparent';",
            text,
            count=1,
        )
    return text.encode("utf-8")


def _get_remote_browser_client() -> RemoteBrowserGatewayClient:
    return RemoteBrowserGatewayClient()


def _remote_ws_connect(url: str, **kwargs):
    return websockets.connect(url, **kwargs)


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


def _safe_asset_path(raw_path: str) -> str:
    try:
        return safe_novnc_asset_path(raw_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/bots/{bot_id}/browser/live", dependencies=[Depends(require_bot_access)])
def get_live_browser_status(
    bot_id: str,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """查询当前用户在指定智能体下是否存在活跃的可视浏览器桌面会话。"""
    response.headers["Cache-Control"] = "no-store"
    if is_remote_browser_enabled():
        return _get_remote_browser_client().get_status(
            bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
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

    if is_remote_browser_enabled():
        try:
            _gw_url, res = _get_remote_browser_client().acquire_session(
                bot_id=bot_id,
                owner_subject=user.subject,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
                policy=scoped.browser,
                container_config=bcfg,
                idle_ttl_seconds=session_ttl,
                allow_proxy_fake_ip=allow_fake_ip,
                start_live_desktop=True,
                initial_url=(payload.url or "").strip(),
                takeover=bool(payload.takeover),
            )
        except BrowserAccessError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SandboxUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        _audit_egress(list(res.get("audit_delta") or []))
        with suppress(Exception):
            agent_dependencies._write_agent_audit(
                user,
                action="agent.browser.manual_start",
                bot_id=bot_id,
                metadata={
                    "session_id": str(res.get("session_id") or ""),
                    "initial_url": (payload.url or "").strip()[:300],
                    "takeover": bool(payload.takeover),
                },
            )
        return {
            "active": True,
            "session_id": str(res.get("session_id") or ""),
            "takeover_active": bool(res.get("takeover_active", payload.takeover)),
            "url": str(res.get("url") or ""),
            "title": str(res.get("title") or ""),
            "idle_remaining_seconds": res.get("idle_remaining_seconds"),
        }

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
    if is_remote_browser_enabled():
        res = _get_remote_browser_client().issue_ticket(
            session_id,
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
        if res is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        ticket = str(res.get("ticket") or "")
        if not ticket:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        ws_path = (
            f"api/agent/bots/{quote(bot_id, safe='')}/browser/live/{quote(session_id, safe='')}/websockify"
            f"?ticket={quote(ticket, safe='')}"
        )
        viewer_url = (
            f"/api/agent/bots/{quote(bot_id, safe='')}/browser/live/{quote(session_id, safe='')}/novnc/vnc_lite.html"
            f"?ticket={quote(ticket, safe='')}&path={quote(ws_path, safe='/')}"
            f"&password={quote(str(res.get('vnc_password') or ''), safe='')}&scale=true&autoconnect=true"
        )
        return {
            "ticket": ticket,
            "session_id": str(res.get("session_id") or session_id),
            "viewer_url": viewer_url,
            "takeover_active": bool(res.get("takeover_active")),
            "url": str(res.get("url") or ""),
            "title": str(res.get("title") or ""),
        }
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
    if is_remote_browser_enabled():
        res = _get_remote_browser_client().set_takeover(
            session_id,
            bool(payload.active),
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
        if res is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        return {
            "active": True,
            "session_id": str(res.get("session_id") or session_id),
            "takeover_active": bool(res.get("takeover_active")),
            "url": str(res.get("url") or ""),
            "title": str(res.get("title") or ""),
        }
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
    if is_remote_browser_enabled():
        try:
            result = _get_remote_browser_client().restart_window(
                session_id,
                bot_id=bot_id,
                owner_subject=user.subject,
                issuer=user.issuer,
                tenant_id=user.tenant_id,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"重启浏览器窗口失败: {exc}") from exc
        if result is None:
            raise HTTPException(status_code=404, detail="当前浏览会话不存在或已销毁")
        return result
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
    if is_remote_browser_enabled():
        closed = _get_remote_browser_client().close_session(
            session_id,
            bot_id=bot_id,
            owner_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )
        return {"closed": bool(closed), "session_id": session_id}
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
    if is_remote_browser_enabled():
        if ext in _HTML_EXTENSIONS and not raw_ticket:
            raise HTTPException(status_code=401, detail="浏览桌面会话凭证无效或已过期")
        try:
            status_code, _upstream_ct, body = _get_remote_browser_client().fetch_novnc_asset(
                session_id,
                safe_path,
                bot_id=bot_id,
                ticket=raw_ticket or None,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"无法连接浏览器桌面服务: {exc}") from exc
        if status_code == 401:
            raise HTTPException(status_code=401, detail="浏览桌面会话凭证无效或已过期")
        if status_code == 404:
            raise HTTPException(status_code=404, detail="noVNC 静态资源不存在")
        if len(body) > MAX_NOVNC_ASSET_BYTES:
            raise HTTPException(status_code=502, detail="noVNC 静态资源超出大小上限")
        chunks = [body]
    else:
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
        chunks = []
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
    body_bytes = b"".join(chunks)
    if safe_path == "vnc_lite.html" and status_code == 200:
        body_bytes = _enhance_novnc_lite_html(body_bytes)
    out = Response(
        content=body_bytes,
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
    if is_remote_browser_enabled():
        if not raw_ticket:
            await websocket.close(code=4401)
            return
        try:
            upstream_url, upstream_headers = _get_remote_browser_client().build_websockify_ws_url(
                session_id,
                bot_id=bot_id,
                ticket=raw_ticket,
            )
        except Exception:
            await websocket.close(code=4401)
            return
        requested_protocols = websocket.headers.get("sec-websocket-protocol", "")
        subprotocol = "binary" if "binary" in [p.strip().lower() for p in requested_protocols.split(",")] else None
        try:
            async with _remote_ws_connect(
                upstream_url,
                additional_headers=upstream_headers or None,
                subprotocols=["binary"],
                max_size=16 * 1024 * 1024,
                open_timeout=5.0,
            ) as upstream:
                await websocket.accept(subprotocol=subprotocol)

                async def _remote_up_to_client() -> None:
                    async for msg in upstream:
                        if isinstance(msg, (bytes, bytearray)):
                            await websocket.send_bytes(bytes(msg))
                        else:
                            await websocket.send_text(str(msg))

                async def _remote_client_to_up() -> None:
                    while True:
                        packet = await websocket.receive()
                        if packet.get("type") == "websocket.disconnect":
                            break
                        raw = packet.get("bytes")
                        if raw is not None:
                            await upstream.send(raw)
                        elif packet.get("text") is not None:
                            await upstream.send(str(packet["text"]))

                task_up = asyncio.create_task(_remote_up_to_client())
                task_down = asyncio.create_task(_remote_client_to_up())
                _done, pending = await asyncio.wait(
                    {task_up, task_down},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.debug("Remote noVNC websocket proxy closed (%s): %s", session_id, exc)
            with suppress(Exception):
                await websocket.close(code=4401)
        finally:
            with suppress(Exception):
                await websocket.close()
        return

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
