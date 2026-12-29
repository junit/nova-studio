"""FastAPI WebSocket gateway exposing Nova Studio's hardened Docker sandbox remotely."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import shutil
import struct
import subprocess
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect

from .docker_backend import (
    build_docker_run_command,
    remove_container_best_effort,
    safe_docker_env,
    validate_docker_runtime_policy,
    verify_docker_image,
)
from .gateway_registry import (
    DEFAULT_GATEWAY_HEARTBEAT_INTERVAL_SECONDS,
    SandboxGatewayRegistryStore,
    derive_gateway_id,
)
from .protocol import (
    MAX_IPC_BYTES,
    SandboxConfig,
    SandboxUnavailableError,
    load_sandbox_config,
    unpack_payload,
)
from .pty_manager import (
    DEFAULT_PTY_COLS,
    DEFAULT_PTY_ROWS,
    PtySpawner,
    SandboxPtyManager,
    serve_pty_websocket,
    spawn_docker_exec_pty,
)
from .work_sync import (
    list_container_work_manifest,
    pull_files_from_container,
    push_files_to_container,
)

logger = logging.getLogger("tim.agent.sandbox.gateway")

DEFAULT_MAX_SANDBOX_SESSIONS = 16
DEFAULT_SESSION_IDLE_TTL_SECONDS = 600.0
MAX_SESSION_KEY_LENGTH = 160


def _is_loopback_host(host: str) -> bool:
    clean = str(host or "").strip().lower().strip("[]")
    if clean in {"127.0.0.1", "localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _resolve_max_sessions(explicit: int | None = None) -> int:
    if explicit is not None:
        return max(1, int(explicit))
    raw = (os.getenv("NOVA_STUDIO_SANDBOX_MAX_SESSIONS") or "").strip()
    try:
        val = int(raw) if raw else DEFAULT_MAX_SANDBOX_SESSIONS
    except ValueError:
        val = DEFAULT_MAX_SANDBOX_SESSIONS
    return max(1, val)


def _resolve_idle_ttl_seconds(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.05, float(explicit))
    raw = (os.getenv("NOVA_STUDIO_SANDBOX_IDLE_TTL_SECONDS") or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_SESSION_IDLE_TTL_SECONDS
    except ValueError:
        val = DEFAULT_SESSION_IDLE_TTL_SECONDS
    return max(60.0, min(3600.0, val))


def _sanitize_session_key(raw: str | None) -> str:
    clean = str(raw or "").strip()
    if not clean or len(clean) > MAX_SESSION_KEY_LENGTH:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return ""
    return clean


def _is_header_authorized(headers: Mapping[str, str], auth_token: str | None) -> bool:
    if not auth_token:
        return True
    header = headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return False
    provided = header[7:].strip()
    return hmac.compare_digest(provided, auth_token)


def _is_authorized(websocket: WebSocket, auth_token: str | None) -> bool:
    return _is_header_authorized(websocket.headers, auth_token)


MAX_BG_PIN_SECONDS = 3600.0


@dataclass
class _GatewayPersistentSession:
    session_key: str
    container_name: str
    proc: asyncio.subprocess.Process
    ready_payload: bytes
    attached: bool
    evicted: bool
    last_activity: float
    disposer: Callable[[str, asyncio.subprocess.Process | None], Awaitable[None]]
    pty_pin_count: int = 0
    template: str = "analytics"
    active_bg_jobs: int = 0
    bg_pinned_since: float = 0.0

    def is_bg_pinned(self, now: float) -> bool:
        if self.active_bg_jobs <= 0:
            return False
        if self.bg_pinned_since > 0 and (now - self.bg_pinned_since) >= MAX_BG_PIN_SECONDS:
            self.active_bg_jobs = 0
            self.bg_pinned_since = 0.0
            return False
        return True


class GatewaySessionRegistry:
    """Asyncio LRU registry of detachable, cross-node reattachable sandbox containers."""

    def __init__(self, *, idle_ttl_seconds: float) -> None:
        self.idle_ttl_seconds = max(0.05, float(idle_ttl_seconds))
        self._lock = asyncio.Lock()
        self._sessions: OrderedDict[str, _GatewayPersistentSession] = OrderedDict()

    @property
    def total_count(self) -> int:
        return len(self._sessions)

    def stats(self) -> dict[str, int]:
        total = len(self._sessions)
        attached = sum(1 for item in self._sessions.values() if item.attached)
        return {"total": total, "attached": attached, "idle": total - attached}

    async def try_attach_existing(
        self,
        session_key: str,
        *,
        expected_template: str | None = None,
    ) -> tuple[_GatewayPersistentSession | None, bool]:
        stale: _GatewayPersistentSession | None = None
        exp_tpl = str(expected_template or "").strip().lower() if expected_template else ""
        async with self._lock:
            entry = self._sessions.get(session_key)
            if entry is None:
                return None, False
            if entry.proc.returncode is not None or entry.evicted:
                self._sessions.pop(session_key, None)
                entry.evicted = True
                stale = entry
            elif entry.attached:
                return None, True
            elif exp_tpl and entry.template != exp_tpl:
                self._sessions.pop(session_key, None)
                entry.evicted = True
                stale = entry
            else:
                entry.attached = True
                entry.last_activity = time.monotonic()
                self._sessions.move_to_end(session_key)
                return entry, False
        if stale is not None:
            await stale.disposer(stale.container_name, stale.proc)
        return None, False

    async def register_attached(
        self,
        session_key: str,
        container_name: str,
        proc: asyncio.subprocess.Process,
        ready_payload: bytes,
        disposer: Callable[[str, asyncio.subprocess.Process | None], Awaitable[None]],
        *,
        attached: bool = True,
        template: str = "analytics",
    ) -> _GatewayPersistentSession:
        entry = _GatewayPersistentSession(
            session_key=session_key,
            container_name=container_name,
            proc=proc,
            ready_payload=ready_payload,
            attached=attached,
            evicted=False,
            last_activity=time.monotonic(),
            disposer=disposer,
            template=str(template or "analytics").strip().lower() or "analytics",
        )
        old: _GatewayPersistentSession | None = None
        async with self._lock:
            existing = self._sessions.get(session_key)
            if existing is not None:
                existing.evicted = True
                old = existing
            self._sessions[session_key] = entry
            self._sessions.move_to_end(session_key)
        if old is not None:
            await old.disposer(old.container_name, old.proc)
        return entry

    async def get_entry(
        self,
        session_key: str,
        *,
        expected_template: str | None = None,
    ) -> _GatewayPersistentSession | None:
        stale: _GatewayPersistentSession | None = None
        exp_tpl = str(expected_template or "").strip().lower() if expected_template else ""
        async with self._lock:
            entry = self._sessions.get(session_key)
            if entry is None:
                return None
            if entry.proc.returncode is not None or entry.evicted:
                self._sessions.pop(session_key, None)
                entry.evicted = True
                stale = entry
            elif exp_tpl and not entry.attached and entry.template != exp_tpl:
                self._sessions.pop(session_key, None)
                entry.evicted = True
                stale = entry
            else:
                entry.last_activity = time.monotonic()
                self._sessions.move_to_end(session_key)
                return entry
        if stale is not None:
            await stale.disposer(stale.container_name, stale.proc)
        return None

    async def set_active_bg_jobs(self, session_key: str, running_count: int) -> None:
        val = max(0, int(running_count or 0))
        async with self._lock:
            entry = self._sessions.get(session_key)
            if entry is None:
                return
            entry.active_bg_jobs = val
            if val > 0:
                if entry.bg_pinned_since <= 0:
                    entry.bg_pinned_since = time.monotonic()
            else:
                entry.bg_pinned_since = 0.0
            entry.last_activity = time.monotonic()

    async def pin_pty(self, session_key: str) -> _GatewayPersistentSession | None:
        async with self._lock:
            entry = self._sessions.get(session_key)
            if entry is None or entry.proc.returncode is not None or entry.evicted:
                return None
            entry.pty_pin_count += 1
            entry.last_activity = time.monotonic()
            self._sessions.move_to_end(session_key)
            return entry

    async def unpin_pty(self, session_key: str) -> None:
        async with self._lock:
            entry = self._sessions.get(session_key)
            if entry is None:
                return
            entry.pty_pin_count = max(0, entry.pty_pin_count - 1)
            entry.last_activity = time.monotonic()

    async def detach_or_dispose(
        self,
        entry: _GatewayPersistentSession,
        *,
        keep_alive: bool,
    ) -> bool:
        dispose = False
        async with self._lock:
            current = self._sessions.get(entry.session_key)
            if (
                keep_alive
                and current is entry
                and not entry.evicted
                and entry.proc.returncode is None
            ):
                entry.attached = False
                entry.last_activity = time.monotonic()
                self._sessions.move_to_end(entry.session_key)
            else:
                if current is entry:
                    self._sessions.pop(entry.session_key, None)
                entry.evicted = True
                dispose = True
        if dispose:
            await entry.disposer(entry.container_name, entry.proc)
            return False
        return True

    async def evict_one_idle(self) -> bool:
        now = time.monotonic()
        target: _GatewayPersistentSession | None = None
        async with self._lock:
            for key, entry in list(self._sessions.items()):
                if not entry.attached and entry.pty_pin_count <= 0 and not entry.is_bg_pinned(now):
                    self._sessions.pop(key, None)
                    entry.evicted = True
                    target = entry
                    break
        if target is None:
            return False
        await target.disposer(target.container_name, target.proc)
        return True

    async def delete_session(self, session_key: str) -> bool:
        async with self._lock:
            entry = self._sessions.pop(session_key, None)
            if entry is None:
                return False
            entry.evicted = True
        await entry.disposer(entry.container_name, entry.proc)
        return True

    async def delete_prefix(self, prefix: str) -> int:
        clean = str(prefix or "")
        if not clean:
            return 0
        exact = clean[:-1] if clean.endswith(":") else clean
        targets: list[_GatewayPersistentSession] = []
        async with self._lock:
            for key in list(self._sessions.keys()):
                if key == exact or key.startswith(clean):
                    entry = self._sessions.pop(key)
                    entry.evicted = True
                    targets.append(entry)
        if targets:
            await asyncio.gather(
                *(entry.disposer(entry.container_name, entry.proc) for entry in targets),
                return_exceptions=True,
            )
        return len(targets)

    async def prune_idle(self) -> int:
        now = time.monotonic()
        stale: list[_GatewayPersistentSession] = []
        async with self._lock:
            for key, entry in list(self._sessions.items()):
                if entry.attached or entry.pty_pin_count > 0:
                    continue
                if entry.proc.returncode is not None:
                    self._sessions.pop(key, None)
                    entry.evicted = True
                    stale.append(entry)
                elif not entry.is_bg_pinned(now) and (now - entry.last_activity) >= self.idle_ttl_seconds:
                    self._sessions.pop(key, None)
                    entry.evicted = True
                    stale.append(entry)
        if stale:
            await asyncio.gather(
                *(entry.disposer(entry.container_name, entry.proc) for entry in stale),
                return_exceptions=True,
            )
        return len(stale)

    async def close_all(self) -> int:
        async with self._lock:
            targets = list(self._sessions.values())
            for entry in targets:
                entry.evicted = True
            self._sessions.clear()
        if targets:
            await asyncio.gather(
                *(entry.disposer(entry.container_name, entry.proc) for entry in targets),
                return_exceptions=True,
            )
        return len(targets)


@dataclass
class _WarmContainer:
    container_name: str
    proc: asyncio.subprocess.Process
    ready_payload: bytes
    created_at: float


async def _dispose_container(
    docker_bin: str,
    container_name: str,
    proc: asyncio.subprocess.Process | None,
    env: dict[str, str],
) -> None:
    if proc is not None and proc.returncode is None:
        with suppress(ProcessLookupError, Exception):
            proc.kill()
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
    await asyncio.to_thread(remove_container_best_effort, docker_bin, container_name, env)


class SandboxWarmPool:
    """Maintains pre-started, pre-imported single-use containers for low-latency sessions."""

    def __init__(
        self,
        config: SandboxConfig,
        env: dict[str, str],
        *,
        target_size: int = 0,
        ttl_seconds: float = 600.0,
    ) -> None:
        self.config = config
        self.env = env
        self.target_size = max(0, int(target_size))
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self._docker_bin: str | None = None
        self._ready: deque[_WarmContainer] = deque()
        self._booting: set[tuple[str, asyncio.subprocess.Process]] = set()
        self._closed = False
        self._wake = asyncio.Event()
        self._maintainer: asyncio.Task[None] | None = None

    @property
    def ready_count(self) -> int:
        now = time.monotonic()
        return sum(
            1
            for item in self._ready
            if item.proc.returncode is None and (now - item.created_at) < self.ttl_seconds
        )

    async def start(self) -> None:
        if self.target_size <= 0:
            return
        self._docker_bin = shutil.which("docker")
        if not self._docker_bin:
            logger.warning("Docker unavailable; warm pool disabled.")
            return
        try:
            await asyncio.to_thread(verify_docker_image, self._docker_bin, self.config.image, self.env)
        except SandboxUnavailableError as exc:
            logger.warning("Sandbox warm pool image verification failed: %s", exc)
            return
        self._closed = False
        self._maintainer = asyncio.create_task(self._maintain_loop(), name="SandboxWarmPool")

    async def _spawn_one(self) -> _WarmContainer | None:
        docker_bin = self._docker_bin
        if not docker_bin or self._closed:
            return None
        container_name = f"nova-studio-sb-{uuid.uuid4().hex}"
        cmd = build_docker_run_command(docker_bin, self.config, container_name)
        proc: asyncio.subprocess.Process | None = None
        tracked: tuple[str, asyncio.subprocess.Process] | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            tracked = (container_name, proc)
            self._booting.add(tracked)
            assert proc.stdout is not None
            header = await asyncio.wait_for(proc.stdout.readexactly(4), timeout=25.0)
            size = struct.unpack("!I", header)[0]
            if size > MAX_IPC_BYTES:
                raise RuntimeError("warm container ready frame exceeds limit")
            payload = await asyncio.wait_for(proc.stdout.readexactly(size), timeout=25.0)
            msg = unpack_payload(payload)
            if msg.get("kind") != "ready":
                raise RuntimeError(f"unexpected warm container frame: {msg.get('kind')}")
            if self._closed:
                await _dispose_container(docker_bin, container_name, proc, self.env)
                return None
            return _WarmContainer(
                container_name=container_name,
                proc=proc,
                ready_payload=payload,
                created_at=time.monotonic(),
            )
        except asyncio.CancelledError:
            await _dispose_container(docker_bin, container_name, proc, self.env)
            raise
        except Exception as exc:
            logger.warning("Warm container startup failed (%s): %s", container_name, exc)
            await _dispose_container(docker_bin, container_name, proc, self.env)
            return None
        finally:
            if tracked is not None:
                self._booting.discard(tracked)

    async def _prune_stale(self) -> None:
        docker_bin = self._docker_bin
        if not docker_bin:
            return
        now = time.monotonic()
        stale: list[_WarmContainer] = []
        kept: deque[_WarmContainer] = deque()
        while self._ready:
            item = self._ready.popleft()
            if item.proc.returncode is None and (now - item.created_at) < self.ttl_seconds:
                kept.append(item)
            else:
                stale.append(item)
        self._ready = kept
        for item in stale:
            await _dispose_container(docker_bin, item.container_name, item.proc, self.env)

    async def _maintain_loop(self) -> None:
        sweep_interval = min(30.0, max(1.0, self.ttl_seconds / 4.0))
        while not self._closed:
            self._wake.clear()
            await self._prune_stale()
            deficit = self.target_size - len(self._ready)
            if deficit > 0 and not self._closed:
                results = await asyncio.gather(
                    *(self._spawn_one() for _ in range(deficit)),
                    return_exceptions=True,
                )
                for item in results:
                    if isinstance(item, _WarmContainer):
                        if self._closed:
                            assert self._docker_bin is not None
                            await _dispose_container(self._docker_bin, item.container_name, item.proc, self.env)
                        else:
                            self._ready.append(item)
            if self._closed:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=sweep_interval)
            except TimeoutError:
                continue

    async def acquire(self) -> _WarmContainer | None:
        if self.target_size <= 0 or self._closed:
            return None
        docker_bin = self._docker_bin
        now = time.monotonic()
        stale: list[_WarmContainer] = []
        selected: _WarmContainer | None = None
        while self._ready:
            item = self._ready.popleft()
            if item.proc.returncode is None and (now - item.created_at) < self.ttl_seconds:
                selected = item
                break
            stale.append(item)
        if stale and docker_bin:
            for item in stale:
                asyncio.create_task(
                    _dispose_container(docker_bin, item.container_name, item.proc, self.env)
                )
        self._wake.set()
        return selected

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        maintainer = self._maintainer
        self._maintainer = None
        if maintainer is not None:
            maintainer.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await maintainer
        docker_bin = self._docker_bin or shutil.which("docker")
        to_dispose: list[tuple[str, asyncio.subprocess.Process]] = []
        while self._ready:
            item = self._ready.popleft()
            to_dispose.append((item.container_name, item.proc))
        if self._booting:
            to_dispose.extend(list(self._booting))
            self._booting.clear()
        if docker_bin and to_dispose:
            await asyncio.gather(
                *(
                    _dispose_container(docker_bin, name, proc, self.env)
                    for name, proc in to_dispose
                ),
                return_exceptions=True,
            )


def create_sandbox_gateway_app(
    *,
    auth_token: str | None = None,
    config: SandboxConfig | None = None,
    warm_pool_size: int | None = None,
    warm_pool_ttl_seconds: float | None = None,
    preimport_modules: tuple[str, ...] | None = None,
    bind_host: str = "127.0.0.1",
    max_sessions: int | None = None,
    session_idle_ttl_seconds: float | None = None,
    advertise_url: str | None = None,
    gateway_id: str | None = None,
    registry_db_path: str | None = None,
    capabilities: tuple[str, ...] = ("code", "browser"),
    heartbeat_interval_seconds: float = DEFAULT_GATEWAY_HEARTBEAT_INTERVAL_SECONDS,
    container_spawner: Callable[[], Awaitable[tuple[str, asyncio.subprocess.Process, bytes]]] | None = None,
    container_disposer: Callable[[str, asyncio.subprocess.Process | None], Awaitable[None]] | None = None,
    pty_spawner: PtySpawner | None = None,
) -> FastAPI:
    """Create a standalone FastAPI app that hosts hardened sandbox containers."""
    if not auth_token and not _is_loopback_host(bind_host):
        raise RuntimeError(
            f"Refusing to bind sandbox gateway to non-loopback host '{bind_host}' "
            "without NOVA_STUDIO_SANDBOX_GATEWAY_TOKEN configured."
        )
    effective_max_sessions = _resolve_max_sessions(max_sessions)
    effective_idle_ttl = _resolve_idle_ttl_seconds(session_idle_ttl_seconds)
    eff_advertise_url = str(advertise_url or "").strip()
    eff_gateway_id = derive_gateway_id(eff_advertise_url or uuid.uuid4().hex, gateway_id)
    eff_capabilities = tuple(
        c for c in (str(x or "").strip().lower() for x in capabilities) if c in {"code", "browser"}
    ) or ("code", "browser")
    eff_hb_interval = max(0.05, float(heartbeat_interval_seconds or DEFAULT_GATEWAY_HEARTBEAT_INTERVAL_SECONDS))
    drain_state = {"status": "active"}
    registry_store = SandboxGatewayRegistryStore(registry_db_path) if eff_advertise_url else None
    active_ephemeral = 0
    active_lock = asyncio.Lock()
    session_registry = GatewaySessionRegistry(idle_ttl_seconds=effective_idle_ttl)
    pty_manager = SandboxPtyManager(
        max_sessions=effective_max_sessions,
        idle_ttl_seconds=effective_idle_ttl,
        spawner=pty_spawner or spawn_docker_exec_pty,
    )

    cfg = config or load_sandbox_config()
    if cfg.backend != "docker":
        # Gateway itself always spawns hardened local Docker containers (or gVisor/Kata runtime).
        cfg = replace(cfg, backend="docker")
    if warm_pool_size is not None:
        cfg = replace(cfg, warm_pool_size=max(0, int(warm_pool_size)))
    if warm_pool_ttl_seconds is not None:
        cfg = replace(cfg, warm_pool_ttl_seconds=max(1.0, float(warm_pool_ttl_seconds)))
    if preimport_modules is not None:
        cfg = replace(cfg, preimport_modules=tuple(preimport_modules))

    env = safe_docker_env()
    _container_proxies: dict[str, Any] = {}
    pool = SandboxWarmPool(
        cfg,
        env,
        target_size=cfg.warm_pool_size,
        ttl_seconds=cfg.warm_pool_ttl_seconds,
    )

    def _stop_container_proxy(name: str) -> None:
        proxy = _container_proxies.pop(name, None)
        if proxy is not None:
            with suppress(Exception):
                proxy.stop()

    async def _default_disposer(name: str, proc: asyncio.subprocess.Process | None) -> None:
        docker_bin = shutil.which("docker")
        try:
            if container_disposer is not None:
                await container_disposer(name, proc)
                return
            await _dispose_container(docker_bin or "docker", name, proc, env)
        finally:
            _stop_container_proxy(name)

    async def _read_ready_frame(proc: asyncio.subprocess.Process) -> bytes:
        assert proc.stdout is not None
        header = await asyncio.wait_for(proc.stdout.readexactly(4), timeout=25.0)
        size = struct.unpack("!I", header)[0]
        if size > MAX_IPC_BYTES:
            raise RuntimeError("sandbox ready frame exceeds limit")
        payload = await asyncio.wait_for(proc.stdout.readexactly(size), timeout=25.0)
        msg = unpack_payload(payload)
        if msg.get("kind") != "ready":
            raise RuntimeError(f"unexpected sandbox startup frame: {msg.get('kind')}")
        return payload

    from .templates import (
        get_sandbox_template,
        list_sandbox_templates_public,
        normalize_sandbox_template,
        resolve_sandbox_config_for_template,
    )

    async def _spawn_container_with_ready(
        docker_bin: str | None,
        *,
        template_cfg: SandboxConfig | None = None,
    ) -> tuple[str, asyncio.subprocess.Process, bytes]:
        eff_cfg = template_cfg or cfg
        if container_spawner is not None:
            return await container_spawner()
        if eff_cfg.template == "analytics":
            warm = await pool.acquire()
            if warm is not None:
                return warm.container_name, warm.proc, warm.ready_payload
        assert docker_bin is not None
        name = f"nova-studio-sb-{uuid.uuid4().hex}"
        proxy = None
        proxy_url = ""
        extra_hosts: tuple[str, ...] = ()
        if eff_cfg.template == "coding" and eff_cfg.egress_allowed_domains:
            from .egress_proxy import prepare_coding_egress_network

            proxy, proxy_url, extra_hosts = await asyncio.to_thread(
                prepare_coding_egress_network,
                docker_bin,
                eff_cfg,
                env,
            )
            if proxy is not None:
                _container_proxies[name] = proxy
        cmd_kwargs: dict[str, Any] = {}
        if proxy_url or extra_hosts:
            cmd_kwargs["proxy_url"] = proxy_url
            cmd_kwargs["extra_hosts"] = extra_hosts
        cmd = build_docker_run_command(docker_bin, eff_cfg, name, **cmd_kwargs)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except BaseException:
            _stop_container_proxy(name)
            raise
        try:
            ready_payload = await _read_ready_frame(proc)
        except BaseException:
            await _default_disposer(name, proc)
            raise
        return name, proc, ready_payload

    async def _reaper_loop() -> None:
        interval = max(0.05, min(30.0, effective_idle_ttl / 4.0))
        while True:
            await asyncio.sleep(interval)
            with suppress(Exception):
                await asyncio.to_thread(pty_manager.prune_idle)
            with suppress(Exception):
                await session_registry.prune_idle()

    browser_registry: Any | None = None
    browser_pool: Any | None = None
    eff_browser_max = 8
    with suppress(Exception):
        from ..browser.gateway import create_browser_gateway_router
        from ..browser.live_registry import BrowserLiveRegistry
        from ..browser.session import PersistentBrowserSessionPool, _resolve_max_active_sessions

        eff_browser_max = int(_resolve_max_active_sessions())
        browser_registry = BrowserLiveRegistry()
        browser_pool = PersistentBrowserSessionPool(live_registry=browser_registry)

    def _publish_heartbeat_sync() -> None:
        if registry_store is None or not eff_advertise_url:
            return
        code_active = active_ephemeral + session_registry.total_count
        browser_active = int(browser_pool.stats()["active_sessions"]) if browser_pool is not None else 0
        registry_store.heartbeat_node(
            gateway_id=eff_gateway_id,
            advertise_url=eff_advertise_url,
            capabilities=eff_capabilities,
            status=drain_state["status"],
            code_active=code_active,
            code_max=effective_max_sessions,
            browser_active=browser_active,
            browser_max=eff_browser_max,
            image=cfg.image,
            runtime=cfg.docker_runtime or "default",
            warm_pool_size=pool.target_size,
            warm_pool_ready=pool.ready_count,
        )

    async def _heartbeat_loop() -> None:
        while True:
            await asyncio.sleep(eff_hb_interval)
            with suppress(Exception):
                await asyncio.to_thread(_publish_heartbeat_sync)
            if registry_store is not None:
                with suppress(Exception):
                    await asyncio.to_thread(registry_store.prune_expired_routes)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if container_spawner is None:
            validate_docker_runtime_policy(cfg)
            await pool.start()
        if registry_store is not None:
            with suppress(Exception):
                await asyncio.to_thread(_publish_heartbeat_sync)
        reaper_task = asyncio.create_task(_reaper_loop(), name="GatewaySessionReaper")
        hb_task = (
            asyncio.create_task(_heartbeat_loop(), name="GatewayRegistryHeartbeat")
            if registry_store is not None
            else None
        )
        try:
            yield
        finally:
            reaper_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await reaper_task
            if hb_task is not None:
                hb_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await hb_task
            await asyncio.to_thread(pty_manager.close_all)
            await session_registry.close_all()
            if browser_pool is not None:
                with suppress(Exception):
                    browser_pool.close_all()
            if registry_store is not None:
                with suppress(Exception):
                    await asyncio.to_thread(registry_store.deregister_node, eff_gateway_id)
            if container_spawner is None:
                await pool.close()
            for cname in list(_container_proxies.keys()):
                _stop_container_proxy(cname)

    app = FastAPI(title="Nova Studio Sandbox Gateway", version="1.2.0", lifespan=lifespan)
    if browser_pool is not None and browser_registry is not None:
        app.include_router(
            create_browser_gateway_router(
                auth_token=auth_token,
                pool=browser_pool,
                live_registry=browser_registry,
            )
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        pstats = session_registry.stats()
        coding_egress_domains: list[str] = []
        with suppress(Exception):
            coding_cfg = resolve_sandbox_config_for_template(cfg, "coding")
            coding_egress_domains = list(coding_cfg.egress_allowed_domains)
        return {
            "status": "ok",
            "gateway_id": eff_gateway_id,
            "gateway_status": drain_state["status"],
            "capabilities": list(eff_capabilities),
            "backend": "docker",
            "image": cfg.image,
            "runtime": cfg.docker_runtime,
            "warm_pool_size": pool.target_size,
            "warm_pool_ready": pool.ready_count,
            "active_sessions": active_ephemeral + pstats["attached"],
            "max_sessions": effective_max_sessions,
            "persistent_sessions": pstats,
            "pty_sessions": pty_manager.stats(),
            "browser_active_sessions": int(browser_pool.stats()["active_sessions"]) if browser_pool is not None else 0,
            "browser_max_sessions": eff_browser_max,
            "preimport": list(cfg.preimport_modules),
            "templates": list_sandbox_templates_public(cfg),
            "coding_egress_enabled": bool(coding_egress_domains),
            "coding_egress_domains": coding_egress_domains,
        }

    @app.post("/v1/gateway/drain")
    async def drain_gateway(request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        drain_state["status"] = "draining"
        if registry_store is not None:
            with suppress(Exception):
                await asyncio.to_thread(_publish_heartbeat_sync)
        return {
            "ok": True,
            "gateway_id": eff_gateway_id,
            "status": "draining",
            "code_sessions": active_ephemeral + session_registry.total_count,
            "browser_sessions": int(browser_pool.stats()["active_sessions"]) if browser_pool is not None else 0,
        }

    @app.post("/v1/gateway/activate")
    async def activate_gateway(request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        drain_state["status"] = "active"
        if registry_store is not None:
            with suppress(Exception):
                await asyncio.to_thread(_publish_heartbeat_sync)
        return {
            "ok": True,
            "gateway_id": eff_gateway_id,
            "status": "active",
        }

    async def _ensure_persistent_container(
        session_key: str,
        *,
        template: str | None = None,
    ) -> tuple[_GatewayPersistentSession, bool]:
        nonlocal active_ephemeral
        norm_tpl = normalize_sandbox_template(template)
        req_cfg = resolve_sandbox_config_for_template(cfg, norm_tpl)
        await session_registry.prune_idle()
        existing = await session_registry.get_entry(session_key, expected_template=norm_tpl)
        if existing is not None:
            return existing, False
        docker_bin: str | None = None
        if container_spawner is None:
            validate_docker_runtime_policy(req_cfg)
            docker_bin = shutil.which("docker")
            if not docker_bin:
                raise SandboxUnavailableError("Docker unavailable")
            await asyncio.to_thread(
                verify_docker_image,
                docker_bin,
                req_cfg.image,
                env,
                dockerfile_hint=get_sandbox_template(req_cfg.template).dockerfile,
            )
        async with active_lock:
            if (active_ephemeral + session_registry.total_count) >= effective_max_sessions:
                evicted = await session_registry.evict_one_idle()
                if not evicted or (active_ephemeral + session_registry.total_count) >= effective_max_sessions:
                    raise RuntimeError("Sandbox capacity exceeded")
        container_name, proc, ready_payload = await _spawn_container_with_ready(
            docker_bin, template_cfg=req_cfg
        )
        entry = await session_registry.register_attached(
            session_key,
            container_name,
            proc,
            ready_payload,
            _default_disposer,
            attached=False,
            template=req_cfg.template,
        )
        return entry, True

    @app.delete("/v1/sandbox/sessions/{session_key}")
    async def delete_persistent_session(session_key: str, request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        clean_key = _sanitize_session_key(session_key)
        if not clean_key:
            raise HTTPException(status_code=400, detail="Invalid session_key")
        await asyncio.to_thread(pty_manager.close_session, clean_key)
        deleted = await session_registry.delete_session(clean_key)
        return {"ok": True, "deleted": deleted, "session_key": clean_key}

    @app.delete("/v1/sandbox/sessions")
    async def delete_persistent_sessions_by_prefix(
        request: Request,
        prefix: str = Query(..., min_length=1, max_length=MAX_SESSION_KEY_LENGTH),
    ) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        clean_prefix = _sanitize_session_key(prefix)
        if not clean_prefix:
            raise HTTPException(status_code=400, detail="Invalid prefix")
        await asyncio.to_thread(pty_manager.close_prefix, clean_prefix)
        deleted_count = await session_registry.delete_prefix(clean_prefix)
        return {"ok": True, "deleted_count": deleted_count, "prefix": clean_prefix}

    @app.post("/v1/sandbox/terminal/ensure")
    async def ensure_terminal_session(request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        body = await request.json()
        clean_key = _sanitize_session_key(body.get("session_key") if isinstance(body, dict) else "")
        req_template = body.get("template") if isinstance(body, dict) else None
        if not clean_key:
            raise HTTPException(status_code=400, detail="Invalid session_key")
        try:
            entry, created = await _ensure_persistent_container(clean_key, template=req_template)
        except SandboxUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        return {
            "ok": True,
            "session_key": clean_key,
            "template": entry.template,
            "container_name": entry.container_name,
            "created": created,
            "pty_active": pty_manager.get_session(clean_key) is not None,
        }

    @app.post("/v1/sandbox/sessions/{session_key}/work/push")
    async def push_session_work(session_key: str, request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        clean_key = _sanitize_session_key(session_key)
        if not clean_key:
            raise HTTPException(status_code=400, detail="Invalid session_key")
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Invalid payload")
        want_ensure = bool(body.get("ensure", True))
        req_template = body.get("template")
        prune = bool(body.get("prune_writable_areas", False))
        ensure_standard_dirs = bool(body.get("ensure_standard_dirs", False))
        files = list(body.get("files") or [])
        entry = await session_registry.get_entry(clean_key)
        created = False
        if entry is None:
            if not want_ensure:
                raise HTTPException(status_code=404, detail="Sandbox session not found")
            try:
                entry, created = await _ensure_persistent_container(clean_key, template=req_template)
            except SandboxUnavailableError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise HTTPException(status_code=503, detail="Docker unavailable")
        result = await asyncio.to_thread(
            push_files_to_container,
            docker_bin,
            entry.container_name,
            files,
            env=env,
            prune_writable_areas=prune,
            ensure_standard_dirs=ensure_standard_dirs,
        )
        return {**result, "container_name": entry.container_name, "created": created}

    @app.get("/v1/sandbox/sessions/{session_key}/work/manifest")
    async def get_session_work_manifest(session_key: str, request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        clean_key = _sanitize_session_key(session_key)
        if not clean_key:
            raise HTTPException(status_code=400, detail="Invalid session_key")
        entry = await session_registry.get_entry(clean_key)
        if entry is None:
            raise HTTPException(status_code=404, detail="Sandbox session not found")
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise HTTPException(status_code=503, detail="Docker unavailable")
        result = await asyncio.to_thread(
            list_container_work_manifest,
            docker_bin,
            entry.container_name,
            env=env,
        )
        return {**result, "container_name": entry.container_name}

    @app.get("/v1/sandbox/sessions/{session_key}/coding/diff")
    async def get_session_coding_diff(
        session_key: str,
        request: Request,
        action: str = Query(default="diff"),
        path: str = Query(default=""),
        stat_only: bool = Query(default=False),
        include_untracked: bool = Query(default=True),
    ) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        clean_key = _sanitize_session_key(session_key)
        if not clean_key:
            raise HTTPException(status_code=400, detail="Invalid session_key")
        entry = await session_registry.get_entry(clean_key)
        if entry is None:
            raise HTTPException(status_code=404, detail="Sandbox session not found")
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise HTTPException(status_code=503, detail="Docker unavailable")
        from .repo_snapshot import inspect_container_coding_diff

        result = await asyncio.to_thread(
            inspect_container_coding_diff,
            docker_bin,
            entry.container_name,
            env=env,
            action=action,
            path=path,
            stat_only=stat_only,
            include_untracked=include_untracked,
        )
        return {**result, "container_name": entry.container_name}

    @app.post("/v1/sandbox/sessions/{session_key}/work/pull")
    async def pull_session_work(session_key: str, request: Request) -> dict[str, Any]:
        if not _is_header_authorized(request.headers, auth_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        clean_key = _sanitize_session_key(session_key)
        if not clean_key:
            raise HTTPException(status_code=400, detail="Invalid session_key")
        only_paths: list[str] | None = None
        raw_body = await request.body()
        if raw_body and raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=400, detail="Invalid payload")
            raw_paths = parsed.get("paths")
            if raw_paths is not None:
                if not isinstance(raw_paths, list):
                    raise HTTPException(status_code=400, detail="paths must be a list")
                only_paths = [str(p) for p in raw_paths]
        entry = await session_registry.get_entry(clean_key)
        if entry is None:
            raise HTTPException(status_code=404, detail="Sandbox session not found")
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise HTTPException(status_code=503, detail="Docker unavailable")
        result = await asyncio.to_thread(
            pull_files_from_container,
            docker_bin,
            entry.container_name,
            only_paths=only_paths,
            env=env,
        )
        return {**result, "container_name": entry.container_name}

    @app.websocket("/v1/sandbox/terminal")
    async def sandbox_terminal(websocket: WebSocket) -> None:
        if not _is_authorized(websocket, auth_token):
            await websocket.close(code=1008, reason="Unauthorized")
            return
        clean_key = _sanitize_session_key(websocket.query_params.get("session_key"))
        if not clean_key:
            await websocket.close(code=1008, reason="Invalid session_key")
            return
        try:
            rows = int(websocket.query_params.get("rows") or DEFAULT_PTY_ROWS)
        except ValueError:
            rows = DEFAULT_PTY_ROWS
        try:
            cols = int(websocket.query_params.get("cols") or DEFAULT_PTY_COLS)
        except ValueError:
            cols = DEFAULT_PTY_COLS
        raw_ro = str(websocket.query_params.get("read_only") or "").strip().lower()
        is_read_only = raw_ro in {"1", "true", "yes"}
        raw_tpl = str(websocket.query_params.get("template") or "").strip()

        try:
            if raw_tpl:
                entry, _created = await _ensure_persistent_container(clean_key, template=raw_tpl)
            else:
                await session_registry.prune_idle()
                existing = await session_registry.get_entry(clean_key)
                if existing is not None:
                    entry = existing
                else:
                    entry, _created = await _ensure_persistent_container(clean_key)
        except SandboxUnavailableError as exc:
            await websocket.close(code=1011, reason=str(exc)[:120])
            return
        except RuntimeError as exc:
            await websocket.close(code=1013, reason=str(exc)[:120])
            return

        pinned = await session_registry.pin_pty(clean_key)
        if pinned is None:
            await websocket.close(code=1011, reason="Sandbox session unavailable")
            return

        try:
            docker_bin = shutil.which("docker") or "docker"
            if pty_spawner is None and not shutil.which("docker"):
                await websocket.close(code=1011, reason="Docker unavailable")
                return
            try:
                pty_session, reattached = await asyncio.to_thread(
                    pty_manager.ensure_session,
                    clean_key,
                    pinned.container_name,
                    docker_bin=docker_bin,
                    rows=rows,
                    cols=cols,
                    env=env,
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
                extra_ready={"gateway_id": eff_gateway_id},
            )
        finally:
            with anyio.CancelScope(shield=True):
                await session_registry.unpin_pty(clean_key)
            with suppress(Exception):
                await websocket.close()

    @app.websocket("/v1/sandbox/sessions")
    async def sandbox_session(websocket: WebSocket) -> None:
        nonlocal active_ephemeral
        if not _is_authorized(websocket, auth_token):
            await websocket.close(code=1008, reason="Unauthorized")
            return
        req_template = normalize_sandbox_template(websocket.query_params.get("template"))
        req_cfg = resolve_sandbox_config_for_template(cfg, req_template)
        docker_bin: str | None = None
        if container_spawner is None:
            try:
                validate_docker_runtime_policy(req_cfg)
            except SandboxUnavailableError as exc:
                await websocket.close(code=1011, reason=str(exc)[:120])
                return
            docker_bin = shutil.which("docker")
            if not docker_bin:
                await websocket.close(code=1011, reason="Docker unavailable")
                return
            try:
                await asyncio.to_thread(
                    verify_docker_image,
                    docker_bin,
                    req_cfg.image,
                    env,
                    dockerfile_hint=get_sandbox_template(req_cfg.template).dockerfile,
                )
            except SandboxUnavailableError as exc:
                await websocket.close(code=1011, reason=str(exc)[:120])
                return

        raw_persistent = str(websocket.query_params.get("persistent") or "").strip().lower()
        want_persistent = raw_persistent in {"1", "true", "yes"}
        session_key = _sanitize_session_key(websocket.query_params.get("session_key")) if want_persistent else ""

        managed_entry: _GatewayPersistentSession | None = None
        ephemeral_counted = False
        proc: asyncio.subprocess.Process | None = None
        container_name: str | None = None
        ready_payload: bytes | None = None
        keep_alive = False

        try:
            if session_key:
                await session_registry.prune_idle()
                existing, conflict_attached = await session_registry.try_attach_existing(
                    session_key, expected_template=req_cfg.template
                )
                if existing is not None:
                    managed_entry = existing
                    container_name = existing.container_name
                    proc = existing.proc
                    ready_payload = existing.ready_payload
                elif conflict_attached:
                    # Same session currently attached elsewhere: isolate this concurrent run in an ephemeral container.
                    session_key = ""

            if managed_entry is None:
                async with active_lock:
                    if (active_ephemeral + session_registry.total_count) >= effective_max_sessions:
                        evicted = await session_registry.evict_one_idle()
                        if not evicted or (active_ephemeral + session_registry.total_count) >= effective_max_sessions:
                            await websocket.close(code=1013, reason="Sandbox capacity exceeded")
                            return
                    if not session_key:
                        active_ephemeral += 1
                        ephemeral_counted = True

            await websocket.accept()
            if managed_entry is None:
                container_name, proc, ready_payload = await _spawn_container_with_ready(
                    docker_bin, template_cfg=req_cfg
                )
                if session_key:
                    managed_entry = await session_registry.register_attached(
                        session_key,
                        container_name,
                        proc,
                        ready_payload,
                        _default_disposer,
                        template=req_cfg.template,
                    )
            assert proc is not None and ready_payload is not None
            await websocket.send_bytes(ready_payload)

            async def _ws_to_container() -> None:
                nonlocal keep_alive
                assert proc is not None and proc.stdin is not None
                try:
                    while True:
                        payload = await websocket.receive_bytes()
                        if len(payload) > MAX_IPC_BYTES:
                            return
                        kind = ""
                        with suppress(Exception):
                            msg = unpack_payload(payload)
                            if isinstance(msg, dict):
                                kind = str(msg.get("kind") or "")
                        if kind == "detach" and managed_entry is not None:
                            keep_alive = True
                            return
                        if kind == "close":
                            keep_alive = False
                            proc.stdin.write(struct.pack("!I", len(payload)) + payload)
                            await proc.stdin.drain()
                            return
                        proc.stdin.write(struct.pack("!I", len(payload)) + payload)
                        await proc.stdin.drain()
                except (WebSocketDisconnect, BrokenPipeError, ConnectionResetError, OSError):
                    return

            async def _container_to_ws() -> None:
                assert proc is not None and proc.stdout is not None
                try:
                    while True:
                        header = await proc.stdout.readexactly(4)
                        size = struct.unpack("!I", header)[0]
                        if size > MAX_IPC_BYTES:
                            return
                        payload = await proc.stdout.readexactly(size)
                        if managed_entry is not None:
                            with suppress(Exception):
                                msg = unpack_payload(payload)
                                if isinstance(msg, dict) and msg.get("kind") == "shell_bg_result":
                                    if "running_bg_jobs" in msg and msg.get("running_bg_jobs") is not None:
                                        await session_registry.set_active_bg_jobs(
                                            managed_entry.session_key,
                                            int(msg["running_bg_jobs"] or 0),
                                        )
                        await websocket.send_bytes(payload)
                except (asyncio.IncompleteReadError, WebSocketDisconnect, RuntimeError, OSError):
                    return

            t1 = asyncio.create_task(_ws_to_container())
            t2 = asyncio.create_task(_container_to_ws())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in (*done, *pending):
                with suppress(asyncio.CancelledError, Exception):
                    await task
        finally:
            with anyio.CancelScope(shield=True):
                if ephemeral_counted:
                    async with active_lock:
                        active_ephemeral = max(0, active_ephemeral - 1)
                if managed_entry is not None:
                    await session_registry.detach_or_dispose(managed_entry, keep_alive=keep_alive)
                elif container_name is not None:
                    await _default_disposer(container_name, proc)
            with suppress(Exception):
                await websocket.close()

    return app


__all__ = ["GatewaySessionRegistry", "SandboxWarmPool", "create_sandbox_gateway_app"]
