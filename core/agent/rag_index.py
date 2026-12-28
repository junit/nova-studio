"""SQLite FTS5 lexical index and cached float32 vector matrix for RAG scopes.

Both structures stay strictly optional & sidecar-based:
- Zero schema migrations for PostgreSQL (PG gracefully falls back to existing path).
- Strict scope isolation: private keys encode ``(issuer, tenant_id, owner_subject, bot_id)``
  and shared keys encode ``(issuer, tenant_id, kb_id)``.
- Lazy fingerprint-based invalidation ensures edits, toggles, deletes, and chunk updates
  are reflected automatically without manual cache juggling.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import OrderedDict
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Callable

import numpy as np

from core.db_backend import is_postgres_url

from .rag_embeddings import DEFAULT_VECTOR_MIN_SIMILARITY, cosine_similarity_batch

logger = logging.getLogger("tim.agent.rag_index")

_FTS_PROBE_LOCK = threading.Lock()
_FTS5_AVAILABLE: bool | None = None
_MAX_VECTOR_CACHE_SCOPES = 64
_MAX_FTS_QUERY_TOKENS = 32


def sqlite_fts5_available() -> bool:
    """Probe SQLite FTS5 support once per process."""
    global _FTS5_AVAILABLE
    if _FTS5_AVAILABLE is not None:
        return _FTS5_AVAILABLE
    with _FTS_PROBE_LOCK:
        if _FTS5_AVAILABLE is not None:
            return _FTS5_AVAILABLE
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE _probe_fts USING fts5(a, b)")
            _FTS5_AVAILABLE = True
        except sqlite3.Error:
            _FTS5_AVAILABLE = False
        finally:
            if conn is not None:
                conn.close()
        return _FTS5_AVAILABLE


def private_scope_key(issuer: str, tenant_id: str, owner_subject: str, bot_id: str) -> str:
    return f"private:{issuer}|{tenant_id}|{owner_subject}|{bot_id}"


def shared_scope_key(issuer: str, tenant_id: str, kb_id: str) -> str:
    return f"shared:{issuer}|{tenant_id}|{kb_id}"


def make_chunk_key(is_shared: bool, document_key: str, chunk_index: int) -> str:
    prefix = "s" if is_shared else "p"
    return f"{prefix}|{document_key}|{int(chunk_index)}"


def parse_chunk_key(chunk_key: str) -> tuple[bool, str, int] | None:
    parts = chunk_key.rsplit("|", 1)
    if len(parts) != 2:
        return None
    head, idx_str = parts
    if head.startswith("p|"):
        is_shared = False
        doc_key = head[2:]
    elif head.startswith("s|"):
        is_shared = True
        doc_key = head[2:]
    else:
        return None
    try:
        return is_shared, doc_key, int(idx_str)
    except ValueError:
        return None


def compute_private_fingerprint(
    conn: Any,
    bot_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "",
) -> str:
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), '') AS max_u, COALESCE(SUM(version), 0) AS sum_v
        FROM rag_documents
        WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ? AND status = 'ENABLED'
        """,
        (str(bot_id), issuer, tenant_id, owner_subject),
    ).fetchone()
    if row is None:
        return "0||0"
    return f"{int(row[0])}|{row[1]}|{int(row[2])}"


def compute_shared_fingerprint(
    conn: Any,
    kb_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
) -> str:
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), '') AS max_u, COALESCE(SUM(version), 0) AS sum_v
        FROM shared_kb_documents
        WHERE kb_id = ? AND issuer = ? AND tenant_id = ? AND status = 'ENABLED'
        """,
        (str(kb_id), issuer, tenant_id),
    ).fetchone()
    if row is None:
        return "0||0"
    return f"{int(row[0])}|{row[1]}|{int(row[2])}"


def list_private_doc_fingerprints(
    conn: Any,
    bot_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "",
) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT document_key, COALESCE(updated_at, ''), COALESCE(version, 1)
        FROM rag_documents
        WHERE bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ? AND status = 'ENABLED'
        """,
        (str(bot_id), issuer, tenant_id, owner_subject),
    ).fetchall()
    return {str(r[0]): f"{r[1]}|{int(r[2])}" for r in rows}


def list_shared_doc_fingerprints(
    conn: Any,
    kb_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT document_key, COALESCE(updated_at, ''), COALESCE(version, 1)
        FROM shared_kb_documents
        WHERE kb_id = ? AND issuer = ? AND tenant_id = ? AND status = 'ENABLED'
        """,
        (str(kb_id), issuer, tenant_id),
    ).fetchall()
    return {str(r[0]): f"{r[1]}|{int(r[2])}" for r in rows}


def iter_doc_index_batches(
    needed_map: dict[str, set[int]],
    max_params: int = 200,
) -> list[list[tuple[str, list[int]]]]:
    """Group ``{doc_key: {chunk_index, ...}}`` into SQLite parameter-safe batches."""
    batches: list[list[tuple[str, list[int]]]] = []
    cur_batch: list[tuple[str, list[int]]] = []
    cur_params = 0
    limit = max(8, int(max_params))
    for doc_key, idx_set in needed_map.items():
        if not idx_set:
            continue
        sorted_idxs = sorted(idx_set)
        # Split exceptionally large single-doc requests so we never exceed max_params
        pos = 0
        while pos < len(sorted_idxs):
            room = limit - cur_params - 1
            if cur_batch and room <= 0:
                batches.append(cur_batch)
                cur_batch = []
                cur_params = 0
                room = limit - 1
            take = max(1, room)
            slice_idxs = sorted_idxs[pos : pos + take]
            cur_batch.append((doc_key, slice_idxs))
            cur_params += 1 + len(slice_idxs)
            pos += len(slice_idxs)
            if cur_params >= limit:
                batches.append(cur_batch)
                cur_batch = []
                cur_params = 0
    if cur_batch:
        batches.append(cur_batch)
    return batches


def build_fts5_match_query(query_tokens: list[str], *, max_tokens: int = _MAX_FTS_QUERY_TOKENS) -> str:
    """Escape and quote tokens into a safe FTS5 ``OR`` query string."""
    unique: list[str] = []
    seen: set[str] = set()
    for raw in query_tokens:
        tok = str(raw or "").strip()
        if not tok or tok in seen:
            continue
        seen.add(tok)
        unique.append(tok)
        if len(unique) >= max_tokens:
            break
    if not unique:
        return ""
    return " OR ".join('"' + tok.replace('"', '""') + '"' for tok in unique)


class RagFtsIndex:
    """Lazy fingerprint-synced SQLite FTS5 lexical index across RAG scopes."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized_dbs: set[str] = set()

    def is_enabled_for(self, db_path: str) -> bool:
        return bool(db_path) and not is_postgres_url(db_path) and sqlite_fts5_available()

    def ensure_tables(self, conn: sqlite3.Connection, db_path: str) -> None:
        if db_path in self._initialized_dbs:
            return
        with self._lock:
            if db_path in self._initialized_dbs:
                return
            existing_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(rag_chunks_fts)").fetchall()
            }
            if existing_cols and "doc_key" not in existing_cols:
                conn.execute("DROP TABLE IF EXISTS rag_chunks_fts")
                with suppress(sqlite3.Error):
                    conn.execute("DELETE FROM rag_fts_scope_state")
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks_fts USING fts5(
                    chunk_key UNINDEXED,
                    scope_key UNINDEXED,
                    doc_key UNINDEXED,
                    title_toks,
                    body_toks
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_fts_scope_state (
                    scope_key TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_fts_doc_state (
                    scope_key TEXT NOT NULL,
                    doc_key TEXT NOT NULL,
                    doc_fp TEXT NOT NULL,
                    PRIMARY KEY (scope_key, doc_key)
                )
                """
            )
            conn.commit()
            self._initialized_dbs.add(db_path)

    def sync_scope_if_stale(
        self,
        conn: sqlite3.Connection,
        db_path: str,
        scope_key: str,
        fingerprint: str,
        loader_fn: Callable[[], list[tuple[Any, ...]]],
    ) -> bool:
        """Rebuild one scope's FTS5 rows when its fingerprint changed.

        ``loader_fn`` returns ``[(chunk_key, title_toks, body_toks), ...]`` or
        ``[(chunk_key, doc_key, title_toks, body_toks), ...]``.
        Returns ``True`` when a rebuild occurred.
        """
        self.ensure_tables(conn, db_path)
        row = conn.execute(
            "SELECT fingerprint FROM rag_fts_scope_state WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        if row is not None and str(row[0]) == fingerprint:
            return False

        raw_rows = loader_fn()
        normalized: list[tuple[str, str, str, str, str]] = []
        for item in raw_rows:
            if len(item) == 4:
                ck, dk, t_toks, b_toks = item
            else:
                ck, t_toks, b_toks = item
                parsed = parse_chunk_key(str(ck))
                dk = parsed[1] if parsed is not None else ""
            normalized.append((str(ck), scope_key, str(dk), str(t_toks), str(b_toks)))
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            try:
                conn.execute("DELETE FROM rag_chunks_fts WHERE scope_key = ?", (scope_key,))
                conn.execute("DELETE FROM rag_fts_doc_state WHERE scope_key = ?", (scope_key,))
                if normalized:
                    conn.executemany(
                        "INSERT INTO rag_chunks_fts (chunk_key, scope_key, doc_key, title_toks, body_toks) VALUES (?, ?, ?, ?, ?)",
                        normalized,
                    )
                conn.execute(
                    """
                    INSERT INTO rag_fts_scope_state (scope_key, fingerprint, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        fingerprint = excluded.fingerprint,
                        updated_at = excluded.updated_at
                    """,
                    (scope_key, fingerprint, now),
                )
                conn.commit()
            except Exception:
                with suppress(Exception):
                    conn.rollback()
                raise
        return True

    def sync_scope_incremental(
        self,
        conn: sqlite3.Connection,
        db_path: str,
        scope_key: str,
        scope_fingerprint: str,
        current_doc_fps_fn: Callable[[], dict[str, str]] | dict[str, str],
        load_docs_rows_fn: Callable[[list[str]], list[tuple[str, str, str, str]]],
    ) -> dict[str, int]:
        """Incrementally sync only added/changed/deleted documents inside a scope.

        ``current_doc_fps_fn`` can be either a ``{doc_key: doc_fp}`` dict or a lazy
        callable returning one (avoiding extra SQL on steady-state cache hits).
        ``load_docs_rows_fn(changed_doc_keys)`` returns
        ``[(chunk_key, doc_key, title_toks, body_toks), ...]``.
        """
        self.ensure_tables(conn, db_path)
        row = conn.execute(
            "SELECT fingerprint FROM rag_fts_scope_state WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        if row is not None and str(row[0]) == scope_fingerprint:
            return {"rebuilt_docs": 0, "removed_docs": 0}

        current_doc_fps = current_doc_fps_fn() if callable(current_doc_fps_fn) else current_doc_fps_fn
        old_rows = conn.execute(
            "SELECT doc_key, doc_fp FROM rag_fts_doc_state WHERE scope_key = ?",
            (scope_key,),
        ).fetchall()
        old_map = {str(r[0]): str(r[1]) for r in old_rows}

        removed = [dk for dk in old_map if dk not in current_doc_fps]
        changed = [dk for dk, fp in current_doc_fps.items() if old_map.get(dk) != fp]

        new_rows = load_docs_rows_fn(changed) if changed else []
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            try:
                for start in range(0, len(removed), 200):
                    batch = removed[start : start + 200]
                    ph = ",".join("?" for _ in batch)
                    conn.execute(
                        f"DELETE FROM rag_chunks_fts WHERE scope_key = ? AND doc_key IN ({ph})",
                        (scope_key, *batch),
                    )
                    conn.execute(
                        f"DELETE FROM rag_fts_doc_state WHERE scope_key = ? AND doc_key IN ({ph})",
                        (scope_key, *batch),
                    )
                for start in range(0, len(changed), 200):
                    batch = changed[start : start + 200]
                    ph = ",".join("?" for _ in batch)
                    conn.execute(
                        f"DELETE FROM rag_chunks_fts WHERE scope_key = ? AND doc_key IN ({ph})",
                        (scope_key, *batch),
                    )
                if new_rows:
                    conn.executemany(
                        "INSERT INTO rag_chunks_fts (chunk_key, scope_key, doc_key, title_toks, body_toks) VALUES (?, ?, ?, ?, ?)",
                        [(str(ck), scope_key, str(dk), str(t_toks), str(b_toks)) for ck, dk, t_toks, b_toks in new_rows],
                    )
                if changed:
                    conn.executemany(
                        """
                        INSERT INTO rag_fts_doc_state (scope_key, doc_key, doc_fp)
                        VALUES (?, ?, ?)
                        ON CONFLICT(scope_key, doc_key) DO UPDATE SET
                            doc_fp = excluded.doc_fp
                        """,
                        [(scope_key, dk, current_doc_fps[dk]) for dk in changed],
                    )
                conn.execute(
                    """
                    INSERT INTO rag_fts_scope_state (scope_key, fingerprint, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        fingerprint = excluded.fingerprint,
                        updated_at = excluded.updated_at
                    """,
                    (scope_key, scope_fingerprint, now),
                )
                conn.commit()
            except Exception:
                with suppress(Exception):
                    conn.rollback()
                raise
        return {"rebuilt_docs": len(changed), "removed_docs": len(removed)}

    def search_scopes(
        self,
        conn: sqlite3.Connection,
        db_path: str,
        scope_keys: list[str],
        query_tokens: list[str],
        *,
        limit: int = 80,
    ) -> list[tuple[str, float]] | None:
        if not scope_keys:
            return []
        match_expr = build_fts5_match_query(query_tokens)
        if not match_expr:
            return []
        self.ensure_tables(conn, db_path)
        placeholders = ",".join("?" for _ in scope_keys)
        try:
            rows = conn.execute(
                f"""
                SELECT chunk_key, -bm25(rag_chunks_fts, 2.0, 1.0) AS score
                FROM rag_chunks_fts
                WHERE scope_key IN ({placeholders}) AND rag_chunks_fts MATCH ?
                ORDER BY score DESC
                LIMIT ?
                """,
                (*scope_keys, match_expr, max(1, int(limit))),
            ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("SQLite FTS5 RAG search fallback: %s", exc)
            return None
        return [(str(r[0]), max(0.01, float(r[1]))) for r in rows]

    def invalidate_scope(self, db_path: str, scope_key: str) -> None:
        if not self.is_enabled_for(db_path):
            return
        with suppress(Exception):
            conn = sqlite3.connect(db_path, timeout=5.0)
            try:
                self.ensure_tables(conn, db_path)
                with self._lock:
                    conn.execute("DELETE FROM rag_chunks_fts WHERE scope_key = ?", (scope_key,))
                    conn.execute("DELETE FROM rag_fts_doc_state WHERE scope_key = ?", (scope_key,))
                    conn.execute("DELETE FROM rag_fts_scope_state WHERE scope_key = ?", (scope_key,))
                    conn.commit()
            finally:
                conn.close()


class RagVectorCache:
    """Thread-safe bounded LRU cache storing decoded float32 embedding matrices per scope."""

    def __init__(self, max_scopes: int = _MAX_VECTOR_CACHE_SCOPES) -> None:
        self._max_scopes = max(4, int(max_scopes))
        self._lock = threading.RLock()
        self._entries: OrderedDict[tuple[str, str, str], tuple[str, list[str], np.ndarray]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "cached_scopes": len(self._entries),
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0

    def invalidate_scope(self, db_path: str, scope_key: str) -> None:
        with self._lock:
            drop_keys = [k for k in self._entries if k[0] == str(db_path) and k[1] == scope_key]
            for k in drop_keys:
                self._entries.pop(k, None)

    def get_or_load(
        self,
        db_path: str,
        scope_key: str,
        embedding_model: str,
        fingerprint: str,
        loader_fn: Callable[[], tuple[list[str], np.ndarray]],
    ) -> tuple[list[str], np.ndarray, bool]:
        cache_key = (str(db_path), scope_key, embedding_model)
        with self._lock:
            cached = self._entries.get(cache_key)
            if cached is not None and cached[0] == fingerprint:
                self._entries.move_to_end(cache_key)
                self._hits += 1
                return cached[1], cached[2], True
            self._misses += 1

        chunk_keys, matrix = loader_fn()
        with self._lock:
            self._entries[cache_key] = (fingerprint, chunk_keys, matrix)
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self._max_scopes:
                self._entries.popitem(last=False)
        return chunk_keys, matrix, False

    def search_scope(
        self,
        db_path: str,
        scope_key: str,
        embedding_model: str,
        fingerprint: str,
        query_vec: np.ndarray,
        loader_fn: Callable[[], tuple[list[str], np.ndarray]],
        *,
        top_n: int = 80,
        min_sim: float = DEFAULT_VECTOR_MIN_SIMILARITY,
    ) -> list[tuple[str, float]]:
        chunk_keys, matrix, _hit = self.get_or_load(
            db_path, scope_key, embedding_model, fingerprint, loader_fn
        )
        if not chunk_keys or matrix.ndim != 2 or matrix.shape[0] == 0:
            return []
        if matrix.shape[1] != int(np.asarray(query_vec).reshape(-1).shape[0]):
            return []
        sims = cosine_similarity_batch(query_vec, matrix)
        scored = [
            (cid, float(sim_val))
            for cid, sim_val in zip(chunk_keys, sims.tolist())
            if sim_val >= min_sim
        ]
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[: max(1, int(top_n))]


rag_fts_index = RagFtsIndex()
rag_vector_cache = RagVectorCache()

__all__ = [
    "RagFtsIndex",
    "RagVectorCache",
    "build_fts5_match_query",
    "compute_private_fingerprint",
    "compute_shared_fingerprint",
    "iter_doc_index_batches",
    "list_private_doc_fingerprints",
    "list_shared_doc_fingerprints",
    "make_chunk_key",
    "parse_chunk_key",
    "private_scope_key",
    "rag_fts_index",
    "rag_vector_cache",
    "shared_scope_key",
    "sqlite_fts5_available",
]
