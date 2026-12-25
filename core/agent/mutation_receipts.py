"""Write-action idempotency ledger (mutation receipts).

Inspired by Orca's ``mutation-receipt-store.ts``: records ``pending -> completed``
receipts keyed by ``(issuer, tenant_id, owner_subject, caller_scope, request_id)``
with a canonical payload SHA-256 hash so retries or duplicate webhooks never
execute a mutating action twice, while conflicting payloads fail fast with an
explicit error.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

MUTATION_RECEIPT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_mutation_receipts (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    caller_scope TEXT NOT NULL,
    request_id TEXT NOT NULL,
    method TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    receipt_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, owner_subject, caller_scope, request_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_mutation_receipts_updated
    ON agent_mutation_receipts(updated_at);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


class MutationReceiptConflictError(RuntimeError):
    """Raised when an idempotency key is reused with a different method or payload."""


def reset_mutation_receipt_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def compute_payload_hash(payload: Any) -> str:
    canonical = json.dumps(
        payload if payload is not None else {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _ensure_receipt_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _INITIALIZED_SCHEMAS:
                connection.executescript(MUTATION_RECEIPT_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_row(row: Any) -> dict[str, Any]:
    raw_receipt = str(row["receipt_json"] or "{}")
    try:
        receipt = json.loads(raw_receipt)
    except ValueError:
        receipt = {}
    if not isinstance(receipt, dict):
        receipt = {}
    return {
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "caller_scope": str(row["caller_scope"]),
        "request_id": str(row["request_id"]),
        "method": str(row["method"]),
        "payload_hash": str(row["payload_hash"]),
        "state": str(row["state"]),
        "receipt": receipt,
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class MutationReceiptStore:
    """Durable SQLite/PostgreSQL idempotency store for write actions."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def _select_one(
        self,
        conn: Any,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        caller_scope: str,
        request_id: str,
    ) -> Any:
        return conn.execute(
            """
            SELECT * FROM agent_mutation_receipts
            WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
              AND caller_scope = ? AND request_id = ?
            LIMIT 1
            """,
            (issuer, tenant_id, owner_subject, caller_scope, request_id),
        ).fetchone()

    def begin(
        self,
        caller_scope: str,
        request_id: str,
        *,
        method: str,
        payload: Any = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        eff_iss = str(issuer or "")
        eff_tenant = str(tenant_id or "")
        eff_owner = str(owner_subject or "local")
        eff_scope = str(caller_scope or "").strip()
        eff_req = str(request_id or "").strip()
        eff_method = str(method or "").strip()
        payload_hash = compute_payload_hash(payload)
        now = time.time()

        conn = _ensure_receipt_schema(self.db_path)
        try:
            if not is_postgres_url(self.db_path):
                conn.execute("BEGIN IMMEDIATE")
            existing = self._select_one(
                conn,
                issuer=eff_iss,
                tenant_id=eff_tenant,
                owner_subject=eff_owner,
                caller_scope=eff_scope,
                request_id=eff_req,
            )
            if existing is not None:
                decoded = _decode_row(existing)
                if decoded["method"] != eff_method or decoded["payload_hash"] != payload_hash:
                    raise MutationReceiptConflictError(
                        f"幂等键 {eff_req} 已被不同操作或参数占用，拒绝重复提交。"
                    )
                commit_if_needed(conn)
                return {
                    "disposition": decoded["state"],
                    "row": decoded,
                    "payload_hash": payload_hash,
                }

            conn.execute(
                """
                INSERT INTO agent_mutation_receipts (
                    issuer, tenant_id, owner_subject, caller_scope, request_id,
                    method, payload_hash, state, receipt_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '{}', ?, ?)
                """,
                (
                    eff_iss,
                    eff_tenant,
                    eff_owner,
                    eff_scope,
                    eff_req,
                    eff_method,
                    payload_hash,
                    now,
                    now,
                ),
            )
            created = self._select_one(
                conn,
                issuer=eff_iss,
                tenant_id=eff_tenant,
                owner_subject=eff_owner,
                caller_scope=eff_scope,
                request_id=eff_req,
            )
            commit_if_needed(conn)
            return {
                "disposition": "started",
                "row": _decode_row(created),
                "payload_hash": payload_hash,
            }
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def complete(
        self,
        caller_scope: str,
        request_id: str,
        *,
        method: str,
        payload_hash: str,
        receipt: dict[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        eff_iss = str(issuer or "")
        eff_tenant = str(tenant_id or "")
        eff_owner = str(owner_subject or "local")
        eff_scope = str(caller_scope or "").strip()
        eff_req = str(request_id or "").strip()
        eff_method = str(method or "").strip()
        now = time.time()
        receipt_json = json.dumps(dict(receipt or {}), ensure_ascii=False, default=str)

        conn = _ensure_receipt_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                UPDATE agent_mutation_receipts
                SET state = 'completed', receipt_json = ?, updated_at = ?
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND caller_scope = ? AND request_id = ?
                  AND method = ? AND payload_hash = ?
                """,
                (
                    receipt_json,
                    now,
                    eff_iss,
                    eff_tenant,
                    eff_owner,
                    eff_scope,
                    eff_req,
                    eff_method,
                    payload_hash,
                ),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) != 1:
                raise MutationReceiptConflictError(
                    f"幂等键 {eff_req} 状态已变更，无法完成回执写入。"
                )
            updated = self._select_one(
                conn,
                issuer=eff_iss,
                tenant_id=eff_tenant,
                owner_subject=eff_owner,
                caller_scope=eff_scope,
                request_id=eff_req,
            )
            commit_if_needed(conn)
            return _decode_row(updated)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_uncertain(
        self,
        caller_scope: str,
        request_id: str,
        *,
        method: str,
        payload_hash: str,
        error_summary: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        eff_iss = str(issuer or "")
        eff_tenant = str(tenant_id or "")
        eff_owner = str(owner_subject or "local")
        eff_scope = str(caller_scope or "").strip()
        eff_req = str(request_id or "").strip()
        eff_method = str(method or "").strip()
        now = time.time()
        receipt_json = json.dumps(
            {
                "ok": False,
                "uncertain": True,
                "error": str(error_summary or "")[:500],
            },
            ensure_ascii=False,
            default=str,
        )

        conn = _ensure_receipt_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                UPDATE agent_mutation_receipts
                SET state = 'uncertain', receipt_json = ?, updated_at = ?
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND caller_scope = ? AND request_id = ?
                  AND method = ? AND payload_hash = ? AND state = 'pending'
                """,
                (
                    receipt_json,
                    now,
                    eff_iss,
                    eff_tenant,
                    eff_owner,
                    eff_scope,
                    eff_req,
                    eff_method,
                    payload_hash,
                ),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) != 1:
                commit_if_needed(conn)
                return None
            updated = self._select_one(
                conn,
                issuer=eff_iss,
                tenant_id=eff_tenant,
                owner_subject=eff_owner,
                caller_scope=eff_scope,
                request_id=eff_req,
            )
            commit_if_needed(conn)
            return _decode_row(updated) if updated is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def discard_pending(
        self,
        caller_scope: str,
        request_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> bool:
        conn = _ensure_receipt_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                DELETE FROM agent_mutation_receipts
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND caller_scope = ? AND request_id = ? AND state = 'pending'
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(caller_scope or "").strip(),
                    str(request_id or "").strip(),
                ),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def prune_old(self, max_age_seconds: float = 7 * 86400) -> int:
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_receipt_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM agent_mutation_receipts WHERE updated_at < ?",
                (cutoff,),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "MUTATION_RECEIPT_SCHEMA_SQL",
    "MutationReceiptConflictError",
    "MutationReceiptStore",
    "compute_payload_hash",
    "reset_mutation_receipt_schema_cache",
]
