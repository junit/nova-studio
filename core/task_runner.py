"""
批处理任务调度器与 SSE 事件流推送
"""

from __future__ import annotations

import json
import hashlib
import os
import queue
import random
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from typing import Any

from .batch_protocol import (
    extract_response_fields,
    merge_row_into_request,
    normalize_extract_fields,
    sanitize_base_request_options,
)
from .blob_store import SharedBlobStore, is_db_blob_store_enabled
from .cloud_client import UniversalCloudClient, resolve_legacy_config_for_service
from .config import load_config
from .db_backend import DbIntegrityError, acquire_tx_lock
from .persistence import (
    BATCH_TASK_LEASE_SECONDS,
    BATCH_TERMINAL_STATUSES,
    SqliteTaskStore,
    database_path,
    open_database,
)
from .protocols import (
    ExecutionContext,
    UnifiedCredentialVault,
    protocol_id_for_api,
)
from .registry import registry
from .agent.risk import is_high_risk_api
from .namespace import get_env
from .runtime_context import AuthScope, runtime_auth_scope, runtime_openapi_env_pins

_DEFAULT_STORAGE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "storage")
)
STORAGE_DIR = os.path.abspath(
    get_env("STORAGE_DIR", default=_DEFAULT_STORAGE_DIR) or _DEFAULT_STORAGE_DIR
)
RESULTS_DIR = os.path.abspath(
    get_env("RESULTS_DIR", default=os.path.join(STORAGE_DIR, "batch_results"))
    or os.path.join(STORAGE_DIR, "batch_results")
)
IDEMPOTENCY_DB_PATH = database_path()
MAX_CACHED_TASKS = 50
MAX_EVENTS_PER_TASK = 2000
MAX_ITEMS_PER_TASK = 100_000
MAX_INLINE_HISTORY_RESULTS = 1_000
MAX_IDEMPOTENCY_KEY_LENGTH = 256
IDEMPOTENCY_RETENTION_SECONDS = 24 * 60 * 60
IDEMPOTENCY_GC_INTERVAL_SECONDS = 24 * 60 * 60
IDEMPOTENCY_EXPIRABLE_STATES = frozenset(
    {"COMPLETED", "FAILED", "CANCELLED"}
)
ORPHAN_RESULTS_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
ORPHAN_RESULTS_GC_INTERVAL_SECONDS = 24 * 60 * 60
MAX_TASK_INPUT_BYTES = 32 * 1024 * 1024
# Rate limiting is transient: retry a single item three times after its
# initial request, with bounded exponential backoff and jitter.
MAX_RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_BASE_SEC = 0.2
RATE_LIMIT_BACKOFF_JITTER_SEC = 0.1
RATE_LIMIT_ERROR_CODES = frozenset({"90001", "429", "requestlimitexceeded"})


class IdempotencyConflict(ValueError):
    """The same idempotency key was reused for a different request."""


class InvalidIdempotencyKey(ValueError):
    """The request supplied an invalid Idempotency-Key value."""


class BatchValidationError(ValueError):
    """The batch request violated payload/count/risk validation rules."""


class BatchCapacityError(ValueError):
    """The local batch runner cache is temporarily at capacity."""


class ResultPersistenceError(RuntimeError):
    """A result row could not be durably written and indexed."""


def _normalize_idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    key = str(value).strip()
    if not key:
        return None
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise InvalidIdempotencyKey(
            f"Idempotency-Key 不能超过 {MAX_IDEMPOTENCY_KEY_LENGTH} 个字符"
        )
    return key


def resolve_effective_batch_concurrency(
    requested: int | None,
    *,
    delay_sec: float,
    is_high_risk: bool,
    dry_run: bool,
) -> int:
    """Resolve effective batch worker concurrency consistently across routes and runner."""
    conc = max(1, min(5, int(requested or 1)))
    if (is_high_risk and not dry_run) or float(delay_sec) >= 0.5:
        return 1
    return conc


def batch_request_fingerprint(
    api_id: str,
    items: list[dict],
    delay_sec: float,
    dry_run: bool,
    allow_high_risk: bool,
    *,
    approved_high_risk_paths: list[str] | None = None,
    service_id: str | None = None,
    environment_id: str | None = None,
    base_request_options: dict[str, Any] | None = None,
    field_mapping: dict[str, Any] | None = None,
    concurrency: int = 1,
    extract_fields: list[dict[str, Any]] | None = None,
) -> str:
    """Create a stable fingerprint for an idempotent batch submission.

    Optional universal-batch parameters are included only when non-default so
    legacy fingerprints remain byte-for-byte identical.
    """
    payload: dict[str, Any] = {
        "api_id": api_id,
        "items": items,
        "delay_sec": float(delay_sec),
        "dry_run": bool(dry_run),
        "allow_high_risk": bool(allow_high_risk),
        "approved_high_risk_paths": sorted(
            str(path).strip().lower()
            for path in (approved_high_risk_paths or [])
            if str(path).strip()
        ),
    }
    clean_service = str(service_id or "").strip().lower()
    if clean_service:
        payload["service_id"] = clean_service
    clean_env = str(environment_id or "").strip()
    if clean_env:
        payload["environment_id"] = clean_env
    sanitized_opts = sanitize_base_request_options(base_request_options)
    if sanitized_opts:
        payload["base_request_options"] = sanitized_opts
    if isinstance(field_mapping, dict) and field_mapping:
        payload["field_mapping"] = field_mapping
    norm_concurrency = max(1, min(5, int(concurrency or 1)))
    if norm_concurrency > 1:
        payload["concurrency"] = norm_concurrency
    norm_extract = normalize_extract_fields(extract_fields)
    if norm_extract:
        payload["extract_fields"] = norm_extract
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _open_idempotency_db() -> sqlite3.Connection:
    return open_database(IDEMPOTENCY_DB_PATH)


def cleanup_expired_idempotency_records(now: float | None = None) -> int:
    """Delete only terminal, safely reusable idempotency records.

    ``UNKNOWN`` is deliberately retained indefinitely: it means an external
    side effect may have happened and the result was lost.  Expiring that row
    would allow the same key to create a second side effect after a restart.
    """
    cutoff = (time.time() if now is None else float(now)) - IDEMPOTENCY_RETENTION_SECONDS
    connection = _open_idempotency_db()
    try:
        placeholders = ", ".join("?" for _ in IDEMPOTENCY_EXPIRABLE_STATES)
        cursor = connection.execute(
            f"""
            DELETE FROM idempotency_keys
            WHERE operation_kind = 'batch'
              AND state IN ({placeholders})
              AND created_at < ?
            """,
            (*sorted(IDEMPOTENCY_EXPIRABLE_STATES), cutoff),
        )
        connection.commit()
        return int(cursor.rowcount)
    finally:
        connection.close()


def _reserve_idempotency(
    owner_id: str | None,
    issuer: str | None,
    tenant_id: str | None,
    idempotency_key: str,
    request_hash: str,
    task_id: str,
    api_id: str,
    total: int,
    delay_sec: float,
    dry_run: bool,
    items_json: str,
    environment_id: str | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Atomically reserve a key and create its durable task reservation."""
    owner_scope = owner_id or ""
    issuer_scope = issuer or ""
    tenant_scope = tenant_id or ""
    now = time.time()
    connection = _open_idempotency_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        acquire_tx_lock(connection, "idempotency_batch", f"{issuer_scope}:{tenant_scope}:{owner_scope}:{idempotency_key}")
        row = connection.execute(
            """
            SELECT request_hash, task_id, api_id, total, delay_sec, dry_run,
                   created_at, state, lease_until, worker_id
            FROM idempotency_keys
            WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
              AND operation_kind = 'batch' AND idempotency_key = ?
            """,
            (issuer_scope, tenant_scope, owner_scope, idempotency_key),
        ).fetchone()
        if row is not None:
            existing = {
                "request_hash": row[0],
                "task_id": row[1],
                "api_id": row[2],
                "total": row[3],
                "delay_sec": row[4],
                "dry_run": bool(row[5]),
                "created_at": row[6],
                "state": row[7],
                "lease_until": row[8],
                "worker_id": row[9],
            }
            existing_state = str(existing["state"] or "").upper()
            tombstoned = connection.execute(
                """
                SELECT 1
                FROM batch_task_tombstones
                WHERE task_id = ?
                """,
                (str(existing["task_id"]),),
            ).fetchone() is not None
            if (
                now - float(existing["created_at"]) > IDEMPOTENCY_RETENTION_SECONDS
                and existing_state in IDEMPOTENCY_EXPIRABLE_STATES
            ):
                connection.execute(
                    """
                    DELETE FROM idempotency_keys
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                      AND operation_kind = 'batch' AND idempotency_key = ?
                    """,
                    (issuer_scope, tenant_scope, owner_scope, idempotency_key),
                )
            elif tombstoned:
                existing["state"] = "DELETED"
                connection.commit()
                return False, existing
            elif existing["request_hash"] != request_hash:
                raise IdempotencyConflict(
                    "同一 Idempotency-Key 已用于不同的批处理请求"
                )
            else:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO batch_tasks (
                        task_id, issuer, tenant_id, owner_subject, api_id,
                        status, current_index, total, success_count,
                        failed_count, dry_run, request_hash, items_json,
                        environment_id, delay_sec, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        str(existing["task_id"]),
                        issuer_scope,
                        tenant_scope,
                        owner_scope,
                        str(existing["api_id"]),
                        str(existing["state"] or "RESERVED"),
                        int(existing["total"] or 0),
                        int(bool(existing["dry_run"])),
                        str(existing["request_hash"]),
                        items_json,
                        environment_id,
                        float(existing["delay_sec"]),
                        float(existing["created_at"]),
                        now,
                    ),
                )
                connection.commit()
                return False, existing

        connection.execute(
            """
            INSERT INTO idempotency_keys
                (
                    issuer, tenant_id, owner_subject, operation_kind,
                    idempotency_key, request_hash, task_id, api_id, total,
                    delay_sec, dry_run, state, created_at, updated_at
                )
            VALUES (?, ?, ?, 'batch', ?, ?, ?, ?, ?, ?, ?, 'RESERVED', ?, ?)
            """,
            (
                issuer_scope,
                tenant_scope,
                owner_scope,
                idempotency_key,
                request_hash,
                task_id,
                api_id,
                total,
                float(delay_sec),
                int(bool(dry_run)),
                now,
                now,
            ),
        )
        connection.execute(
            """
            INSERT INTO batch_tasks (
                task_id, issuer, tenant_id, owner_subject, api_id, status,
                current_index, total, success_count, failed_count, dry_run,
                request_hash, items_json, environment_id, delay_sec,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, 'RESERVED', 0, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                task_id,
                issuer_scope,
                tenant_scope,
                owner_scope,
                api_id,
                int(total),
                int(bool(dry_run)),
                request_hash,
                items_json,
                environment_id,
                float(delay_sec),
                now,
                now,
            ),
        )
        connection.commit()
        return True, None
    except (sqlite3.IntegrityError, DbIntegrityError):
        with suppress(Exception):
            connection.rollback()
        row = connection.execute(
            """
            SELECT request_hash, task_id, api_id, total, delay_sec, dry_run,
                   created_at, state, lease_until, worker_id
            FROM idempotency_keys
            WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
              AND operation_kind = 'batch' AND idempotency_key = ?
            """,
            (issuer_scope, tenant_scope, owner_scope, idempotency_key),
        ).fetchone()
        if row is not None:
            existing = {
                "request_hash": row[0],
                "task_id": row[1],
                "api_id": row[2],
                "total": row[3],
                "delay_sec": row[4],
                "dry_run": bool(row[5]),
                "created_at": row[6],
                "state": row[7],
                "lease_until": row[8],
                "worker_id": row[9],
            }
            if existing["request_hash"] != request_hash:
                raise IdempotencyConflict("同一 Idempotency-Key 已用于不同的批处理请求") from None
            return False, existing
        raise
    except Exception:
        with suppress(Exception):
            connection.rollback()
        raise
    finally:
        connection.close()


def _release_idempotency(
    owner_id: str | None,
    issuer: str | None,
    tenant_id: str | None,
    idempotency_key: str,
    task_id: str,
) -> None:
    connection = _open_idempotency_db()
    try:
        connection.execute(
            """
            DELETE FROM idempotency_keys
            WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
              AND operation_kind = 'batch' AND idempotency_key = ? AND task_id = ?
            """,
            (issuer or "", tenant_id or "", owner_id or "", idempotency_key, task_id),
        )
        connection.commit()
    finally:
        connection.close()


def _is_rate_limited_response(response: Any) -> bool:
    """Return whether a normalized cloud response represents transient rate limiting."""
    if not isinstance(response, dict):
        return False
    if response.get("_retryable") is True:
        return True
    code = response.get("ErrorCode")
    code_lower = str(code).strip().lower()
    if code_lower in RATE_LIMIT_ERROR_CODES or code_lower.startswith(("throttling", "flowcontrol")):
        return True
    info = str(response.get("ErrorInfo", ""))
    return bool(re.search(r"(?:^|\b)HTTP\s*429(?:\b|$)", info, re.IGNORECASE))


def _resolve_batch_env_binding(
    api_meta: Any | None,
    cfg: dict[str, Any],
    scope: AuthScope,
    requested_env_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Resolve locked environment ID & service bindings for any protocol."""
    clean_requested = str(requested_env_id or "").strip()
    if api_meta is None:
        return clean_requested or str(cfg.get("active_env_id") or ""), {}

    proto_id = protocol_id_for_api(api_meta)
    service_id = str(getattr(api_meta, "service_type", "") or "").strip().lower()

    if clean_requested and service_id:
        try:
            profile = UnifiedCredentialVault(IDEMPOTENCY_DB_PATH).resolve_credential_profile(
                service_id,
                proto_id,
                env_id=clean_requested,
                scope=scope,
                include_secrets=False,
            )
            if profile.env_id:
                return profile.env_id, {service_id: profile.env_id}
        except (KeyError, ValueError, PermissionError) as exc:
            raise BatchValidationError(f"指定的环境 {clean_requested} 不可用或无权限: {exc}") from exc

    if proto_id in {"tc_im_v4", "tc_api3"}:
        if service_id:
            try:
                profile = UnifiedCredentialVault(IDEMPOTENCY_DB_PATH).resolve_credential_profile(
                    service_id,
                    proto_id,
                    env_id=None,
                    scope=scope,
                    include_secrets=False,
                )
                if profile.env_id:
                    return profile.env_id, {service_id: profile.env_id}
            except Exception:
                pass
        return str(cfg.get("active_env_id") or ""), {}

    if not service_id:
        return "", {}

    pins = runtime_openapi_env_pins.get() or {}
    pinned = str(pins.get(service_id) or "").strip()
    if pinned:
        return pinned, {service_id: pinned}

    try:
        profile = UnifiedCredentialVault(IDEMPOTENCY_DB_PATH).resolve_credential_profile(
            service_id,
            proto_id,
            env_id=None,
            scope=scope,
            include_secrets=False,
        )
        if profile.env_id:
            return profile.env_id, {service_id: profile.env_id}
    except Exception:
        pass
    return "", {}


def _normalise_history_status(value: Any) -> str:
    status = str(value or "COMPLETED").upper()
    if status not in {
        "RESERVED",
        "RUNNING",
        "PAUSED",
        "COMPLETED",
        "FAILED",
        "CANCELLED",
        "UNKNOWN",
        "EXPIRED",
    }:
        return "COMPLETED"
    return status


def _history_summary_from_row(
    row: dict[str, Any],
) -> dict[str, Any]:
    created = float(row.get("created_at") or time.time())
    started = row.get("started_at")
    finished = row.get("finished_at")
    success_count = int(row.get("success_count") or 0)
    failed_count = int(row.get("failed_count") or 0)
    summary = {
        "task_id": str(row.get("task_id") or ""),
        "api_id": row.get("api_id"),
        "issuer": row.get("issuer") or "",
        "tenant_id": row.get("tenant_id") or "",
        "owner_id": row.get("owner_subject") or None,
        "total": int(row.get("total") or 0),
        "success": success_count,
        "failed": failed_count,
        "status": row.get("status"),
        "created_at": time.strftime(
            "%Y-%m-%d %H:%M:%S",
            time.localtime(created),
        ),
        "result_count": success_count + failed_count,
    }
    for field in ("api_name", "service_type", "protocol_id", "environment_id", "batch_options"):
        if field in row and row[field] is not None:
            summary[field] = row[field]
    if ("service_type" not in summary or "protocol_id" not in summary) and summary.get("api_id"):
        with suppress(Exception):
            api_meta = registry.get_api(
                str(summary["api_id"]),
                service_type=summary.get("service_type") or None,
            )
            if api_meta is not None:
                summary.setdefault("api_name", getattr(api_meta, "name", None) or summary["api_id"])
                summary.setdefault("service_type", getattr(api_meta, "service_type", "") or "")
                summary.setdefault("protocol_id", protocol_id_for_api(api_meta))
    if row.get("result_location"):
        summary["results_path"] = row["result_location"]
    if started is not None and finished is not None:
        summary["duration_sec"] = round(
            max(0.0, float(finished) - float(started)),
            2,
        )
    return summary


def load_history(
    *,
    issuer: str | None = None,
    tenant_id: str | None = None,
    owner_subject: str | None = None,
    include_all: bool = True,
    limit: int = MAX_CACHED_TASKS,
) -> list[dict]:
    """Return task history from the unified SQLite store."""
    store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
    rows = store.list_batch_tasks(
        owner_subject=owner_subject,
        issuer=issuer,
        tenant_id=tenant_id,
        include_all=include_all,
        limit=limit,
    )
    return [
        _history_summary_from_row(row)
        for row in rows
        if row.get("task_id")
    ]


def save_history_item(batch_record: dict):
    """Ensure the durable task row exists."""

    status = _normalise_history_status(batch_record.get("status"))
    store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
    store.create_batch_task(
        {
            "task_id": str(batch_record["task_id"]),
            "issuer": batch_record.get("issuer") or "",
            "tenant_id": batch_record.get("tenant_id") or "",
            "owner_subject": batch_record.get("owner_id") or "",
            "api_id": str(batch_record.get("api_id") or ""),
            "status": status,
            "total": int(batch_record.get("total") or 0),
            "success_count": int(batch_record.get("success") or 0),
            "failed_count": int(batch_record.get("failed") or 0),
            "dry_run": bool(batch_record.get("dry_run")),
            "result_location": batch_record.get("results_path"),
        }
    )


def delete_history_item(task_id: str) -> bool:
    store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
    durable_record = store.get_batch_task(
        task_id,
        reconcile_expired=False,
        include_items=False,
    )
    if durable_record is None:
        return False
    if str(durable_record.get("status")) not in BATCH_TERMINAL_STATUSES:
        return False
    if not store.delete_batch_task(task_id):
        return False

    with suppress(OSError):
        os.remove(task_results_path(task_id))
    _delete_task_results_blob(task_id)
    return True


def clear_history(
    *,
    issuer: str | None = None,
    tenant_id: str | None = None,
) -> bool:
    store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
    try:
        terminal_ids = store.delete_all_batch_tasks_scoped(
            issuer=issuer,
            tenant_id=tenant_id,
        )
    except Exception as exc:
        print(f"[WARN] Failed to clear terminal batch history: {exc}")
        return False

    for task_id in terminal_ids:
        with suppress(OSError):
            os.remove(task_results_path(task_id))
        _delete_task_results_blob(task_id)
    if issuer is None and tenant_id is None:
        with suppress(OSError):
            os.rmdir(RESULTS_DIR)
    return True

def task_results_path(task_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id))
    return os.path.join(RESULTS_DIR, f"task_{safe_id}.jsonl")


def _task_results_blob_uri(task_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(task_id))
    return f"batch-results/task_{safe_id}.jsonl"


def _task_result_index_uri(task_id: str, path: str) -> str:
    if is_db_blob_store_enabled(IDEMPOTENCY_DB_PATH):
        return _task_results_blob_uri(task_id)
    return path


def _upload_task_results_blob(task_id: str, path: str) -> None:
    if not is_db_blob_store_enabled(IDEMPOTENCY_DB_PATH):
        return
    if not os.path.isfile(path):
        return
    try:
        SharedBlobStore(IDEMPOTENCY_DB_PATH).put_file(
            _task_results_blob_uri(task_id),
            path,
            content_type="application/x-ndjson",
        )
    except Exception as exc:
        print(f"[WARN] Failed to upload batch results blob for {task_id}: {exc}")


def _hydrate_task_results_blob(task_id: str, path: str) -> bool:
    if os.path.isfile(path):
        return True
    if not is_db_blob_store_enabled(IDEMPOTENCY_DB_PATH):
        return False
    try:
        return bool(
            SharedBlobStore(IDEMPOTENCY_DB_PATH).hydrate_to_path(
                _task_results_blob_uri(task_id),
                path,
            )
        )
    except Exception:
        return False


def _delete_task_results_blob(task_id: str) -> None:
    if not is_db_blob_store_enabled(IDEMPOTENCY_DB_PATH):
        return
    with suppress(Exception):
        SharedBlobStore(IDEMPOTENCY_DB_PATH).delete_blob(_task_results_blob_uri(task_id))


def cleanup_orphan_task_results(max_age_seconds: int = ORPHAN_RESULTS_MAX_AGE_SECONDS) -> int:
    """Remove stale JSONL result files no longer referenced by history.

    A crash can leave a task result file behind before its summary reaches
    SQLite. Only files older than the retention window are eligible, so an
    in-flight or recently completed task remains recoverable.
    """
    if not os.path.isdir(RESULTS_DIR):
        return 0
    try:
        store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
        valid_ids = set(store.list_batch_task_ids())
    except Exception:
        # Fail closed on DB read failure: never delete files when valid IDs are unknown.
        return 0
    cutoff = time.time() - max(0, int(max_age_seconds))
    removed = 0
    try:
        names = os.listdir(RESULTS_DIR)
    except OSError:
        return 0
    for name in names:
        if not name.startswith("task_") or not name.endswith(".jsonl"):
            continue
        task_id = name[5:-6]
        if task_id in valid_ids:
            continue
        path = os.path.join(RESULTS_DIR, name)
        try:
            if not os.path.isfile(path) or os.path.getmtime(path) >= cutoff:
                continue
            os.remove(path)
            removed += 1
        except OSError:
            continue
    return removed


def append_task_result(task_id: str, result: dict[str, Any]) -> str:
    """Append one batch result and publish its durable index.

    The JSONL file is the Blob layer and ``batch_task_items`` is the database
    index.  They cannot share one atomic transaction, so the safe ordering is
    file ``fsync`` first, then the index insert.  If the index insert fails,
    truncate the just-written bytes and fail the task instead of silently
    continuing with an unindexed result.
    """
    os.makedirs(RESULTS_DIR, mode=0o700, exist_ok=True)
    with suppress(OSError):
        os.chmod(RESULTS_DIR, 0o700)
    path = task_results_path(task_id)
    encoded = (
        json.dumps(
            result,
            ensure_ascii=False,
            default=str,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
    index_uri = _task_result_index_uri(task_id, path)
    try:
        sequence = store.count_batch_task_items(task_id, result_uri=index_uri)
    except Exception as exc:
        raise ResultPersistenceError("读取批处理结果索引失败") from exc

    def rollback_file(offset: int) -> None:
        try:
            with open(path, "r+b") as rollback_handle:
                rollback_handle.truncate(offset)
                rollback_handle.flush()
                os.fsync(rollback_handle.fileno())
        except OSError as rollback_error:
            raise ResultPersistenceError(
                "批处理结果索引写入失败，且结果文件回滚失败"
            ) from rollback_error

    try:
        with open(path, "ab") as handle:
            byte_offset = handle.tell()
            try:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            except Exception:
                rollback_file(byte_offset)
                raise
    except ResultPersistenceError:
        raise
    except Exception as exc:
        raise ResultPersistenceError("写入批处理结果文件失败") from exc

    with suppress(OSError):
        os.chmod(path, 0o600)

    try:
        indexed = store.append_batch_task_item(
            task_id,
            sequence=sequence,
            status=str(result.get("_status") or "UNKNOWN"),
            error_code=result.get("_err_code"),
            result_sha256=hashlib.sha256(encoded).hexdigest(),
            byte_offset=byte_offset,
            byte_length=len(encoded),
            result_uri=index_uri,
        )
    except Exception as exc:
        rollback_file(byte_offset)
        raise ResultPersistenceError("写入批处理结果索引失败") from exc
    if not indexed:
        rollback_file(byte_offset)
        raise ResultPersistenceError("批处理结果索引未写入，拒绝继续执行")

    return path


def _result_consistency_result(
    *,
    file_exists: bool,
    indexed_count: int,
    file_count: int,
    consistent: bool,
    error: str | None = None,
) -> dict[str, Any]:
    result = {
        "file_exists": file_exists,
        "indexed_count": indexed_count,
        "file_count": file_count,
        "consistent": consistent,
    }
    if error:
        result["error"] = error
    return result


def task_result_consistency(task_id: str) -> dict[str, Any]:
    """Verify the JSONL body against every SQLite result-index row.

    A count-only check misses same-length tampering and stale trailing bytes.
    The index already stores offsets, lengths and SHA-256 values, so validate
    those fields before an export or history response is allowed to read the
    file.
    """
    path = task_results_path(task_id)
    file_exists = _hydrate_task_results_blob(task_id, path)
    store = SqliteTaskStore(IDEMPOTENCY_DB_PATH)
    try:
        index_uri = _task_result_index_uri(task_id, path)
        indexed_count = store.count_batch_task_items(
            task_id,
            result_uri=index_uri,
        )
        if indexed_count == 0 and index_uri != path:
            # Compatibility fallback for rows indexed before logical blob URIs.
            indexed_count = store.count_batch_task_items(
                task_id,
                result_uri=path,
            )
        indexed_rows = store.list_batch_task_items(
            task_id,
            limit=max(1, indexed_count),
        )
        task_record = store.get_batch_task(
            task_id,
            reconcile_expired=False,
        )
    except Exception:
        return _result_consistency_result(
            file_exists=file_exists,
            indexed_count=0,
            file_count=0,
            consistent=False,
            error="结果数据库索引不可读",
        )

    current_task_has_results = bool(
        task_record
        and (
            task_record.get("result_location")
            or int(task_record.get("current_index") or 0) > 0
            or (
                int(task_record.get("success_count") or 0)
                + int(task_record.get("failed_count") or 0)
            )
            > 0
        )
    )

    if not file_exists:
        return _result_consistency_result(
            file_exists=False,
            indexed_count=indexed_count,
            file_count=0,
            consistent=indexed_count == 0 and not current_task_has_results,
            error=(
                "结果文件缺失"
                if indexed_count or current_task_has_results
                else None
            ),
        )

    if indexed_count != len(indexed_rows):
        return _result_consistency_result(
            file_exists=True,
            indexed_count=indexed_count,
            file_count=len(indexed_rows),
            consistent=False,
            error="结果数据库索引读取不完整",
        )

    file_count = 0
    try:
        expected_offset = 0
        with open(path, "rb") as handle:
            for row in indexed_rows:
                byte_offset = int(row["byte_offset"])
                byte_length = int(row["byte_length"])
                if byte_offset != expected_offset or byte_length <= 0:
                    return _result_consistency_result(
                        file_exists=True,
                        indexed_count=indexed_count,
                        file_count=file_count,
                        consistent=False,
                        error="结果索引偏移或长度不连续",
                    )
                handle.seek(byte_offset)
                encoded = handle.read(byte_length)
                if len(encoded) != byte_length:
                    return _result_consistency_result(
                        file_exists=True,
                        indexed_count=indexed_count,
                        file_count=file_count,
                        consistent=False,
                        error="结果文件被截断",
                    )
                if hashlib.sha256(encoded).hexdigest() != str(row["result_sha256"]):
                    return _result_consistency_result(
                        file_exists=True,
                        indexed_count=indexed_count,
                        file_count=file_count,
                        consistent=False,
                        error="结果文件哈希与数据库索引不一致",
                    )
                if not encoded.endswith(b"\n"):
                    return _result_consistency_result(
                        file_exists=True,
                        indexed_count=indexed_count,
                        file_count=file_count,
                        consistent=False,
                        error="结果文件存在未完成的 JSONL 行",
                    )
                try:
                    decoded = json.loads(encoded.decode("utf-8"))
                except (UnicodeDecodeError, TypeError, ValueError):
                    return _result_consistency_result(
                        file_exists=True,
                        indexed_count=indexed_count,
                        file_count=file_count,
                        consistent=False,
                        error="结果文件存在无法解析的 JSONL 行",
                    )
                if not isinstance(decoded, dict):
                    return _result_consistency_result(
                        file_exists=True,
                        indexed_count=indexed_count,
                        file_count=file_count,
                        consistent=False,
                        error="结果文件行不是 JSON 对象",
                    )
                file_count += 1
                expected_offset += byte_length
            trailing = handle.read()
            if trailing:
                return _result_consistency_result(
                    file_exists=True,
                    indexed_count=indexed_count,
                    file_count=file_count,
                    consistent=False,
                    error="结果文件存在未建立索引的尾部数据",
                )
    except (OSError, UnicodeError) as exc:
        return _result_consistency_result(
            file_exists=True,
            indexed_count=indexed_count,
            file_count=file_count,
            consistent=False,
            error=f"结果文件不可读: {type(exc).__name__}",
        )

    return _result_consistency_result(
        file_exists=True,
        indexed_count=indexed_count,
        file_count=file_count,
        consistent=True,
    )


def iter_task_results(task_id: str, offset: int = 0, limit: int | None = None):
    path = task_results_path(task_id)
    if not _hydrate_task_results_blob(task_id, path):
        return iter(())

    def _iterator():
        seen = 0
        emitted = 0
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                if seen < offset:
                    seen += 1
                    continue
                if limit is not None and emitted >= limit:
                    break
                seen += 1
                try:
                    item = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(item, dict):
                    yield item
                    emitted += 1

    return _iterator()


def count_task_results(task_id: str) -> int:
    path = task_results_path(task_id)
    if not _hydrate_task_results_blob(task_id, path):
        return 0
    with suppress(Exception):
        return SqliteTaskStore(IDEMPOTENCY_DB_PATH).count_batch_task_items(
            task_id,
            result_uri=path,
        )
    return 0


class BatchTask:
    def __init__(
        self,
        task_id: str,
        api_id: str,
        items: list[dict],
        delay_sec: float = 0.05,
        dry_run: bool = False,
        config_snapshot: dict | None = None,
        owner_id: str | None = None,
        idempotent_replay: bool = False,
        replay_only: bool = False,
        database_path_override: str | None = None,
        environment_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        persistent: bool = True,
        execution_context: ExecutionContext | None = None,
        service_id: str | None = None,
        base_request_options: dict[str, Any] | None = None,
        field_mapping: dict[str, Any] | None = None,
        concurrency: int = 1,
        extract_fields: list[dict[str, Any]] | None = None,
    ):

        self.task_id = task_id
        self.api_id = api_id
        self.items = items
        self.delay_sec = delay_sec
        self.dry_run = dry_run
        self.config_snapshot = config_snapshot
        self.owner_id = owner_id
        self.issuer = str(issuer or "")
        self.tenant_id = str(tenant_id or "")
        self.idempotent_replay = idempotent_replay
        self.replay_only = replay_only
        self.environment_id = environment_id
        self.persistent = persistent
        self.execution_context = execution_context
        self.service_id = str(service_id or "").strip().lower() or None
        self.base_request_options = sanitize_base_request_options(base_request_options)
        self.field_mapping = dict(field_mapping) if isinstance(field_mapping, dict) and field_mapping else None
        self.concurrency = max(1, min(5, int(concurrency or 1)))
        self.extract_fields = normalize_extract_fields(extract_fields)
        self._store = (
            SqliteTaskStore(database_path_override)
            if persistent
            else None
        )
        self.total = len(items)
        self.current = 0
        self.success = 0
        self.failed = 0
        self.status = "PENDING"
        self.results = []
        self.events: list[dict] = []
        self.event_queue = queue.Queue(maxsize=MAX_EVENTS_PER_TASK)  # 兼容向后单队列引用
        self._subscribers: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.start_time: float | None = None
        self.end_time: float | None = None
        self._started = False
        self._finalized = False
        self._finalize_callback: Callable[[], None] | None = None
        self._local_execution = False
        self.worker_id: str | None = None
        self.last_heartbeat: float | None = None
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # set means running, clear means paused
        self._lease_stop_event = threading.Event()

    def _persist_event(self, event_type: str, data: dict, timestamp: float) -> None:
        if self._store is None:
            return
        with suppress(Exception):
            self._store.append_task_event(
                self.task_id,
                event_type,
                data,
                timestamp=timestamp,
            )

    def _persist_progress(self) -> None:
        if self._store is None:
            return
        with suppress(Exception):
            self._store.update_batch_task(
                self.task_id,
                current_index=self.current,
                success_count=self.success,
                failed_count=self.failed,
                last_heartbeat=self.last_heartbeat,
                expected_worker_id=self.worker_id,
            )

    def refresh_from_store(self) -> dict[str, Any] | None:
        if self._store is None:
            return None
        record = self._store.get_batch_task(self.task_id, include_items=False)
        if record is None:
            return None
        with self._lock:
            persisted_status = str(record.get("status") or self.status)
            # The lease loop also sets _stop_event when it quarantines a task
            # as UNKNOWN. Treating every stop event as an explicit cancel
            # would turn an indeterminate external side effect into a false
            # CANCELLED/COMPLETED result.
            local_stop_requested = self.status == "CANCELLED" or (
                self._stop_event.is_set()
                and self.status not in {"UNKNOWN", "EXPIRED"}
            )
            if local_stop_requested and persisted_status in {
                "RESERVED",
                "PENDING",
                "RUNNING",
                "PAUSED",
                "UNKNOWN",
                "EXPIRED",
            }:
                self.status = "CANCELLED"
            else:
                self.status = persisted_status
            self.current = int(record.get("current_index") or self.current)
            self.success = int(record.get("success_count") or self.success)
            self.failed = int(record.get("failed_count") or self.failed)
            self.worker_id = record.get("worker_id")
            self.last_heartbeat = record.get("last_heartbeat")
            if record.get("started_at") is not None:
                self.start_time = float(record["started_at"])
            if record.get("finished_at") is not None:
                self.end_time = float(record["finished_at"])
            if self.status in {"CANCELLED", "UNKNOWN", "EXPIRED"}:
                self._stop_event.set()
                self._pause_event.set()
            elif self.status == "PAUSED":
                self._pause_event.clear()
            elif self.status == "RUNNING":
                self._pause_event.set()
        return record

    def heartbeat(self) -> bool:
        if self._store is None or not self.worker_id:
            return False
        result = self._store.heartbeat_batch_task(
            self.task_id,
            self.worker_id,
            lease_seconds=BATCH_TASK_LEASE_SECONDS,
        )
        if result:
            self.last_heartbeat = time.time()
        return result

    def register_subscriber(self) -> tuple:
        """注册新订阅者并获取全量历史事件快照，支持无感重连防事件撕裂"""
        q = queue.Queue(maxsize=MAX_EVENTS_PER_TASK)
        with self._lock:
            self._subscribers.append(q)
            history = list(self.events)
        if self._store is not None:
            with suppress(Exception):
                persisted = [
                    event
                    for _sequence, event in self._store.list_task_events(self.task_id)
                ]
                if persisted:
                    history = persisted
        return q, history

    def unregister_subscriber(self, q: queue.Queue):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def emit(self, event_type: str, data: dict):
        evt = {"type": event_type, "data": data, "timestamp": time.time()}
        with self._lock:
            self.events.append(evt)
            if len(self.events) > MAX_EVENTS_PER_TASK:
                del self.events[:-MAX_EVENTS_PER_TASK]
            subs = list(self._subscribers)
        self._persist_event(event_type, data, float(evt["timestamp"]))
        # 兼容老版单队列
        with suppress(queue.Full):
            self.event_queue.put_nowait(evt)
        for sub in subs:
            with suppress(queue.Full):
                sub.put_nowait(evt)

    def stop(self):
        callback = None
        with self._lock:
            if self._finalized:
                return
            self._stop_event.set()
            self.status = "CANCELLED"
            self._pause_event.set()
            if not self._started:
                callback = self._finalize_callback
        if self._store is not None:
            with suppress(Exception):
                existing_result = task_results_path(self.task_id)
                self._store.request_control(
                    self.task_id,
                    "stop",
                    result_location=(
                        existing_result if os.path.isfile(existing_result) else None
                    ),
                )
        if callback:
            callback()

    def pause(self):
        with self._lock:
            if self.status in ("PENDING", "CANCELLED", "COMPLETED", "FAILED"):
                return
            self._pause_event.clear()
            self.status = "PAUSED"
        if self._store is not None:
            with suppress(Exception):
                self._store.request_control(self.task_id, "pause")

    def resume(self):
        with self._lock:
            if self.status != "PAUSED":
                return
            self._pause_event.set()
            self.status = "RUNNING"
        if self._store is not None:
            with suppress(Exception):
                self._store.request_control(self.task_id, "resume")


class TaskRunner:
    def __init__(self):
        self.tasks: dict[str, BatchTask] = {}
        self._lock = threading.Lock()
        self._last_orphan_gc = 0.0
        self._last_idempotency_gc = 0.0
        self.worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _serialize_task_items(items: list[dict]) -> str:
        return TaskRunner._serialize_task_bundle(items, None)

    @staticmethod
    def _serialize_task_bundle(items: list[dict], options: dict[str, Any] | None = None) -> str:
        cleaned_options: dict[str, Any] = {}
        if isinstance(options, dict):
            svc = str(options.get("service_id") or "").strip().lower()
            if svc:
                cleaned_options["service_id"] = svc
            base_opts = sanitize_base_request_options(options.get("base_request_options"))
            if base_opts:
                cleaned_options["base_request_options"] = base_opts
            fmap = options.get("field_mapping")
            if isinstance(fmap, dict) and fmap:
                cleaned_options["field_mapping"] = fmap
            conc = max(1, min(5, int(options.get("concurrency") or 1)))
            if conc > 1:
                cleaned_options["concurrency"] = conc
            ext = normalize_extract_fields(options.get("extract_fields"))
            if ext:
                cleaned_options["extract_fields"] = ext

        payload: Any = (
            {"_v": 2, "items": items, "options": cleaned_options}
            if cleaned_options
            else items
        )
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        if len(encoded.encode("utf-8")) > MAX_TASK_INPUT_BYTES:
            raise BatchValidationError(
                f"批处理请求体超过 {MAX_TASK_INPUT_BYTES // (1024 * 1024)} MiB 安全上限"
            )
        return encoded

    @staticmethod
    def _decode_task_bundle(items_json: str | None) -> tuple[list[dict], dict[str, Any]]:
        if not items_json:
            return [], {}
        try:
            decoded = json.loads(items_json)
        except (TypeError, ValueError):
            return [], {}
        if isinstance(decoded, list):
            return [item for item in decoded if isinstance(item, dict)], {}
        if isinstance(decoded, dict) and isinstance(decoded.get("items"), list):
            raw_items = [item for item in decoded["items"] if isinstance(item, dict)]
            raw_opts = decoded.get("options") if isinstance(decoded.get("options"), dict) else {}
            if "base_request_options" in raw_opts:
                sanitized_opts = sanitize_base_request_options(raw_opts.get("base_request_options"))
                raw_opts = {**raw_opts}
                if sanitized_opts:
                    raw_opts["base_request_options"] = sanitized_opts
                else:
                    raw_opts.pop("base_request_options", None)
            return raw_items, raw_opts
        return [], {}

    @staticmethod
    def _decode_task_items(items_json: str | None) -> list[dict]:
        return TaskRunner._decode_task_bundle(items_json)[0]

    def _store(self) -> SqliteTaskStore:
        # Resolve the constant at call time so focused tests and embedded
        # deployments can select an isolated SQLite file before creating a
        # runner.
        return SqliteTaskStore(IDEMPOTENCY_DB_PATH)

    def _cache_task(self, task: BatchTask) -> None:
        with self._lock:
            if task.task_id in self.tasks:
                self.tasks[task.task_id] = task
                return
            if len(self.tasks) >= MAX_CACHED_TASKS:
                completed_keys = [
                    key
                    for key, cached in self.tasks.items()
                    if cached.status in (
                        "COMPLETED",
                        "CANCELLED",
                        "FAILED",
                        "UNKNOWN",
                    )
                ]
                for key in completed_keys[: len(self.tasks) - MAX_CACHED_TASKS + 1]:
                    self.tasks.pop(key, None)
            if len(self.tasks) >= MAX_CACHED_TASKS:
                foreign_keys = [
                    key
                    for key, cached in self.tasks.items()
                    if cached.replay_only or not cached._local_execution
                ]
                for key in foreign_keys[: len(self.tasks) - MAX_CACHED_TASKS + 1]:
                    self.tasks.pop(key, None)
            if len(self.tasks) >= MAX_CACHED_TASKS:
                raise BatchCapacityError("批处理任务缓存已满，请等待现有任务结束")
            self.tasks[task.task_id] = task

    def _hydrate_task(
        self,
        record: dict[str, Any],
        *,
        idempotent_replay: bool = False,
        replay_only: bool | None = None,
    ) -> BatchTask:
        status = str(record.get("status") or "UNKNOWN")
        is_replay_only = (
            status
            in {
                "RUNNING",
                "PAUSED",
                "COMPLETED",
                "FAILED",
                "CANCELLED",
                "UNKNOWN",
            }
            if replay_only is None
            else replay_only
        )
        items, task_opts = self._decode_task_bundle(record.get("items_json"))
        recorded_service_id = str(task_opts.get("service_id") or "").strip().lower() or None
        task_scope = AuthScope(
            issuer=str(record.get("issuer") or ""),
            tenant_id=str(record.get("tenant_id") or ""),
            subject=str(record.get("owner_subject") or "local"),
        )
        recorded_env_id = str(record.get("environment_id") or "").strip()
        bootstrap_ctx = ExecutionContext(
            auth_scope=task_scope,
            actor_subject=task_scope.subject,
            is_operator=True,
        )
        with bootstrap_ctx.activate():
            api_meta = (
                registry.get_api(str(record["api_id"]), service_type=recorded_service_id)
                if recorded_service_id
                else registry.get_api(str(record["api_id"]))
            )
        proto_id = protocol_id_for_api(api_meta) if api_meta is not None else "tc_im_v4"

        env_bindings: dict[str, str] = {}
        if proto_id in {"tc_im_v4", "tc_api3"}:
            svc_id = str(getattr(api_meta, "service_type", "") or "im").strip().lower()
            try:
                config_snapshot = resolve_legacy_config_for_service(
                    svc_id,
                    proto_id,
                    env_id=record.get("environment_id"),
                    scope=task_scope,
                    db_path=IDEMPOTENCY_DB_PATH,
                )
            except (KeyError, RuntimeError, ValueError):
                if not is_replay_only:
                    raise
                config_snapshot = {}
        else:
            config_snapshot = {}
            svc_id = str(getattr(api_meta, "service_type", "") or "").strip().lower()
            if svc_id and recorded_env_id:
                env_bindings[svc_id] = recorded_env_id

        exec_ctx = ExecutionContext(
            auth_scope=task_scope,
            actor_subject=task_scope.subject,
            is_operator=True,
            service_env_bindings=env_bindings,
        )

        recorded_delay = record.get("delay_sec")
        effective_delay = (
            float(recorded_delay)
            if recorded_delay is not None
            else float(config_snapshot.get("delay_sec", 0.05))
        )
        task = BatchTask(
            task_id=str(record["task_id"]),
            api_id=str(record["api_id"]),
            items=items,
            delay_sec=effective_delay,
            dry_run=bool(record.get("dry_run")),
            config_snapshot=dict(config_snapshot),
            owner_id=record.get("owner_subject") or None,
            issuer=record.get("issuer") or "",
            tenant_id=record.get("tenant_id") or "",
            idempotent_replay=idempotent_replay,
            replay_only=is_replay_only,
            database_path_override=IDEMPOTENCY_DB_PATH,
            environment_id=record.get("environment_id"),
            execution_context=exec_ctx,
            service_id=recorded_service_id,
            base_request_options=task_opts.get("base_request_options"),
            field_mapping=task_opts.get("field_mapping"),
            concurrency=int(task_opts.get("concurrency") or 1),
            extract_fields=task_opts.get("extract_fields"),
        )
        task.status = status
        task.current = int(record.get("current_index") or 0)
        task.total = int(record.get("total") or len(items))
        task.success = int(record.get("success_count") or 0)
        task.failed = int(record.get("failed_count") or 0)
        task.worker_id = record.get("worker_id")
        task.last_heartbeat = record.get("last_heartbeat")
        task.start_time = record.get("started_at")
        task.end_time = record.get("finished_at")
        task._started = status in {
            "RUNNING",
            "PAUSED",
            "COMPLETED",
            "FAILED",
            "CANCELLED",
            "UNKNOWN",
        }
        task._finalized = status in {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
            "UNKNOWN",
        }
        if status == "PAUSED":
            task._pause_event.clear()
        if status == "CANCELLED":
            task._stop_event.set()
        return task

    def _maybe_cleanup_orphan_results(self) -> None:
        """Run bounded orphan-result GC at most once per day per runner.

        Module import performs an initial sweep; this periodic hook covers
        long-lived processes where stale files can accumulate after a crash.
        Cleanup is best-effort and never blocks task creation on an error.
        """
        now = time.time()
        if now - self._last_orphan_gc < ORPHAN_RESULTS_GC_INTERVAL_SECONDS:
            return
        self._last_orphan_gc = now
        with suppress(Exception):
            cleanup_orphan_task_results()

    def _maybe_cleanup_expired_idempotency(self) -> None:
        now = time.time()
        if now - self._last_idempotency_gc < IDEMPOTENCY_GC_INTERVAL_SECONDS:
            return
        self._last_idempotency_gc = now
        with suppress(Exception):
            cleanup_expired_idempotency_records(now)

    @staticmethod
    def _invoke_with_rate_limit_retry(
        client: UniversalCloudClient,
        api_meta: Any,
        payload: dict,
        stop_event: threading.Event | None = None,
        *,
        request_options: dict[str, Any] | None = None,
    ) -> dict:
        """Invoke one item, retrying transient rate-limit responses.

        ``MAX_RATE_LIMIT_RETRIES`` counts retries after the initial request.
        A task cancellation interrupts the backoff wait, while the last
        response is still returned so the item is accounted for exactly once.
        """
        def _call() -> dict:
            if request_options is not None:
                return client.invoke_api(api_meta, payload, request_options=request_options)
            return client.invoke_api(api_meta, payload)

        response = _call()
        for retry_index in range(MAX_RATE_LIMIT_RETRIES):
            if not _is_rate_limited_response(response):
                break
            delay = (
                RATE_LIMIT_BACKOFF_BASE_SEC * (2 ** retry_index)
                + random.uniform(0, RATE_LIMIT_BACKOFF_JITTER_SEC)
            )
            if stop_event is not None:
                if stop_event.wait(delay):
                    break
            else:
                time.sleep(delay)
            response = _call()
        return response

    def create_task(
        self,
        api_id: str,
        items: list[dict],
        delay_sec: float | None = None,
        dry_run: bool = False,
        owner_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        allow_high_risk: bool = False,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
        *,
        service_id: str | None = None,
        environment_id: str | None = None,
        base_request_options: dict[str, Any] | None = None,
        field_mapping: dict[str, Any] | None = None,
        concurrency: int = 1,
        extract_fields: list[dict[str, Any]] | None = None,
    ) -> BatchTask:

        if len(items) > MAX_ITEMS_PER_TASK:
            raise BatchValidationError(f"批处理任务行数超过 {MAX_ITEMS_PER_TASK} 条安全上限")

        self._maybe_cleanup_orphan_results()
        self._maybe_cleanup_expired_idempotency()

        clean_service_id = str(service_id or "").strip().lower() or None
        sanitized_base_opts = sanitize_base_request_options(base_request_options)
        norm_field_mapping = (
            dict(field_mapping) if isinstance(field_mapping, dict) and field_mapping else None
        )
        norm_extract_fields = normalize_extract_fields(extract_fields)
        norm_concurrency = max(1, min(5, int(concurrency or 1)))

        current_scope = runtime_auth_scope.get()
        task_scope = AuthScope(
            issuer=issuer if issuer is not None else current_scope.issuer,
            tenant_id=tenant_id if tenant_id is not None else current_scope.tenant_id,
            subject=owner_id if owner_id is not None else current_scope.subject,
        )
        with ExecutionContext(
            auth_scope=task_scope,
            actor_subject=task_scope.subject,
            is_operator=True,
        ).activate():
            api_meta = (
                registry.get_api(api_id, service_type=clean_service_id)
                if clean_service_id
                else registry.get_api(api_id)
            )
            is_high_risk = False
            if api_meta:
                from .agent.risk import get_configured_high_risk_keywords
                is_high_risk = is_high_risk_api(
                    api_id, api_meta, keywords=get_configured_high_risk_keywords()
                )
                if not dry_run and is_high_risk and not allow_high_risk:
                    raise BatchValidationError("高危批处理接口必须经过显式确认")

            cfg = load_config()
            locked_env_id, env_bindings = _resolve_batch_env_binding(
                api_meta, cfg, task_scope, requested_env_id=environment_id
            )

        exec_ctx = ExecutionContext(
            auth_scope=task_scope,
            actor_subject=task_scope.subject,
            is_operator=True,
            service_env_bindings=env_bindings,
        )

        if delay_sec is None:
            vault_delay = None
            if api_meta is not None:
                _proto_id = protocol_id_for_api(api_meta)
                _svc_id = str(getattr(api_meta, "service_type", "") or "").strip().lower()
                if _proto_id in {"tc_im_v4", "tc_api3"} and _svc_id:
                    with suppress(Exception):
                        _prof = UnifiedCredentialVault(IDEMPOTENCY_DB_PATH).resolve_credential_profile(
                            _svc_id,
                            _proto_id,
                            env_id=env_bindings.get(_svc_id),
                            scope=task_scope,
                            include_secrets=False,
                        )
                        if isinstance(_prof.extra, dict) and _prof.extra.get("delay_sec") is not None:
                            vault_delay = float(_prof.extra["delay_sec"])
            delay_sec = vault_delay if vault_delay is not None else float(cfg.get("delay_sec", 0.05))
        from .config import validate_delay_sec

        delay_sec = validate_delay_sec(delay_sec)
        norm_concurrency = resolve_effective_batch_concurrency(
            norm_concurrency,
            delay_sec=delay_sec,
            is_high_risk=is_high_risk,
            dry_run=dry_run,
        )

        bundle_options = {
            "service_id": clean_service_id,
            "base_request_options": sanitized_base_opts,
            "field_mapping": norm_field_mapping,
            "concurrency": norm_concurrency,
            "extract_fields": norm_extract_fields,
        }
        normalized_key = _normalize_idempotency_key(idempotency_key)
        items_json = self._serialize_task_bundle(items, bundle_options)
        request_hash = request_fingerprint or batch_request_fingerprint(
            api_id,
            items,
            delay_sec,
            dry_run,
            allow_high_risk,
            service_id=clean_service_id,
            environment_id=environment_id,
            base_request_options=sanitized_base_opts,
            field_mapping=norm_field_mapping,
            concurrency=norm_concurrency,
            extract_fields=norm_extract_fields,
        )
        task_id = uuid.uuid4().hex[:12]

        if normalized_key:
            created, existing = _reserve_idempotency(
                owner_id,
                issuer,
                tenant_id,
                normalized_key,
                request_hash,
                task_id,
                api_id,
                len(items),
                delay_sec,
                dry_run,
                items_json,
                locked_env_id,
            )
            if not created and existing is not None:
                # Only reuse an object already owned by this runner.  Loading
                # a durable row here would turn a replay into a local worker
                # candidate before the caller has decided whether recovery of
                # a RESERVED task is allowed.
                local_task = self.tasks.get(str(existing["task_id"]))
                if local_task is not None:
                    local_task.idempotent_replay = True
                    return local_task
                if str(existing.get("state") or "").upper() == "DELETED":
                    deleted_task = BatchTask(
                        task_id=str(existing["task_id"]),
                        api_id=str(existing["api_id"]),
                        items=items,
                        delay_sec=float(existing["delay_sec"]),
                        dry_run=bool(existing["dry_run"]),
                        owner_id=owner_id,
                        issuer=issuer,
                        tenant_id=tenant_id,
                        idempotent_replay=True,
                        replay_only=True,
                        database_path_override=IDEMPOTENCY_DB_PATH,
                        environment_id=locked_env_id,
                        execution_context=exec_ctx,
                    )
                    deleted_task.status = "DELETED"
                    self._cache_task(deleted_task)
                    return deleted_task
                record = self._store().get_batch_task(str(existing["task_id"]))
                if record is None:
                    raise RuntimeError("幂等记录对应的批处理任务不存在")
                task = self._hydrate_task(
                    record,
                    idempotent_replay=True,
                    replay_only=True,
                )
                task.delay_sec = float(existing["delay_sec"])
                self._cache_task(task)
                return task

        # 快照当前激活配置：对旧协议按 UnifiedCredentialVault 锁定环境解析，避免读取陈旧 EnvVaultStore
        config_snapshot = dict(cfg)
        _task_proto = protocol_id_for_api(api_meta) if api_meta is not None else ""
        if _task_proto in {"tc_im_v4", "tc_api3"} and api_meta is not None:
            _task_svc = str(getattr(api_meta, "service_type", "") or getattr(api_meta, "service_name", "") or "im").strip().lower()
            with suppress(Exception):
                from .cloud_client import resolve_legacy_config_for_service

                config_snapshot = resolve_legacy_config_for_service(
                    _task_svc,
                    _task_proto,
                    env_id=locked_env_id or env_bindings.get(_task_svc),
                    scope=task_scope,
                    vault=UnifiedCredentialVault(IDEMPOTENCY_DB_PATH),
                )
        task = BatchTask(
            task_id,
            api_id,
            items,
            delay_sec=delay_sec,
            dry_run=dry_run,
            config_snapshot=config_snapshot,
            owner_id=owner_id,
            issuer=issuer,
            tenant_id=tenant_id,
            database_path_override=IDEMPOTENCY_DB_PATH,
            environment_id=locked_env_id,
            execution_context=exec_ctx,
            service_id=clean_service_id,
            base_request_options=sanitized_base_opts,
            field_mapping=norm_field_mapping,
            concurrency=norm_concurrency,
            extract_fields=norm_extract_fields,
        )

        task._finalize_callback = lambda task=task: self._finalize_task(task, None, "任务在启动前被取消")
        try:
            if not normalized_key:
                created = self._store().create_batch_task(
                    {
                        "task_id": task_id,
                        "issuer": issuer or "",
                        "tenant_id": tenant_id or "",
                        "owner_subject": owner_id or "",
                        "api_id": api_id,
                        "status": "RESERVED",
                        "total": len(items),
                        "dry_run": dry_run,
                        "request_hash": request_hash,
                        "items_json": items_json,
                        "environment_id": locked_env_id,
                        "delay_sec": float(delay_sec),
                    }
                )
                if not created:
                    raise ValueError("批处理任务 ID 已存在，请重试")
            self._cache_task(task)
        except Exception:
            if normalized_key:
                with suppress(Exception):
                    _release_idempotency(
                        owner_id,
                        issuer,
                        tenant_id,
                        normalized_key,
                        task_id,
                    )
            with suppress(Exception):
                self._store().delete_batch_task(task_id, allow_active=True)
            raise
        return task

    def get_task(self, task_id: str) -> BatchTask | None:
        record = self._store().get_batch_task(task_id)
        if record is None:
            local = self.tasks.get(task_id)
            if local is not None and not getattr(local, "persistent", True):
                return local
            # SQLite is authoritative for persistent tasks. A local object can
            # outlive a deletion request in the same process, so evict it
            # before returning the externally visible 404.
            self.tasks.pop(task_id, None)
            return None
        local = self.tasks.get(task_id)
        if local is not None:
            return local
        task = self._hydrate_task(record)
        with suppress(ValueError):
            self._cache_task(task)
        return task

    def get_task_record(self, task_id: str) -> dict[str, Any] | None:
        return self._store().get_batch_task(task_id, include_items=False)

    def list_task_events(
        self,
        task_id: str,
        *,
        after_sequence: int = -1,
        limit: int = MAX_EVENTS_PER_TASK,
    ) -> list[tuple[int, dict[str, Any]]]:
        return self._store().list_task_events(
            task_id,
            after_sequence=after_sequence,
            limit=limit,
        )

    def control_task(self, task_id: str, action: str) -> dict[str, Any] | None:
        """Apply a durable control command and wake a local worker if present."""
        result_location = None
        if action == "stop":
            candidate = task_results_path(task_id)
            if os.path.isfile(candidate):
                result_location = candidate
        record = self._store().request_control(
            task_id,
            action,
            result_location=result_location,
        )
        local = self.tasks.get(task_id)
        if local is None or record is None:
            return record
        expected_status = {
            "stop": "CANCELLED",
            "pause": "PAUSED",
            "resume": "RUNNING",
        }[action]
        # request_control can be a no-op for a terminal task. Do not mutate a
        # local cache unless the durable row actually reached the requested
        # state.
        if str(record.get("status")) == expected_status:
            with local._lock:
                if action == "stop":
                    local._stop_event.set()
                    local._pause_event.set()
                    local.status = "CANCELLED"
                elif action == "pause":
                    local._pause_event.clear()
                    local.status = "PAUSED"
                elif action == "resume":
                    local._pause_event.set()
                    local.status = "RUNNING"
        return record

    def start_task(self, task_id: str, *, recover_reserved: bool = False) -> bool:
        if self._store().is_batch_task_tombstoned(task_id):
            self.tasks.pop(task_id, None)
            return False
        task = self.tasks.get(task_id)
        if task is None and recover_reserved:
            task = self.get_task(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        if task.replay_only:
            if task.status == "RESERVED" and recover_reserved:
                pass
            elif task.status in {
                "RESERVED",
                "RUNNING",
                "PAUSED",
                "COMPLETED",
                "FAILED",
                "CANCELLED",
            }:
                self.tasks.pop(task.task_id, None)
                return True
            else:
                self.tasks.pop(task.task_id, None)
                return False
        if task.status in {"COMPLETED", "FAILED", "CANCELLED"}:
            return True
        if task.idempotent_replay and task.status in {"RUNNING", "PAUSED"}:
            return True
        with task._lock:
            if task._started or task._finalized:
                return bool(task.idempotent_replay and task.status in {"RUNNING", "PAUSED"})
            if task.status not in {"PENDING", "RESERVED"}:
                return False
            task._started = True
        if task._store is not None:
            claimed = task._store.claim_batch_task(
                task.task_id,
                self.worker_id,
                lease_seconds=BATCH_TASK_LEASE_SECONDS,
            )
            if not claimed:
                refreshed = task.refresh_from_store() or {}
                return str(refreshed.get("status")) in {
                    "RUNNING",
                    "PAUSED",
                    "COMPLETED",
                    "FAILED",
                    "CANCELLED",
                }
            task.worker_id = self.worker_id
            task._local_execution = True
            task.status = "RUNNING"
        threading.Thread(target=self._worker, args=(task,), daemon=True).start()
        return True

    def _finalize_task(self, task: BatchTask, api_meta: Any | None, error_message: str | None = None):
        if task._store is not None:
            with suppress(Exception):
                task.refresh_from_store()
        with task._lock:
            if task._finalized:
                return
            task._finalized = True
            finalization_time = task.end_time or time.time()
            if task.status == "CANCELLED":
                final_status = "CANCELLED"
            elif task.status in {"UNKNOWN", "EXPIRED"}:
                # UNKNOWN means an external request may have completed before
                # the worker lost its lease. It is a manual-reconciliation
                # state and must never be silently promoted to COMPLETED.
                task.status = "UNKNOWN"
                final_status = "UNKNOWN"
                error_message = error_message or (
                    "任务租约已过期，外部请求结果未知，需要人工核对后再决定是否重试"
                )
            elif error_message:
                task.status = "FAILED"
                final_status = "FAILED"
            elif task.status == "FAILED":
                final_status = "FAILED"
                error_message = "批处理任务执行失败"
            else:
                task.status = "COMPLETED"
                final_status = "COMPLETED"
            worker_id = task.worker_id
            current_index = task.current
            success_count = task.success
            failed_count = task.failed
            started_at = task.start_time
        result_path = task_results_path(task.task_id)
        if os.path.isfile(result_path):
            _upload_task_results_blob(task.task_id, result_path)
        persisted_result_path = result_path if os.path.isfile(result_path) else None
        skip_local_history = False
        if task._store is not None:
            terminal_written = False
            try:
                terminal_written = task._store.set_task_terminal(
                    task.task_id,
                    status=final_status,
                    worker_id=worker_id,
                    current_index=current_index,
                    success_count=success_count,
                    failed_count=failed_count,
                    error_message=error_message
                    if final_status == "FAILED"
                    else None,
                    result_location=persisted_result_path,
                    started_at=started_at,
                    finished_at=finalization_time,
                )
            except Exception as exc:
                print(f"[WARN] Failed to persist batch terminal state: {exc}")
            if not terminal_written:
                if (
                    final_status in {"CANCELLED", "UNKNOWN"}
                    and persisted_result_path is not None
                ):
                    with suppress(Exception):
                        task._store.attach_result_location(
                            task.task_id, persisted_result_path
                        )
                # A remote stop, lease expiry, or another terminal writer may
                # have won the race after the local refresh above. Re-read the
                # durable row and align the local event/history with it rather
                # than publishing a stale COMPLETED result.
                with suppress(Exception):
                    durable = task._store.get_batch_task(
                        task.task_id,
                        reconcile_expired=False,
                    )
                    if durable is not None:
                        durable_status = str(durable.get("status") or "")
                        if durable_status in BATCH_TERMINAL_STATUSES or durable_status == "UNKNOWN":
                            final_status = durable_status
                            with task._lock:
                                task.status = durable_status
                            if durable.get("finished_at") is not None:
                                finalization_time = float(durable["finished_at"])
                            current_index = int(
                                durable.get("current_index") or current_index
                            )
                            success_count = int(
                                durable.get("success_count") or success_count
                            )
                            failed_count = int(
                                durable.get("failed_count") or failed_count
                            )
                            if final_status in {"FAILED", "UNKNOWN"}:
                                error_message = error_message or (
                                    durable.get("error_message")
                                    or (
                                        "任务执行结果未知，需要人工核对"
                                        if final_status == "UNKNOWN"
                                        else "批处理任务执行失败"
                                    )
                                )
                        else:
                            # The row is still active but this worker no
                            # longer owns a valid terminal transition. Do not
                            # write a contradictory local history record.
                            skip_local_history = True
                            final_status = "UNKNOWN"
                            error_message = (
                                error_message
                                or "任务执行权已丢失，执行结果未知，需要人工核对"
                            )
                            with task._lock:
                                task.status = "UNKNOWN"
        if skip_local_history:
            with task._lock:
                task.end_time = finalization_time
            return

        end_time = finalization_time
        start_time = started_at or end_time
        summary = {
            "task_id": task.task_id,
            "api_id": task.api_id,
            "issuer": task.issuer,
            "tenant_id": task.tenant_id,
            "owner_id": task.owner_id,
            "api_name": api_meta.name if api_meta else task.api_id,
            "service_type": (
                getattr(api_meta, "service_type", None)
                if api_meta
                else (task.service_id or "im")
            )
            or "im",
            "protocol_id": protocol_id_for_api(api_meta) if api_meta else "",
            "environment_id": task.environment_id or "",
            "total": task.total,
            "success": success_count,
            "failed": failed_count,
            "duration_sec": round(end_time - start_time, 2),
            "status": final_status,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_time)),
        }
        if (error_message and final_status != "CANCELLED") or final_status == "UNKNOWN":
            task.emit("error", {"message": error_message, "status": final_status})
        else:
            task.emit("complete", summary)
        with task._lock:
            task.end_time = finalization_time
        try:
            result_count = success_count + failed_count
            record = {**summary, "result_count": result_count}
            if persisted_result_path:
                record["results_path"] = persisted_result_path
            if result_count <= MAX_INLINE_HISTORY_RESULTS:
                record["results"] = task.results
            save_history_item(record)
        except Exception as exc:
            print(f"[WARN] Failed to save batch history: {exc}")

    def _worker(self, task: BatchTask):
        exec_ctx = task.execution_context or ExecutionContext(
            auth_scope=AuthScope(
                issuer=task.issuer,
                tenant_id=task.tenant_id,
                subject=task.owner_id or "local",
            ),
            actor_subject=task.owner_id or "local",
            is_operator=True,
        )
        with exec_ctx.activate():
            with task._lock:
                if task._finalized:
                    return
                if task._stop_event.is_set() or task.status == "CANCELLED":
                    cancelled_before_start = True
                    api_meta = None
                else:
                    cancelled_before_start = False
                    task.status = "RUNNING"
                    task.start_time = time.time()
                    api_meta = (
                        registry.get_api(task.api_id, service_type=task.service_id)
                        if task.service_id
                        else registry.get_api(task.api_id)
                    )
                    task._local_execution = True
                    task.heartbeat()
            if cancelled_before_start:
                self._finalize_task(task, None)
                return
            if not api_meta:
                self._finalize_task(task, None, f"API {task.api_id} 未注册")
                return

            if (
                task.environment_id
                and protocol_id_for_api(api_meta) not in {"tc_im_v4", "tc_api3"}
            ):
                svc_id = str(getattr(api_meta, "service_type", "") or "").strip().lower()
                if svc_id and svc_id not in exec_ctx.service_env_bindings:
                    exec_ctx = ExecutionContext(
                        auth_scope=exec_ctx.auth_scope,
                        actor_subject=exec_ctx.actor_subject,
                        is_operator=exec_ctx.is_operator,
                        is_admin=exec_ctx.is_admin,
                        service_env_bindings={
                            **exec_ctx.service_env_bindings,
                            svc_id: str(task.environment_id),
                        },
                        credential_profiles=exec_ctx.credential_profiles,
                    )

            lease_thread = threading.Thread(
                target=self._lease_heartbeat_loop,
                args=(task,),
                name=f"batch-lease-{task.task_id}",
                daemon=True,
            )
            lease_thread.start()
            try:
                # 使用该任务创建时固化的独立配置快照与 ExecutionContext 实例化统一云客户端
                _worker_proto = protocol_id_for_api(api_meta) if api_meta is not None else ""
                _client_cfg = task.config_snapshot if _worker_proto in {"tc_im_v4", "tc_api3"} else None
                client = UniversalCloudClient(config=_client_cfg)
                if hasattr(client, "execution_context"):
                    client.execution_context = exec_ctx

                # Load environment default_params once so required-field validation matches driver compilation
                env_default_params: dict[str, Any] = {}
                _svc_for_defaults = str(getattr(api_meta, "service_type", "") or task.service_id or "").strip().lower()
                if _svc_for_defaults:
                    with suppress(Exception):
                        _prof = UnifiedCredentialVault(IDEMPOTENCY_DB_PATH).resolve_credential_profile(
                            _svc_for_defaults,
                            _worker_proto,
                            env_id=exec_ctx.service_env_bindings.get(_svc_for_defaults) or task.environment_id or None,
                            scope=exec_ctx.auth_scope,
                            include_secrets=False,
                        )
                        if isinstance(_prof.default_params, dict):
                            env_default_params = dict(_prof.default_params)

                _is_high_risk = False
                if api_meta is not None:
                    from .agent.risk import get_configured_high_risk_keywords
                    _is_high_risk = is_high_risk_api(
                        task.api_id, api_meta, keywords=get_configured_high_risk_keywords()
                    )
                effective_concurrency = resolve_effective_batch_concurrency(
                    getattr(task, "concurrency", 1),
                    delay_sec=task.delay_sec,
                    is_high_risk=_is_high_risk,
                    dry_run=bool(task.dry_run),
                )

                task.emit("start", {
                    "task_id": task.task_id,
                    "api_id": task.api_id,
                    "service_type": getattr(api_meta, "service_type", task.service_id or "im"),
                    "protocol_id": _worker_proto,
                    "environment_id": task.environment_id or "",
                    "api_name": api_meta.name,
                    "total": task.total,
                    "concurrency": effective_concurrency,
                })

                progress_lock = threading.Lock()
                pace_lock = threading.Lock()
                next_dispatch_mono = [0.0]

                def _execute_item(idx: int, row: dict[str, Any]) -> tuple[bool, dict[str, Any], Any, str, int, Any, str]:
                    http_status: Any = None
                    resp_proto = _worker_proto
                    extracted: dict[str, Any] = {}
                    try:
                        payload, row_options, val_errors = merge_row_into_request(
                            api_meta,
                            row,
                            base_request_options=getattr(task, "base_request_options", None),
                            field_mapping=getattr(task, "field_mapping", None),
                            default_params=env_default_params or None,
                        )
                        if val_errors:
                            action_status = "FAIL"
                            err_code: Any = -422
                            err_info = "; ".join(val_errors)
                            cost_ms = 0
                        elif task.dry_run:
                            action_status = "OK"
                            err_code = 0
                            err_info = "【预览演练】参数结构与必填项校验通过 (未发起真实网络请求)"
                            cost_ms = 0
                        else:
                            with exec_ctx.activate():
                                resp = self._invoke_with_rate_limit_retry(
                                    client,
                                    api_meta,
                                    payload,
                                    stop_event=task._stop_event,
                                    request_options=row_options,
                                )
                            action_status = resp.get("ActionStatus", "FAIL")
                            err_code = resp.get("ErrorCode", -1)
                            err_info = resp.get("ErrorInfo", "")
                            cost_ms = resp.get("_cost_ms", 0)
                            http_status = resp.get("HttpStatus")
                            if resp.get("_protocol"):
                                resp_proto = str(resp["_protocol"])
                            extracted = extract_response_fields(
                                resp, getattr(task, "extract_fields", None)
                            )
                    except Exception as item_err:
                        action_status = "FAIL"
                        err_code = -999
                        err_info = f"参数转换或执行异常: {item_err!s}"
                        cost_ms = 0

                    is_ok = action_status == "OK" and err_code == 0
                    result_item: dict[str, Any] = {
                        **row,
                        "_status": action_status,
                        "_err_code": err_code,
                        "_err_info": err_info,
                        "_cost_ms": cost_ms,
                    }
                    if http_status is not None:
                        result_item["_http_status"] = http_status
                    if resp_proto:
                        result_item["_protocol"] = resp_proto
                    if extracted:
                        result_item.update(extracted)
                    return is_ok, result_item, err_code, err_info, cost_ms, http_status, resp_proto

                def _record_result(
                    completed_idx: int | None,
                    is_ok: bool,
                    result_item: dict[str, Any],
                    err_code: Any,
                    err_info: str,
                    cost_ms: int,
                    http_status: Any,
                    resp_proto: str,
                ) -> None:
                    # Consistent lock order: progress_lock -> task._lock
                    with progress_lock:
                        with task._lock:
                            if completed_idx is None:
                                task.current += 1
                                c_idx = task.current
                            else:
                                task.current = max(task.current, completed_idx)
                                c_idx = task.current
                            if is_ok:
                                task.success += 1
                            else:
                                task.failed += 1
                            task.results.append(result_item)
                            if len(task.results) > MAX_INLINE_HISTORY_RESULTS:
                                del task.results[:-MAX_INLINE_HISTORY_RESULTS]
                            task.last_heartbeat = time.time()
                            cur_total = task.total
                            cur_success = task.success
                            cur_failed = task.failed
                        append_task_result(task.task_id, result_item)
                        task._persist_progress()
                        task.emit("progress", {
                            "index": c_idx,
                            "total": cur_total,
                            "current": c_idx,
                            "success": cur_success,
                            "failed": cur_failed,
                            "percent": round(c_idx / cur_total * 100, 1) if cur_total else 0.0,
                            "is_ok": is_ok,
                            "err_code": err_code,
                            "err_info": err_info,
                            "cost_ms": cost_ms,
                            "http_status": http_status,
                            "protocol_id": resp_proto,
                            "item": result_item,
                        })

                def _wait_if_paused() -> bool:
                    last_pause_refresh = time.monotonic()
                    last_pause_heartbeat = time.monotonic()
                    while not task._pause_event.wait(timeout=0.25):
                        if task._stop_event.is_set():
                            return True
                        now_mono = time.monotonic()
                        if now_mono - last_pause_refresh >= 1.0:
                            task.refresh_from_store()
                            last_pause_refresh = now_mono
                        if task._stop_event.is_set():
                            return True
                        if now_mono - last_pause_heartbeat >= max(
                            2.0, BATCH_TASK_LEASE_SECONDS / 3
                        ):
                            task.heartbeat()
                            last_pause_heartbeat = now_mono
                    return task._stop_event.is_set()

                if effective_concurrency <= 1:
                    for idx, row in enumerate(task.items, start=1):
                        task.refresh_from_store()
                        if task._stop_event.is_set():
                            break
                        if _wait_if_paused():
                            break
                        with task._lock:
                            task.current = idx
                        task.heartbeat()
                        outcome = _execute_item(idx, row)
                        _record_result(idx, *outcome)
                        if task.delay_sec > 0 and task._stop_event.wait(task.delay_sec):
                            break
                else:
                    def _paced_worker(item_idx: int, row: dict[str, Any]):
                        if task._stop_event.is_set() or _wait_if_paused():
                            return None
                        if task.delay_sec > 0:
                            with pace_lock:
                                now_m = time.monotonic()
                                wait_for = next_dispatch_mono[0] - now_m
                                target_m = max(now_m, next_dispatch_mono[0])
                                next_dispatch_mono[0] = target_m + task.delay_sec
                            if wait_for > 0 and task._stop_event.wait(wait_for):
                                return None
                        if task._stop_event.is_set():
                            return None
                        return _execute_item(item_idx, row)

                    # Bounded sliding window: avoids queuing all 100k items in memory
                    # and makes pause/stop responsive immediately.
                    max_in_flight = effective_concurrency * 2
                    item_iter = iter(enumerate(task.items, start=1))
                    in_flight: dict[Any, int] = {}
                    exhausted = False
                    stopped = False
                    with ThreadPoolExecutor(
                        max_workers=effective_concurrency,
                        thread_name_prefix=f"batch-{task.task_id}",
                    ) as pool:
                        while (not exhausted or in_flight) and not stopped:
                            while not exhausted and len(in_flight) < max_in_flight:
                                task.refresh_from_store()
                                if task._stop_event.is_set() or _wait_if_paused():
                                    stopped = True
                                    break
                                try:
                                    idx, row = next(item_iter)
                                except StopIteration:
                                    exhausted = True
                                    break
                                in_flight[pool.submit(_paced_worker, idx, row)] = idx
                            if stopped:
                                for fut in in_flight:
                                    fut.cancel()
                                break
                            if not in_flight:
                                break
                            done, _ = wait(
                                list(in_flight.keys()),
                                timeout=0.25,
                                return_when=FIRST_COMPLETED,
                            )
                            if not done:
                                task.refresh_from_store()
                                if task._stop_event.is_set():
                                    for fut in list(in_flight):
                                        if fut.done():
                                            in_flight.pop(fut, None)
                                            if not fut.cancelled():
                                                with suppress(Exception):
                                                    outcome = fut.result()
                                                    if outcome is not None:
                                                        _record_result(None, *outcome)
                                        else:
                                            fut.cancel()
                                    break
                                continue
                            for fut in done:
                                in_flight.pop(fut, None)
                                if fut.cancelled():
                                    continue
                                outcome = fut.result()
                                if outcome is None:
                                    continue
                                _record_result(None, *outcome)
                task.refresh_from_store()
            except Exception as global_err:
                self._finalize_task(task, api_meta, f"批处理工作线程异常中断: {global_err!s}")
                return
            finally:
                task._lease_stop_event.set()
            self._finalize_task(task, api_meta)

    def _lease_heartbeat_loop(self, task: BatchTask) -> None:
        interval = max(1.0, BATCH_TASK_LEASE_SECONDS / 3)
        consecutive_errors = 0
        while not task._lease_stop_event.wait(interval):
            if task._stop_event.is_set():
                return
            try:
                renewed = task.heartbeat()
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                print(f"[WARN] batch heartbeat transient failure ({consecutive_errors}): {exc}")
                if consecutive_errors < 3:
                    continue
                renewed = False
            if not renewed:
                # A different process may have cancelled or taken over the
                # lease.  The current worker must stop at the next safe
                # polling point instead of publishing a second terminal state.
                with task._lock:
                    task.status = "UNKNOWN"
                task._stop_event.set()
                task._pause_event.set()
                return


cleanup_orphan_task_results()
task_runner = TaskRunner()
