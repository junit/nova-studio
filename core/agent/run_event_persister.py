"""Coalescing DB event persister extracted from AgentRun (ARCH-1)."""

from __future__ import annotations

import logging
import threading
from copy import deepcopy
from typing import Any

CHUNK_EVENTS = frozenset({"chunk", "thought_chunk", "execution_chunk"})
logger = logging.getLogger(__name__)


class RunEventPersister:
    """Buffers consecutive same-kind streaming chunk deltas while flushing control/terminal events immediately."""

    def __init__(self, run_id: str, *, flush_interval: float = 0.25) -> None:
        self.run_id = run_id
        self.flush_interval = max(0.01, float(flush_interval))
        self.event_seq = 0
        self.last_snapshot_sync_ts = 0.0
        self._pending_chunk: dict[str, Any] | None = None
        self._persist_lock = threading.Lock()

    def prepare(
        self,
        *,
        store: Any | None,
        event_name: str,
        data: dict[str, Any],
        now_ts: float,
        cur_status: str,
        cur_stream_status: str,
        cur_step: int,
        snapshot_builder: Any,
    ) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
        """Call under the owning run's state lock; returns (seq, db_ops, snapshot_for_db)."""
        snapshot_for_db: dict[str, Any] | None = None
        if store is not None and event_name in CHUNK_EVENTS:
            is_terminal = cur_status != "running"
            can_merge = (
                self._pending_chunk is not None
                and self._pending_chunk["event_name"] == event_name
                and self._pending_chunk["data"].get("step") == data.get("step")
                and isinstance(data.get("delta"), str)
                and isinstance(self._pending_chunk["data"].get("delta"), str)
            )
            db_ops: list[dict[str, Any]] = []
            if can_merge and self._pending_chunk is not None:
                self._pending_chunk["data"]["delta"] += str(data.get("delta") or "")
                self._pending_chunk["status"] = cur_status
                self._pending_chunk["stream_status"] = cur_stream_status
                self._pending_chunk["current_step"] = cur_step
            else:
                if self._pending_chunk is not None:
                    db_ops.append(self._pending_chunk)
                    self._pending_chunk = None
                self.event_seq += 1
                self._pending_chunk = {
                    "seq": self.event_seq,
                    "event_name": event_name,
                    "data": deepcopy(data),
                    "status": cur_status,
                    "stream_status": cur_stream_status,
                    "current_step": cur_step,
                }
            seq = self.event_seq
            if is_terminal or (now_ts - self.last_snapshot_sync_ts) >= self.flush_interval:
                if self._pending_chunk is not None:
                    snapshot_for_db = snapshot_builder()
                    snapshot_for_db["snapshot_seq"] = self._pending_chunk["seq"]
                    self._pending_chunk["snapshot"] = snapshot_for_db
                    db_ops.append(self._pending_chunk)
                    self._pending_chunk = None
                    self.last_snapshot_sync_ts = now_ts
            return seq, db_ops, snapshot_for_db

        db_ops = []
        if store is not None and self._pending_chunk is not None:
            db_ops.append(self._pending_chunk)
            self._pending_chunk = None
        self.event_seq += 1
        seq = self.event_seq
        if store is not None:
            snapshot_for_db = snapshot_builder()
            snapshot_for_db["snapshot_seq"] = seq
            self.last_snapshot_sync_ts = now_ts
            db_ops.append(
                {
                    "seq": seq,
                    "event_name": event_name,
                    "data": deepcopy(data),
                    "snapshot": snapshot_for_db,
                    "status": cur_status,
                    "stream_status": cur_stream_status,
                    "current_step": cur_step,
                }
            )
        return seq, db_ops, snapshot_for_db

    def flush(
        self,
        *,
        store: Any | None,
        db_ops: list[dict[str, Any]],
        event_name: str,
        cur_status: str,
        cur_stream_status: str,
        snapshot_for_db: dict[str, Any] | None,
        fallback_snapshot_builder: Any,
        end_time_val: float,
    ) -> None:
        """Persist queued ops strictly serialized per run outside the run state lock."""
        if store is None or (not db_ops and cur_status not in ("done", "error", "stopped")):
            return
        with self._persist_lock:
            try:
                for op in db_ops:
                    store.append_event(
                        self.run_id,
                        op["seq"],
                        op["event_name"],
                        op["data"],
                        snapshot=op.get("snapshot"),
                        status=op.get("status"),
                        stream_status=op.get("stream_status"),
                        current_step=op.get("current_step"),
                    )
                if cur_status in ("done", "error", "stopped"):
                    store.mark_terminal(
                        self.run_id,
                        status=cur_status,
                        stream_status=cur_stream_status or "done",
                        snapshot=snapshot_for_db or fallback_snapshot_builder(),
                        end_time=end_time_val,
                    )
            except Exception as exc:
                logger.warning(
                    "Persist run event %s/%s failed: %s", self.run_id, event_name, exc
                )


__all__ = ["CHUNK_EVENTS", "RunEventPersister"]
