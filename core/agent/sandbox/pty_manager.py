"""Interactive PTY session manager for local and gateway Docker sandboxes."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import pty
import signal
import struct
import subprocess
import termios
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("tim.agent.sandbox.pty")

DEFAULT_PTY_ROWS = 24
DEFAULT_PTY_COLS = 80
MIN_PTY_ROWS = 5
MAX_PTY_ROWS = 200
MIN_PTY_COLS = 20
MAX_PTY_COLS = 400
MAX_SCROLLBACK_BYTES = 64 * 1024
MAX_SUBSCRIBER_QUEUE_ITEMS = 256
DEFAULT_MAX_PTY_SESSIONS = 16
DEFAULT_PTY_IDLE_TTL_SECONDS = 600.0


def clamp_terminal_size(rows: int | None, cols: int | None) -> tuple[int, int]:
    """Clamp terminal dimensions to safe PTY bounds."""
    try:
        r = int(rows if rows is not None else DEFAULT_PTY_ROWS)
    except (TypeError, ValueError):
        r = DEFAULT_PTY_ROWS
    try:
        c = int(cols if cols is not None else DEFAULT_PTY_COLS)
    except (TypeError, ValueError):
        c = DEFAULT_PTY_COLS
    return (
        max(MIN_PTY_ROWS, min(MAX_PTY_ROWS, r)),
        max(MIN_PTY_COLS, min(MAX_PTY_COLS, c)),
    )


def _set_fd_winsize(fd: int, rows: int, cols: int) -> None:
    packed = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


@dataclass
class SpawnedPtyHandle:
    """Handle returned by a PTY spawner (real docker exec or fake in tests)."""

    master_fd: int
    proc: Any
    on_resize: Callable[[int, int], None] | None = None
    on_close: Callable[[], None] | None = None


PtySpawner = Callable[..., SpawnedPtyHandle]


def spawn_docker_exec_pty(
    docker_bin: str,
    container_name: str,
    *,
    rows: int = DEFAULT_PTY_ROWS,
    cols: int = DEFAULT_PTY_COLS,
    env: dict[str, str] | None = None,
) -> SpawnedPtyHandle:
    """Spawn an interactive bash shell inside ``container_name`` attached to a PTY."""
    safe_rows, safe_cols = clamp_terminal_size(rows, cols)
    master_fd, slave_fd = pty.openpty()
    try:
        _set_fd_winsize(master_fd, safe_rows, safe_cols)
        cmd = [
            docker_bin,
            "exec",
            "-i",
            "-t",
            "-e",
            "TERM=xterm-256color",
            "-e",
            "COLORTERM=truecolor",
            "-e",
            "LANG=C.UTF-8",
            "-e",
            r"PS1=\[\033[1;34m\]sandbox\[\033[0m\]:\[\033[1;32m\]\w\[\033[0m\]\$ ",
            "-w",
            "/work",
            container_name,
            "/bin/bash",
            "--norc",
            "--noprofile",
            "-i",
        ]
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
    except BaseException:
        with suppress(OSError):
            os.close(master_fd)
        raise
    finally:
        # Parent must close slave_fd immediately so EOF arrives when child exits.
        with suppress(OSError):
            os.close(slave_fd)
    return SpawnedPtyHandle(master_fd=master_fd, proc=proc)


def _enqueue_from_thread(
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[bytes | None],
    item: bytes | None,
) -> None:
    def _deliver() -> None:
        if queue.full():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(item)

    if loop.is_closed():
        return
    with suppress(RuntimeError):
        loop.call_soon_threadsafe(_deliver)


class SandboxPtySession:
    """Thread-safe PTY session with bounded scrollback and async fan-out."""

    def __init__(
        self,
        *,
        session_key: str,
        container_name: str,
        handle: SpawnedPtyHandle,
        rows: int = DEFAULT_PTY_ROWS,
        cols: int = DEFAULT_PTY_COLS,
        scrollback_limit: int = MAX_SCROLLBACK_BYTES,
    ) -> None:
        self.session_key = session_key
        self.container_name = container_name
        self._handle = handle
        self._master_fd: int | None = handle.master_fd
        self._proc = handle.proc
        self._scrollback_limit = max(1024, int(scrollback_limit))
        self.rows, self.cols = clamp_terminal_size(rows, cols)
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._scrollback = bytearray()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[bytes | None]]] = []
        self._closed = False
        self._exited = False
        self.exit_code: int | None = None
        self.last_activity = time.monotonic()
        self._reader_thread = threading.Thread(
            target=self._read_loop,
            daemon=True,
            name=f"SandboxPty-{session_key[-12:]}",
        )
        self._reader_thread.start()

    @property
    def is_alive(self) -> bool:
        with self._lock:
            if self._closed or self._exited:
                return False
            poll = getattr(self._proc, "poll", None)
            if callable(poll):
                rc = poll()
                if rc is not None:
                    self._exited = True
                    self.exit_code = int(rc)
                    return False
            return True

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def _append_scrollback_locked(self, data: bytes) -> None:
        if not data:
            return
        self._scrollback.extend(data)
        overflow = len(self._scrollback) - self._scrollback_limit
        if overflow > 0:
            del self._scrollback[:overflow]

    def _read_loop(self) -> None:
        try:
            while True:
                with self._lock:
                    fd = self._master_fd
                    if self._closed or fd is None:
                        break
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                with self._lock:
                    self.last_activity = time.monotonic()
                    self._append_scrollback_locked(chunk)
                    subs = list(self._subscribers)
                for loop, queue in subs:
                    _enqueue_from_thread(loop, queue, chunk)
        finally:
            rc = None
            wait_fn = getattr(self._proc, "poll", None)
            if callable(wait_fn):
                with suppress(Exception):
                    rc = wait_fn()
            if rc is None:
                wait_blocking = getattr(self._proc, "wait", None)
                if callable(wait_blocking):
                    with suppress(Exception):
                        rc = wait_blocking(timeout=0.5)
            with self._lock:
                self._exited = True
                if rc is not None:
                    self.exit_code = int(rc)
                subs = list(self._subscribers)
                self._subscribers.clear()
            for loop, queue in subs:
                _enqueue_from_thread(loop, queue, None)

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> tuple[bytes, asyncio.Queue[bytes | None]]:
        """Atomically capture scrollback snapshot and subscribe to live PTY bytes."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=MAX_SUBSCRIBER_QUEUE_ITEMS)
        with self._lock:
            snapshot = bytes(self._scrollback)
            self.last_activity = time.monotonic()
            if self._closed or self._exited:
                queue.put_nowait(None)
            else:
                self._subscribers.append((loop, queue))
        return snapshot, queue

    def unsubscribe(self, queue: asyncio.Queue[bytes | None]) -> None:
        with self._lock:
            self._subscribers = [(lp, q) for lp, q in self._subscribers if q is not queue]
            self.last_activity = time.monotonic()

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            fd = self._master_fd
            if self._closed or self._exited or fd is None:
                raise EOFError("PTY 会话已关闭")
            self.last_activity = time.monotonic()
        with self._write_lock:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise EOFError("PTY 写入失败")
                written += n

    def resize(self, rows: int, cols: int) -> tuple[int, int]:
        safe_rows, safe_cols = clamp_terminal_size(rows, cols)
        with self._lock:
            fd = self._master_fd
            proc = self._proc
            closed = self._closed or self._exited
            self.rows = safe_rows
            self.cols = safe_cols
            self.last_activity = time.monotonic()
        if closed:
            return safe_rows, safe_cols
        if fd is not None:
            with suppress(OSError):
                _set_fd_winsize(fd, safe_rows, safe_cols)
        if callable(self._handle.on_resize):
            with suppress(Exception):
                self._handle.on_resize(safe_rows, safe_cols)
        send_sig = getattr(proc, "send_signal", None)
        if callable(send_sig):
            with suppress(ProcessLookupError, OSError, ValueError):
                send_sig(signal.SIGWINCH)
        return safe_rows, safe_cols

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fd = self._master_fd
            self._master_fd = None
            proc = self._proc
            subs = list(self._subscribers)
            self._subscribers.clear()
        if callable(self._handle.on_close):
            with suppress(Exception):
                self._handle.on_close()
        if proc is not None:
            poll_fn = getattr(proc, "poll", None)
            alive = poll_fn() is None if callable(poll_fn) else True
            if alive:
                terminate_fn = getattr(proc, "terminate", None)
                if callable(terminate_fn):
                    with suppress(ProcessLookupError, OSError, Exception):
                        terminate_fn()
                wait_fn = getattr(proc, "wait", None)
                if callable(wait_fn):
                    try:
                        wait_fn(timeout=1.0)
                    except Exception:
                        kill_fn = getattr(proc, "kill", None)
                        if callable(kill_fn):
                            with suppress(ProcessLookupError, OSError, Exception):
                                kill_fn()
                        with suppress(Exception):
                            wait_fn(timeout=1.0)
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        for loop, queue in subs:
            _enqueue_from_thread(loop, queue, None)


def _resolve_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        val = int(raw) if raw else default
    except ValueError:
        val = default
    return max(minimum, min(maximum, val))


def _resolve_float_env(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        val = float(raw) if raw else default
    except ValueError:
        val = default
    return max(minimum, min(maximum, val))


class SandboxPtyManager:
    """Thread-safe LRU registry of interactive PTY sessions."""

    def __init__(
        self,
        *,
        max_sessions: int | None = None,
        idle_ttl_seconds: float | None = None,
        scrollback_limit: int = MAX_SCROLLBACK_BYTES,
        spawner: PtySpawner = spawn_docker_exec_pty,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._sessions: OrderedDict[str, SandboxPtySession] = OrderedDict()
        self._max_sessions = (
            max(1, int(max_sessions))
            if max_sessions is not None
            else _resolve_int_env("NOVA_STUDIO_SANDBOX_MAX_PTY_SESSIONS", DEFAULT_MAX_PTY_SESSIONS, minimum=1, maximum=128)
        )
        self._idle_ttl_seconds = (
            max(0.05, float(idle_ttl_seconds))
            if idle_ttl_seconds is not None
            else _resolve_float_env("NOVA_STUDIO_SANDBOX_PTY_IDLE_TTL_SECONDS", DEFAULT_PTY_IDLE_TTL_SECONDS, minimum=30.0, maximum=3600.0)
        )
        self._scrollback_limit = max(1024, int(scrollback_limit))
        self._spawner = spawner
        self._clock = clock

    def ensure_session(
        self,
        session_key: str,
        container_name: str,
        *,
        docker_bin: str = "docker",
        rows: int = DEFAULT_PTY_ROWS,
        cols: int = DEFAULT_PTY_COLS,
        env: dict[str, str] | None = None,
    ) -> tuple[SandboxPtySession, bool]:
        """Return ``(session, reattached)`` for ``session_key`` and ``container_name``."""
        clean_key = str(session_key or "").strip()
        clean_container = str(container_name or "").strip()
        if not clean_key or not clean_container:
            raise ValueError("session_key 与 container_name 不能为空")

        safe_rows, safe_cols = clamp_terminal_size(rows, cols)
        stale: list[SandboxPtySession] = []
        with self._lock:
            stale.extend(self._prune_idle_locked(self._clock()))
            existing = self._sessions.get(clean_key)
            if existing is not None:
                if existing.container_name == clean_container and existing.is_alive:
                    existing.last_activity = self._clock()
                    self._sessions.move_to_end(clean_key)
                    existing.resize(safe_rows, safe_cols)
                    reused = existing
                else:
                    self._sessions.pop(clean_key, None)
                    stale.append(existing)
                    reused = None
            else:
                reused = None
        for item in stale:
            item.close()
        if reused is not None:
            return reused, True

        evicted: list[SandboxPtySession] = []
        with self._lock:
            evicted.extend(self._evict_if_full_locked())
            if len(self._sessions) >= self._max_sessions:
                raise RuntimeError("PTY 并发会话已达上限")
        for item in evicted:
            item.close()

        handle = self._spawner(
            docker_bin,
            clean_container,
            rows=safe_rows,
            cols=safe_cols,
            env=env,
        )
        session = SandboxPtySession(
            session_key=clean_key,
            container_name=clean_container,
            handle=handle,
            rows=safe_rows,
            cols=safe_cols,
            scrollback_limit=self._scrollback_limit,
        )
        replaced: SandboxPtySession | None = None
        with self._lock:
            prev = self._sessions.get(clean_key)
            if prev is not None:
                replaced = prev
            self._sessions[clean_key] = session
            self._sessions.move_to_end(clean_key)
        if replaced is not None:
            replaced.close()
        return session, False

    def get_session(self, session_key: str) -> SandboxPtySession | None:
        clean_key = str(session_key or "").strip()
        if not clean_key:
            return None
        with self._lock:
            session = self._sessions.get(clean_key)
            if session is None:
                return None
            if not session.is_alive:
                self._sessions.pop(clean_key, None)
                stale = session
            else:
                return session
        stale.close()
        return None

    def _prune_idle_locked(self, now: float) -> list[SandboxPtySession]:
        stale: list[SandboxPtySession] = []
        for key, session in list(self._sessions.items()):
            if not session.is_alive:
                self._sessions.pop(key, None)
                stale.append(session)
                continue
            if session.subscriber_count == 0 and (now - session.last_activity) >= self._idle_ttl_seconds:
                self._sessions.pop(key, None)
                stale.append(session)
        return stale

    def _evict_if_full_locked(self) -> list[SandboxPtySession]:
        evicted: list[SandboxPtySession] = []
        if len(self._sessions) < self._max_sessions:
            return evicted
        for key, session in list(self._sessions.items()):
            if len(self._sessions) < self._max_sessions:
                break
            if session.subscriber_count == 0:
                self._sessions.pop(key, None)
                evicted.append(session)
        return evicted

    def close_session(self, session_key: str) -> bool:
        clean_key = str(session_key or "").strip()
        with self._lock:
            session = self._sessions.pop(clean_key, None)
        if session is None:
            return False
        session.close()
        return True

    def close_prefix(self, prefix: str) -> int:
        clean = str(prefix or "")
        if not clean:
            return 0
        exact = clean[:-1] if clean.endswith(":") else clean
        targets: list[SandboxPtySession] = []
        with self._lock:
            for key in list(self._sessions.keys()):
                if key == exact or key.startswith(clean):
                    targets.append(self._sessions.pop(key))
        for session in targets:
            session.close()
        return len(targets)

    def prune_idle(self) -> int:
        with self._lock:
            stale = self._prune_idle_locked(self._clock())
        for session in stale:
            session.close()
        return len(stale)

    def close_all(self) -> int:
        with self._lock:
            targets = list(self._sessions.values())
            self._sessions.clear()
        for session in targets:
            session.close()
        return len(targets)

    def stats(self) -> dict[str, int]:
        with self._lock:
            total = len(self._sessions)
            attached = sum(1 for item in self._sessions.values() if item.subscriber_count > 0)
            return {
                "total": total,
                "attached": attached,
                "idle": max(0, total - attached),
                "max_sessions": self._max_sessions,
            }


async def serve_pty_websocket(
    websocket: Any,
    session: SandboxPtySession,
    *,
    reattached: bool,
    read_only: bool = False,
    extra_ready: dict[str, Any] | None = None,
) -> None:
    """Pump bidirectional binary I/O and JSON control frames between a WS and PTY."""
    loop = asyncio.get_running_loop()
    scrollback, queue = session.subscribe(loop)
    try:
        ready_msg: dict[str, Any] = {
            "type": "ready",
            "session_key": session.session_key,
            "container_name": session.container_name,
            "rows": session.rows,
            "cols": session.cols,
            "reattached": bool(reattached),
            "read_only": bool(read_only),
        }
        if extra_ready:
            ready_msg.update(extra_ready)
        await websocket.send_text(json.dumps(ready_msg, ensure_ascii=False))
        if scrollback:
            await websocket.send_bytes(scrollback)

        read_only_notice = json.dumps(
            {
                "type": "error",
                "code": "read_only",
                "error": "当前处于只读终端模式，已禁止向容器写入输入",
            },
            ensure_ascii=False,
        )

        async def _ws_to_pty() -> None:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                raw_bytes = msg.get("bytes")
                if raw_bytes is not None:
                    if read_only:
                        await websocket.send_text(read_only_notice)
                        continue
                    if raw_bytes:
                        session.write(bytes(raw_bytes))
                    continue
                raw_text = msg.get("text")
                if not raw_text:
                    continue
                try:
                    ctrl = json.loads(raw_text)
                except ValueError:
                    if read_only:
                        await websocket.send_text(read_only_notice)
                        continue
                    session.write(raw_text.encode("utf-8"))
                    continue
                if not isinstance(ctrl, dict):
                    if read_only:
                        await websocket.send_text(read_only_notice)
                    continue
                msg_type = str(ctrl.get("type") or "").strip().lower()
                if msg_type == "resize":
                    session.resize(
                        int(ctrl.get("rows") or session.rows),
                        int(ctrl.get("cols") or session.cols),
                    )
                elif msg_type == "input":
                    if read_only:
                        await websocket.send_text(read_only_notice)
                        continue
                    data_str = str(ctrl.get("data") or "")
                    if data_str:
                        session.write(data_str.encode("utf-8"))
                elif msg_type == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
                elif read_only:
                    await websocket.send_text(read_only_notice)

        async def _pty_to_ws() -> None:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    with suppress(Exception):
                        await websocket.send_text(
                            json.dumps(
                                {"type": "exit", "code": session.exit_code},
                                ensure_ascii=False,
                            )
                        )
                    return
                await websocket.send_bytes(chunk)

        t_in = asyncio.create_task(_ws_to_pty())
        t_out = asyncio.create_task(_pty_to_ws())
        done, pending = await asyncio.wait({t_in, t_out}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in (*done, *pending):
            with suppress(asyncio.CancelledError, EOFError, Exception):
                await task
    finally:
        session.unsubscribe(queue)


sandbox_pty_manager = SandboxPtyManager()

__all__ = [
    "DEFAULT_MAX_PTY_SESSIONS",
    "DEFAULT_PTY_COLS",
    "DEFAULT_PTY_IDLE_TTL_SECONDS",
    "DEFAULT_PTY_ROWS",
    "MAX_PTY_COLS",
    "MAX_PTY_ROWS",
    "MAX_SCROLLBACK_BYTES",
    "MIN_PTY_COLS",
    "MIN_PTY_ROWS",
    "SandboxPtyManager",
    "SandboxPtySession",
    "SpawnedPtyHandle",
    "clamp_terminal_size",
    "sandbox_pty_manager",
    "serve_pty_websocket",
    "spawn_docker_exec_pty",
]
