"""PostgreSQL sidecar lexical (tsvector/GIN) and optional pgvector index for RAG scopes.

Design goals:
- Zero required external extensions: ``tsvector`` + GIN works out of the box on PostgreSQL.
- Optional ``pgvector`` acceleration: automatically detected via ``pg_extension`` and used
  when installed; otherwise callers transparently fall back to ``rag_vector_cache``.
- Per-document incremental sync mirroring ``RagFtsIndex`` so editing one document never
  rebuilds the entire scope.
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Callable

import numpy as np

from core.db_backend import is_postgres_url

from .rag_embeddings import DEFAULT_VECTOR_MIN_SIMILARITY

logger = logging.getLogger("tim.agent.rag_pg_index")

_MAX_PG_QUERY_TOKENS = 32
_TSQUERY_UNSAFE_RE = re.compile(r"['&|!():*<>\\\s]+")


def clean_pg_lexemes(
    tokens: list[str] | str,
    *,
    max_tokens: int | None = None,
) -> list[str]:
    """Normalize, strip unsafe tsquery chars, and deduplicate tokens for PG lexeme arrays."""
    raw_items = str(tokens).split() if isinstance(tokens, str) else list(tokens or [])
    unique: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        cleaned = _TSQUERY_UNSAFE_RE.sub("", str(raw or "").strip().lower())
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique.append(cleaned)
        if max_tokens is not None and len(unique) >= max_tokens:
            break
    return unique


def build_pg_tsquery(query_tokens: list[str], *, max_tokens: int = _MAX_PG_QUERY_TOKENS) -> str:
    """Clean and join tokens into a safe PostgreSQL ``to_tsquery('simple', ...)`` OR expression."""
    unique = clean_pg_lexemes(query_tokens, max_tokens=max_tokens)
    if not unique:
        return ""
    return " | ".join(f"'{tok}'" for tok in unique)


def format_pgvector_literal(vec: np.ndarray | list[float]) -> str:
    """Serialize a 1-D vector as a pgvector text literal ``[v1,v2,...]``."""
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    return "[" + ",".join(f"{float(x):.6g}" for x in arr.tolist()) + "]"


class RagPgIndex:
    """Lazy fingerprint-synced PostgreSQL tsvector/GIN and optional pgvector index."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized_dsns: set[str] = set()
        self._pgvector_support: dict[str, bool] = {}

    def is_enabled_for(self, db_path: str) -> bool:
        return is_postgres_url(db_path)

    def has_pgvector(self, db_path: str) -> bool:
        return bool(self._pgvector_support.get(str(db_path), False))

    def ensure_tables(self, conn: Any, db_path: str) -> bool:
        """Create PG sidecar index tables idempotently and probe ``pgvector``."""
        dsn_key = str(db_path)
        if dsn_key in self._initialized_dsns:
            return self.has_pgvector(dsn_key)
        with self._lock:
            if dsn_key in self._initialized_dsns:
                return self.has_pgvector(dsn_key)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_pg_chunks_idx (
                    chunk_key TEXT PRIMARY KEY,
                    scope_key TEXT NOT NULL,
                    doc_key TEXT NOT NULL,
                    search_tsv tsvector NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rag_pg_chunks_scope_doc ON rag_pg_chunks_idx (scope_key, doc_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rag_pg_chunks_tsv ON rag_pg_chunks_idx USING GIN (search_tsv)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_pg_scope_state (
                    scope_key TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_pg_doc_state (
                    scope_key TEXT NOT NULL,
                    doc_key TEXT NOT NULL,
                    doc_fp TEXT NOT NULL,
                    PRIMARY KEY (scope_key, doc_key)
                )
                """
            )

            pgvec_ok = False
            try:
                ext_row = conn.execute(
                    "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
                ).fetchone()
                pgvec_ok = ext_row is not None
            except Exception:
                with suppress(Exception):
                    conn.rollback()
                pgvec_ok = False

            if pgvec_ok:
                try:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS rag_pg_vectors (
                            chunk_key TEXT PRIMARY KEY,
                            scope_key TEXT NOT NULL,
                            doc_key TEXT NOT NULL,
                            embedding_model TEXT NOT NULL,
                            embedding vector NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_rag_pg_vectors_scope_model ON rag_pg_vectors (scope_key, embedding_model)"
                    )
                except Exception as exc:
                    logger.warning("Failed to initialize optional rag_pg_vectors table: %s", exc)
                    with suppress(Exception):
                        conn.rollback()
                    pgvec_ok = False

            with suppress(Exception):
                conn.commit()
            self._pgvector_support[dsn_key] = pgvec_ok
            self._initialized_dsns.add(dsn_key)
            return pgvec_ok

    def sync_scope_incremental(
        self,
        conn: Any,
        db_path: str,
        scope_key: str,
        scope_fingerprint: str,
        current_doc_fps_fn: Callable[[], dict[str, str]] | dict[str, str],
        load_docs_rows_fn: Callable[[list[str]], list[tuple[Any, ...]]],
    ) -> dict[str, int]:
        """Incrementally sync only added/changed/deleted documents into PG sidecar tables.

        ``load_docs_rows_fn(changed_doc_keys)`` returns either 4-tuples
        ``(chunk_key, doc_key, title_toks, body_toks)`` or 6-tuples
        ``(chunk_key, doc_key, title_toks, body_toks, embedding_model, vector_array)``.
        """
        pgvec_ok = self.ensure_tables(conn, db_path)
        row = conn.execute(
            "SELECT fingerprint FROM rag_pg_scope_state WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        if row is not None and str(row[0]) == scope_fingerprint:
            return {"rebuilt_docs": 0, "removed_docs": 0}

        current_doc_fps = current_doc_fps_fn() if callable(current_doc_fps_fn) else current_doc_fps_fn
        old_rows = conn.execute(
            "SELECT doc_key, doc_fp FROM rag_pg_doc_state WHERE scope_key = ?",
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
                        f"DELETE FROM rag_pg_chunks_idx WHERE scope_key = ? AND doc_key IN ({ph})",
                        (scope_key, *batch),
                    )
                    if pgvec_ok:
                        conn.execute(
                            f"DELETE FROM rag_pg_vectors WHERE scope_key = ? AND doc_key IN ({ph})",
                            (scope_key, *batch),
                        )
                    conn.execute(
                        f"DELETE FROM rag_pg_doc_state WHERE scope_key = ? AND doc_key IN ({ph})",
                        (scope_key, *batch),
                    )

                for start in range(0, len(changed), 200):
                    batch = changed[start : start + 200]
                    ph = ",".join("?" for _ in batch)
                    conn.execute(
                        f"DELETE FROM rag_pg_chunks_idx WHERE scope_key = ? AND doc_key IN ({ph})",
                        (scope_key, *batch),
                    )
                    if pgvec_ok:
                        conn.execute(
                            f"DELETE FROM rag_pg_vectors WHERE scope_key = ? AND doc_key IN ({ph})",
                            (scope_key, *batch),
                        )

                for item in new_rows:
                    if len(item) >= 6:
                        ck, dk, t_toks, b_toks, emb_model, vec = item[:6]
                    else:
                        ck, dk, t_toks, b_toks = item[:4]
                        emb_model, vec = "", None
                    title_lexemes = clean_pg_lexemes(t_toks)
                    body_lexemes = clean_pg_lexemes(b_toks)
                    conn.execute(
                        """
                        INSERT INTO rag_pg_chunks_idx (chunk_key, scope_key, doc_key, search_tsv)
                        VALUES (
                            ?, ?, ?,
                            setweight(array_to_tsvector(?::text[]), 'A')
                            || setweight(array_to_tsvector(?::text[]), 'B')
                        )
                        ON CONFLICT (chunk_key) DO UPDATE SET
                            scope_key = EXCLUDED.scope_key,
                            doc_key = EXCLUDED.doc_key,
                            search_tsv = EXCLUDED.search_tsv
                        """,
                        (str(ck), scope_key, str(dk), title_lexemes, body_lexemes),
                    )
                    if pgvec_ok and emb_model and vec is not None:
                        vec_lit = format_pgvector_literal(vec)
                        conn.execute(
                            """
                            INSERT INTO rag_pg_vectors (chunk_key, scope_key, doc_key, embedding_model, embedding)
                            VALUES (?, ?, ?, ?, ?::vector)
                            ON CONFLICT (chunk_key) DO UPDATE SET
                                scope_key = EXCLUDED.scope_key,
                                doc_key = EXCLUDED.doc_key,
                                embedding_model = EXCLUDED.embedding_model,
                                embedding = EXCLUDED.embedding
                            """,
                            (str(ck), scope_key, str(dk), str(emb_model), vec_lit),
                        )

                for dk in changed:
                    conn.execute(
                        """
                        INSERT INTO rag_pg_doc_state (scope_key, doc_key, doc_fp)
                        VALUES (?, ?, ?)
                        ON CONFLICT (scope_key, doc_key) DO UPDATE SET
                            doc_fp = EXCLUDED.doc_fp
                        """,
                        (scope_key, dk, current_doc_fps[dk]),
                    )
                conn.execute(
                    """
                    INSERT INTO rag_pg_scope_state (scope_key, fingerprint, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (scope_key) DO UPDATE SET
                        fingerprint = EXCLUDED.fingerprint,
                        updated_at = EXCLUDED.updated_at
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
        conn: Any,
        db_path: str,
        scope_keys: list[str],
        query_tokens: list[str],
        *,
        limit: int = 80,
    ) -> list[tuple[str, float]] | None:
        if not scope_keys:
            return []
        tsq = build_pg_tsquery(query_tokens)
        if not tsq:
            return []
        self.ensure_tables(conn, db_path)
        placeholders = ",".join("?" for _ in scope_keys)
        try:
            rows = conn.execute(
                f"""
                SELECT chunk_key, ts_rank(search_tsv, to_tsquery('simple', ?)) AS score
                FROM rag_pg_chunks_idx
                WHERE scope_key IN ({placeholders})
                  AND search_tsv @@ to_tsquery('simple', ?)
                ORDER BY score DESC
                LIMIT ?
                """,
                (tsq, *scope_keys, tsq, max(1, int(limit))),
            ).fetchall()
        except Exception as exc:
            logger.warning("PostgreSQL tsvector RAG search fallback: %s", exc)
            with suppress(Exception):
                conn.rollback()
            return None
        return [(str(r[0]), max(0.01, float(r[1]))) for r in rows]

    def search_vectors_pgvector(
        self,
        conn: Any,
        db_path: str,
        scope_keys: list[str],
        embedding_model: str,
        query_vec: np.ndarray,
        *,
        limit: int = 80,
        min_sim: float = DEFAULT_VECTOR_MIN_SIMILARITY,
    ) -> list[tuple[str, float]] | None:
        if not scope_keys or not embedding_model:
            return []
        if not self.ensure_tables(conn, db_path):
            return None
        vec_lit = format_pgvector_literal(query_vec)
        placeholders = ",".join("?" for _ in scope_keys)
        try:
            rows = conn.execute(
                f"""
                SELECT chunk_key, 1.0 - (embedding <=> ?::vector) AS sim
                FROM rag_pg_vectors
                WHERE scope_key IN ({placeholders})
                  AND embedding_model = ?
                ORDER BY embedding <=> ?::vector ASC
                LIMIT ?
                """,
                (vec_lit, *scope_keys, str(embedding_model), vec_lit, max(1, int(limit))),
            ).fetchall()
        except Exception as exc:
            logger.warning("pgvector search fallback to in-memory cache: %s", exc)
            with suppress(Exception):
                conn.rollback()
            return None
        out: list[tuple[str, float]] = []
        for r in rows:
            sim = float(r[1])
            if sim >= min_sim:
                out.append((str(r[0]), sim))
        return out


rag_pg_index = RagPgIndex()

__all__ = [
    "RagPgIndex",
    "build_pg_tsquery",
    "clean_pg_lexemes",
    "format_pgvector_literal",
    "rag_pg_index",
]
