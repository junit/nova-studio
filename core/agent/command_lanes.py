"""Two-tier command concurrency lanes (inspired by openclaw/hermes-agent).

Separates user-facing interactive runs, delegated subagents, and background
maintenance (after-turn evolution, proactive patrols, scheduled memory sleep)
so heavy background work can never starve interactive turns, while serializing
conflicting operations on the same ``session_key``.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from typing import Any

LANE_INTERACTIVE = "interactive"
LANE_SUBAGENT = "subagent"
LANE_BACKGROUND = "background"
VALID_LANES = frozenset({LANE_INTERACTIVE, LANE_SUBAGENT, LANE_BACKGROUND})

_DEFAULT_LIMITS: dict[str, int] = {
    LANE_INTERACTIVE: 8,
    LANE_SUBAGENT: 6,
    LANE_BACKGROUND: 2,
}
_ENV_LIMIT_KEYS: dict[str, str] = {
    LANE_INTERACTIVE: "NOVA_STUDIO_LANE_INTERACTIVE_MAX",
    LANE_SUBAGENT: "NOVA_STUDIO_LANE_SUBAGENT_MAX",
    LANE_BACKGROUND: "NOVA_STUDIO_LANE_BACKGROUND_MAX",
}


def _env_lane_limit(lane: str) -> int:
    env_key = _ENV_LIMIT_KEYS.get(lane, "")
    raw = str(os.getenv(env_key, "") or "").strip() if env_key else ""
    if raw:
        try:
            return max(1, min(64, int(raw)))
        except ValueError:
            pass
    return _DEFAULT_LIMITS.get(lane, 2)


class CommandLaneScheduler:
    """Two-tier scheduler: per-session mutex + global per-lane bounded semaphore."""

    def __init__(self, *, limits: Mapping[str, int] | None = None) -> None:
        self._meta_lock = threading.Lock()
        self._limits: dict[str, int] = {}
        self._semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._stats: dict[str, dict[str, int]] = {}
        for lane in (LANE_INTERACTIVE, LANE_SUBAGENT, LANE_BACKGROUND):
            raw_lim = limits.get(lane) if isinstance(limits, Mapping) and lane in limits else _env_lane_limit(lane)
            lim = max(1, int(raw_lim or 1))
            self._limits[lane] = lim
            self._semaphores[lane] = threading.BoundedSemaphore(lim)
            self._stats[lane] = {
                "active": 0,
                "waiting": 0,
                "completed": 0,
                "timed_out": 0,
            }
        self._session_locks: dict[str, threading.Lock] = {}
        self._session_refs: dict[str, int] = {}

    def _checkout_session_lock(self, session_key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_key] = lock
                self._session_refs[session_key] = 0
            self._session_refs[session_key] += 1
            return lock

    def _checkin_session_lock(self, session_key: str, *, release: bool) -> None:
        with self._meta_lock:
            lock = self._session_locks.get(session_key)
            if release and lock is not None:
                lock.release()
            refs = self._session_refs.get(session_key, 0) - 1
            if refs <= 0:
                self._session_refs.pop(session_key, None)
                self._session_locks.pop(session_key, None)
            else:
                self._session_refs[session_key] = refs

    @staticmethod
    def _poll_acquire(
        acquire_fn: Callable[[float], bool],
        *,
        deadline: float,
        cancel_checker: Callable[[], bool] | None,
        timeout_message: str,
    ) -> None:
        while True:
            if callable(cancel_checker) and cancel_checker():
                raise RuntimeError("任务在等待并发车道时已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(timeout_message)
            if acquire_fn(min(0.05, remaining)):
                return

    @contextmanager
    def acquire(
        self,
        lane: str = LANE_BACKGROUND,
        *,
        session_key: str | None = None,
        timeout_seconds: float = 120.0,
        cancel_checker: Callable[[], bool] | None = None,
    ):
        norm_lane = str(lane or LANE_BACKGROUND).strip().lower()
        if norm_lane not in VALID_LANES:
            norm_lane = LANE_BACKGROUND

        deadline = time.monotonic() + max(0.05, float(timeout_seconds))
        clean_session = str(session_key or "").strip()
        session_lock: threading.Lock | None = None
        session_acquired = False
        sem = self._semaphores[norm_lane]
        lane_acquired = False

        with self._meta_lock:
            self._stats[norm_lane]["waiting"] += 1

        try:
            if clean_session:
                session_lock = self._checkout_session_lock(clean_session)
                self._poll_acquire(
                    lambda step: session_lock.acquire(timeout=step),
                    deadline=deadline,
                    cancel_checker=cancel_checker,
                    timeout_message=f"会话并发锁等待超时 ({clean_session})",
                )
                session_acquired = True

            self._poll_acquire(
                lambda step: sem.acquire(timeout=step),
                deadline=deadline,
                cancel_checker=cancel_checker,
                timeout_message=f"并发车道等待超时 ({norm_lane})",
            )
            lane_acquired = True
            with self._meta_lock:
                self._stats[norm_lane]["waiting"] = max(0, self._stats[norm_lane]["waiting"] - 1)
                self._stats[norm_lane]["active"] += 1
        except TimeoutError:
            with self._meta_lock:
                self._stats[norm_lane]["waiting"] = max(0, self._stats[norm_lane]["waiting"] - 1)
                self._stats[norm_lane]["timed_out"] += 1
            if clean_session and session_lock is not None:
                self._checkin_session_lock(clean_session, release=session_acquired)
            raise
        except BaseException:
            with self._meta_lock:
                self._stats[norm_lane]["waiting"] = max(0, self._stats[norm_lane]["waiting"] - 1)
            if clean_session and session_lock is not None:
                self._checkin_session_lock(clean_session, release=session_acquired)
            raise

        try:
            yield norm_lane
        finally:
            if lane_acquired:
                sem.release()
                with self._meta_lock:
                    self._stats[norm_lane]["active"] = max(0, self._stats[norm_lane]["active"] - 1)
                    self._stats[norm_lane]["completed"] += 1
            if clean_session and session_lock is not None:
                self._checkin_session_lock(clean_session, release=session_acquired)

    def snapshot_stats(self) -> dict[str, Any]:
        with self._meta_lock:
            return {
                "lanes": {
                    lane: {
                        "max_concurrency": self._limits[lane],
                        **dict(self._stats[lane]),
                    }
                    for lane in (LANE_INTERACTIVE, LANE_SUBAGENT, LANE_BACKGROUND)
                },
                "active_session_locks": len(self._session_locks),
            }


command_lane_scheduler = CommandLaneScheduler()

__all__ = [
    "CommandLaneScheduler",
    "LANE_BACKGROUND",
    "LANE_INTERACTIVE",
    "LANE_SUBAGENT",
    "VALID_LANES",
    "command_lane_scheduler",
]
