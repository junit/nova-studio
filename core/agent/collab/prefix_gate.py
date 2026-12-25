"""Leader/follower prompt-cache gate for concurrent sibling subagents
(inspired by Hermes subagents/prefix_gate.py).

When multiple sibling subagents target the same model route concurrently, the
first becomes Leader and warms the provider prefix cache; Followers wait up to
``timeout_seconds`` so they hit warm cache reads instead of paying N cold writes.
"""

from __future__ import annotations

import threading
import time

from ..model_streaming import check_model_cancellation


class PrefixCacheGate:
    """Thread-safe per-route leader/follower barrier with cancellation and timeout."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[str, threading.Event] = {}
        self._leader_count = 0
        self._follower_waits = 0
        self._timeouts = 0

    def acquire_role(self, route_key: str) -> tuple[bool, threading.Event]:
        key = str(route_key or "").strip() or "default"
        with self._lock:
            existing = self._events.get(key)
            if existing is None:
                event = threading.Event()
                self._events[key] = event
                self._leader_count += 1
                return True, event
            return False, existing

    def wait_if_follower(
        self,
        route_key: str,
        *,
        timeout_seconds: float = 8.0,
    ) -> bool:
        """Return True if this caller is Leader or waited cleanly until warmed."""
        is_leader, event = self.acquire_role(route_key)
        if is_leader:
            return True
        with self._lock:
            self._follower_waits += 1
        if event.is_set():
            return True
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while not event.is_set():
            check_model_cancellation()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    self._timeouts += 1
                return False
            event.wait(timeout=min(0.05, remaining))
        return True

    def notify_warmed(self, route_key: str) -> None:
        """Wake all waiting followers for ``route_key`` (safe to call repeatedly)."""
        key = str(route_key or "").strip() or "default"
        with self._lock:
            event = self._events.get(key)
            if event is None:
                event = threading.Event()
                self._events[key] = event
            event.set()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "leader_count": self._leader_count,
                "follower_waits": self._follower_waits,
                "timeouts": self._timeouts,
            }


__all__ = ["PrefixCacheGate"]
