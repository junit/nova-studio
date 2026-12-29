"""HTTP and reverse WebSocket routes for local Chrome/Edge MV3 extension pairing and control."""

from __future__ import annotations

import io
import json
import os
import threading
import time
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel, Field

from core.agent.browser.local_hub import (
    MAX_WS_MESSAGE_BYTES,
    MIN_EXTENSION_VERSION,
    PROTOCOL_VERSION,
    RECOMMENDED_EXTENSION_VERSION,
    WS_SUBPROTOCOL,
    extract_ws_device_token,
    is_extension_version_outdated,
    local_browser_hub,
)
from core.agent.browser.local_store import LocalBrowserStore
from core.agent.browser.policy import BrowserAccessError
from core.auth import CurrentUser, current_user

from . import agent_dependencies
from .agent_dependencies import require_bot_access

router = APIRouter()

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EXTENSION_DIR = _REPO_ROOT / "extensions" / "nova-browser-bridge"
_SKIP_ZIP_NAMES = frozenset({".DS_Store", "__pycache__", "node_modules", ".git", "tests", "package.json"})

_PAIR_RATE_LOCK = threading.Lock()
_PAIR_FAILURES: dict[str, list[float]] = {}
_PAIR_MAX_FAILURES_PER_MIN = 20


class PairRequestPayload(BaseModel):
    label: str = Field(default="", max_length=80)


class PairExchangePayload(BaseModel):
    pairing_code: str = Field(..., min_length=4, max_length=256)
    label: str = Field(default="", max_length=80)
    extension_version: str = Field(default="", max_length=32)
    browser_name: str = Field(default="", max_length=64)


class PreferencePayload(BaseModel):
    preferred_backend: Literal["auto", "local", "sandbox"]


class LocalBrowserActionPayload(BaseModel):
    action: Literal["start", "preview", "focus", "pause", "resume", "stop", "return_tab"]
    url: str = Field(default="", max_length=4096)


def _manager_db_path() -> str | None:
    mgr = getattr(agent_dependencies, "bot_manager", None)
    raw = str(getattr(mgr, "database_path", "") or "").strip()
    return raw or None


def _request_base_urls(request: Request) -> tuple[str, str]:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto or request.url.scheme.lower()
    if scheme not in {"http", "https"}:
        scheme = "http"
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or ""
    ).split(",", 1)[0].strip()
    ws_scheme = "wss" if scheme == "https" else "ws"
    http_origin = f"{scheme}://{host}" if host else ""
    ws_url = f"{ws_scheme}://{host}/api/agent/local-browser/ws" if host else "/api/agent/local-browser/ws"
    return http_origin, ws_url


def _allowed_ws_origins(websocket: WebSocket) -> set[str]:
    forwarded_proto = (websocket.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    scheme = forwarded_proto or websocket.url.scheme.lower()
    if scheme == "wss":
        scheme = "https"
    elif scheme == "ws":
        scheme = "http"
    host = (
        websocket.headers.get("x-forwarded-host")
        or websocket.headers.get("host")
        or websocket.url.netloc
        or ""
    ).split(",", 1)[0].strip().lower()
    allowed: set[str] = set()
    if scheme in {"http", "https"} and host:
        allowed.add(f"{scheme}://{host}")
    raw = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    for item in raw.split(","):
        val = item.strip().rstrip("/").lower()
        if val:
            allowed.add(val)
    return allowed


def _is_extension_ws_origin_allowed(websocket: WebSocket) -> bool:
    origin = (websocket.headers.get("origin") or "").strip()
    if not origin:
        return True
    lower = origin.lower().rstrip("/")
    if lower.startswith(("chrome-extension://", "edge-extension://", "moz-extension://")):
        return True
    parsed = urlsplit(lower)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return f"{parsed.scheme}://{parsed.netloc}" in _allowed_ws_origins(websocket)


def _check_pair_rate_limit(client_ip: str) -> None:
    now = time.monotonic()
    cutoff = now - 60.0
    with _PAIR_RATE_LOCK:
        bucket = [t for t in _PAIR_FAILURES.get(client_ip, []) if t > cutoff]
        if len(bucket) >= _PAIR_MAX_FAILURES_PER_MIN:
            raise HTTPException(status_code=429, detail="配对失败次数过多，请 1 分钟后再试")
        _PAIR_FAILURES[client_ip] = bucket


def _record_pair_failure(client_ip: str) -> None:
    now = time.monotonic()
    cutoff = now - 60.0
    with _PAIR_RATE_LOCK:
        bucket = [t for t in _PAIR_FAILURES.get(client_ip, []) if t > cutoff]
        bucket.append(now)
        _PAIR_FAILURES[client_ip] = bucket


def _extension_package_available() -> bool:
    return _EXTENSION_DIR.is_dir() and (_EXTENSION_DIR / "manifest.json").is_file()


def _build_status_payload(user: CurrentUser, *, db_path: str | None) -> dict:
    store = LocalBrowserStore(db_path)
    device = store.get_active_device(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    connected = bool(
        local_browser_hub.is_owner_connected(
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
            db_path=db_path,
        )
    )
    if device is not None:
        device = {**device, "connected": connected}
    pref = store.get_preference(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {
        "enabled": True,
        "paired": device is not None,
        "connected": connected,
        "device": device,
        "preferred_backend": pref,
        "extension_package_available": _extension_package_available(),
        "min_extension_version": MIN_EXTENSION_VERSION,
        "recommended_extension_version": RECOMMENDED_EXTENSION_VERSION,
        "update_available": bool(
            device is not None and is_extension_version_outdated(device.get("extension_version"))
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@router.get("/me/local-browser")
def get_my_local_browser_status(
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """查询当前用户的本机 Chrome 扩展配对与在线状态。"""
    response.headers["Cache-Control"] = "no-store"
    return _build_status_payload(user, db_path=_manager_db_path())


@router.post("/me/local-browser/pair")
def create_local_browser_pairing_code(
    payload: PairRequestPayload,
    request: Request,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """生成一个 5 分钟有效、单次使用的一次性配对码，供本机扩展换取设备令牌。"""
    response.headers["Cache-Control"] = "no-store"
    db_path = _manager_db_path()
    store = LocalBrowserStore(db_path)
    issued = store.create_pairing_code(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        label=payload.label,
        ttl_seconds=300,
    )
    http_origin, ws_url = _request_base_urls(request)
    exchange_url = (
        f"{http_origin}/api/agent/local-browser/pair/exchange"
        if http_origin
        else "/api/agent/local-browser/pair/exchange"
    )
    bundle = json.dumps(
        {
            "server": http_origin,
            "code": issued["pairing_code"],
            "exchange_url": exchange_url,
            "ws_url": ws_url,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    with suppress(Exception):
        agent_dependencies._write_agent_audit(
            user,
            action="agent.local_browser.pair_code_created",
            bot_id="me",
            metadata={"ttl_seconds": issued["ttl_seconds"]},
        )
    return {
        "pairing_code": issued["pairing_code"],
        "expires_at": issued["expires_at"],
        "ttl_seconds": issued["ttl_seconds"],
        "server_origin": http_origin,
        "exchange_url": exchange_url,
        "ws_url": ws_url,
        "pairing_bundle": bundle,
    }


@router.post("/me/local-browser/revoke")
def revoke_my_local_browser_device(
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """吊销当前用户的本机 Chrome 扩展设备并立即断开活跃反向连接。"""
    response.headers["Cache-Control"] = "no-store"
    db_path = _manager_db_path()
    store = LocalBrowserStore(db_path)
    revoked = store.revoke_active_device(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if revoked:
        local_browser_hub.disconnect_devices(revoked)
    with suppress(Exception):
        agent_dependencies._write_agent_audit(
            user,
            action="agent.local_browser.revoked",
            bot_id="me",
            metadata={"revoked_count": len(revoked)},
        )
    return _build_status_payload(user, db_path=db_path)


@router.put("/me/local-browser/preference")
def update_my_local_browser_preference(
    payload: PreferencePayload,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """保存当前用户的默认浏览器运行模式偏好（auto / local / sandbox）。"""
    response.headers["Cache-Control"] = "no-store"
    db_path = _manager_db_path()
    pref = LocalBrowserStore(db_path).set_preference(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        preferred_backend=payload.preferred_backend,
    )
    return {
        "preferred_backend": pref,
        **_build_status_payload(user, db_path=db_path),
    }


@router.get("/me/local-browser/extension.zip")
def download_local_browser_extension_zip(
    user: CurrentUser = Depends(current_user),
):
    """动态打包下载自研 Chrome/Edge MV3 扩展包（无需外部 CDN）。"""
    del user
    if not _extension_package_available():
        raise HTTPException(status_code=404, detail="本机浏览器扩展包尚未就绪")
    buf = io.BytesIO()
    base = _EXTENSION_DIR.resolve()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_ZIP_NAMES)
            for fname in sorted(files):
                if fname in _SKIP_ZIP_NAMES:
                    continue
                fpath = Path(root) / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                resolved = fpath.resolve()
                if base not in resolved.parents:
                    continue
                rel = resolved.relative_to(base).as_posix()
                zf.write(resolved, arcname=f"nova-browser-bridge/{rel}")
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="nova-browser-bridge.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/local-browser/pair/exchange")
def exchange_local_browser_pairing_code(
    payload: PairExchangePayload,
    request: Request,
    response: Response,
):
    """扩展侧免 Bearer 调用：使用一次性配对码原子换取长期设备令牌。"""
    response.headers["Cache-Control"] = "no-store"
    client_ip = (
        (request.headers.get("x-forwarded-for") or "").split(",", 1)[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    _check_pair_rate_limit(client_ip)
    db_path = _manager_db_path()
    result = LocalBrowserStore(db_path).exchange_pairing_code(
        payload.pairing_code,
        label=payload.label,
        extension_version=payload.extension_version,
        browser_name=payload.browser_name,
    )
    if result is None:
        _record_pair_failure(client_ip)
        raise HTTPException(status_code=401, detail="配对码无效、已使用或已过期")
    revoked = list(result.get("revoked_devices") or [])
    if revoked:
        local_browser_hub.disconnect_devices(revoked)
    return {
        "device_id": result["device_id"],
        "device_token": result["device_token"],
        "label": result["label"],
        "ws_path": "/api/agent/local-browser/ws",
        "protocol_version": PROTOCOL_VERSION,
    }


@router.websocket("/local-browser/ws")
async def local_browser_extension_ws(
    websocket: WebSocket,
    token: str = Query(default=""),
):
    """本机 Chrome/Edge MV3 扩展反向 WebSocket 长连接通道。"""
    import asyncio

    if not _is_extension_ws_origin_allowed(websocket):
        await websocket.close(code=4403, reason="origin not allowed")
        return

    raw_proto_header = websocket.headers.get("sec-websocket-protocol") or ""
    offered_protocols = [p.strip() for p in raw_proto_header.split(",") if p.strip()]
    device_token = extract_ws_device_token(offered_protocols, query_token=token)
    if not device_token:
        await websocket.close(code=4401, reason="missing device token")
        return

    db_path = _manager_db_path()
    device = LocalBrowserStore(db_path).authenticate_device_token(device_token)
    if device is None:
        await websocket.close(code=4401, reason="invalid or revoked device token")
        return

    selected_subproto = WS_SUBPROTOCOL if WS_SUBPROTOCOL in offered_protocols else None
    await websocket.accept(subprotocol=selected_subproto)
    loop = asyncio.get_running_loop()
    conn = local_browser_hub.register_connection(
        device_id=device["device_id"],
        issuer=device["issuer"],
        tenant_id=device["tenant_id"],
        owner_subject=device["owner_subject"],
        websocket=websocket,
        loop=loop,
        db_path=db_path,
        extension_version=device.get("extension_version", ""),
        browser_name=device.get("browser_name", ""),
    )
    if conn is None:
        await websocket.close(code=4401, reason="device revoked")
        return

    try:
        while True:
            raw_text = await websocket.receive_text()
            if len(raw_text.encode("utf-8")) > MAX_WS_MESSAGE_BYTES:
                await conn.close_socket(code=1009, reason="message too large")
                break
            try:
                data = json.loads(raw_text)
            except ValueError:
                continue
            if isinstance(data, dict):
                await conn.handle_message(data)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        local_browser_hub.unregister_connection(conn, db_path=db_path)


@router.post("/local-browser/_internal/forward")
async def local_browser_internal_forward(request: Request):
    """多节点内部转发入口：仅限持有集群共享密钥的对等节点调用。"""
    if not local_browser_hub.verify_cluster_token(request.headers):
        raise HTTPException(status_code=403, detail="无效的集群内部通信密钥")
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    try:
        return local_browser_hub.handle_internal_forward(payload, db_path=_manager_db_path())
    except BrowserAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/bots/{bot_id}/local-browser/status", dependencies=[Depends(require_bot_access)])
def get_bot_local_browser_status(
    bot_id: str,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """查询指定智能体下的本机 Chrome 任务状态（在线、当前 URL、暂停态、当前动作）。"""
    response.headers["Cache-Control"] = "no-store"
    return local_browser_hub.get_task_status(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        bot_id=bot_id,
        db_path=_manager_db_path(),
    )


@router.post("/bots/{bot_id}/local-browser/action", dependencies=[Depends(require_bot_access)])
def control_bot_local_browser(
    bot_id: str,
    payload: LocalBrowserActionPayload,
    response: Response,
    user: CurrentUser = Depends(current_user),
):
    """对指定智能体下的本机 Chrome 任务执行控制（start / preview / focus / pause / resume / stop / return_tab）。"""
    response.headers["Cache-Control"] = "no-store"
    try:
        return local_browser_hub.control_task(
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
            bot_id=bot_id,
            action=payload.action,
            url=payload.url,
            db_path=_manager_db_path(),
        )
    except BrowserAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
