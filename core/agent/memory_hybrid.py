"""Hybrid vector cache & forget-tombstone stores for long-term memory (P2-9).

Compatible with both SQLite and PostgreSQL via ``open_database`` and standard
SQL constructs. Reuses vector encoding helpers from ``rag_embeddings.py`` and
similarity matching from ``evolution.memory_sleep``.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any

import numpy as np

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from .rag_embeddings import decode_vector_b64, encode_vector_b64

MEMORY_HYBRID_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_memory_vectors (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    memory_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    embedding_model TEXT NOT NULL DEFAULT '',
    vector_b64 TEXT NOT NULL,
    dim INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (bot_id, issuer, tenant_id, owner_subject, memory_key)
);

CREATE TABLE IF NOT EXISTS agent_memory_tombstones (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    memory_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    content_preview TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT 'user_deleted',
    deleted_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (bot_id, issuer, tenant_id, owner_subject, memory_key)
);

CREATE INDEX IF NOT EXISTS idx_agent_mem_tomb_scope
    ON agent_memory_tombstones(bot_id, issuer, tenant_id, owner_subject, deleted_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_memory_hybrid_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _schema_cache_key(db_path: str) -> tuple[str, int, int]:
    resolved = database_path(db_path)
    if is_postgres_url(resolved):
        return (resolved, 0, 0)
    real = os.path.realpath(resolved)
    try:
        st = os.stat(real)
        return (real, int(st.st_ino), int(st.st_dev))
    except OSError:
        return (real, -1, -1)


def _ensure_memory_hybrid_schema(db_path: str):
    key = _schema_cache_key(db_path)
    conn = open_database(db_path)
    with _schema_lock:
        if key not in _INITIALIZED_SCHEMAS:
            try:
                conn.executescript(MEMORY_HYBRID_SCHEMA_SQL)
                commit_if_needed(conn)
                if key[1] >= 0:
                    _INITIALIZED_SCHEMAS.add(key)
            except BaseException:
                rollback_if_needed(conn)
                conn.close()
                raise
    return conn


def memory_content_hash(content: str) -> str:
    """Compute canonical SHA-256 hash of normalized memory text."""
    normalized = " ".join(str(content or "").lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class MemoryVectorStore:
    """Stores L2-normalized embedding vectors for long-term bot memories."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def upsert_vector(
        self,
        bot_id: str,
        memory_key: str,
        *,
        content_hash: str,
        embedding_model: str,
        vector: Any,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> None:
        vec_b64, dim = encode_vector_b64(vector)
        ts = float(now if now is not None else time.time())
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_memory_vectors (
                    bot_id, issuer, tenant_id, owner_subject, memory_key,
                    content_hash, embedding_model, vector_b64, dim, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (bot_id, issuer, tenant_id, owner_subject, memory_key)
                DO UPDATE SET
                    content_hash = excluded.content_hash,
                    embedding_model = excluded.embedding_model,
                    vector_b64 = excluded.vector_b64,
                    dim = excluded.dim,
                    updated_at = excluded.updated_at
                """,
                (
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(memory_key),
                    str(content_hash),
                    str(embedding_model or ""),
                    vec_b64,
                    int(dim),
                    ts,
                ),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_vectors(
        self,
        bot_id: str,
        *,
        embedding_model: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, tuple[str, np.ndarray]]:
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            clauses = [
                "bot_id = ?",
                "issuer = ?",
                "tenant_id = ?",
                "owner_subject = ?",
            ]
            params: list[Any] = [
                str(bot_id),
                str(issuer or ""),
                str(tenant_id or ""),
                str(owner_subject or "local"),
            ]
            if embedding_model:
                clauses.append("embedding_model = ?")
                params.append(str(embedding_model))
            rows = conn.execute(
                f"SELECT memory_key, content_hash, vector_b64, dim FROM agent_memory_vectors "
                f"WHERE {' AND '.join(clauses)}",
                tuple(params),
            ).fetchall()
            out: dict[str, tuple[str, np.ndarray]] = {}
            for row in rows:
                dim = int(row["dim"] or 0) or None
                vec = decode_vector_b64(str(row["vector_b64"] or ""), expected_dim=dim)
                if vec is not None:
                    out[str(row["memory_key"])] = (str(row["content_hash"] or ""), vec)
            return out
        finally:
            conn.close()

    def delete_vector(
        self,
        bot_id: str,
        memory_key: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> None:
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            conn.execute(
                """
                DELETE FROM agent_memory_vectors
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND memory_key = ?
                """,
                (
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(memory_key),
                ),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


class MemoryTombstoneStore:
    """Tracks explicitly forgotten memories to prevent silent re-addition/resurrection."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def record_tombstone(
        self,
        bot_id: str,
        memory_key: str,
        content: str,
        *,
        reason: str = "user_deleted",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> None:
        clean_content = str(content or "").strip()
        if not clean_content:
            return
        ts = float(now if now is not None else time.time())
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_memory_tombstones (
                    bot_id, issuer, tenant_id, owner_subject, memory_key,
                    content_hash, content_preview, reason, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (bot_id, issuer, tenant_id, owner_subject, memory_key)
                DO UPDATE SET
                    content_hash = excluded.content_hash,
                    content_preview = excluded.content_preview,
                    reason = excluded.reason,
                    deleted_at = excluded.deleted_at
                """,
                (
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(memory_key),
                    memory_content_hash(clean_content),
                    clean_content[:500],
                    str(reason or "user_deleted")[:64],
                    ts,
                ),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_tombstones(
        self,
        bot_id: str,
        *,
        ttl_days: float = 90.0,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        eff_now = float(now if now is not None else time.time())
        cutoff = eff_now - max(0.0, float(ttl_days)) * 86400.0
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT bot_id, memory_key, content_hash, content_preview, reason, deleted_at
                FROM agent_memory_tombstones
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND deleted_at >= ?
                ORDER BY deleted_at DESC
                """,
                (
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    cutoff,
                ),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def find_matching_tombstone(
        self,
        bot_id: str,
        memory_key: str,
        content: str,
        *,
        ttl_days: float = 90.0,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        del memory_key  # Match forgotten facts by content across keys (renamed re-add guard).
        clean_content = str(content or "").strip()
        if not clean_content:
            return None
        tombstones = self.list_tombstones(
            bot_id,
            ttl_days=ttl_days,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            now=now,
        )
        if not tombstones:
            return None
        target_hash = memory_content_hash(clean_content)
        for tomb in tombstones:
            if str(tomb.get("content_hash") or "") == target_hash:
                return tomb
        from .evolution.memory_sleep import find_recently_removed_match

        removed_items = [
            {
                "key": str(t.get("memory_key") or ""),
                "content": str(t.get("content_preview") or ""),
            }
            for t in tombstones
            if str(t.get("content_preview") or "").strip()
        ]
        matched = find_recently_removed_match(clean_content, removed_items)
        if matched is None:
            return None
        matched_key = str(matched.get("key") or "")
        return next(
            (t for t in tombstones if str(t.get("memory_key") or "") == matched_key),
            tombstones[0],
        )

    def clear_tombstone(
        self,
        bot_id: str,
        memory_key: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> bool:
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                DELETE FROM agent_memory_tombstones
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND memory_key = ?
                """,
                (
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(memory_key),
                ),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def prune_old(self, max_age_seconds: float = 90 * 86400) -> int:
        if max_age_seconds <= 0:
            return 0
        cutoff = time.time() - float(max_age_seconds)
        conn = _ensure_memory_hybrid_schema(self.db_path)
        try:
            cur = conn.execute(
                "DELETE FROM agent_memory_tombstones WHERE deleted_at < ?",
                (cutoff,),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "MEMORY_HYBRID_SCHEMA_SQL",
    "MemoryTombstoneStore",
    "MemoryVectorStore",
    "memory_content_hash",
    "reset_memory_hybrid_schema_cache",
]
