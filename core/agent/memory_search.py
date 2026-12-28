"""BM25 / SQLite FTS5 long-term memory search with CJK tokenization and recency boost."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_.\-]{2,}")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fa5]")
_DECAY_HALF_SCALE_DAYS = 30.0
_RECENCY_BOOST_WEIGHT = 0.15


def tokenize_for_memory_search(text: str) -> list[str]:
    """Tokenize mixed English/identifier/Chinese text for FTS5 & BM25 scoring."""
    raw = str(text or "").lower().strip()
    if not raw:
        return []
    tokens: list[str] = []
    for match in _ASCII_TOKEN_RE.findall(raw):
        clean = match.strip("._-")
        if len(clean) >= 2:
            tokens.append(clean)
            # Also split composite identifiers (e.g. group_id -> group, id)
            for part in re.split(r"[_.\-]+", clean):
                if len(part) >= 2 and part != clean:
                    tokens.append(part)
    cjk_runs = re.findall(r"[\u4e00-\u9fa5]+", raw)
    for run in cjk_runs:
        if len(run) == 1:
            tokens.append(run)
        else:
            for idx in range(len(run) - 1):
                tokens.append(run[idx : idx + 2])
    return tokens


def _extract_memory_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    if hasattr(item, "model_dump"):
        return dict(item.model_dump())
    return {
        "key": str(getattr(item, "key", "") or ""),
        "content": str(getattr(item, "content", "") or ""),
        "updated_at": getattr(item, "updated_at", None),
        "created_at": getattr(item, "created_at", None),
    }


def _parse_timestamp(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _recency_multiplier(mem: Mapping[str, Any], now_ts: float) -> float:
    ts = _parse_timestamp(mem.get("updated_at") or mem.get("created_at"))
    if ts is None:
        return 1.0
    age_days = max(0.0, (now_ts - ts) / 86400.0)
    return 1.0 + _RECENCY_BOOST_WEIGHT * math.exp(-age_days / _DECAY_HALF_SCALE_DAYS)


def _fts5_bm25_scores(
    docs: list[tuple[list[str], list[str]]],
    query_tokens: list[str],
) -> dict[int, float] | None:
    """Compute BM25 scores via in-memory SQLite FTS5 (key weight 2.0, content weight 1.0)."""
    if not docs or not query_tokens:
        return {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE mem_fts USING fts5(key_toks, body_toks)")
        conn.executemany(
            "INSERT INTO mem_fts(rowid, key_toks, body_toks) VALUES (?, ?, ?)",
            [
                (idx + 1, " ".join(kt), " ".join(bt))
                for idx, (kt, bt) in enumerate(docs)
            ],
        )
        # Escape FTS5 operators by quoting every token.
        unique_q = list(dict.fromkeys(query_tokens))[:24]
        fts_query = " OR ".join('"' + t.replace('"', '""') + '"' for t in unique_q)
        rows = conn.execute(
            "SELECT rowid, -bm25(mem_fts, 2.0, 1.0) AS score FROM mem_fts WHERE mem_fts MATCH ?",
            (fts_query,),
        ).fetchall()
        return {int(r[0]) - 1: max(0.01, float(r[1])) for r in rows}
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def _python_bm25_scores(
    docs: list[tuple[list[str], list[str]]],
    query_tokens: list[str],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> dict[int, float]:
    """Pure-Python BM25 fallback when SQLite FTS5 is unavailable."""
    if not docs or not query_tokens:
        return {}
    n_docs = len(docs)
    unique_q = list(dict.fromkeys(query_tokens))
    # Give key tokens 2x multiplicity so key matches outrank body matches.
    weighted_docs = [kt + kt + bt for kt, bt in docs]
    avgdl = sum(len(d) for d in weighted_docs) / max(1, n_docs)
    df: Counter[str] = Counter()
    for d in weighted_docs:
        for tok in set(d):
            df[tok] += 1
    scores: dict[int, float] = {}
    for idx, d in enumerate(weighted_docs):
        if not d:
            continue
        tf = Counter(d)
        dl = len(d)
        total = 0.0
        for q in unique_q:
            freq = tf.get(q, 0)
            if not freq:
                continue
            idf = math.log((n_docs - df[q] + 0.5) / (df[q] + 0.5) + 1.0)
            denom = freq + k1 * (1.0 - b + b * (dl / max(1.0, avgdl)))
            total += idf * (freq * (k1 + 1.0)) / denom
        if total > 0:
            scores[idx] = total
    return scores


def search_memories(
    memories: Sequence[Any],
    query: str,
    *,
    limit: int = 50,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Rank long-term memories using FTS5/BM25, exact-match boost, and recency decay."""
    if not memories:
        return []
    q_clean = str(query or "").lower().strip()
    if not q_clean or q_clean == "all":
        return [_extract_memory_dict(m) for m in memories[:limit]]

    eff_now = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    dicts = [_extract_memory_dict(m) for m in memories]
    docs = [
        (
            tokenize_for_memory_search(str(d.get("key") or "")),
            tokenize_for_memory_search(str(d.get("content") or "")),
        )
        for d in dicts
    ]
    q_tokens = tokenize_for_memory_search(q_clean)

    bm25_map = _fts5_bm25_scores(docs, q_tokens)
    if bm25_map is None:
        bm25_map = _python_bm25_scores(docs, q_tokens)

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, mem in enumerate(dicts):
        key_low = str(mem.get("key") or "").lower()
        body_low = str(mem.get("content") or "").lower()
        base = float(bm25_map.get(idx, 0.0))
        if q_clean in key_low:
            base += 3.0
        elif q_clean in body_low:
            base += 1.5
        if base <= 0.0:
            continue
        final_score = base * _recency_multiplier(mem, eff_now)
        scored.append((final_score, idx, mem))

    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    return [item[2] for item in scored[: max(1, int(limit or 50))]]


def search_memories_hybrid(
    memories: Sequence[Any],
    query: str,
    *,
    query_vector: Any | None = None,
    memory_vectors: Mapping[str, Any] | None = None,
    limit: int = 50,
    now_ts: float | None = None,
    rrf_k: int = 60,
    vector_min_sim: float = 0.18,
) -> list[dict[str, Any]]:
    """Fuse FTS5/BM25 lexical search with dense vector cosine similarity via RRF.

    Falls back seamlessly to pure ``search_memories`` when vectors are absent or mismatched.
    """
    if not memories:
        return []
    q_clean = str(query or "").lower().strip()
    if not q_clean or q_clean == "all":
        return [_extract_memory_dict(m) for m in memories[:limit]]
    if query_vector is None or not memory_vectors:
        return search_memories(memories, query, limit=limit, now_ts=now_ts)

    import numpy as np
    from .rag_embeddings import cosine_similarity_batch, rrf_fuse

    eff_now = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    dicts = [_extract_memory_dict(m) for m in memories]
    docs = [
        (
            tokenize_for_memory_search(str(d.get("key") or "")),
            tokenize_for_memory_search(str(d.get("content") or "")),
        )
        for d in dicts
    ]
    q_tokens = tokenize_for_memory_search(q_clean)
    bm25_map = _fts5_bm25_scores(docs, q_tokens)
    if bm25_map is None:
        bm25_map = _python_bm25_scores(docs, q_tokens)

    bm25_scored: list[tuple[str, float]] = []
    for idx, mem in enumerate(dicts):
        key_low = str(mem.get("key") or "").lower()
        body_low = str(mem.get("content") or "").lower()
        base = float(bm25_map.get(idx, 0.0))
        if q_clean in key_low:
            base += 3.0
        elif q_clean in body_low:
            base += 1.5
        if base > 0.0:
            bm25_scored.append((str(idx), base))
    bm25_scored.sort(key=lambda item: item[1], reverse=True)

    q_arr = np.asarray(query_vector, dtype=np.float32).reshape(-1)
    if q_arr.size == 0 or not np.all(np.isfinite(q_arr)):
        return search_memories(memories, query, limit=limit, now_ts=now_ts)

    vec_indices: list[int] = []
    vec_rows: list[np.ndarray] = []
    for idx, mem in enumerate(dicts):
        key = str(mem.get("key") or "")
        raw_vec = memory_vectors.get(key)
        if raw_vec is None:
            continue
        arr = np.asarray(raw_vec, dtype=np.float32).reshape(-1)
        if arr.size != q_arr.size or not np.all(np.isfinite(arr)):
            continue
        vec_indices.append(idx)
        vec_rows.append(arr)

    if not vec_rows:
        return search_memories(memories, query, limit=limit, now_ts=now_ts)

    matrix = np.stack(vec_rows, axis=0)
    sims = cosine_similarity_batch(q_arr, matrix)
    vec_ranked: list[tuple[str, float]] = []
    for idx, sim in zip(vec_indices, sims):
        sim_val = float(sim)
        if sim_val >= float(vector_min_sim):
            vec_ranked.append((str(idx), sim_val))
    vec_ranked.sort(key=lambda item: item[1], reverse=True)

    if not vec_ranked and not bm25_scored:
        return []

    fused = rrf_fuse(
        bm25_scored,
        vec_ranked,
        k=max(10, int(rrf_k or 60)),
        bm25_weight=1.0,
        vector_weight=1.2,
        normalize=True,
    )
    final: list[tuple[float, int, dict[str, Any]]] = []
    for idx_str, fused_score in fused:
        idx = int(idx_str)
        mem = dicts[idx]
        final.append((fused_score * _recency_multiplier(mem, eff_now), idx, mem))
    final.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    return [item[2] for item in final[: max(1, int(limit or 50))]]


__all__ = [
    "search_memories",
    "search_memories_hybrid",
    "tokenize_for_memory_search",
]
