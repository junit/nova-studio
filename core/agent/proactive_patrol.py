"""Proactive read-only patrol ("Look Around") and actionable suggestions store.

Inspired by Orca's ``bot-look-around-prompt.ts``: runs strictly under
``read_only_mode=True`` and ``skip_history_persist=True`` so background patrols
never mutate systems or pollute chat transcripts, while deduplicating suggestions
against open, started, and dismissed history.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import anyio

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database
from core.runtime_context import (
    AuthScope,
    runtime_auth_scope,
    runtime_is_admin,
    runtime_is_operator,
    runtime_user_id,
)

logger = logging.getLogger("tim.agent.patrol")

NO_SUGGESTIONS_MARKER = "[NO_SUGGESTIONS]"
MAX_SUGGESTIONS_PER_RUN = 3
MIN_PATROL_INTERVAL_MINUTES = 15
MAX_PATROL_INTERVAL_MINUTES = 1440
DEFAULT_PATROL_INTERVAL_MINUTES = 240

PATROL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_patrol_configs (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    bot_id TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    interval_minutes INTEGER NOT NULL DEFAULT 240,
    focus TEXT NOT NULL DEFAULT '',
    last_run_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    next_run_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    PRIMARY KEY (issuer, tenant_id, owner_subject, bot_id)
);

CREATE TABLE IF NOT EXISTS agent_proactive_suggestions (
    suggestion_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    bot_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    ask TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'info',
    status TEXT NOT NULL DEFAULT 'open',
    source_run_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_proactive_suggestions_scope
    ON agent_proactive_suggestions(issuer, tenant_id, owner_subject, bot_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_agent_patrol_configs_due
    ON agent_patrol_configs(enabled, next_run_at);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_VALID_SEVERITIES = frozenset({"info", "warning", "urgent"})


def reset_patrol_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_patrol_schema(db_path: str) -> Any:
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
                connection.executescript(PATROL_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


NEAR_DUPLICATE_TITLE_THRESHOLD = 0.72


def _title_fingerprint(title: str) -> str:
    norm = re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(title or "")).strip().lower())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _title_tokens(title: str) -> set[str]:
    norm = re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(title or "")).strip().lower())
    tokens: set[str] = {w for w in re.findall(r"[a-z0-9_.\-]{2,}", norm)}
    for run in re.findall(r"[\u4e00-\u9fa5]+", norm):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _title_jaccard(a: str, b: str) -> float:
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    if inter == 0:
        return 0.0
    return inter / float(len(ta | tb))


def _default_config(bot_id: str) -> dict[str, Any]:
    return {
        "bot_id": str(bot_id),
        "enabled": False,
        "interval_minutes": DEFAULT_PATROL_INTERVAL_MINUTES,
        "focus": "",
        "last_run_at": 0.0,
        "next_run_at": 0.0,
        "last_status": "",
        "last_error": "",
    }


def _decode_config(row: Any) -> dict[str, Any]:
    return {
        "bot_id": str(row["bot_id"]),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "enabled": bool(int(row["enabled"] or 0)),
        "interval_minutes": int(row["interval_minutes"] or DEFAULT_PATROL_INTERVAL_MINUTES),
        "focus": str(row["focus"] or ""),
        "last_run_at": float(row["last_run_at"] or 0.0),
        "next_run_at": float(row["next_run_at"] or 0.0),
        "last_status": str(row["last_status"] or ""),
        "last_error": str(row["last_error"] or ""),
        "updated_at": float(row["updated_at"] or 0.0),
    }


def _decode_suggestion(row: Any) -> dict[str, Any]:
    return {
        "suggestion_id": str(row["suggestion_id"]),
        "bot_id": str(row["bot_id"]),
        "fingerprint": str(row["fingerprint"]),
        "title": str(row["title"]),
        "why": str(row["why"] or ""),
        "ask": str(row["ask"] or ""),
        "severity": str(row["severity"] or "info"),
        "status": str(row["status"] or "open"),
        "source_run_id": str(row["source_run_id"] or ""),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class ProactivePatrolStore:
    """Durable store for per-bot read-only patrol configs and suggestions."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def get_config(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        conn = _ensure_patrol_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM agent_patrol_configs
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                LIMIT 1
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)),
            ).fetchone()
            return _decode_config(row) if row is not None else _default_config(bot_id)
        finally:
            conn.close()

    def upsert_config(
        self,
        bot_id: str,
        *,
        enabled: bool,
        interval_minutes: int = DEFAULT_PATROL_INTERVAL_MINUTES,
        focus: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        now = time.time()
        eff_iss = str(issuer or "")
        eff_tenant = str(tenant_id or "")
        eff_owner = str(owner_subject or "local")
        eff_bot = str(bot_id)
        clamped_interval = max(
            MIN_PATROL_INTERVAL_MINUTES,
            min(MAX_PATROL_INTERVAL_MINUTES, int(interval_minutes or DEFAULT_PATROL_INTERVAL_MINUTES)),
        )
        clean_focus = str(focus or "").strip()[:1000]
        eff_enabled = 1 if enabled else 0

        conn = _ensure_patrol_schema(self.db_path)
        try:
            existing = conn.execute(
                """
                SELECT next_run_at FROM agent_patrol_configs
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                LIMIT 1
                """,
                (eff_iss, eff_tenant, eff_owner, eff_bot),
            ).fetchone()
            prev_next = float(existing["next_run_at"] or 0.0) if existing is not None else 0.0
            next_run = (prev_next if prev_next > 0 else now + clamped_interval * 60.0) if enabled else 0.0
            if enabled and (existing is None or prev_next <= 0):
                next_run = now + clamped_interval * 60.0

            conn.execute(
                """
                INSERT INTO agent_patrol_configs (
                    issuer, tenant_id, owner_subject, bot_id, enabled,
                    interval_minutes, focus, last_run_at, next_run_at,
                    last_status, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, ?, '', '', ?)
                ON CONFLICT(issuer, tenant_id, owner_subject, bot_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    interval_minutes = excluded.interval_minutes,
                    focus = excluded.focus,
                    next_run_at = excluded.next_run_at,
                    updated_at = excluded.updated_at
                """,
                (eff_iss, eff_tenant, eff_owner, eff_bot, eff_enabled, clamped_interval, clean_focus, next_run, now),
            )
            commit_if_needed(conn)
            row = conn.execute(
                """
                SELECT * FROM agent_patrol_configs
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                LIMIT 1
                """,
                (eff_iss, eff_tenant, eff_owner, eff_bot),
            ).fetchone()
            return _decode_config(row)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def claim_due_configs(
        self,
        *,
        now: float | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        now_ts = float(now if now is not None else time.time())
        conn = _ensure_patrol_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_patrol_configs
                WHERE enabled = 1 AND next_run_at > 0 AND next_run_at <= ?
                ORDER BY next_run_at ASC
                LIMIT ?
                """,
                (now_ts, max(1, min(int(limit or 10), 50))),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for row in rows:
                interval = max(
                    MIN_PATROL_INTERVAL_MINUTES,
                    min(MAX_PATROL_INTERVAL_MINUTES, int(row["interval_minutes"] or DEFAULT_PATROL_INTERVAL_MINUTES)),
                )
                next_ts = now_ts + interval * 60.0
                cursor = conn.execute(
                    """
                    UPDATE agent_patrol_configs
                    SET next_run_at = ?, updated_at = ?
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                      AND enabled = 1 AND next_run_at = ?
                    """,
                    (
                        next_ts,
                        now_ts,
                        row["issuer"],
                        row["tenant_id"],
                        row["owner_subject"],
                        row["bot_id"],
                        row["next_run_at"],
                    ),
                )
                if int(getattr(cursor, "rowcount", 0) or 0) == 1:
                    decoded = _decode_config(row)
                    decoded["next_run_at"] = next_ts
                    claimed.append(decoded)
            commit_if_needed(conn)
            return claimed
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def record_run_result(
        self,
        bot_id: str,
        *,
        status: str,
        error: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> None:
        now = time.time()
        conn = _ensure_patrol_schema(self.db_path)
        try:
            existing = conn.execute(
                """
                SELECT bot_id FROM agent_patrol_configs
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                LIMIT 1
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO agent_patrol_configs (
                        issuer, tenant_id, owner_subject, bot_id, enabled,
                        interval_minutes, focus, last_run_at, next_run_at,
                        last_status, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, 0, ?, '', ?, 0.0, ?, ?, ?)
                    """,
                    (
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or "local"),
                        str(bot_id),
                        DEFAULT_PATROL_INTERVAL_MINUTES,
                        now,
                        str(status or "")[:40],
                        str(error or "")[:500],
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE agent_patrol_configs
                    SET last_run_at = ?, last_status = ?, last_error = ?, updated_at = ?
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                    """,
                    (
                        now,
                        str(status or "")[:40],
                        str(error or "")[:500],
                        now,
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or "local"),
                        str(bot_id),
                    ),
                )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_suggestions(
        self,
        bot_id: str,
        *,
        status: str | None = "open",
        limit: int = 20,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> list[dict[str, Any]]:
        conn = _ensure_patrol_schema(self.db_path)
        try:
            clauses = ["issuer = ?", "tenant_id = ?", "owner_subject = ?", "bot_id = ?"]
            params: list[Any] = [str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)]
            if status:
                clauses.append("status = ?")
                params.append(str(status))
            params.append(max(1, min(int(limit or 20), 100)))
            rows = conn.execute(
                f"SELECT * FROM agent_proactive_suggestions WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_suggestion(row) for row in rows]
        finally:
            conn.close()

    def save_suggestions(
        self,
        bot_id: str,
        items: Sequence[Mapping[str, Any]],
        *,
        source_run_id: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> list[dict[str, Any]]:
        if not items:
            return []
        eff_iss = str(issuer or "")
        eff_tenant = str(tenant_id or "")
        eff_owner = str(owner_subject or "local")
        eff_bot = str(bot_id)
        now = time.time()

        conn = _ensure_patrol_schema(self.db_path)
        try:
            seen_rows = conn.execute(
                """
                SELECT fingerprint, title FROM agent_proactive_suggestions
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                  AND status IN ('open', 'started', 'dismissed')
                """,
                (eff_iss, eff_tenant, eff_owner, eff_bot),
            ).fetchall()
            seen_fps = {str(r["fingerprint"]) for r in seen_rows}
            seen_titles = [str(r["title"] or "") for r in seen_rows if str(r["title"] or "").strip()]
            saved: list[dict[str, Any]] = []
            for item in items:
                if len(saved) >= MAX_SUGGESTIONS_PER_RUN:
                    break
                title = str(item.get("title") or "").strip()[:120]
                if not title:
                    continue
                fp = _title_fingerprint(title)
                if fp in seen_fps:
                    continue
                if any(_title_jaccard(title, prev) >= NEAR_DUPLICATE_TITLE_THRESHOLD for prev in seen_titles):
                    continue
                seen_fps.add(fp)
                seen_titles.append(title)
                why = str(item.get("why") or "").strip()[:400]
                ask = str(item.get("ask") or title).strip()[:1000]
                raw_sev = str(item.get("severity") or "info").strip().lower()
                severity = raw_sev if raw_sev in _VALID_SEVERITIES else "info"
                suggestion_id = f"sug_{uuid.uuid4().hex[:14]}"
                conn.execute(
                    """
                    INSERT INTO agent_proactive_suggestions (
                        suggestion_id, issuer, tenant_id, owner_subject, bot_id,
                        fingerprint, title, why, ask, severity, status,
                        source_run_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                    """,
                    (
                        suggestion_id,
                        eff_iss,
                        eff_tenant,
                        eff_owner,
                        eff_bot,
                        fp,
                        title,
                        why,
                        ask,
                        severity,
                        str(source_run_id or ""),
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM agent_proactive_suggestions WHERE suggestion_id = ?",
                    (suggestion_id,),
                ).fetchone()
                if row is not None:
                    saved.append(_decode_suggestion(row))
            commit_if_needed(conn)
            return saved
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def _update_suggestion_status(
        self,
        suggestion_id: str,
        bot_id: str,
        new_status: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        now = time.time()
        conn = _ensure_patrol_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                UPDATE agent_proactive_suggestions
                SET status = ?, updated_at = ?
                WHERE suggestion_id = ? AND bot_id = ?
                  AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (
                    new_status,
                    now,
                    str(suggestion_id),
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
                "SELECT * FROM agent_proactive_suggestions WHERE suggestion_id = ?",
                (str(suggestion_id),),
            ).fetchone()
            commit_if_needed(conn)
            return _decode_suggestion(row) if row is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def accept_suggestion(
        self,
        suggestion_id: str,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        return self._update_suggestion_status(
            suggestion_id,
            bot_id,
            "started",
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    def dismiss_suggestion(
        self,
        suggestion_id: str,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        return self._update_suggestion_status(
            suggestion_id,
            bot_id,
            "dismissed",
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    def prune_old(self, max_age_seconds: float = 30 * 86400) -> int:
        """Delete old resolved suggestions while keeping open ones."""
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_patrol_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                DELETE FROM agent_proactive_suggestions
                WHERE status IN ('accepted', 'started', 'dismissed', 'superseded')
                  AND updated_at < ?
                """,
                (cutoff,),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


def build_patrol_prompt(
    *,
    focus: str = "",
    open_titles: Sequence[str] = (),
    started_titles: Sequence[str] = (),
    dismissed_titles: Sequence[str] = (),
) -> str:
    """Build a strict read-only patrol prompt mirroring Orca's Look Around."""
    focus_text = str(focus or "").strip() or (
        "检查当前智能体能力范围内的业务状态、知识库要点或待处理异常，寻找值得提醒用户的具体事项。"
    )
    parts = [
        "【定时只读巡检（主动发现）】",
        "你正在执行一次严格只读的后台巡检。禁止调用任何写入、修改或删除动作。",
        f"巡检重点：{focus_text}",
    ]
    if open_titles:
        parts.append("仍在待办列表中的建议（除非有新变化否则不要重复）：" + "；".join(open_titles[:10]))
    if started_titles:
        parts.append("用户已开始处理的建议（绝对不要重复）：" + "；".join(started_titles[:10]))
    if dismissed_titles:
        parts.append("用户已忽略的建议（绝对不要再次提醒）：" + "；".join(dismissed_titles[:10]))
    parts.append(
        f"最多输出 {MAX_SUGGESTIONS_PER_RUN} 条有明确下一步动作的建议，输出 JSON 数组（或结构化信封 "
        '{"notify":true,"suggestions":[...]}）：\n'
        '[{"title":"简短标题","why":"为什么现在需要关注","ask":"用户一键点击后直接发送给你的执行指令","severity":"info|warning|urgent"}]\n'
        f"如果没有任何值得打扰用户的事项，仅回复 {{\"notify\":false}} 或 {NO_SUGGESTIONS_MARKER}。"
    )
    return "\n\n".join(parts)


def parse_patrol_suggestions(raw_text: str, *, max_items: int = MAX_SUGGESTIONS_PER_RUN) -> list[dict[str, str]]:
    text = str(raw_text or "").strip()
    if not text or NO_SUGGESTIONS_MARKER in text:
        return []
    candidates: list[str] = []
    for match in _FENCED_JSON_RE.finditer(text):
        candidates.append(match.group(1).strip())
    obj_start = text.find("{")
    obj_end = text.rfind("}")
    if obj_start != -1 and obj_end > obj_start:
        candidates.append(text[obj_start : obj_end + 1])
    start_idx = text.find("[")
    end_idx = text.rfind("]")
    if start_idx != -1 and end_idx > start_idx:
        candidates.append(text[start_idx : end_idx + 1])

    parsed_list: Any = None
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict) and ("notify" in obj or "suggestions" in obj):
            if obj.get("notify") is False:
                return []
            if isinstance(obj.get("suggestions"), list):
                parsed_list = obj["suggestions"]
                break
        if isinstance(obj, list):
            parsed_list = obj
            break
    if not isinstance(parsed_list, list):
        return []

    out: list[dict[str, str]] = []
    for item in parsed_list:
        if len(out) >= max_items:
            break
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title") or "").strip()[:120]
        if not title:
            continue
        raw_sev = str(item.get("severity") or "info").strip().lower()
        out.append(
            {
                "title": title,
                "why": str(item.get("why") or "").strip()[:400],
                "ask": str(item.get("ask") or title).strip()[:1000],
                "severity": raw_sev if raw_sev in _VALID_SEVERITIES else "info",
            }
        )
    return out


def run_bot_read_only_patrol(
    bot_id: str,
    *,
    store: ProactivePatrolStore,
    bot_manager: Any,
    engine: Any,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    is_admin: bool = False,
    is_operator: bool = True,
) -> dict[str, Any]:
    """Run one strictly read-only, non-persisted patrol scan for a bot."""
    eff_iss = str(issuer or "")
    eff_tenant = str(tenant_id or "")
    eff_owner = str(owner_subject or "local")

    config = store.get_config(bot_id, issuer=eff_iss, tenant_id=eff_tenant, owner_subject=eff_owner)
    open_items = store.list_suggestions(bot_id, status="open", issuer=eff_iss, tenant_id=eff_tenant, owner_subject=eff_owner)
    started_items = store.list_suggestions(bot_id, status="started", issuer=eff_iss, tenant_id=eff_tenant, owner_subject=eff_owner)
    dismissed_items = store.list_suggestions(bot_id, status="dismissed", issuer=eff_iss, tenant_id=eff_tenant, owner_subject=eff_owner)

    prompt = build_patrol_prompt(
        focus=str(config.get("focus") or ""),
        open_titles=[i["title"] for i in open_items],
        started_titles=[i["title"] for i in started_items],
        dismissed_titles=[i["title"] for i in dismissed_items],
    )
    patrol_run_id = f"patrol_{bot_id}_{uuid.uuid4().hex[:10]}"

    scope_tok = runtime_auth_scope.set(AuthScope(issuer=eff_iss, tenant_id=eff_tenant, subject=eff_owner))
    user_tok = runtime_user_id.set(eff_owner)
    admin_tok = runtime_is_admin.set(bool(is_admin))
    op_tok = runtime_is_operator.set(bool(is_operator))
    chunk_parts: list[str] = []
    final_message = ""
    try:
        bot = bot_manager.get_bot(bot_id)
        if bot is None:
            raise ValueError(f"智能体 '{bot_id}' 不存在")
        stream_gen = engine.run_agent_stream(
            bot_id,
            prompt,
            skip_user_append=True,
            skip_history_persist=True,
            read_only_mode=True,
            run_id=patrol_run_id,
        )
        for evt in stream_gen:
            if not isinstance(evt, Mapping):
                continue
            ename = str(evt.get("event") or "")
            edata = evt.get("data") if isinstance(evt.get("data"), Mapping) else {}
            if ename == "chunk" and edata.get("delta"):
                chunk_parts.append(str(edata["delta"]))
            elif ename == "message" and edata.get("content"):
                final_message = str(edata["content"])
            elif ename == "error":
                raise RuntimeError(str(edata.get("error") or "巡检执行失败"))
        raw_text = (final_message or "".join(chunk_parts)).strip()
        parsed = parse_patrol_suggestions(raw_text)
        created = store.save_suggestions(
            bot_id,
            parsed,
            source_run_id=patrol_run_id,
            issuer=eff_iss,
            tenant_id=eff_tenant,
            owner_subject=eff_owner,
        )
        store.record_run_result(
            bot_id,
            status="ok",
            issuer=eff_iss,
            tenant_id=eff_tenant,
            owner_subject=eff_owner,
        )
        return {
            "config": store.get_config(bot_id, issuer=eff_iss, tenant_id=eff_tenant, owner_subject=eff_owner),
            "created": created,
            "suggestions": store.list_suggestions(
                bot_id, status="open", issuer=eff_iss, tenant_id=eff_tenant, owner_subject=eff_owner
            ),
            "raw_preview": raw_text[:400],
        }
    except Exception as exc:
        store.record_run_result(
            bot_id,
            status="error",
            error=str(exc),
            issuer=eff_iss,
            tenant_id=eff_tenant,
            owner_subject=eff_owner,
        )
        raise
    finally:
        runtime_is_operator.reset(op_tok)
        runtime_is_admin.reset(admin_tok)
        runtime_user_id.reset(user_tok)
        runtime_auth_scope.reset(scope_tok)


async def patrol_scheduler_worker(
    db_path: str | None = None,
    *,
    poll_interval_seconds: float = 60.0,
) -> None:
    """Background worker executing due read-only bot patrols."""
    interval = max(10.0, float(poll_interval_seconds or 60.0))
    while True:
        try:
            from .bot_manager import bot_manager
            from .engine import agent_engine
            from .run_manager import agent_run_manager

            effective_db = db_path or getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            if effective_db:
                store = ProactivePatrolStore(effective_db)
                due = await anyio.to_thread.run_sync(lambda: store.claim_due_configs(limit=5))
                for cfg in due:
                    bid = str(cfg["bot_id"])
                    owner = str(cfg["owner_subject"])
                    iss = str(cfg["issuer"])
                    ten = str(cfg["tenant_id"])
                    if agent_run_manager.get_active_run(bid, owner, iss, ten) is not None:
                        continue
                    try:
                        from .command_lanes import LANE_BACKGROUND, command_lane_scheduler

                        def _run_patrol_in_lane(b=bid, o=owner, i=iss, t=ten):
                            with command_lane_scheduler.acquire(
                                LANE_BACKGROUND,
                                session_key=f"patrol:{b}:{o}",
                                timeout_seconds=60.0,
                            ):
                                return run_bot_read_only_patrol(
                                    b,
                                    store=store,
                                    bot_manager=bot_manager,
                                    engine=agent_engine,
                                    issuer=i,
                                    tenant_id=t,
                                    owner_subject=o,
                                )

                        await anyio.to_thread.run_sync(_run_patrol_in_lane)
                    except Exception as exc:
                        logger.warning("Read-only patrol failed for bot %s: %s", bid, exc)
        except anyio.get_cancelled_exc_class():
            raise
        except Exception as exc:
            logger.warning("Patrol scheduler tick failed: %s", exc)
        await anyio.sleep(interval)


__all__ = [
    "DEFAULT_PATROL_INTERVAL_MINUTES",
    "MAX_PATROL_INTERVAL_MINUTES",
    "MAX_SUGGESTIONS_PER_RUN",
    "MIN_PATROL_INTERVAL_MINUTES",
    "NO_SUGGESTIONS_MARKER",
    "PATROL_SCHEMA_SQL",
    "ProactivePatrolStore",
    "build_patrol_prompt",
    "parse_patrol_suggestions",
    "patrol_scheduler_worker",
    "reset_patrol_schema_cache",
    "run_bot_read_only_patrol",
]
