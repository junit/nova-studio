"""Thread-safe in-process progress and cancellation tracker for async RAG batch reparse jobs."""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Literal

_MAX_TRACKED_JOBS = 64
JobDocStatus = Literal["completed", "failed", "cancelled"]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


class RagReparseJobTracker:
    """Tracks bounded in-memory batch reparse jobs with cooperative cancellation."""

    def __init__(self, max_jobs: int = _MAX_TRACKED_JOBS) -> None:
        self._max_jobs = max(8, int(max_jobs))
        self._lock = threading.RLock()
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancel_events: dict[str, threading.Event] = {}

    def _matches_scope(
        self,
        job: dict[str, Any],
        *,
        scope_type: str,
        scope_id: str,
        issuer: str = "",
        tenant_id: str = "",
    ) -> bool:
        return (
            job.get("scope_type") == str(scope_type)
            and job.get("scope_id") == str(scope_id)
            and job.get("issuer") == str(issuer or "")
            and job.get("tenant_id") == str(tenant_id or "")
        )

    @staticmethod
    def _public_snapshot(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "job_id": job["job_id"],
            "scope_type": job["scope_type"],
            "scope_id": job["scope_id"],
            "status": job["status"],
            "total_docs": job["total_docs"],
            "queued_docs": job["queued_docs"],
            "completed_docs": job["completed_docs"],
            "skipped_docs": job["skipped_docs"],
            "cancelled_docs": job["cancelled_docs"],
            "failed_count": len(job["failed_docs"]),
            "failed_docs": list(job["failed_docs"]),
            "cancel_requested": job["cancel_requested"],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
        }

    def create_job(
        self,
        scope_type: str,
        scope_id: str,
        *,
        total_docs: int,
        queued_docs: int,
        skipped_docs: int,
        failed_docs: list[dict[str, str]] | None = None,
        issuer: str = "",
        tenant_id: str = "",
    ) -> tuple[str, threading.Event, dict[str, Any]]:
        job_id = f"rjob_{uuid.uuid4().hex[:16]}"
        cancel_event = threading.Event()
        now = _now_iso()
        initial_status = "running" if int(queued_docs) > 0 else "completed"
        job: dict[str, Any] = {
            "job_id": job_id,
            "scope_type": str(scope_type),
            "scope_id": str(scope_id),
            "issuer": str(issuer or ""),
            "tenant_id": str(tenant_id or ""),
            "status": initial_status,
            "total_docs": int(total_docs),
            "queued_docs": int(queued_docs),
            "completed_docs": 0,
            "skipped_docs": int(skipped_docs),
            "cancelled_docs": 0,
            "failed_docs": list(failed_docs or []),
            "cancel_requested": False,
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_event
            self._jobs.move_to_end(job_id)
            while len(self._jobs) > self._max_jobs:
                old_id, _ = self._jobs.popitem(last=False)
                self._cancel_events.pop(old_id, None)
            snap = self._public_snapshot(job)
        return job_id, cancel_event, snap

    def mark_doc_done(
        self,
        job_id: str,
        doc_status: JobDocStatus,
        *,
        doc_id: str = "",
        name: str = "",
        error: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job is None:
                return None
            if doc_status == "completed":
                job["completed_docs"] += 1
            elif doc_status == "cancelled":
                job["cancelled_docs"] += 1
            else:
                job["failed_docs"].append(
                    {"doc_id": str(doc_id), "name": str(name or doc_id), "error": str(error)[:300]}
                )
            processed = job["completed_docs"] + job["cancelled_docs"] + max(
                0,
                len(job["failed_docs"]) - max(0, job["total_docs"] - job["queued_docs"] - job["skipped_docs"]),
            )
            if processed >= job["queued_docs"]:
                job["status"] = "cancelled" if (job["cancel_requested"] or job["cancelled_docs"] > 0) else "completed"
            job["updated_at"] = _now_iso()
            return self._public_snapshot(job)

    def get_job(
        self,
        job_id: str,
        *,
        scope_type: str,
        scope_id: str,
        issuer: str = "",
        tenant_id: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job is None or not self._matches_scope(
                job, scope_type=scope_type, scope_id=scope_id, issuer=issuer, tenant_id=tenant_id
            ):
                return None
            return self._public_snapshot(job)

    def cancel_job(
        self,
        job_id: str,
        *,
        scope_type: str,
        scope_id: str,
        issuer: str = "",
        tenant_id: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job is None or not self._matches_scope(
                job, scope_type=scope_type, scope_id=scope_id, issuer=issuer, tenant_id=tenant_id
            ):
                return None
            job["cancel_requested"] = True
            ev = self._cancel_events.get(str(job_id))
            if ev is not None:
                ev.set()
            if job["status"] == "running" and job["queued_docs"] == 0:
                job["status"] = "cancelled"
            job["updated_at"] = _now_iso()
            return self._public_snapshot(job)


rag_reparse_jobs = RagReparseJobTracker()

__all__ = [
    "RagReparseJobTracker",
    "rag_reparse_jobs",
]
