"""Thread-safe LRU session pool keeping agent sandbox containers alive across turns."""

from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import logging
import threading
import time
from typing import Any
from unittest.mock import NonCallableMock

from ...namespace import get_env
from .protocol import SandboxConfig

logger = logging.getLogger("tim.agent.sandbox.pool")

DEFAULT_IDLE_TTL_SECONDS = 600
DEFAULT_MAX_SESSIONS = 8


def is_persistent_sandbox_enabled() -> bool:
    raw = str(get_env("SANDBOX_PERSISTENT_SESSION", default="true") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def sandbox_idle_ttl_seconds() -> int:
    raw = get_env("SANDBOX_IDLE_TTL_SECONDS", default=str(DEFAULT_IDLE_TTL_SECONDS))
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        val = DEFAULT_IDLE_TTL_SECONDS
    return max(60, min(3600, val))


def sandbox_max_sessions() -> int:
    raw = get_env("SANDBOX_MAX_SESSIONS", default=str(DEFAULT_MAX_SESSIONS))
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        val = DEFAULT_MAX_SESSIONS
    return max(1, min(64, val))


def sandbox_config_fingerprint(config: SandboxConfig | None) -> str:
    if config is None:
        return "default"
    parts = (
        str(getattr(config, "backend", "") or ""),
        str(getattr(config, "image", "") or ""),
        str(getattr(config, "docker_runtime", "") or ""),
        str(getattr(config, "memory_limit", "") or ""),
        str(getattr(config, "cpus", "") or ""),
        str(getattr(config, "pids_limit", "") or ""),
        str(getattr(config, "tmpfs_size", "") or ""),
        str(getattr(config, "timezone", "") or ""),
        str(getattr(config, "remote_url", "") or ""),
    )
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def _executor_is_reusable(executor: Any) -> bool:
    if isinstance(executor, NonCallableMock):
        return False
    fn = getattr(executor, "is_reusable", None)
    if not callable(fn):
        return False
    try:
        return fn() is True
    except Exception:
        return False


def _close_quietly(executor: Any) -> None:
    if executor is None:
        return
    with suppress(Exception):
        close = getattr(executor, "close", None)
        if callable(close):
            close()


@dataclass
class _PoolEntry:
    executor: Any
    fingerprint: str
    in_use: bool
    last_used_at: float


class PersistentSandboxPool:
    """Per-session LRU pool reusing live sandbox containers across chat turns."""

    def __init__(
        self,
        *,
        idle_ttl_seconds: Callable[[], float] | float | None = None,
        max_sessions: Callable[[], int] | int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _PoolEntry] = OrderedDict()
        self._idle_ttl_cfg = idle_ttl_seconds
        self._max_sessions_cfg = max_sessions
        self._clock = clock

    def _idle_ttl(self) -> float:
        if callable(self._idle_ttl_cfg):
            return float(self._idle_ttl_cfg())
        if isinstance(self._idle_ttl_cfg, (int, float)):
            return float(self._idle_ttl_cfg)
        return float(sandbox_idle_ttl_seconds())

    def _max_sessions(self) -> int:
        if callable(self._max_sessions_cfg):
            return max(1, int(self._max_sessions_cfg()))
        if isinstance(self._max_sessions_cfg, int):
            return max(1, self._max_sessions_cfg)
        return sandbox_max_sessions()

    def _prune_idle_locked(self, now: float) -> list[Any]:
        ttl = self._idle_ttl()
        to_close: list[Any] = []
        for key, entry in list(self._entries.items()):
            if entry.in_use:
                continue
            if (now - entry.last_used_at) >= ttl or not _executor_is_reusable(entry.executor):
                self._entries.pop(key, None)
                to_close.append(entry.executor)
        return to_close

    def _evict_lru_idle_locked(self, max_sessions: int) -> list[Any]:
        to_close: list[Any] = []
        if len(self._entries) < max_sessions:
            return to_close
        for key, entry in list(self._entries.items()):
            if len(self._entries) < max_sessions:
                break
            if not entry.in_use:
                self._entries.pop(key, None)
                to_close.append(entry.executor)
        return to_close

    def acquire(
        self,
        session_key: str,
        *,
        fingerprint: str,
        factory: Callable[[], Any],
    ) -> tuple[Any, bool]:
        """Acquire a pooled executor for ``session_key``.

        Returns ``(executor, managed)``. When ``managed`` is ``False``, the
        caller owns an ephemeral executor (e.g., concurrent turn on the same
        session or pool full of active runs) and must call ``executor.close()``.
        """
        key = str(session_key or "").strip()
        if not key:
            return factory(), False

        to_close: list[Any] = []
        reused_exec: Any = None
        reserve_slot = False
        now = self._clock()
        with self._lock:
            to_close.extend(self._prune_idle_locked(now))
            existing = self._entries.get(key)
            if existing is not None:
                if existing.in_use:
                    # Do not share a live container across concurrent runs of the same session.
                    reserve_slot = False
                elif existing.fingerprint == fingerprint and _executor_is_reusable(existing.executor):
                    existing.in_use = True
                    existing.last_used_at = now
                    self._entries.move_to_end(key)
                    reused_exec = existing.executor
                else:
                    self._entries.pop(key, None)
                    to_close.append(existing.executor)
                    reserve_slot = True
            else:
                reserve_slot = True

        for stale in to_close:
            _close_quietly(stale)

        if reused_exec is not None:
            return reused_exec, True

        executor = factory()
        if not reserve_slot:
            return executor, False

        # Mock/legacy executors without detach_for_pool/is_reusable stay ephemeral.
        if isinstance(executor, NonCallableMock) or not (
            callable(getattr(executor, "is_reusable", None))
            and callable(getattr(executor, "detach_for_pool", None))
        ):
            return executor, False

        evicted: list[Any] = []
        managed = False
        with self._lock:
            now = self._clock()
            evicted.extend(self._prune_idle_locked(now))
            if key in self._entries:
                managed = False
            else:
                max_sessions = self._max_sessions()
                evicted.extend(self._evict_lru_idle_locked(max_sessions))
                if len(self._entries) < max_sessions:
                    self._entries[key] = _PoolEntry(
                        executor=executor,
                        fingerprint=fingerprint,
                        in_use=True,
                        last_used_at=now,
                    )
                    self._entries.move_to_end(key)
                    managed = True
        for stale in evicted:
            _close_quietly(stale)
        return executor, managed

    def release(
        self,
        session_key: str,
        executor: Any,
        *,
        keep_alive: bool = True,
    ) -> bool:
        """Return ``executor`` to the pool if alive and allowed, else close it."""
        key = str(session_key or "").strip()
        if executor is None:
            return False

        should_keep = False
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.executor is not executor:
                should_keep = False
            elif keep_alive and is_persistent_sandbox_enabled() and _executor_is_reusable(executor):
                should_keep = True
                try:
                    executor.detach_for_pool()
                except Exception as exc:
                    logger.debug("Failed to detach sandbox executor %s for pool: %s", key, exc)
                    should_keep = False
                    self._entries.pop(key, None)
                else:
                    entry.in_use = False
                    entry.last_used_at = self._clock()
                    self._entries.move_to_end(key)
            else:
                self._entries.pop(key, None)
                should_keep = False

        if not should_keep:
            _close_quietly(executor)
        return should_keep

    def close_session(self, session_key: str) -> bool:
        key = str(session_key or "").strip()
        with self._lock:
            entry = self._entries.pop(key, None)
        if entry is None:
            return False
        _close_quietly(entry.executor)
        return True

    def close_prefix(self, prefix: str) -> int:
        exact = prefix[:-1] if prefix.endswith(":") else prefix
        to_close: list[Any] = []
        with self._lock:
            for key in list(self._entries.keys()):
                if key == exact or key.startswith(prefix):
                    entry = self._entries.pop(key)
                    to_close.append(entry.executor)
        for executor in to_close:
            _close_quietly(executor)
        return len(to_close)

    def prune_idle(self) -> int:
        with self._lock:
            to_close = self._prune_idle_locked(self._clock())
        for executor in to_close:
            _close_quietly(executor)
        return len(to_close)

    def close_all(self) -> int:
        with self._lock:
            to_close = [entry.executor for entry in self._entries.values()]
            self._entries.clear()
        for executor in to_close:
            _close_quietly(executor)
        return len(to_close)

    def stats(self) -> dict[str, int]:
        with self._lock:
            total = len(self._entries)
            in_use = sum(1 for e in self._entries.values() if e.in_use)
            return {"total": total, "in_use": in_use, "idle": total - in_use}


persistent_sandbox_pool = PersistentSandboxPool()
atexit.register(persistent_sandbox_pool.close_all)

__all__ = [
    "DEFAULT_IDLE_TTL_SECONDS",
    "DEFAULT_MAX_SESSIONS",
    "PersistentSandboxPool",
    "is_persistent_sandbox_enabled",
    "persistent_sandbox_pool",
    "sandbox_config_fingerprint",
    "sandbox_idle_ttl_seconds",
    "sandbox_max_sessions",
]
