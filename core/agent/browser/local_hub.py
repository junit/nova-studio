"""Reverse WebSocket hub and multi-node forwarder for local Chrome/Edge MV3 extensions."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hmac
import logging
import os
import socket
import threading
import time
import urllib.parse
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx2

from core.namespace import get_env
from core.runtime_context import runtime_capability_cancelled

from .local_store import DEFAULT_LEASE_TTL_SECONDS, LocalBrowserStore
from .policy import BrowserAccessError, validate_local_browser_url

logger = logging.getLogger("tim.agent.browser.local_hub")

PROTOCOL_VERSION = 1
WS_SUBPROTOCOL = "nova-browser-v1"
WS_AUTH_SUBPROTOCOL_PREFIX = "nova-browser-auth."
HEARTBEAT_INTERVAL_MS = 15000
CLUSTER_TOKEN_HEADER = "X-Local-Browser-Cluster-Token"
MIN_EXTENSION_VERSION = "0.1.0"
RECOMMENDED_EXTENSION_VERSION = "0.3.0"
MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024
PREVIEW_CACHE_SECONDS = 0.8

_PAUSE_BYPASS_RPC_METHODS = frozenset(
    {
        "screenshot",
        "focus",
        "console_logs",
        "network_logs",
        "inspect_element",
        "tab_list",
        "tab_return",
        "close_task",
        "page_action_active_tab",
    }
)


def _parse_version_tuple(raw: str | None) -> tuple[int, ...] | None:
    text = str(raw or "").strip().lstrip("vV")
    if not text:
        return None
    parts = text.split(".")
    nums: list[int] = []
    for part in parts:
        clean = part.split("-", 1)[0].split("+", 1)[0].strip()
        if not clean.isdigit():
            return None
        nums.append(int(clean))
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:3])


def is_extension_version_outdated(
    version: str | None,
    recommended: str = RECOMMENDED_EXTENSION_VERSION,
) -> bool:
    """Return True when the connected extension version is missing or older than recommended."""
    curr = _parse_version_tuple(version)
    target = _parse_version_tuple(recommended)
    if target is None:
        return False
    if curr is None:
        return True
    return curr < target


def extract_ws_device_token(subprotocols: Sequence[str], query_token: str = "") -> str:
    """Extract device token from Sec-WebSocket-Protocol first, falling back to query param."""
    for proto in subprotocols or ():
        clean = str(proto or "").strip()
        if clean.startswith(WS_AUTH_SUBPROTOCOL_PREFIX):
            tok = clean[len(WS_AUTH_SUBPROTOCOL_PREFIX) :].strip()
            if tok:
                return tok
    return str(query_token or "").strip()


def _normalize_internal_url(raw: str | None) -> str:
    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _owner_key(issuer: str, tenant_id: str, owner_subject: str) -> tuple[str, str, str]:
    return (str(issuer or ""), str(tenant_id or ""), str(owner_subject or ""))


def _task_key(issuer: str, tenant_id: str, owner_subject: str, bot_id: str) -> tuple[str, str, str, str]:
    return (str(issuer or ""), str(tenant_id or ""), str(owner_subject or ""), str(bot_id or ""))


@dataclass
class _LocalTaskState:
    session_id: str = field(default_factory=lambda: f"lbsess_{uuid.uuid4().hex[:16]}")
    active: bool = False
    url: str = ""
    title: str = ""
    paused: bool = False
    borrowed: bool = False
    borrowed_tab_id: int | None = None
    waiting_for_help: bool = False
    current_action: str = ""
    action_started_at: float = 0.0
    last_error: str = ""
    last_preview_b64: str = ""
    last_preview_format: str = "jpeg"
    last_preview_at: float = 0.0
    updated_at: float = field(default_factory=time.time)
    _pause_hydrated: bool = field(default=False, repr=False)
    _resume_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def __post_init__(self) -> None:
        if not self.paused:
            self._resume_event.set()


class _ExtensionConnection:
    """One live reverse WebSocket connection bound to a specific asyncio event loop."""

    def __init__(
        self,
        *,
        device_id: str,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        websocket: Any,
        loop: asyncio.AbstractEventLoop,
        hub: LocalBrowserHub,
        db_path: str | None = None,
        extension_version: str = "",
        browser_name: str = "",
    ) -> None:
        self.device_id = str(device_id)
        self.issuer = str(issuer or "")
        self.tenant_id = str(tenant_id or "")
        self.owner_subject = str(owner_subject or "")
        self.websocket = websocket
        self.loop = loop
        self._hub = hub
        self._db_path = db_path
        self.extension_version = str(extension_version or "")
        self.browser_name = str(browser_name or "")
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise BrowserAccessError("本机 Chrome 扩展连接已断开")
        async with self._send_lock:
            await self.websocket.send_json(payload)

    async def send_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        session_key: str,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if self.closed:
            raise BrowserAccessError("本机 Chrome 扩展连接已断开")
        req_id = f"req_{uuid.uuid4().hex[:16]}"
        fut: asyncio.Future[dict[str, Any]] = self.loop.create_future()
        with self._pending_lock:
            if self.closed:
                raise BrowserAccessError("本机 Chrome 扩展连接已断开")
            self._pending[req_id] = fut
        try:
            await self.send_json(
                {
                    "type": "rpc_request",
                    "req_id": req_id,
                    "session_key": str(session_key or ""),
                    "method": str(method),
                    "params": dict(params or {}),
                }
            )
            reply = await asyncio.wait_for(fut, timeout=max(1.0, float(timeout)))
        except asyncio.TimeoutError as exc:
            raise BrowserAccessError(f"本机浏览器操作「{method}」超时（{int(timeout)}s）") from exc
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)
        if not isinstance(reply, dict) or not reply.get("ok"):
            err_msg = (
                str(reply.get("error") or f"本机浏览器操作「{method}」失败")
                if isinstance(reply, dict)
                else f"本机浏览器操作「{method}」返回无效响应"
            )
            raise BrowserAccessError(err_msg)
        data = reply.get("data")
        return dict(data) if isinstance(data, dict) else {}

    async def handle_message(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        msg_type = str(data.get("type") or "").strip()
        if msg_type == "rpc_response":
            req_id = str(data.get("req_id") or "")
            if not req_id:
                return
            with self._pending_lock:
                fut = self._pending.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(data)
            return

        if msg_type == "ping":
            ok = LocalBrowserStore(self._db_path).renew_device_lease(
                self.device_id,
                node_id=self._hub.node_id,
                lease_ttl_seconds=DEFAULT_LEASE_TTL_SECONDS,
            )
            if not ok:
                await self.close_socket(code=4401, reason="device revoked or superseded")
                return
            await self.send_json({"type": "pong", "ts": data.get("ts")})
            return

        if msg_type == "hello":
            ver = str(data.get("extension_version") or "").strip()[:32]
            browser = str(data.get("browser_name") or "").strip()[:64]
            if ver:
                self.extension_version = ver
            if browser:
                self.browser_name = browser
            ok = LocalBrowserStore(self._db_path).set_device_online(
                self.device_id,
                node_id=self._hub.node_id,
                node_url=self._hub.internal_url,
                lease_ttl_seconds=DEFAULT_LEASE_TTL_SECONDS,
                extension_version=self.extension_version,
                browser_name=self.browser_name,
            )
            if not ok:
                await self.close_socket(code=4401, reason="device revoked")
                return
            await self.send_json(
                {
                    "type": "hello_ack",
                    "device_id": self.device_id,
                    "protocol_version": PROTOCOL_VERSION,
                    "heartbeat_interval_ms": HEARTBEAT_INTERVAL_MS,
                }
            )
            return

        if msg_type == "task_event":
            session_key = str(data.get("session_key") or "").strip()
            event = str(data.get("event") or "").strip().lower()
            if session_key and event:
                self._hub._apply_task_event(
                    issuer=self.issuer,
                    tenant_id=self.tenant_id,
                    owner_subject=self.owner_subject,
                    bot_id=session_key,
                    event=event,
                    payload=data,
                )

    def fail_all_pending(self, reason: str) -> None:
        self.closed = True
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for fut in pending:
            if not fut.done():
                with suppress(Exception):
                    self.loop.call_soon_threadsafe(
                        lambda f=fut: f.set_result({"ok": False, "error": reason}) if not f.done() else None
                    )

    async def close_socket(self, *, code: int = 1000, reason: str = "") -> None:
        self.fail_all_pending(reason or "connection closed")
        with suppress(Exception):
            await self.websocket.close(code=code, reason=reason[:120])


class LocalBrowserHub:
    """In-process reverse WS connection registry with PG-leased multi-node HTTP forwarding."""

    def __init__(
        self,
        *,
        node_id: str | None = None,
        internal_url: str | None = None,
        cluster_secret: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._conn_cond = threading.Condition(self._lock)
        self._conns_by_device: dict[str, _ExtensionConnection] = {}
        self._device_by_owner: dict[tuple[str, str, str], str] = {}
        self._db_path_by_owner: dict[tuple[str, str, str], str] = {}
        self._tasks: dict[tuple[str, str, str, str], _LocalTaskState] = {}
        self._explicit_node_id = node_id
        self._explicit_internal_url = internal_url
        self._explicit_cluster_secret = cluster_secret
        self._default_node_id = f"node-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._http_client = httpx2.Client(follow_redirects=False)

    @property
    def node_id(self) -> str:
        if self._explicit_node_id:
            return self._explicit_node_id
        return (
            (get_env("LOCAL_BROWSER_NODE_ID", default="") or "").strip()
            or (get_env("SANDBOX_GATEWAY_ID", default="") or "").strip()
            or self._default_node_id
        )

    @property
    def internal_url(self) -> str:
        if self._explicit_internal_url is not None:
            return _normalize_internal_url(self._explicit_internal_url)
        raw = (
            (get_env("LOCAL_BROWSER_INTERNAL_URL", default="") or "").strip()
            or (get_env("SANDBOX_GATEWAY_ADVERTISE_URL", default="") or "").strip()
        )
        return _normalize_internal_url(raw)

    @property
    def cluster_secret(self) -> str:
        if self._explicit_cluster_secret is not None:
            return self._explicit_cluster_secret
        return (
            (get_env("LOCAL_BROWSER_CLUSTER_SECRET", default="") or "").strip()
            or (get_env("SANDBOX_GATEWAY_TOKEN", default="") or "").strip()
        )

    def verify_cluster_token(self, headers: Mapping[str, str]) -> bool:
        expected = self.cluster_secret
        if not expected:
            return False
        presented = ""
        for k, v in headers.items():
            if k.lower() == CLUSTER_TOKEN_HEADER.lower():
                presented = str(v or "").strip()
                break
        if not presented:
            return False
        return hmac.compare_digest(presented, expected)

    def register_connection(
        self,
        *,
        device_id: str,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        websocket: Any,
        loop: asyncio.AbstractEventLoop,
        db_path: str | None = None,
        extension_version: str = "",
        browser_name: str = "",
    ) -> _ExtensionConnection | None:
        conn = _ExtensionConnection(
            device_id=device_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            websocket=websocket,
            loop=loop,
            hub=self,
            db_path=db_path,
            extension_version=extension_version,
            browser_name=browser_name,
        )
        ok = LocalBrowserStore(db_path).set_device_online(
            device_id,
            node_id=self.node_id,
            node_url=self.internal_url,
            lease_ttl_seconds=DEFAULT_LEASE_TTL_SECONDS,
            extension_version=extension_version,
            browser_name=browser_name,
        )
        if not ok:
            return None
        to_replace: list[_ExtensionConnection] = []
        okey = _owner_key(issuer, tenant_id, owner_subject)
        with self._lock:
            if db_path:
                self._db_path_by_owner[okey] = str(db_path)
            prev_owner_dev = self._device_by_owner.get(okey)
            if prev_owner_dev and prev_owner_dev != device_id:
                prev_conn = self._conns_by_device.pop(prev_owner_dev, None)
                if prev_conn is not None:
                    to_replace.append(prev_conn)
            prev_same = self._conns_by_device.get(device_id)
            if prev_same is not None and prev_same is not conn:
                to_replace.append(prev_same)
            self._conns_by_device[device_id] = conn
            self._device_by_owner[okey] = device_id
            self._conn_cond.notify_all()
        for old in to_replace:
            self._schedule_close(old, code=4409, reason="replaced by new connection")
        return conn

    def unregister_connection(self, conn: _ExtensionConnection, *, db_path: str | None = None) -> None:
        conn.fail_all_pending("本机 Chrome 扩展连接已断开")
        should_mark_offline = False
        okey = _owner_key(conn.issuer, conn.tenant_id, conn.owner_subject)
        with self._lock:
            current = self._conns_by_device.get(conn.device_id)
            if current is conn:
                self._conns_by_device.pop(conn.device_id, None)
                if self._device_by_owner.get(okey) == conn.device_id:
                    self._device_by_owner.pop(okey, None)
                should_mark_offline = True
        if should_mark_offline:
            with suppress(Exception):
                LocalBrowserStore(db_path or conn._db_path).set_device_offline(
                    conn.device_id,
                    node_id=self.node_id,
                )

    def _schedule_close(self, conn: _ExtensionConnection, *, code: int = 4401, reason: str = "") -> None:
        conn.fail_all_pending(reason or "connection closed")
        with suppress(Exception):
            asyncio.run_coroutine_threadsafe(conn.close_socket(code=code, reason=reason), conn.loop)

    def disconnect_device_local(self, device_id: str, *, code: int = 4401, reason: str = "revoked") -> bool:
        with self._lock:
            conn = self._conns_by_device.pop(str(device_id), None)
            if conn is not None:
                okey = _owner_key(conn.issuer, conn.tenant_id, conn.owner_subject)
                if self._device_by_owner.get(okey) == str(device_id):
                    self._device_by_owner.pop(okey, None)
        if conn is None:
            return False
        self._schedule_close(conn, code=code, reason=reason)
        return True

    def disconnect_devices(self, revoked_devices: Sequence[Mapping[str, str]]) -> None:
        for item in revoked_devices or ():
            device_id = str(item.get("device_id") or "")
            if not device_id:
                continue
            if self.disconnect_device_local(device_id, code=4401, reason="revoked"):
                continue
            peer_url = _normalize_internal_url(item.get("node_url"))
            peer_node = str(item.get("node_id") or "")
            if peer_url and peer_node != self.node_id and self.cluster_secret:
                with suppress(Exception):
                    self._forward_to_node(
                        peer_url,
                        {"op": "disconnect", "device_id": device_id, "reason": "revoked"},
                        timeout=5.0,
                    )

    def _get_local_conn(self, *, issuer: str, tenant_id: str, owner_subject: str) -> _ExtensionConnection | None:
        okey = _owner_key(issuer, tenant_id, owner_subject)
        with self._lock:
            dev_id = self._device_by_owner.get(okey)
            if not dev_id:
                return None
            conn = self._conns_by_device.get(dev_id)
            if conn is None or conn.closed:
                return None
            return conn

    def _get_or_create_task(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
    ) -> _LocalTaskState:
        tkey = _task_key(issuer, tenant_id, owner_subject, bot_id)
        with self._lock:
            state = self._tasks.get(tkey)
            if state is None:
                state = _LocalTaskState()
                self._tasks[tkey] = state
            return state

    def _remember_db_path(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        db_path: str | None,
    ) -> str | None:
        okey = _owner_key(issuer, tenant_id, owner_subject)
        if db_path:
            clean = str(db_path)
            with self._lock:
                self._db_path_by_owner[okey] = clean
            return clean
        with self._lock:
            return self._db_path_by_owner.get(okey)

    def _persist_pause(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        paused: bool,
        reason: str = "",
        db_path: str | None = None,
    ) -> None:
        eff_db = self._remember_db_path(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            db_path=db_path,
        )
        if not eff_db:
            return
        with suppress(Exception):
            store = LocalBrowserStore(eff_db)
            if paused:
                store.mark_task_paused(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                    reason=reason,
                )
            else:
                store.clear_task_paused(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                )

    def _hydrate_task_pause(
        self,
        state: _LocalTaskState,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        db_path: str | None = None,
        force: bool = False,
    ) -> bool:
        eff_db = self._remember_db_path(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            db_path=db_path,
        )
        with self._lock:
            if state._pause_hydrated and not force:
                return bool(state.paused)
        if not eff_db:
            with self._lock:
                return bool(state.paused)
        try:
            db_paused = LocalBrowserStore(eff_db).is_task_paused(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
            )
        except Exception:
            with self._lock:
                return bool(state.paused)
        with self._lock:
            state.paused = bool(db_paused)
            if db_paused:
                state._resume_event.clear()
            else:
                state._resume_event.set()
            state._pause_hydrated = True
            return bool(state.paused)

    def _apply_task_event(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        event: str,
        payload: dict[str, Any],
    ) -> None:
        state = self._get_or_create_task(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
        )
        persist_action: tuple[bool, str] | None = None
        with self._lock:
            state.updated_at = time.time()
            if event == "paused":
                state.paused = True
                state._pause_hydrated = True
                state._resume_event.clear()
                persist_action = (True, str(payload.get("reason") or "user_interrupt"))
            elif event == "resumed":
                state.paused = False
                state._pause_hydrated = True
                state._resume_event.set()
                persist_action = (False, "")
            elif event == "tab_borrowed":
                state.borrowed = True
                raw_tid = payload.get("tab_id")
                if raw_tid is not None:
                    with suppress(TypeError, ValueError):
                        state.borrowed_tab_id = int(raw_tid)
                if payload.get("url"):
                    state.url = str(payload["url"])
                if payload.get("title"):
                    state.title = str(payload["title"])
                state.active = True
            elif event == "tab_returned":
                state.borrowed = False
                state.borrowed_tab_id = None
                has_active = bool(payload.get("has_active_tab", False))
                state.active = has_active
                if not has_active:
                    state.paused = False
                    state._pause_hydrated = True
                    state.current_action = ""
                    state.action_started_at = 0.0
                    state._resume_event.set()
                    persist_action = (False, "")
            elif event == "stopped":
                state.active = False
                state.paused = False
                state._pause_hydrated = True
                state.borrowed = False
                state.borrowed_tab_id = None
                state.current_action = ""
                state.action_started_at = 0.0
                state._resume_event.set()
                persist_action = (False, "")
            elif event == "tab_closed":
                raw_tid = payload.get("tab_id")
                if raw_tid is None or state.borrowed_tab_id == raw_tid or not payload.get("has_borrowed_tab", False):
                    state.borrowed = False
                    state.borrowed_tab_id = None
                has_active = bool(payload.get("has_active_tab", False))
                state.active = has_active
                if not has_active:
                    state.paused = False
                    state._pause_hydrated = True
                    state.current_action = ""
                    state.action_started_at = 0.0
                    state._resume_event.set()
                    persist_action = (False, "")
            elif event == "page_updated":
                if payload.get("url"):
                    state.url = str(payload["url"])
                if payload.get("title"):
                    state.title = str(payload["title"])
                state.active = True
            elif event == "error":
                state.last_error = str(payload.get("error") or "")[:300]
        if persist_action is not None:
            self._persist_pause(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                paused=persist_action[0],
                reason=persist_action[1],
            )

    def _resolve_peer_device(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        db_path: str | None = None,
    ) -> dict[str, Any] | None:
        dev = LocalBrowserStore(db_path).get_active_device(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if not dev or not dev.get("connected"):
            return None
        peer_url = _normalize_internal_url(dev.get("node_url"))
        if not peer_url or str(dev.get("node_id") or "") == self.node_id:
            return None
        return {**dev, "node_url": peer_url}

    def _forward_to_node(
        self,
        peer_url: str,
        payload: dict[str, Any],
        *,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        secret = self.cluster_secret
        if not secret:
            raise BrowserAccessError("本机浏览器设备连接在另一节点，但未配置跨节点通信密钥")
        endpoint = f"{peer_url.rstrip('/')}/api/agent/local-browser/_internal/forward"
        try:
            resp = self._http_client.post(
                endpoint,
                json=payload,
                headers={CLUSTER_TOKEN_HEADER: secret},
                timeout=max(2.0, float(timeout)),
            )
        except Exception as exc:
            raise BrowserAccessError(f"跨节点转发本机浏览器指令失败: {exc}") from exc
        if resp.status_code >= 400:
            detail = ""
            with suppress(Exception):
                body = resp.json()
                detail = str(body.get("detail") or body.get("error") or "")
            raise BrowserAccessError(detail or f"跨节点转发失败（HTTP {resp.status_code}）")
        data = resp.json()
        return dict(data) if isinstance(data, dict) else {}

    def is_owner_connected(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        db_path: str | None = None,
    ) -> bool:
        if self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject) is not None:
            return True
        return (
            self._resolve_peer_device(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                db_path=db_path,
            )
            is not None
        )

    def _wait_for_reconnect(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        wait_seconds: float = 4.0,
        db_path: str | None = None,
    ) -> tuple[_ExtensionConnection | None, dict[str, Any] | None]:
        if wait_seconds <= 0:
            return None, None
        dev = LocalBrowserStore(db_path).get_active_device(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if not dev:
            return None, None
        last_seen = float(dev.get("last_seen_at") or 0.0)
        if last_seen <= 0.0 or (time.time() - last_seen) > 120.0:
            return None, None
        stop_fn = runtime_capability_cancelled.get()
        deadline = time.monotonic() + float(wait_seconds)
        with self._conn_cond:
            while True:
                conn = self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
                if conn is not None:
                    return conn, None
                peer = self._resolve_peer_device(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    db_path=db_path,
                )
                if peer is not None:
                    return None, peer
                if callable(stop_fn) and stop_fn():
                    return None, None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, None
                self._conn_cond.wait(timeout=min(0.4, remaining))

    def close_all(self, *, db_path: str | None = None) -> None:
        with self._lock:
            conns = list(self._conns_by_device.values())
            self._conns_by_device.clear()
            self._device_by_owner.clear()
            self._conn_cond.notify_all()
        for conn in conns:
            self._schedule_close(conn, code=1012, reason="server restart")
        with suppress(Exception):
            LocalBrowserStore(db_path).mark_stale_devices_offline(
                node_id=self.node_id,
                include_unadvertised=not bool(self.internal_url),
            )

    def _send_task_control_best_effort(
        self,
        conn: _ExtensionConnection,
        *,
        bot_id: str,
        action: str,
    ) -> None:
        with suppress(Exception):
            asyncio.run_coroutine_threadsafe(
                conn.send_json({"type": "task_control", "session_key": bot_id, "action": action}),
                conn.loop,
            )

    def _call_rpc_local(
        self,
        conn: _ExtensionConnection,
        *,
        bot_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        state = self._get_or_create_task(
            issuer=conn.issuer,
            tenant_id=conn.tenant_id,
            owner_subject=conn.owner_subject,
            bot_id=bot_id,
        )
        track_action = method not in {
            "screenshot",
            "focus",
            "console_logs",
            "network_logs",
            "inspect_element",
            "tab_list",
            "page_action_active_tab",
        }
        with self._lock:
            if track_action:
                state.current_action = method
                state.action_started_at = time.time()
            state.updated_at = time.time()
        try:
            future = asyncio.run_coroutine_threadsafe(
                conn.send_rpc(method, params or {}, session_key=bot_id, timeout=timeout),
                conn.loop,
            )
            data = future.result(timeout=max(2.0, float(timeout) + 2.0))
        except concurrent.futures.TimeoutError as exc:
            with self._lock:
                state.last_error = f"操作「{method}」超时"
            raise BrowserAccessError(f"本机浏览器操作「{method}」超时（{int(timeout)}s）") from exc
        except BrowserAccessError as exc:
            with self._lock:
                state.last_error = str(exc)[:300]
            raise
        except Exception as exc:
            with self._lock:
                state.last_error = str(exc)[:300]
            raise BrowserAccessError(f"本机浏览器操作「{method}」失败: {exc}") from exc
        else:
            clear_pause = False
            is_page_action = method in {
                "page_action_active_tab",
                "page_action_read",
                "page_action_fill",
                "page_action_pick",
            }
            with self._lock:
                if not is_page_action:
                    if data.get("url"):
                        state.url = str(data["url"])
                    if data.get("title"):
                        state.title = str(data["title"])
                if method == "close_task":
                    state.active = False
                    state.paused = False
                    state._pause_hydrated = True
                    state.borrowed = False
                    state.borrowed_tab_id = None
                    state._resume_event.set()
                    clear_pause = True
                elif method == "tab_borrow":
                    state.borrowed = True
                    raw_tid = data.get("tab_id")
                    if raw_tid is not None:
                        with suppress(TypeError, ValueError):
                            state.borrowed_tab_id = int(raw_tid)
                    state.active = True
                    state.last_error = ""
                elif method == "tab_return":
                    state.borrowed = False
                    state.borrowed_tab_id = None
                    state.active = bool(data.get("has_active_tab", False))
                    if not state.active:
                        state.paused = False
                        state._pause_hydrated = True
                        state.last_preview_b64 = ""
                        state.last_preview_at = 0.0
                        state._resume_event.set()
                        clear_pause = True
                    state.last_error = ""
                elif not is_page_action and method not in {"focus", "tab_list"}:
                    state.active = True
                    state.last_error = ""
                elif is_page_action:
                    state.last_error = ""
                state.updated_at = time.time()
            if clear_pause:
                self._persist_pause(
                    issuer=conn.issuer,
                    tenant_id=conn.tenant_id,
                    owner_subject=conn.owner_subject,
                    bot_id=bot_id,
                    paused=False,
                    db_path=conn._db_path,
                )
            return data
        finally:
            if track_action:
                with self._lock:
                    state.current_action = ""
                    state.action_started_at = 0.0

    def call_rpc_sync(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
        db_path: str | None = None,
        reconnect_wait_seconds: float = 4.0,
    ) -> dict[str, Any]:
        if method not in _PAUSE_BYPASS_RPC_METHODS:
            self.wait_if_paused(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                db_path=db_path,
            )
        conn = self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
        peer = None
        if conn is None:
            peer = self._resolve_peer_device(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                db_path=db_path,
            )
        if conn is None and peer is None:
            conn, peer = self._wait_for_reconnect(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                wait_seconds=reconnect_wait_seconds,
                db_path=db_path,
            )
        if conn is not None:
            return self._call_rpc_local(conn, bot_id=bot_id, method=method, params=params, timeout=timeout)
        if peer is not None:
            res = self._forward_to_node(
                peer["node_url"],
                {
                    "op": "rpc",
                    "issuer": issuer,
                    "tenant_id": tenant_id,
                    "owner_subject": owner_subject,
                    "bot_id": bot_id,
                    "method": method,
                    "params": params or {},
                    "timeout": timeout,
                },
                timeout=timeout + 5.0,
            )
            return dict(res.get("data") or {})
        raise BrowserAccessError("本机 Chrome 扩展未连接或已离线，请先在扩展弹窗中确认连接状态")

    def get_task_status(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        db_path: str | None = None,
    ) -> dict[str, Any]:
        conn = self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
        if conn is None:
            peer = self._resolve_peer_device(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                db_path=db_path,
            )
            if peer is not None:
                res = self._forward_to_node(
                    peer["node_url"],
                    {
                        "op": "status",
                        "issuer": issuer,
                        "tenant_id": tenant_id,
                        "owner_subject": owner_subject,
                        "bot_id": bot_id,
                    },
                    timeout=10.0,
                )
                return dict(res.get("data") or res)
        state = self._get_or_create_task(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
        )
        eff_db = self._remember_db_path(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            db_path=db_path,
        )
        self._hydrate_task_pause(
            state,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
            db_path=eff_db,
            force=bool(eff_db),
        )
        with self._lock:
            elapsed_ms = (
                max(0, int((time.time() - state.action_started_at) * 1000))
                if state.current_action and state.action_started_at > 0
                else 0
            )
            return {
                "connected": conn is not None,
                "active": bool(state.active),
                "session_id": state.session_id,
                "backend": "local",
                "url": state.url,
                "title": state.title,
                "paused": bool(state.paused),
                "takeover_active": bool(state.paused),
                "borrowed": bool(state.borrowed),
                "borrowed_tab_id": state.borrowed_tab_id,
                "waiting_for_help": bool(state.waiting_for_help),
                "action": state.current_action,
                "action_elapsed_ms": elapsed_ms,
                "last_error": state.last_error,
                "extension_version": conn.extension_version if conn else "",
                "browser_name": conn.browser_name if conn else "",
            }

    def wait_if_paused(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        timeout: float = 300.0,
        stop_checker: Callable[[], bool] | None = None,
        db_path: str | None = None,
    ) -> None:
        eff_db = self._remember_db_path(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            db_path=db_path,
        )
        state = self._get_or_create_task(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
        )
        self._hydrate_task_pause(
            state,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
            db_path=eff_db,
            force=bool(eff_db),
        )
        deadline = time.monotonic() + max(0.5, float(timeout))
        last_db_check = time.monotonic()
        while time.monotonic() < deadline:
            if stop_checker and stop_checker():
                return
            state = self._get_or_create_task(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
            )
            with self._lock:
                if not state.paused:
                    return
                evt = state._resume_event
            if evt.wait(timeout=0.5):
                return
            if eff_db and (time.monotonic() - last_db_check) >= 1.0:
                last_db_check = time.monotonic()
                if not self._hydrate_task_pause(
                    state,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                    db_path=eff_db,
                    force=True,
                ):
                    return

    def set_waiting_for_help(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        waiting: bool,
        db_path: str | None = None,
    ) -> None:
        conn = self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
        if conn is None:
            peer = self._resolve_peer_device(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                db_path=db_path,
            )
            if peer is not None:
                with suppress(Exception):
                    self._forward_to_node(
                        peer["node_url"],
                        {
                            "op": "set_waiting_for_help",
                            "issuer": issuer,
                            "tenant_id": tenant_id,
                            "owner_subject": owner_subject,
                            "bot_id": bot_id,
                            "waiting": bool(waiting),
                        },
                        timeout=10.0,
                    )
                return
        state = self._get_or_create_task(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
        )
        with self._lock:
            state.waiting_for_help = bool(waiting)
            state.updated_at = time.time()

    def control_task(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        action: str,
        url: str = "",
        db_path: str | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in {"start", "preview", "focus", "pause", "resume", "stop", "return_tab"}:
            raise BrowserAccessError(f"不支持的本机浏览器控制操作: {act}")
        conn = self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
        if conn is None:
            peer = self._resolve_peer_device(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                db_path=db_path,
            )
            if peer is not None:
                res = self._forward_to_node(
                    peer["node_url"],
                    {
                        "op": "control",
                        "issuer": issuer,
                        "tenant_id": tenant_id,
                        "owner_subject": owner_subject,
                        "bot_id": bot_id,
                        "action": act,
                        "url": str(url or ""),
                    },
                    timeout=35.0,
                )
                return dict(res.get("data") or res)
            if act in {"pause", "resume", "stop"}:
                state = self._get_or_create_task(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                )
                with self._lock:
                    if act == "pause":
                        state.paused = True
                        state._pause_hydrated = True
                        state._resume_event.clear()
                    elif act == "resume":
                        state.paused = False
                        state._pause_hydrated = True
                        state._resume_event.set()
                    elif act == "stop":
                        state.active = False
                        state.paused = False
                        state._pause_hydrated = True
                        state.current_action = ""
                        state.action_started_at = 0.0
                        state._resume_event.set()
                    state.updated_at = time.time()
                self._persist_pause(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                    paused=(act == "pause"),
                    reason="user_pause" if act == "pause" else "",
                    db_path=db_path,
                )
                return self.get_task_status(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                    db_path=db_path,
                )
            raise BrowserAccessError("本机 Chrome 扩展未连接或已离线，请先在扩展弹窗中确认连接状态")

        state = self._get_or_create_task(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
        )
        if act == "start":
            clean_url = str(url or "").strip()
            with self._lock:
                state.active = True
                state.last_error = ""
                state.updated_at = time.time()
            if clean_url:
                normalized, _host, _port = validate_local_browser_url(clean_url, None, is_navigation=True)
                self._call_rpc_local(conn, bot_id=bot_id, method="open", params={"url": normalized}, timeout=30.0)
            return self.get_task_status(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                db_path=db_path,
            )

        if act == "pause":
            with self._lock:
                state.paused = True
                state._pause_hydrated = True
                state._resume_event.clear()
                state.updated_at = time.time()
            self._persist_pause(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                paused=True,
                reason="user_pause",
                db_path=db_path,
            )
            self._send_task_control_best_effort(conn, bot_id=bot_id, action="pause")
            return self.get_task_status(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                db_path=db_path,
            )

        if act == "resume":
            with self._lock:
                state.paused = False
                state._pause_hydrated = True
                state._resume_event.set()
                state.updated_at = time.time()
            self._persist_pause(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                paused=False,
                db_path=db_path,
            )
            self._send_task_control_best_effort(conn, bot_id=bot_id, action="resume")
            return self.get_task_status(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                db_path=db_path,
            )

        if act == "focus":
            data = self._call_rpc_local(conn, bot_id=bot_id, method="focus", params={}, timeout=10.0)
            return {"ok": True, **data}

        if act == "preview":
            now = time.time()
            with self._lock:
                if state.last_preview_b64 and (now - state.last_preview_at) < PREVIEW_CACHE_SECONDS:
                    return {
                        "image_base64": state.last_preview_b64,
                        "format": state.last_preview_format,
                        "captured_at": state.last_preview_at,
                        "url": state.url,
                        "title": state.title,
                    }
            data = self._call_rpc_local(
                conn,
                bot_id=bot_id,
                method="screenshot",
                params={"format": "jpeg", "quality": 65, "preview": True},
                timeout=12.0,
            )
            img_b64 = str(data.get("content_b64") or "")
            img_fmt = str(data.get("format") or "jpeg").lower()
            if img_fmt not in {"png", "jpeg"}:
                img_fmt = "jpeg"
            captured_at = time.time()
            with self._lock:
                state.last_preview_b64 = img_b64
                state.last_preview_format = img_fmt
                state.last_preview_at = captured_at
            return {
                "image_base64": img_b64,
                "format": img_fmt,
                "captured_at": captured_at,
                "url": str(data.get("url") or state.url),
                "title": str(data.get("title") or state.title),
            }

        if act == "return_tab":
            data = self._call_rpc_local(conn, bot_id=bot_id, method="tab_return", params={}, timeout=10.0)
            with self._lock:
                state.borrowed = False
                state.borrowed_tab_id = None
                state.active = bool(data.get("has_active_tab", False))
                if not state.active:
                    state.paused = False
                    state.current_action = ""
                    state.action_started_at = 0.0
                    state.last_preview_b64 = ""
                    state.last_preview_at = 0.0
                    state._resume_event.set()
                state.updated_at = time.time()
            return self.get_task_status(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                db_path=db_path,
            )

        # stop
        with suppress(Exception):
            self._call_rpc_local(conn, bot_id=bot_id, method="close_task", params={}, timeout=10.0)
        with self._lock:
            state.active = False
            state.paused = False
            state._pause_hydrated = True
            state.borrowed = False
            state.borrowed_tab_id = None
            state.current_action = ""
            state.action_started_at = 0.0
            state.last_preview_b64 = ""
            state.last_preview_at = 0.0
            state._resume_event.set()
            state.updated_at = time.time()
        self._persist_pause(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
            paused=False,
            db_path=db_path,
        )
        return self.get_task_status(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
            db_path=db_path,
        )

    def handle_internal_forward(self, payload: dict[str, Any], *, db_path: str | None = None) -> dict[str, Any]:
        op = str(payload.get("op") or "").strip().lower()
        if op == "disconnect":
            closed = self.disconnect_device_local(
                str(payload.get("device_id") or ""),
                code=4401,
                reason=str(payload.get("reason") or "revoked"),
            )
            return {"ok": True, "disconnected": closed}

        issuer = str(payload.get("issuer") or "")
        tenant_id = str(payload.get("tenant_id") or "")
        owner_subject = str(payload.get("owner_subject") or "")
        bot_id = str(payload.get("bot_id") or "")
        if op == "rpc":
            conn = self._get_local_conn(issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
            if conn is None:
                raise BrowserAccessError("目标节点已无该设备的活跃连接")
            data = self._call_rpc_local(
                conn,
                bot_id=bot_id,
                method=str(payload.get("method") or ""),
                params=dict(payload.get("params") or {}),
                timeout=float(payload.get("timeout") or 30.0),
            )
            return {"ok": True, "data": data}
        if op == "status":
            return {
                "ok": True,
                "data": self.get_task_status(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                    db_path=db_path,
                ),
            }
        if op == "control":
            return {
                "ok": True,
                "data": self.control_task(
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    bot_id=bot_id,
                    action=str(payload.get("action") or ""),
                    url=str(payload.get("url") or ""),
                    db_path=db_path,
                ),
            }
        if op == "set_waiting_for_help":
            self.set_waiting_for_help(
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
                waiting=bool(payload.get("waiting", False)),
                db_path=db_path,
            )
            return {"ok": True}
        raise BrowserAccessError(f"不支持的内部转发操作: {op}")


local_browser_hub = LocalBrowserHub()

__all__ = [
    "CLUSTER_TOKEN_HEADER",
    "HEARTBEAT_INTERVAL_MS",
    "LocalBrowserHub",
    "MAX_WS_MESSAGE_BYTES",
    "MIN_EXTENSION_VERSION",
    "PROTOCOL_VERSION",
    "RECOMMENDED_EXTENSION_VERSION",
    "WS_AUTH_SUBPROTOCOL_PREFIX",
    "WS_SUBPROTOCOL",
    "extract_ws_device_token",
    "is_extension_version_outdated",
    "local_browser_hub",
]
