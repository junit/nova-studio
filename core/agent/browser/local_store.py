"""SQLite/PostgreSQL store for local Chrome extension pairing, device leases, and backend preferences."""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
import uuid
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database
from core.runtime_context import VALID_BROWSER_BACKENDS

DEFAULT_PAIRING_TTL_SECONDS = 300
DEFAULT_LEASE_TTL_SECONDS = 45.0

LOCAL_BROWSER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS local_browser_pairings (
    code_hash TEXT PRIMARY KEY,
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    device_label TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    consumed_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_local_browser_pairings_owner
    ON local_browser_pairings(issuer, tenant_id, owner_subject, expires_at);

CREATE TABLE IF NOT EXISTS local_browser_devices (
    device_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    extension_version TEXT NOT NULL DEFAULT '',
    browser_name TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    node_url TEXT NOT NULL DEFAULT '',
    connected INTEGER NOT NULL DEFAULT 0,
    lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_seen_at DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    revoked_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_local_browser_devices_owner
    ON local_browser_devices(issuer, tenant_id, owner_subject, revoked_at, created_at DESC);

CREATE TABLE IF NOT EXISTS local_browser_preferences (
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    preferred_backend TEXT NOT NULL DEFAULT 'auto',
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, owner_subject)
);

CREATE TABLE IF NOT EXISTS local_browser_task_pauses (
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    paused_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, owner_subject, bot_id)
);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_local_browser_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_schema(db_path: str) -> Any:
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
                connection.executescript(LOCAL_BROWSER_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def hash_secret(raw: str) -> str:
    return hashlib.sha256(str(raw or "").encode("utf-8")).hexdigest()


def _normalize_preference(value: str | None) -> str:
    clean = str(value or "").strip().lower()
    return clean if clean in VALID_BROWSER_BACKENDS else "auto"


def _row_to_public_device(row: Any, *, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else now
    lease_exp = float(row["lease_expires_at"] or 0.0)
    connected = bool(int(row["connected"] or 0) == 1 and lease_exp > ts and row["revoked_at"] is None)
    return {
        "device_id": str(row["device_id"]),
        "label": str(row["label"] or ""),
        "extension_version": str(row["extension_version"] or ""),
        "browser_name": str(row["browser_name"] or ""),
        "node_id": str(row["node_id"] or ""),
        "node_url": str(row["node_url"] or ""),
        "connected": connected,
        "lease_expires_at": lease_exp,
        "last_seen_at": float(row["last_seen_at"] or 0.0),
        "created_at": float(row["created_at"] or 0.0),
    }


class LocalBrowserStore:
    """Durable store for local Chrome extension pairing codes, device tokens, leases, and prefs."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def create_pairing_code(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        label: str = "",
        ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
    ) -> dict[str, Any]:
        clean_ttl = max(30, min(900, int(ttl_seconds or DEFAULT_PAIRING_TTL_SECONDS)))
        now = time.time()
        expires_at = now + clean_ttl
        pairing_code = f"nbp_{secrets.token_urlsafe(24)}"
        code_hash = hash_secret(pairing_code)
        clean_label = str(label or "").strip()[:80]
        conn = _ensure_schema(self.db_path)
        try:
            conn.execute(
                """
                DELETE FROM local_browser_pairings
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND (expires_at <= ? OR consumed_at IS NOT NULL)
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or ""), now),
            )
            conn.execute(
                """
                INSERT INTO local_browser_pairings (
                    code_hash, issuer, tenant_id, owner_subject, device_label,
                    created_at, expires_at, consumed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    code_hash,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or ""),
                    clean_label,
                    now,
                    expires_at,
                ),
            )
            commit_if_needed(conn)
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()
        return {
            "pairing_code": pairing_code,
            "expires_at": expires_at,
            "ttl_seconds": clean_ttl,
        }

    def exchange_pairing_code(
        self,
        pairing_code: str,
        *,
        label: str = "",
        extension_version: str = "",
        browser_name: str = "",
    ) -> dict[str, Any] | None:
        raw_code = str(pairing_code or "").strip()
        if not raw_code or len(raw_code) > 256:
            return None
        code_hash = hash_secret(raw_code)
        now = time.time()
        conn = _ensure_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                UPDATE local_browser_pairings
                SET consumed_at = ?
                WHERE code_hash = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (now, code_hash, now),
            )
            if cursor.rowcount != 1:
                rollback_if_needed(conn)
                return None
            pairing_row = conn.execute(
                """
                SELECT issuer, tenant_id, owner_subject, device_label
                FROM local_browser_pairings
                WHERE code_hash = ?
                """,
                (code_hash,),
            ).fetchone()
            if pairing_row is None:
                rollback_if_needed(conn)
                return None

            issuer = str(pairing_row["issuer"] or "")
            tenant_id = str(pairing_row["tenant_id"] or "")
            owner_subject = str(pairing_row["owner_subject"] or "")
            effective_label = str(label or pairing_row["device_label"] or "本机 Chrome").strip()[:80]
            clean_ver = str(extension_version or "").strip()[:32]
            clean_browser = str(browser_name or "").strip()[:64]

            old_rows = conn.execute(
                """
                SELECT device_id, node_id, node_url
                FROM local_browser_devices
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND revoked_at IS NULL
                """,
                (issuer, tenant_id, owner_subject),
            ).fetchall()
            revoked_devices = [
                {
                    "device_id": str(r["device_id"]),
                    "node_id": str(r["node_id"] or ""),
                    "node_url": str(r["node_url"] or ""),
                }
                for r in old_rows
            ]
            if revoked_devices:
                conn.execute(
                    """
                    UPDATE local_browser_devices
                    SET revoked_at = ?, connected = 0, lease_expires_at = 0
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND revoked_at IS NULL
                    """,
                    (now, issuer, tenant_id, owner_subject),
                )

            device_id = f"lbdev_{uuid.uuid4().hex[:16]}"
            device_token = f"nbl_{secrets.token_urlsafe(32)}"
            token_hash = hash_secret(device_token)
            conn.execute(
                """
                INSERT INTO local_browser_devices (
                    device_id, issuer, tenant_id, owner_subject, token_hash,
                    label, extension_version, browser_name,
                    node_id, node_url, connected, lease_expires_at,
                    last_seen_at, created_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', 0, 0, ?, ?, NULL)
                """,
                (
                    device_id,
                    issuer,
                    tenant_id,
                    owner_subject,
                    token_hash,
                    effective_label,
                    clean_ver,
                    clean_browser,
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            return {
                "device_id": device_id,
                "device_token": device_token,
                "issuer": issuer,
                "tenant_id": tenant_id,
                "owner_subject": owner_subject,
                "label": effective_label,
                "extension_version": clean_ver,
                "browser_name": clean_browser,
                "revoked_devices": revoked_devices,
            }
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def authenticate_device_token(self, raw_token: str) -> dict[str, Any] | None:
        cleaned = str(raw_token or "").strip()
        if not cleaned or len(cleaned) > 512:
            return None
        digest = hash_secret(cleaned)
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT device_id, issuer, tenant_id, owner_subject, label,
                       extension_version, browser_name, node_id, node_url,
                       connected, lease_expires_at, last_seen_at, created_at, revoked_at
                FROM local_browser_devices
                WHERE token_hash = ? AND revoked_at IS NULL
                """,
                (digest,),
            ).fetchone()
            if row is None:
                return None
            return {
                "issuer": str(row["issuer"] or ""),
                "tenant_id": str(row["tenant_id"] or ""),
                "owner_subject": str(row["owner_subject"] or ""),
                **_row_to_public_device(row),
            }
        finally:
            conn.close()

    def set_device_online(
        self,
        device_id: str,
        *,
        node_id: str,
        node_url: str = "",
        lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
        extension_version: str = "",
        browser_name: str = "",
    ) -> bool:
        now = time.time()
        lease_exp = now + max(5.0, float(lease_ttl_seconds))
        clean_ver = str(extension_version or "").strip()[:32]
        clean_browser = str(browser_name or "").strip()[:64]
        conn = _ensure_schema(self.db_path)
        try:
            if clean_ver or clean_browser:
                cur = conn.execute(
                    """
                    UPDATE local_browser_devices
                    SET connected = 1,
                        node_id = ?,
                        node_url = ?,
                        lease_expires_at = ?,
                        last_seen_at = ?,
                        extension_version = CASE WHEN ? != '' THEN ? ELSE extension_version END,
                        browser_name = CASE WHEN ? != '' THEN ? ELSE browser_name END
                    WHERE device_id = ? AND revoked_at IS NULL
                    """,
                    (
                        str(node_id or ""),
                        str(node_url or ""),
                        lease_exp,
                        now,
                        clean_ver,
                        clean_ver,
                        clean_browser,
                        clean_browser,
                        str(device_id),
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE local_browser_devices
                    SET connected = 1,
                        node_id = ?,
                        node_url = ?,
                        lease_expires_at = ?,
                        last_seen_at = ?
                    WHERE device_id = ? AND revoked_at IS NULL
                    """,
                    (str(node_id or ""), str(node_url or ""), lease_exp, now, str(device_id)),
                )
            commit_if_needed(conn)
            return cur.rowcount == 1
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def renew_device_lease(
        self,
        device_id: str,
        *,
        node_id: str,
        lease_ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> bool:
        now = time.time()
        lease_exp = now + max(5.0, float(lease_ttl_seconds))
        conn = _ensure_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                UPDATE local_browser_devices
                SET connected = 1, lease_expires_at = ?, last_seen_at = ?
                WHERE device_id = ? AND node_id = ? AND revoked_at IS NULL
                """,
                (lease_exp, now, str(device_id), str(node_id or "")),
            )
            commit_if_needed(conn)
            return cur.rowcount == 1
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def set_device_offline(self, device_id: str, *, node_id: str = "") -> None:
        conn = _ensure_schema(self.db_path)
        try:
            if node_id:
                conn.execute(
                    """
                    UPDATE local_browser_devices
                    SET connected = 0, lease_expires_at = 0
                    WHERE device_id = ? AND node_id = ?
                    """,
                    (str(device_id), str(node_id)),
                )
            else:
                conn.execute(
                    """
                    UPDATE local_browser_devices
                    SET connected = 0, lease_expires_at = 0
                    WHERE device_id = ?
                    """,
                    (str(device_id),),
                )
            commit_if_needed(conn)
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_stale_devices_offline(
        self,
        *,
        node_id: str = "",
        include_unadvertised: bool = False,
    ) -> int:
        now = time.time()
        clauses = ["lease_expires_at <= ?"]
        params: list[Any] = [now]
        clean_node = str(node_id or "").strip()
        if clean_node:
            clauses.append("node_id = ?")
            params.append(clean_node)
        if include_unadvertised:
            clauses.append("COALESCE(node_url, '') = ''")
        where_stale = " OR ".join(clauses)
        conn = _ensure_schema(self.db_path)
        try:
            cur = conn.execute(
                f"""
                UPDATE local_browser_devices
                SET connected = 0, lease_expires_at = 0
                WHERE connected = 1 AND ({where_stale})
                """,
                tuple(params),
            )
            commit_if_needed(conn)
            return int(cur.rowcount or 0)
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_active_device(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
    ) -> dict[str, Any] | None:
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT device_id, label, extension_version, browser_name,
                       node_id, node_url, connected, lease_expires_at,
                       last_seen_at, created_at, revoked_at
                FROM local_browser_devices
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND revoked_at IS NULL
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "")),
            ).fetchone()
            if row is None:
                return None
            return _row_to_public_device(row)
        finally:
            conn.close()

    def revoke_active_device(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        device_id: str | None = None,
    ) -> list[dict[str, str]]:
        now = time.time()
        conn = _ensure_schema(self.db_path)
        try:
            if device_id:
                rows = conn.execute(
                    """
                    SELECT device_id, node_id, node_url
                    FROM local_browser_devices
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                      AND device_id = ? AND revoked_at IS NULL
                    """,
                    (str(issuer or ""), str(tenant_id or ""), str(owner_subject or ""), str(device_id)),
                ).fetchall()
                revoked = [
                    {
                        "device_id": str(r["device_id"]),
                        "node_id": str(r["node_id"] or ""),
                        "node_url": str(r["node_url"] or ""),
                    }
                    for r in rows
                ]
                if revoked:
                    conn.execute(
                        """
                        UPDATE local_browser_devices
                        SET revoked_at = ?, connected = 0, lease_expires_at = 0
                        WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                          AND device_id = ? AND revoked_at IS NULL
                        """,
                        (now, str(issuer or ""), str(tenant_id or ""), str(owner_subject or ""), str(device_id)),
                    )
            else:
                rows = conn.execute(
                    """
                    SELECT device_id, node_id, node_url
                    FROM local_browser_devices
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND revoked_at IS NULL
                    """,
                    (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "")),
                ).fetchall()
                revoked = [
                    {
                        "device_id": str(r["device_id"]),
                        "node_id": str(r["node_id"] or ""),
                        "node_url": str(r["node_url"] or ""),
                    }
                    for r in rows
                ]
                if revoked:
                    conn.execute(
                        """
                        UPDATE local_browser_devices
                        SET revoked_at = ?, connected = 0, lease_expires_at = 0
                        WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND revoked_at IS NULL
                        """,
                        (now, str(issuer or ""), str(tenant_id or ""), str(owner_subject or "")),
                    )
            commit_if_needed(conn)
            return revoked
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_preference(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
    ) -> str:
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT preferred_backend
                FROM local_browser_preferences
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "")),
            ).fetchone()
            if row is None:
                return "auto"
            return _normalize_preference(str(row["preferred_backend"] or "auto"))
        finally:
            conn.close()

    def set_preference(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        preferred_backend: str,
    ) -> str:
        raw = str(preferred_backend or "").strip().lower()
        if raw not in VALID_BROWSER_BACKENDS:
            raise ValueError(f"无效的浏览器运行模式: {preferred_backend!r}，仅支持 auto / local / sandbox")
        now = time.time()
        conn = _ensure_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO local_browser_preferences (
                    issuer, tenant_id, owner_subject, preferred_backend, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject) DO UPDATE SET
                    preferred_backend = excluded.preferred_backend,
                    updated_at = excluded.updated_at
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or ""), raw, now),
            )
            commit_if_needed(conn)
            return raw
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_task_paused(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        reason: str = "",
    ) -> None:
        now = time.time()
        conn = _ensure_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO local_browser_task_pauses (
                    issuer, tenant_id, owner_subject, bot_id, reason, paused_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject, bot_id) DO UPDATE SET
                    reason = excluded.reason,
                    paused_at = excluded.paused_at
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or ""),
                    str(bot_id or ""),
                    str(reason or "")[:300],
                    now,
                ),
            )
            commit_if_needed(conn)
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def clear_task_paused(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
    ) -> bool:
        conn = _ensure_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                DELETE FROM local_browser_task_pauses
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or ""),
                    str(bot_id or ""),
                ),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except Exception:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def is_task_paused(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
    ) -> bool:
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT 1
                FROM local_browser_task_pauses
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or ""),
                    str(bot_id or ""),
                ),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def list_paused_bots(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
    ) -> list[str]:
        conn = _ensure_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT bot_id
                FROM local_browser_task_pauses
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                ORDER BY paused_at DESC
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "")),
            ).fetchall()
            return [str(r["bot_id"]) for r in rows]
        finally:
            conn.close()


__all__ = [
    "DEFAULT_LEASE_TTL_SECONDS",
    "DEFAULT_PAIRING_TTL_SECONDS",
    "LOCAL_BROWSER_SCHEMA_SQL",
    "LocalBrowserStore",
    "hash_secret",
    "reset_local_browser_schema_cache",
]
