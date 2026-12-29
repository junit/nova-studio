"""Platform persistence stores: request limiter, app settings, audit, and orchestration."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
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


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_AUDIT_CSV_COLUMNS = (
    "event_id",
    "created_at_iso",
    "created_at",
    "actor_subject",
    "action",
    "resource_type",
    "resource_id",
    "outcome",
    "metadata_json",
)


def _escape_like_pattern(value: str, escape_char: str = "!") -> str:
    text = str(value or "")
    return (
        text.replace(escape_char, escape_char + escape_char)
        .replace("%", escape_char + "%")
        .replace("_", escape_char + "_")
    )


def _format_utc_iso(ts: Any) -> str:
    try:
        numeric = float(ts)
    except (TypeError, ValueError):
        return ""
    try:
        return datetime.fromtimestamp(numeric, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def _decode_audit_row(row: Any) -> dict[str, Any]:
    raw = dict(row)
    meta_raw = raw.get("metadata_json")
    metadata: dict[str, Any] = {}
    if isinstance(meta_raw, Mapping):
        metadata = dict(meta_raw)
    elif isinstance(meta_raw, str) and meta_raw.strip():
        try:
            parsed = json.loads(meta_raw)
            if isinstance(parsed, Mapping):
                metadata = dict(parsed)
        except (TypeError, ValueError):
            metadata = {}
    created_at_raw = raw.get("created_at")
    try:
        created_at = float(created_at_raw) if created_at_raw is not None else 0.0
    except (TypeError, ValueError):
        created_at = 0.0
    return {
        "event_id": str(raw.get("event_id") or ""),
        "issuer": str(raw.get("issuer") or ""),
        "tenant_id": str(raw.get("tenant_id") or ""),
        "actor_subject": str(raw.get("actor_subject") or ""),
        "action": str(raw.get("action") or ""),
        "resource_type": str(raw.get("resource_type") or ""),
        "resource_id": None if raw.get("resource_id") is None else str(raw.get("resource_id")),
        "outcome": str(raw.get("outcome") or ""),
        "metadata": metadata,
        "created_at": created_at,
        "created_at_iso": _format_utc_iso(created_at),
    }


def _neutralize_csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if not text:
        return ""
    if text[0] in _CSV_FORMULA_PREFIXES or text.lstrip()[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


def format_audit_events_csv(events: list[dict[str, Any]]) -> str:
    """Serialize audit events as UTF-8 BOM CSV with spreadsheet formula neutralization."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_AUDIT_CSV_COLUMNS)
    for event in events:
        meta_obj = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
        metadata_json = json.dumps(meta_obj, ensure_ascii=False, separators=(",", ":"), default=str)
        writer.writerow(
            [
                _neutralize_csv_cell(event.get("event_id") or ""),
                _neutralize_csv_cell(event.get("created_at_iso") or ""),
                str(event.get("created_at") if event.get("created_at") is not None else ""),
                _neutralize_csv_cell(event.get("actor_subject") or ""),
                _neutralize_csv_cell(event.get("action") or ""),
                _neutralize_csv_cell(event.get("resource_type") or ""),
                _neutralize_csv_cell(event.get("resource_id") or ""),
                _neutralize_csv_cell(event.get("outcome") or ""),
                _neutralize_csv_cell(metadata_json),
            ]
        )
    return "\ufeff" + buf.getvalue()


def format_audit_events_jsonl(events: list[dict[str, Any]]) -> str:
    """Serialize audit events as newline-delimited UTF-8 JSON."""
    if not events:
        return ""
    return "".join(
        json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        for event in events
    )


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

    def query_events(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        actor_subject: str | None = None,
        action: str | None = None,
        action_prefix: str | None = None,
        resource_type: str | None = None,
        outcome: str | None = None,
        search: str | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
        limit: int = 50,
        offset: int = 0,
        max_limit: int = 500,
        include_facets: bool = True,
    ) -> dict[str, Any]:
        iss = str(issuer or "")
        tid = str(tenant_id or "")
        eff_max = max(1, int(max_limit))
        eff_limit = max(1, min(int(limit), eff_max))
        eff_offset = max(0, int(offset))

        clauses = ["issuer = ?", "tenant_id = ?"]
        params: list[Any] = [iss, tid]

        if actor_subject and str(actor_subject).strip():
            clauses.append("actor_subject = ?")
            params.append(str(actor_subject).strip())
        if action and str(action).strip():
            clauses.append("action = ?")
            params.append(str(action).strip())
        if action_prefix and str(action_prefix).strip():
            clauses.append("action LIKE ? ESCAPE '!'")
            params.append(_escape_like_pattern(str(action_prefix).strip()) + "%")
        if resource_type and str(resource_type).strip():
            clauses.append("resource_type = ?")
            params.append(str(resource_type).strip())
        if outcome and str(outcome).strip():
            clauses.append("UPPER(outcome) = ?")
            params.append(str(outcome).strip().upper())
        if since_ts is not None:
            clauses.append("created_at >= ?")
            params.append(float(since_ts))
        if until_ts is not None:
            clauses.append("created_at <= ?")
            params.append(float(until_ts))
        if search and str(search).strip():
            like_pat = "%" + _escape_like_pattern(str(search).strip().lower()) + "%"
            clauses.append(
                "("
                "LOWER(action) LIKE ? ESCAPE '!' "
                "OR LOWER(actor_subject) LIKE ? ESCAPE '!' "
                "OR LOWER(resource_type) LIKE ? ESCAPE '!' "
                "OR LOWER(COALESCE(resource_id, '')) LIKE ? ESCAPE '!' "
                "OR LOWER(COALESCE(metadata_json, '')) LIKE ? ESCAPE '!'"
                ")"
            )
            params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])

        where_sql = " AND ".join(clauses)
        connection = _persistence.open_database(self.path)
        try:
            count_row = connection.execute(
                f"SELECT COUNT(*) AS total FROM audit_events WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            total = int(count_row["total"]) if count_row is not None else 0

            rows = connection.execute(
                f"""
                SELECT * FROM audit_events
                WHERE {where_sql}
                ORDER BY created_at DESC, event_id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, eff_limit, eff_offset),
            ).fetchall()
            events = [_decode_audit_row(row) for row in rows]

            facets = {"actions": [], "resource_types": [], "outcomes": []}
            if include_facets:
                for key, column in (
                    ("actions", "action"),
                    ("resource_types", "resource_type"),
                    ("outcomes", "outcome"),
                ):
                    f_rows = connection.execute(
                        f"""
                        SELECT DISTINCT {column} AS val
                        FROM audit_events
                        WHERE issuer = ? AND tenant_id = ? AND {column} <> ''
                        ORDER BY {column} ASC
                        LIMIT 100
                        """,
                        (iss, tid),
                    ).fetchall()
                    facets[key] = [
                        str(r["val"]) for r in f_rows if r is not None and str(r["val"] or "").strip()
                    ]
        finally:
            connection.close()

        return {
            "events": events,
            "total": total,
            "limit": eff_limit,
            "offset": eff_offset,
            "has_more": (eff_offset + len(events)) < total,
            "facets": facets,
        }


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
