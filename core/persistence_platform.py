"""Platform persistence stores: request limiter, app settings, audit, and orchestration."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Mapping

from core.db_backend import acquire_tx_lock
import core.persistence as _persistence

class WebRequestLimitError(RuntimeError):
    pass


class SqliteWebRequestLimiter:
    """Short transactions only; no connection/lock survives network I/O.

    Limits apply to this database across service processes. The hard global
    ceiling is independent of the tenant's editable policy.
    """

    def __init__(self, path: str):
        self.path = _persistence.database_path(path)

    def acquire(self, *, issuer: str, tenant_id: str, subject: str, concurrency: int,
                per_minute: int, lifetime: int) -> str:
        import uuid

        now = time.time()
        window = int(now // 60) * 60
        lease = uuid.uuid4().hex
        connection = _persistence.open_database(self.path)
        try:
            connection.execute("PRAGMA busy_timeout = 2000")
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "web_request_limiter", "global")
            connection.execute("DELETE FROM web_request_leases WHERE expires_at <= ?", (now,))
            connection.execute("DELETE FROM web_request_rates WHERE window_start < ?", (window - 60,))
            total = connection.execute("SELECT COUNT(*) FROM web_request_leases").fetchone()[0]
            scoped = connection.execute(
                "SELECT COUNT(*) FROM web_request_leases WHERE issuer = ? AND tenant_id = ?",
                (issuer, tenant_id),
            ).fetchone()[0]
            if total >= 8 or scoped >= concurrency:
                raise WebRequestLimitError("网页读取并发已达上限，请稍后重试")
            scopes = (("global", "", "", "", 240),
                      ("tenant", issuer, tenant_id, "", per_minute),
                      ("user", issuer, tenant_id, subject, per_minute))
            for kind, iss, tenant, owner, limit in scopes:
                key = (kind, iss, tenant, owner, window)
                row = connection.execute(
                    "SELECT request_count FROM web_request_rates WHERE scope_type = ? AND issuer = ? "
                    "AND tenant_id = ? AND owner_subject = ? AND window_start = ?", key,
                ).fetchone()
                if row and row[0] >= limit:
                    raise WebRequestLimitError("网页读取每分钟配额已用完，请稍后重试")
                connection.execute(
                    "INSERT INTO web_request_rates VALUES (?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT(scope_type, issuer, tenant_id, owner_subject, window_start) "
                    "DO UPDATE SET request_count = request_count + 1", key,
                )
            connection.execute("INSERT INTO web_request_leases VALUES (?, ?, ?, ?, ?)",
                               (lease, issuer, tenant_id, subject, now + lifetime + 5))
            connection.commit()
            return lease
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def release(self, lease: str) -> None:
        connection = _persistence.open_database(self.path)
        try:
            connection.execute(f"PRAGMA busy_timeout = {_persistence.SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("DELETE FROM web_request_leases WHERE lease_id = ?", (lease,))
        finally:
            connection.close()


class SqliteAppSettingsStore:
    """事务化的小型应用设置存储。

    这里保存的是非机密、需要被多个进程共同看到的配置事实。密钥、Token
    和私钥仍然必须留在环境变量、受限文件或外部 Secret Store 中。
    """

    def __init__(self, path: str | None = None):
        self.path = _persistence.database_path(path)

    @staticmethod
    def _scope(
        issuer: str | None,
        tenant_id: str | None,
    ) -> tuple[str, str]:
        return str(issuer or ""), str(tenant_id or "")

    def get(
        self,
        setting_key: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        issuer_value, tenant_value = self._scope(issuer, tenant_id)
        connection = _persistence.open_database(self.path)
        try:
            row = connection.execute(
                """
                SELECT setting_key, issuer, tenant_id, value_json, version,
                       updated_at, updated_by
                FROM app_settings
                WHERE setting_key = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(setting_key), issuer_value, tenant_value),
            ).fetchone()
            if row is None:
                return None
            return {
                "setting_key": str(row["setting_key"]),
                "issuer": str(row["issuer"] or ""),
                "tenant_id": str(row["tenant_id"] or ""),
                "value": _persistence._json_load_value(row["value_json"]),
                "version": int(row["version"] or 1),
                "updated_at": float(row["updated_at"]),
                "updated_by": str(row["updated_by"] or ""),
            }
        finally:
            connection.close()

    def set(
        self,
        setting_key: str,
        value: Any,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        updated_by: str | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        issuer_value, tenant_value = self._scope(issuer, tenant_id)
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        if len(encoded.encode("utf-8")) > 256 * 1024:
            raise ValueError("应用设置不能超过 256 KiB")
        now = time.time()
        connection = _persistence.open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "app_settings", f"{issuer_value}:{tenant_value}:{setting_key}")
            existing = connection.execute(
                """
                SELECT version
                FROM app_settings
                WHERE setting_key = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(setting_key), issuer_value, tenant_value),
            ).fetchone()
            current_version = int(existing["version"]) if existing is not None else 0
            if expected_version is not None and current_version != int(expected_version):
                raise ValueError(
                    f"应用设置版本冲突: expected={expected_version}, actual={current_version}"
                )
            next_version = current_version + 1
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO app_settings (
                        setting_key, issuer, tenant_id, value_json, version,
                        updated_at, updated_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(setting_key),
                        issuer_value,
                        tenant_value,
                        encoded,
                        next_version,
                        now,
                        str(updated_by or ""),
                    ),
                )
            else:
                changed = connection.execute(
                    """
                    UPDATE app_settings
                    SET value_json = ?, version = ?, updated_at = ?, updated_by = ?
                    WHERE setting_key = ? AND issuer = ? AND tenant_id = ? AND version = ?
                    """,
                    (
                        encoded,
                        next_version,
                        now,
                        str(updated_by or ""),
                        str(setting_key),
                        issuer_value,
                        tenant_value,
                        current_version,
                    ),
                ).rowcount
                if changed != 1:
                    raise ValueError(
                        f"应用设置版本冲突: expected={current_version}"
                    )
            connection.commit()
            return {
                "setting_key": str(setting_key),
                "issuer": issuer_value,
                "tenant_id": tenant_value,
                "value": value,
                "version": next_version,
                "updated_at": now,
                "updated_by": str(updated_by or ""),
            }
        except Exception:
            with _persistence._safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()


class SqliteAuditStore:
    """Append-only audit event adapter shared by API and worker boundaries."""

    def __init__(self, path: str | None = None):
        self.path = _persistence.database_path(path)

    def append(
        self,
        *,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        outcome: str = "SUCCESS",
        actor_subject: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        event_id = uuid.uuid4().hex
        payload = _persistence._sanitize_audit_metadata(metadata or {})
        metadata_json = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        connection = _persistence.open_database(self.path)
        try:
            connection.execute(
                """
                INSERT INTO audit_events (
                    event_id, issuer, tenant_id, actor_subject, action,
                    resource_type, resource_id, outcome, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(actor_subject or ""),
                    str(action)[:128],
                    str(resource_type)[:128],
                    None if resource_id is None else str(resource_id)[:256],
                    str(outcome)[:64],
                    metadata_json[:16_384],
                    time.time(),
                ),
            )
            connection.commit()
        finally:
            connection.close()
        return event_id

    def list_recent(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        connection = _persistence.open_database(self.path)
        try:
            rows = connection.execute(
                """
                SELECT * FROM audit_events
                WHERE issuer = ? AND tenant_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    max(1, min(int(limit), 1000)),
                ),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()


class SqliteOrchestrationStore:
    """SQLite-first store for multi-agent orchestration history.

    New events are inserted transactionally and retained as the latest bounded
    window, so two local processes cannot lose each other's updates.
    """

    MAX_EVENTS = 500
    MAX_RECORD_BYTES = 64 * 1024

    def __init__(self, path: str | None = None):
        self.path = _persistence.database_path(path)

    @classmethod
    def _clean_record(
        cls,
        record: Mapping[str, Any],
        *,
        owner_subject: str,
    ) -> tuple[dict[str, Any], str]:
        cleaned = _persistence._sanitize_audit_metadata(dict(record))
        if not isinstance(cleaned, dict):
            cleaned = {}
        owner = str(owner_subject or cleaned.get("owner_id") or "")
        if owner and not cleaned.get("owner_id"):
            cleaned["owner_id"] = owner
        encoded = json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        if len(encoded.encode("utf-8")) > cls.MAX_RECORD_BYTES:
            cleaned = {
                "caller_bot_id": str(cleaned.get("caller_bot_id") or ""),
                "caller_bot_name": str(cleaned.get("caller_bot_name") or ""),
                "target_bot_id": str(cleaned.get("target_bot_id") or ""),
                "target_bot_name": str(cleaned.get("target_bot_name") or ""),
                "task": str(cleaned.get("task") or "")[:512],
                "status": str(cleaned.get("status") or "")[:64],
                "result_preview": str(cleaned.get("result_preview") or "")[:512],
                "elapsed_seconds": cleaned.get("elapsed_seconds", 0),
                "timestamp": str(cleaned.get("timestamp") or "")[:64],
                "owner_id": owner,
                "_truncated": True,
            }
        return cleaned, owner

    @staticmethod
    def _decode_record(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(str(value or ""))
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _insert_unlocked(
        self,
        connection: sqlite3.Connection,
        record: Mapping[str, Any],
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        created_at: float | None = None,
    ) -> str:
        cleaned, owner = self._clean_record(
            record,
            owner_subject=owner_subject,
        )
        event_id = uuid.uuid4().hex
        encoded = json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        caller_bot_id = str(cleaned.get("caller_bot_id") or "")[:256]
        target_bot_id = str(cleaned.get("target_bot_id") or "")[:256]
        connection.execute(
            """
            INSERT INTO orchestration_events (
                event_id, issuer, tenant_id, owner_subject,
                caller_bot_id, target_bot_id, record_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                str(issuer or ""),
                str(tenant_id or ""),
                owner,
                caller_bot_id,
                target_bot_id,
                encoded,
                float(created_at if created_at is not None else time.time()),
            ),
        )
        return event_id

    def _prune_unlocked(
        self,
        connection: sqlite3.Connection,
        *,
        issuer: str = "",
        tenant_id: str = "",
    ) -> None:
        connection.execute(
            """
            DELETE FROM orchestration_events
            WHERE issuer = ? AND tenant_id = ?
              AND event_id NOT IN (
                  SELECT event_id
                  FROM orchestration_events
                  WHERE issuer = ? AND tenant_id = ?
                  ORDER BY created_at DESC, event_id DESC
                  LIMIT ?
              )
            """,
            (issuer, tenant_id, issuer, tenant_id, self.MAX_EVENTS),
        )

    def append(
        self,
        record: Mapping[str, Any],
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> str:
        connection = _persistence.open_database(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            event_id = self._insert_unlocked(
                connection,
                record,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            self._prune_unlocked(connection, issuer=issuer, tenant_id=tenant_id)
            connection.commit()
            return event_id
        except Exception:
            with _persistence._safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def list_recent(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        is_admin: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not is_admin and not owner_subject:
            return []
        connection = _persistence.open_database(self.path)
        try:
            bounded_limit = max(1, min(int(limit), self.MAX_EVENTS))
            if is_admin:
                rows = connection.execute(
                    """
                    SELECT record_json
                    FROM orchestration_events
                    WHERE issuer = ? AND tenant_id = ?
                    ORDER BY created_at DESC, event_id DESC
                    LIMIT ?
                    """,
                    (str(issuer or ""), str(tenant_id or ""), bounded_limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT record_json
                    FROM orchestration_events
                    WHERE issuer = ? AND tenant_id = ?
                      AND owner_subject = ?
                    ORDER BY created_at DESC, event_id DESC
                    LIMIT ?
                    """,
                    (
                        str(issuer or ""),
                        str(tenant_id or ""),
                        str(owner_subject or ""),
                        bounded_limit,
                    ),
                ).fetchall()
            return [self._decode_record(row["record_json"]) for row in rows]
        finally:
            connection.close()
