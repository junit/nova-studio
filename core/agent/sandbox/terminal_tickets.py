"""SQLite/PostgreSQL-backed single-use WebSocket tickets for sandbox PTY terminals."""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

DEFAULT_TERMINAL_TICKET_TTL_SECONDS = 60.0

TERMINAL_TICKET_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sandbox_terminal_tickets (
    ticket_hash TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    sandbox_key TEXT NOT NULL,
    subject TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    read_only INTEGER NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    used_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_sandbox_term_tickets_expires
    ON sandbox_terminal_tickets(expires_at);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_terminal_ticket_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _hash_ticket(raw_ticket: str) -> str:
    return hashlib.sha256(str(raw_ticket or "").encode("utf-8")).hexdigest()


def _ensure_ticket_schema(db_path: str) -> Any:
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
                connection.executescript(TERMINAL_TICKET_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


class SandboxTerminalTicketStore:
    """Issues and atomically consumes hashed single-use PTY WebSocket tickets."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def issue_ticket(
        self,
        *,
        bot_id: str,
        sandbox_key: str,
        subject: str,
        issuer: str = "",
        tenant_id: str = "",
        read_only: bool = False,
        ttl_seconds: float = DEFAULT_TERMINAL_TICKET_TTL_SECONDS,
        now: float | None = None,
    ) -> tuple[str, float]:
        clean_bot = str(bot_id or "").strip()
        clean_key = str(sandbox_key or "").strip()
        clean_subject = str(subject or "").strip()
        if not clean_bot or not clean_key or not clean_subject:
            raise ValueError("bot_id、sandbox_key 与 subject 不能为空")
        eff_now = float(time.time() if now is None else now)
        expires_at = eff_now + max(5.0, min(300.0, float(ttl_seconds or DEFAULT_TERMINAL_TICKET_TTL_SECONDS)))
        raw_ticket = secrets.token_urlsafe(32)
        ticket_hash = _hash_ticket(raw_ticket)

        conn = _ensure_ticket_schema(self.db_path)
        try:
            conn.execute(
                "DELETE FROM sandbox_terminal_tickets WHERE expires_at <= ?",
                (eff_now,),
            )
            conn.execute(
                """
                INSERT INTO sandbox_terminal_tickets (
                    ticket_hash, bot_id, sandbox_key, subject,
                    issuer, tenant_id, read_only, created_at, expires_at, used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    ticket_hash,
                    clean_bot,
                    clean_key,
                    clean_subject,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    1 if read_only else 0,
                    eff_now,
                    expires_at,
                ),
            )
            commit_if_needed(conn)
            return raw_ticket, expires_at
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def consume_ticket(
        self,
        raw_ticket: str,
        *,
        bot_id: str,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean_ticket = str(raw_ticket or "").strip()
        clean_bot = str(bot_id or "").strip()
        if not clean_ticket or not clean_bot:
            return None
        eff_now = float(time.time() if now is None else now)
        ticket_hash = _hash_ticket(clean_ticket)

        conn = _ensure_ticket_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                UPDATE sandbox_terminal_tickets
                SET used_at = ?
                WHERE ticket_hash = ?
                  AND bot_id = ?
                  AND used_at IS NULL
                  AND expires_at > ?
                """,
                (eff_now, ticket_hash, clean_bot, eff_now),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) != 1:
                commit_if_needed(conn)
                return None
            row = conn.execute(
                """
                SELECT bot_id, sandbox_key, subject, issuer, tenant_id,
                       read_only, created_at, expires_at, used_at
                FROM sandbox_terminal_tickets
                WHERE ticket_hash = ?
                LIMIT 1
                """,
                (ticket_hash,),
            ).fetchone()
            conn.execute(
                "DELETE FROM sandbox_terminal_tickets WHERE expires_at <= ?",
                (eff_now,),
            )
            commit_if_needed(conn)
            if row is None:
                return None
            return {
                "bot_id": str(row["bot_id"]),
                "sandbox_key": str(row["sandbox_key"]),
                "subject": str(row["subject"]),
                "issuer": str(row["issuer"] or ""),
                "tenant_id": str(row["tenant_id"] or ""),
                "read_only": bool(int(row["read_only"] or 0)),
                "created_at": float(row["created_at"] or 0.0),
                "expires_at": float(row["expires_at"] or 0.0),
                "used_at": float(row["used_at"] or 0.0),
            }
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "DEFAULT_TERMINAL_TICKET_TTL_SECONDS",
    "SandboxTerminalTicketStore",
    "reset_terminal_ticket_schema_cache",
]
