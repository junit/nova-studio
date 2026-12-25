"""FastAPI WebSocket gateway exposing Nova Studio's hardened Docker sandbox remotely."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import shutil
import struct
import subprocess
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from .docker_backend import (
    build_docker_run_command,
    remove_container_best_effort,
    safe_docker_env,
    validate_docker_runtime_policy,
    verify_docker_image,
)
from .protocol import (
    MAX_IPC_BYTES,
    SandboxConfig,
    SandboxUnavailableError,
    load_sandbox_config,
    unpack_payload,
)

logger = logging.getLogger("tim.agent.sandbox.gateway")

DEFAULT_MAX_SANDBOX_SESSIONS = 16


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


def _is_authorized(websocket: WebSocket, auth_token: str | None) -> bool:
    if not auth_token:
        return True
    header = websocket.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return False
    provided = header[7:].strip()
    return hmac.compare_digest(provided, auth_token)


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
) -> FastAPI:
    """Create a standalone FastAPI app that hosts hardened sandbox containers."""
    if not auth_token and not _is_loopback_host(bind_host):
        raise RuntimeError(
            f"Refusing to bind sandbox gateway to non-loopback host '{bind_host}' "
            "without NOVA_STUDIO_SANDBOX_GATEWAY_TOKEN configured."
        )
    effective_max_sessions = _resolve_max_sessions(max_sessions)
    active_sessions = 0
    active_lock = asyncio.Lock()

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
    pool = SandboxWarmPool(
        cfg,
        env,
        target_size=cfg.warm_pool_size,
        ttl_seconds=cfg.warm_pool_ttl_seconds,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        validate_docker_runtime_policy(cfg)
        await pool.start()
        try:
            yield
        finally:
            await pool.close()

    app = FastAPI(title="Nova Studio Sandbox Gateway", version="1.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "backend": "docker",
            "image": cfg.image,
            "runtime": cfg.docker_runtime,
            "warm_pool_size": pool.target_size,
            "warm_pool_ready": pool.ready_count,
            "active_sessions": active_sessions,
            "max_sessions": effective_max_sessions,
            "preimport": list(cfg.preimport_modules),
        }

    @app.websocket("/v1/sandbox/sessions")
    async def sandbox_session(websocket: WebSocket) -> None:
        nonlocal active_sessions
        if not _is_authorized(websocket, auth_token):
            await websocket.close(code=1008, reason="Unauthorized")
            return
        try:
            validate_docker_runtime_policy(cfg)
        except SandboxUnavailableError as exc:
            await websocket.close(code=1011, reason=str(exc)[:120])
            return
        docker_bin = shutil.which("docker")
        if not docker_bin:
            await websocket.close(code=1011, reason="Docker unavailable")
            return
        try:
            await asyncio.to_thread(verify_docker_image, docker_bin, cfg.image, env)
        except SandboxUnavailableError as exc:
            await websocket.close(code=1011, reason=str(exc)[:120])
            return

        async with active_lock:
            if active_sessions >= effective_max_sessions:
                await websocket.close(code=1013, reason="Sandbox capacity exceeded")
                return
            active_sessions += 1

        warm = None
        proc: asyncio.subprocess.Process | None = None
        container_name: str | None = None
        try:
            await websocket.accept()
            warm = await pool.acquire()
            if warm is not None:
                container_name = warm.container_name
                proc = warm.proc
                await websocket.send_bytes(warm.ready_payload)
            else:
                container_name = f"nova-studio-sb-{uuid.uuid4().hex}"
                cmd = build_docker_run_command(docker_bin, cfg, container_name)
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )

            async def _ws_to_container() -> None:
                assert proc is not None and proc.stdin is not None
                try:
                    while True:
                        payload = await websocket.receive_bytes()
                        if len(payload) > MAX_IPC_BYTES:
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
            async with active_lock:
                active_sessions = max(0, active_sessions - 1)
            if container_name is not None:
                await _dispose_container(docker_bin, container_name, proc, env)
            with suppress(Exception):
                await websocket.close()

    return app


__all__ = ["SandboxWarmPool", "create_sandbox_gateway_app"]
