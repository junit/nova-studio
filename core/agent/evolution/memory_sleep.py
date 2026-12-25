"""Three-layer sleep memory consolidation funnel
(inspired by Alma memory-sleep-service.ts and memory-sleep-helpers.ts):
  - L1: NFC + whitespace exact dedup & TTL expiry (zero LLM cost).
  - L2: Cosine clustering (optional embeddings or char/word 2-gram fallback) keeping
        the highest survivorRank entry.
  - L3: Borderline pair LLM merge with per-day failure backoff.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

SECONDS_PER_DAY = 86_400.0
DEFAULT_READD_GUARD_DAYS = 14
DEFAULT_READD_SIMILARITY_THRESHOLD = 0.80

MEMORY_CONSOLIDATION_HISTORY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_memory_consolidation_history (
    history_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    status TEXT NOT NULL DEFAULT 'applied',
    snapshot_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL,
    undone_at DOUBLE PRECISION NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_agent_mem_consol_hist_scope
    ON agent_memory_consolidation_history(issuer, tenant_id, owner_subject, bot_id, created_at DESC);
"""

_history_schema_lock = threading.RLock()
_INITIALIZED_HISTORY_SCHEMAS: set[tuple[str, int, int]] = set()
_DIGIT_TOKEN_RE = re.compile(r"\d+")


class MemoryReaddBlockedError(ValueError):
    """Raised when saving a new memory that matches a recently consolidated/removed entry."""

    def __init__(self, matched_content: str) -> None:
        self.matched_content = str(matched_content or "")
        super().__init__(
            f"该记忆与近期整理归档的条目高度相似，已跳过自动回写：{self.matched_content[:80]}"
        )


def reset_consolidation_history_schema_cache() -> None:
    with _history_schema_lock:
        _INITIALIZED_HISTORY_SCHEMAS.clear()


def _ensure_history_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _history_schema_lock:
            if stamp not in _INITIALIZED_HISTORY_SCHEMAS:
                connection.executescript(MEMORY_CONSOLIDATION_HISTORY_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_HISTORY_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _numbers_conflict(text_a: str, text_b: str) -> bool:
    nums_a = set(_DIGIT_TOKEN_RE.findall(str(text_a or "")))
    nums_b = set(_DIGIT_TOKEN_RE.findall(str(text_b or "")))
    return bool((nums_a - nums_b) and (nums_b - nums_a))


def find_recently_removed_match(
    content: str,
    removed_items: Sequence[Mapping[str, Any]],
    *,
    similarity_threshold: float = DEFAULT_READD_SIMILARITY_THRESHOLD,
) -> dict[str, Any] | None:
    """Detect whether ``content`` attempts to resurrect a recently consolidated memory.

    Facts with conflicting numeric tokens (e.g., new PR #, port, or metric) are
    treated as distinct updates and are NOT blocked.
    """
    norm_new = _normalize_text(content)
    if not norm_new:
        return None
    vec_new = _ngram_vector(content)
    for item in removed_items or ():
        if not isinstance(item, Mapping):
            continue
        old_content = str(item.get("content") or "").strip()
        if not old_content:
            continue
        norm_old = _normalize_text(old_content)
        if norm_new == norm_old:
            return dict(item)
        if _numbers_conflict(content, old_content):
            continue
        if _cosine_counter(vec_new, _ngram_vector(old_content)) >= float(similarity_threshold):
            return dict(item)
    return None


def _decode_history_row(row: Any) -> dict[str, Any]:
    try:
        snapshot = json.loads(str(row["snapshot_json"] or "{}"))
    except ValueError:
        snapshot = {}
    try:
        summary = json.loads(str(row["summary_json"] or "{}"))
    except ValueError:
        summary = {}
    return {
        "history_id": str(row["history_id"]),
        "bot_id": str(row["bot_id"]),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "status": str(row["status"] or "applied"),
        "snapshot": snapshot if isinstance(snapshot, dict) else {},
        "summary": summary if isinstance(summary, dict) else {},
        "created_at": float(row["created_at"] or 0.0),
        "undone_at": float(row["undone_at"] or 0.0),
    }


class MemoryConsolidationHistoryStore:
    """Reversible snapshot log for sleep memory consolidations + readd guard."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def record_applied(
        self,
        *,
        bot_id: str,
        removed_items: Sequence[Mapping[str, Any]],
        before_updated_items: Sequence[Mapping[str, Any]],
        summary: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now if now is not None else time.time())
        history_id = f"mch_{uuid.uuid4().hex[:14]}"
        snapshot = {
            "removed_items": [dict(x) for x in removed_items],
            "before_updated_items": [dict(x) for x in before_updated_items],
        }
        conn = _ensure_history_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_memory_consolidation_history (
                    history_id, bot_id, issuer, tenant_id, owner_subject,
                    status, snapshot_json, summary_json, created_at, undone_at
                ) VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, 0.0)
                """,
                (
                    history_id,
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    json.dumps(snapshot, ensure_ascii=False, default=str),
                    json.dumps(dict(summary or {}), ensure_ascii=False, default=str),
                    ts,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                "SELECT * FROM agent_memory_consolidation_history WHERE history_id = ?",
                (history_id,),
            ).fetchone()
            return _decode_history_row(row)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_history(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        conn = _ensure_history_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_memory_consolidation_history
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(bot_id),
                    max(1, min(int(limit or 10), 50)),
                ),
            ).fetchall()
            out = []
            for row in rows:
                d = _decode_history_row(row)
                out.append(
                    {
                        "history_id": d["history_id"],
                        "bot_id": d["bot_id"],
                        "status": d["status"],
                        "summary": d["summary"],
                        "created_at": d["created_at"],
                        "undone_at": d["undone_at"],
                    }
                )
            return out
        finally:
            conn.close()

    def get_history(
        self,
        history_id: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        conn = _ensure_history_schema(self.db_path)
        try:
            clauses = ["history_id = ?", "issuer = ?", "tenant_id = ?", "owner_subject = ?"]
            params: list[Any] = [
                str(history_id),
                str(issuer or ""),
                str(tenant_id or ""),
                str(owner_subject or "local"),
            ]
            if bot_id:
                clauses.append("bot_id = ?")
                params.append(str(bot_id))
            row = conn.execute(
                f"SELECT * FROM agent_memory_consolidation_history WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_history_row(row) if row is not None else None
        finally:
            conn.close()

    def mark_undone(
        self,
        history_id: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        now = time.time()
        conn = _ensure_history_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                UPDATE agent_memory_consolidation_history
                SET status = 'undone', undone_at = ?
                WHERE history_id = ? AND bot_id = ?
                  AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND status = 'applied'
                """,
                (
                    now,
                    str(history_id),
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                ),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) == 0:
                rollback_if_needed(conn)
                return None
            row = conn.execute(
                "SELECT * FROM agent_memory_consolidation_history WHERE history_id = ?",
                (str(history_id),),
            ).fetchone()
            commit_if_needed(conn)
            return _decode_history_row(row) if row is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def prune_old(self, max_age_seconds: float = 30 * 86400) -> int:
        """Delete consolidation history older than max_age_seconds (default 30d > 14d ReaddGuard)."""
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_history_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM agent_memory_consolidation_history WHERE created_at < ?",
                (cutoff,),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def recent_removed_items(
        self,
        bot_id: str,
        *,
        window_days: int = DEFAULT_READD_GUARD_DAYS,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = float(now if now is not None else time.time()) - max(1, int(window_days)) * SECONDS_PER_DAY
        conn = _ensure_history_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT snapshot_json FROM agent_memory_consolidation_history
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND bot_id = ? AND status = 'applied' AND created_at >= ?
                ORDER BY created_at DESC
                LIMIT 20
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(bot_id),
                    cutoff,
                ),
            ).fetchall()
            removed: list[dict[str, Any]] = []
            for row in rows:
                try:
                    snap = json.loads(str(row["snapshot_json"] or "{}"))
                except ValueError:
                    continue
                if isinstance(snap, dict):
                    for item in snap.get("removed_items") or ():
                        if isinstance(item, dict) and item.get("content"):
                            removed.append(item)
            return removed
        finally:
            conn.close()


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(text or "")).strip()).lower()


def _parse_ts(raw: Any, fallback: float) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return fallback
    return fallback


def _mem_to_dict(item: Any, now_ts: float) -> dict[str, Any]:
    if isinstance(item, Mapping):
        key = str(item.get("key") or "").strip()
        content = str(item.get("content") or "").strip()
        permanent = bool(item.get("permanent", False))
        importance = float(item.get("importance", 1.0) or 1.0)
        access_count = int(item.get("access_count", 0) or 0)
        updated_at = _parse_ts(item.get("updated_at") or item.get("created_at"), now_ts)
        created_at = _parse_ts(item.get("created_at"), updated_at)
    else:
        key = str(getattr(item, "key", "") or "").strip()
        content = str(getattr(item, "content", "") or "").strip()
        permanent = bool(getattr(item, "permanent", False))
        importance = float(getattr(item, "importance", 1.0) or 1.0)
        access_count = int(getattr(item, "access_count", 0) or 0)
        updated_at = _parse_ts(getattr(item, "updated_at", None) or getattr(item, "created_at", None), now_ts)
        created_at = _parse_ts(getattr(item, "created_at", None), updated_at)
    return {
        "key": key,
        "content": content,
        "permanent": permanent,
        "importance": importance,
        "access_count": access_count,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _survivor_rank(mem: Mapping[str, Any], now_ts: float) -> float:
    perm_bonus = 100_000.0 if mem.get("permanent") else 0.0
    importance = float(mem.get("importance", 1.0) or 1.0) * 1000.0
    access = float(mem.get("access_count", 0) or 0) * 10.0
    age_days = max(0.0, (now_ts - float(mem.get("updated_at", now_ts))) / SECONDS_PER_DAY)
    recency = max(0.0, 100.0 - age_days)
    return perm_bonus + importance + access + recency


def _ngram_vector(text: str) -> Counter[str]:
    norm = _normalize_text(text)
    if not norm:
        return Counter()
    compact = norm.replace(" ", "")
    feats: list[str] = []
    # Character bigrams work equally well for Chinese and English text.
    if len(compact) >= 2:
        feats.extend(compact[i : i + 2] for i in range(len(compact) - 1))
    else:
        feats.append(compact)
    # Also include word tokens for ASCII/mixed identifiers.
    feats.extend(tok for tok in re.split(r"[^\w]+", norm) if len(tok) >= 2)
    return Counter(feats)


def _cosine_counter(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _cosine_dense(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class SleepBackoffTracker:
    """Tracks per-day L3 LLM consolidation failures so failed scopes back off until tomorrow."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failed_days: dict[str, str] = {}

    @staticmethod
    def _day_str(now_ts: float) -> str:
        return datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")

    def should_back_off(self, scope_key: str, *, now_ts: float | None = None) -> bool:
        if not scope_key:
            return False
        day = self._day_str(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
        with self._lock:
            return self._failed_days.get(scope_key) == day

    def record_failure(self, scope_key: str, *, now_ts: float | None = None) -> None:
        if not scope_key:
            return
        day = self._day_str(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
        with self._lock:
            self._failed_days[scope_key] = day

    def clear(self, scope_key: str | None = None) -> None:
        with self._lock:
            if scope_key is None:
                self._failed_days.clear()
            else:
                self._failed_days.pop(scope_key, None)


sleep_backoff_tracker = SleepBackoffTracker()


@dataclass
class SleepConsolidationPlan:
    survivors: list[dict[str, Any]] = field(default_factory=list)
    deleted_keys: list[str] = field(default_factory=list)
    updated_items: list[dict[str, Any]] = field(default_factory=list)
    l1_deduped: int = 0
    l1_expired: int = 0
    l2_clustered: int = 0
    l3_merged: int = 0
    l3_backed_off: bool = False

    def to_report(self, before_count: int) -> dict[str, Any]:
        return {
            "before_count": before_count,
            "after_count": len(self.survivors),
            "l1_deduped": self.l1_deduped,
            "l1_expired": self.l1_expired,
            "l2_clustered": self.l2_clustered,
            "l3_merged": self.l3_merged,
            "l3_backed_off": self.l3_backed_off,
            "deleted_keys": list(self.deleted_keys),
            "updated_keys": [item["key"] for item in self.updated_items],
        }


def consolidate_bot_memories(
    memories: Sequence[Any],
    *,
    ttl_days: int = 90,
    high_similarity_threshold: float = 0.86,
    borderline_similarity_threshold: float = 0.68,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    merge_llm_fn: Callable[[dict[str, Any], dict[str, Any]], str | None] | None = None,
    backoff_tracker: SleepBackoffTracker | None = None,
    scope_key: str = "",
    now: float | None = None,
) -> SleepConsolidationPlan:
    """Compute a 3-layer memory consolidation plan without mutating storage."""
    now_ts = float(datetime.now(timezone.utc).timestamp() if now is None else now)
    plan = SleepConsolidationPlan()
    if not memories:
        return plan

    parsed = [_mem_to_dict(m, now_ts) for m in memories]
    parsed = [m for m in parsed if m["key"] and m["content"]]

    # --- L1: TTL expiry + NFC/whitespace exact deduplication ---
    ttl_seconds = max(1, int(ttl_days)) * SECONDS_PER_DAY
    by_norm: dict[str, dict[str, Any]] = {}
    for mem in parsed:
        if not mem["permanent"] and (now_ts - mem["updated_at"]) > ttl_seconds:
            plan.deleted_keys.append(mem["key"])
            plan.l1_expired += 1
            continue
        norm = _normalize_text(mem["content"])
        existing = by_norm.get(norm)
        if existing is None:
            by_norm[norm] = mem
            continue
        plan.l1_deduped += 1
        if _survivor_rank(mem, now_ts) > _survivor_rank(existing, now_ts):
            plan.deleted_keys.append(existing["key"])
            by_norm[norm] = mem
        else:
            plan.deleted_keys.append(mem["key"])

    l1_survivors = list(by_norm.values())
    if len(l1_survivors) <= 1:
        plan.survivors = l1_survivors
        return plan

    # Precompute similarity vectors (dense embeddings if provided, else 2-gram TF).
    dense_vecs: list[list[float]] | None = None
    if callable(embed_fn):
        try:
            cand = embed_fn([m["content"] for m in l1_survivors])
            if len(cand) == len(l1_survivors):
                dense_vecs = cand
        except Exception:
            dense_vecs = None
    sparse_vecs = None if dense_vecs is not None else [_ngram_vector(m["content"]) for m in l1_survivors]

    def _sim(i: int, j: int) -> float:
        if dense_vecs is not None:
            return _cosine_dense(dense_vecs[i], dense_vecs[j])
        assert sparse_vecs is not None
        return _cosine_counter(sparse_vecs[i], sparse_vecs[j])

    # --- L2: High-similarity clustering keeping highest survivorRank ---
    order = sorted(range(len(l1_survivors)), key=lambda idx: _survivor_rank(l1_survivors[idx], now_ts), reverse=True)
    kept_indices: list[int] = []
    for idx in order:
        matched_cluster = False
        for rep_idx in kept_indices:
            if _sim(idx, rep_idx) >= high_similarity_threshold:
                plan.deleted_keys.append(l1_survivors[idx]["key"])
                plan.l2_clustered += 1
                matched_cluster = True
                break
        if not matched_cluster:
            kept_indices.append(idx)

    # --- L3: Borderline pair LLM merge with daily failure backoff ---
    tracker = backoff_tracker or sleep_backoff_tracker
    removed_in_l3: set[int] = set()
    if callable(merge_llm_fn):
        if tracker.should_back_off(scope_key, now_ts=now_ts):
            plan.l3_backed_off = True
        else:
            for pos_a in range(len(kept_indices)):
                ia = kept_indices[pos_a]
                if ia in removed_in_l3:
                    continue
                for pos_b in range(pos_a + 1, len(kept_indices)):
                    ib = kept_indices[pos_b]
                    if ib in removed_in_l3:
                        continue
                    score = _sim(ia, ib)
                    if borderline_similarity_threshold <= score < high_similarity_threshold:
                        try:
                            merged_text = (merge_llm_fn(l1_survivors[ia], l1_survivors[ib]) or "").strip()
                        except Exception:
                            tracker.record_failure(scope_key, now_ts=now_ts)
                            plan.l3_backed_off = True
                            merged_text = ""
                            break
                        if merged_text:
                            l1_survivors[ia] = {**l1_survivors[ia], "content": merged_text, "updated_at": now_ts}
                            plan.updated_items.append(l1_survivors[ia])
                            plan.deleted_keys.append(l1_survivors[ib]["key"])
                            removed_in_l3.add(ib)
                            plan.l3_merged += 1
                if plan.l3_backed_off:
                    break

    plan.survivors = [l1_survivors[idx] for idx in kept_indices if idx not in removed_in_l3]
    return plan


def _save_memory_bypass(bot_manager: Any, bot_id: str, key: str, content: str) -> Any:
    try:
        return bot_manager.save_memory(bot_id, key, content, bypass_readd_guard=True)
    except TypeError:
        return bot_manager.save_memory(bot_id, key, content)


def apply_sleep_consolidation(
    bot_manager: Any,
    bot_id: str,
    *,
    dry_run: bool = False,
    ttl_days: int = 90,
    high_similarity_threshold: float = 0.86,
    borderline_similarity_threshold: float = 0.68,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    merge_llm_fn: Callable[[dict[str, Any], dict[str, Any]], str | None] | None = None,
    backoff_tracker: SleepBackoffTracker | None = None,
    scope_key: str = "",
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    now: float | None = None,
) -> dict[str, Any]:
    """Run 3-layer sleep consolidation on a bot's long-term memories."""
    current = list(bot_manager.list_memories(bot_id) or [])
    now_ts = float(now if now is not None else time.time())
    current_by_key = {
        parsed["key"]: parsed
        for parsed in (_mem_to_dict(m, now_ts) for m in current)
        if parsed["key"]
    }
    plan = consolidate_bot_memories(
        current,
        ttl_days=ttl_days,
        high_similarity_threshold=high_similarity_threshold,
        borderline_similarity_threshold=borderline_similarity_threshold,
        embed_fn=embed_fn,
        merge_llm_fn=merge_llm_fn,
        backoff_tracker=backoff_tracker,
        scope_key=scope_key or f"sleep:{bot_id}",
        now=now_ts,
    )
    report = plan.to_report(before_count=len(current))
    report["dry_run"] = bool(dry_run)
    history_id = ""
    if not dry_run and (plan.deleted_keys or plan.updated_items):
        db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
        if isinstance(db_path, str) and db_path.strip():
            removed_snap = [
                {"key": k, "content": current_by_key[k]["content"]}
                for k in plan.deleted_keys
                if k in current_by_key
            ]
            before_upd_snap = [
                {"key": item["key"], "content": current_by_key[item["key"]]["content"]}
                for item in plan.updated_items
                if item["key"] in current_by_key
            ]
            hist_row = MemoryConsolidationHistoryStore(db_path).record_applied(
                bot_id=bot_id,
                removed_items=removed_snap,
                before_updated_items=before_upd_snap,
                summary=report,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                now=now_ts,
            )
            history_id = hist_row["history_id"]
        for item in plan.updated_items:
            _save_memory_bypass(bot_manager, bot_id, item["key"], item["content"])
        for key in plan.deleted_keys:
            bot_manager.delete_memory(bot_id, key)
    if history_id:
        report["history_id"] = history_id
        report["undoable"] = True
    return report


def undo_sleep_consolidation(
    bot_manager: Any,
    bot_id: str,
    history_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
) -> dict[str, Any]:
    """Restore memories removed or modified by a prior consolidation snapshot."""
    db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
    if not (isinstance(db_path, str) and db_path.strip()):
        raise ValueError("当前环境未启用持久化记忆历史存储")
    store = MemoryConsolidationHistoryStore(db_path)
    row = store.get_history(
        history_id,
        bot_id=bot_id,
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
    )
    if row is None:
        raise LookupError("未找到对应的记忆整理记录")
    if row["status"] != "applied":
        raise RuntimeError("该记忆整理记录已被撤销")

    snapshot = row.get("snapshot") or {}
    restored = 0
    for item in snapshot.get("removed_items") or ():
        if isinstance(item, Mapping) and item.get("key") and item.get("content"):
            _save_memory_bypass(bot_manager, bot_id, str(item["key"]), str(item["content"]))
            restored += 1
    reverted = 0
    for item in snapshot.get("before_updated_items") or ():
        if isinstance(item, Mapping) and item.get("key") and item.get("content"):
            _save_memory_bypass(bot_manager, bot_id, str(item["key"]), str(item["content"]))
            reverted += 1
    store.mark_undone(
        history_id,
        bot_id=bot_id,
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
    )
    return {
        "history_id": history_id,
        "status": "undone",
        "restored_count": restored,
        "reverted_count": reverted,
    }


def sweep_due_memory_sleep(
    bot_manager: Any,
    *,
    min_memories: int = 12,
    min_interval_seconds: float = SECONDS_PER_DAY,
    max_bots_per_tick: int = 10,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Run L1/L2 memory sleep consolidation for bots due for periodic maintenance."""
    import logging

    from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

    from ..command_lanes import LANE_BACKGROUND, command_lane_scheduler

    logger = logging.getLogger("tim.agent.evolution.memory_sleep")
    meta_store = getattr(bot_manager, "metadata_store", None)
    db_path = getattr(meta_store, "path", None)
    if not (isinstance(db_path, str) and db_path.strip()) or not hasattr(meta_store, "list_bots"):
        return []

    now_ts = float(now if now is not None else time.time())
    hist_store = MemoryConsolidationHistoryStore(db_path)
    reports: list[dict[str, Any]] = []
    evaluated = 0
    cap = max(1, int(max_bots_per_tick or 10))

    for row in meta_store.list_bots() or []:
        if evaluated >= cap:
            break
        if not isinstance(row, Mapping):
            continue
        bot_id = str(row.get("id") or row.get("bot_id") or "").strip()
        if not bot_id:
            continue
        issuer = str(row.get("issuer") or "")
        tenant_id = str(row.get("tenant_id") or "")
        owner_subject = str(row.get("owner_id") or row.get("owner_subject") or "local")

        recent = hist_store.list_history(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            limit=1,
        )
        if recent and (now_ts - float(recent[0].get("created_at") or 0.0)) < float(min_interval_seconds):
            continue

        scope_tok = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id))
        user_tok = runtime_user_id.set(owner_subject)
        try:
            memories = bot_manager.list_memories(bot_id)
            if len(memories or []) < max(1, int(min_memories)):
                continue
            evaluated += 1
            with command_lane_scheduler.acquire(
                LANE_BACKGROUND,
                session_key=f"sleep:{bot_id}:{owner_subject}",
                timeout_seconds=30.0,
            ):
                report = apply_sleep_consolidation(
                    bot_manager,
                    bot_id,
                    dry_run=False,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                    now=now_ts,
                )
            report["bot_id"] = bot_id
            reports.append(report)
        except Exception as exc:
            logger.warning("Scheduled memory sleep failed for bot %s: %s", bot_id, exc)
        finally:
            runtime_user_id.reset(user_tok)
            runtime_auth_scope.reset(scope_tok)
    return reports


async def memory_sleep_scheduler_worker(
    db_path: str | None = None,
    *,
    poll_interval_seconds: float = 3600.0,
) -> None:
    """Background worker periodically consolidating stale/duplicate bot memories."""
    import logging

    import anyio

    del db_path
    logger = logging.getLogger("tim.agent.evolution.memory_sleep")
    interval = max(60.0, float(poll_interval_seconds or 3600.0))
    await anyio.sleep(min(300.0, interval))
    while True:
        try:
            from ..bot_manager import bot_manager

            await anyio.to_thread.run_sync(lambda: sweep_due_memory_sleep(bot_manager))
        except anyio.get_cancelled_exc_class():
            raise
        except Exception as exc:
            logger.warning("Memory sleep scheduler tick failed: %s", exc)
        await anyio.sleep(interval)


__all__ = [
    "DEFAULT_READD_GUARD_DAYS",
    "DEFAULT_READD_SIMILARITY_THRESHOLD",
    "MEMORY_CONSOLIDATION_HISTORY_SCHEMA_SQL",
    "MemoryConsolidationHistoryStore",
    "MemoryReaddBlockedError",
    "SleepBackoffTracker",
    "SleepConsolidationPlan",
    "apply_sleep_consolidation",
    "consolidate_bot_memories",
    "find_recently_removed_match",
    "memory_sleep_scheduler_worker",
    "reset_consolidation_history_schema_cache",
    "sleep_backoff_tracker",
    "sweep_due_memory_sleep",
    "undo_sleep_consolidation",
]
