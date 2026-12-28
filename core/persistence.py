"""统一的本地持久化入口。

当前实现提供 SQLite 适配器。业务模块只应依赖本模块的数据库连接和路径
解析，不应各自创建独立的 SQLite 文件。未来迁移 PostgreSQL 时，替换本模块
的适配器即可，业务层不需要感知连接驱动。
"""

from __future__ import annotations

import os
import json
import hashlib
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from .namespace import (
    CANONICAL_DATABASE_FILENAME,
    get_env,
)
from .db_backend import (
    DbIntegrityError,
    PostgresConnection,
    acquire_tx_lock,
    is_postgres_url,
    normalize_postgres_url,
    open_postgres_connection,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STORAGE_DIR = PROJECT_ROOT / "storage"
DEFAULT_DATABASE_PATH = DEFAULT_STORAGE_DIR / CANONICAL_DATABASE_FILENAME
DATABASE_URL_ENV = "NOVA_STUDIO_DATABASE_URL"
SQLITE_PATH_ENV = "NOVA_STUDIO_SQLITE_PATH"
SQLITE_BUSY_TIMEOUT_MS = 5_000
SQLITE_JOURNAL_MODE_RETRIES = 20
SQLITE_JOURNAL_MODE_RETRY_DELAY_SECONDS = 0.1
BATCH_TASK_LEASE_SECONDS = 60
SYNC_JOB_LEASE_SECONDS = 60
MAX_TASK_EVENTS = 2_000
BATCH_TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
SYNC_TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "UNKNOWN"})

_initialization_lock = threading.Lock()
_initialized_paths: dict[str, tuple[int, int, int] | None] = {}


class PersistenceConfigurationError(ValueError):
    """持久化配置无法安全解析。"""


class MetadataQuotaExceeded(ValueError):
    """SQLite 元数据作用域配额已达到上限。"""


def _normalize_guideline_instruction(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(normalized.split()).casefold()


def database_path(database_url: str | None = None) -> str:
    """Resolve the current database target (SQLite local path or normalized PostgreSQL DSN)."""
    raw = (
        database_url
        if database_url is not None
        else get_env("DATABASE_URL") or get_env("SQLITE_PATH")
    )
    if raw is None or not str(raw).strip():
        return str(DEFAULT_DATABASE_PATH.resolve())

    value = str(raw).strip()
    if is_postgres_url(value):
        return normalize_postgres_url(value)
    if value.startswith("sqlite:///"):
        value = value[len("sqlite:///") :]
    elif "://" in value:
        raise PersistenceConfigurationError(
            "不支持的数据库协议；请使用 SQLite (sqlite:/// 或文件路径) 或 PostgreSQL (postgresql://)"
        )

    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return str(path.resolve())


def database_target(database_url: str | None = None) -> str:
    """Alias for database_path emphasizing multi-backend (SQLite / PostgreSQL) targets."""
    return database_path(database_url)


def _secure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        # Windows and some mounted filesystems do not support chmod. The
        # deployment check must reject insecure mounts where mode enforcement
        # is required; this adapter remains portable for local development.
        pass


def _secure_file(path: Path) -> None:
    try:
        mode = os.stat(path).st_mode & 0o777
        os.chmod(path, mode & 0o600)
    except OSError:
        pass


def _connection(path: str, *, configure_wal: bool = False) -> Any:
    if is_postgres_url(path):
        return open_postgres_connection(path)
    target = Path(path)
    if configure_wal:
        _secure_directory(target.parent)
    connection = sqlite3.connect(
        str(target),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    connection.execute("PRAGMA foreign_keys = ON")
    if configure_wal:
        # WAL lets readers continue while a writer commits. It is appropriate for
        # the supported single-host local-disk deployment; PostgreSQL is required
        # when the database file must be shared across hosts.
        journal_mode_error: sqlite3.OperationalError | None = None
        for attempt in range(SQLITE_JOURNAL_MODE_RETRIES):
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                journal_mode_error = None
                break
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message or attempt == SQLITE_JOURNAL_MODE_RETRIES - 1:
                    raise
                journal_mode_error = exc
                time.sleep(SQLITE_JOURNAL_MODE_RETRY_DELAY_SECONDS)
        if journal_mode_error is not None:
            raise journal_mode_error
    # Task reservations, idempotency rows and audit facts must survive a
    # process or host power loss as far as SQLite can guarantee on the local
    # filesystem.  NORMAL is faster but can lose the newest WAL commits after
    # an OS crash, which can reopen a side-effecting idempotency key.
    connection.execute("PRAGMA synchronous = FULL")
    return connection


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    operation_kind TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    task_id TEXT NOT NULL,
    api_id TEXT NOT NULL DEFAULT '',
    total INTEGER NOT NULL DEFAULT 0,
    delay_sec REAL NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'RESERVED',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_heartbeat REAL,
    started_at REAL,
    finished_at REAL,
    lease_until REAL,
    worker_id TEXT,
    last_error TEXT,
    result_location TEXT,
    PRIMARY KEY (
        issuer,
        tenant_id,
        owner_subject,
        operation_kind,
        idempotency_key
    )
);

CREATE INDEX IF NOT EXISTS idx_idempotency_created_at
    ON idempotency_keys(created_at);

CREATE INDEX IF NOT EXISTS idx_idempotency_task_id
    ON idempotency_keys(task_id);

CREATE TABLE IF NOT EXISTS batch_tasks (
    task_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    api_id TEXT NOT NULL,
    status TEXT NOT NULL,
    current_index INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 0,
    request_hash TEXT,
    items_json TEXT,
    environment_id TEXT,
    delay_sec REAL,
    worker_id TEXT,
    lease_until REAL,
    last_heartbeat REAL,
    attempt INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    result_location TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_batch_tasks_owner_created
    ON batch_tasks(owner_subject, created_at);

CREATE INDEX IF NOT EXISTS idx_batch_tasks_status_lease
    ON batch_tasks(status, lease_until);

CREATE INDEX IF NOT EXISTS idx_batch_tasks_updated_at
    ON batch_tasks(updated_at);

CREATE TABLE IF NOT EXISTS task_events (
    task_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, sequence),
    FOREIGN KEY (task_id) REFERENCES batch_tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS batch_task_items (
    task_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    result_sha256 TEXT NOT NULL,
    byte_offset INTEGER NOT NULL,
    byte_length INTEGER NOT NULL,
    result_uri TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_batch_task_items_status
    ON batch_task_items(task_id, status, sequence);

CREATE TABLE IF NOT EXISTS sync_jobs (
    task_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    idempotency_key TEXT,
    worker_id TEXT,
    lease_until REAL,
    last_heartbeat REAL,
    attempt INTEGER NOT NULL DEFAULT 0,
    progress_json TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    error_message TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_kind_status
    ON sync_jobs(kind, status, created_at);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_idempotency
    ON sync_jobs(kind, owner_subject, idempotency_key);

CREATE TABLE IF NOT EXISTS batch_task_tombstones (
    task_id TEXT PRIMARY KEY,
    deleted_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    setting_key TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    value_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (setting_key, issuer, tenant_id)
);

CREATE INDEX IF NOT EXISTS idx_app_settings_scope
    ON app_settings(issuer, tenant_id, updated_at);

CREATE TABLE IF NOT EXISTS web_request_leases (
    lease_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_web_leases_expiry ON web_request_leases(expires_at);
CREATE INDEX IF NOT EXISTS idx_web_leases_scope ON web_request_leases(issuer, tenant_id);

CREATE TABLE IF NOT EXISTS web_request_rates (
    scope_type TEXT NOT NULL,
    issuer TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    request_count INTEGER NOT NULL,
    PRIMARY KEY (scope_type, issuer, tenant_id, owner_subject, window_start)
);
CREATE INDEX IF NOT EXISTS idx_web_rates_window ON web_request_rates(window_start);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    actor_subject TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT,
    outcome TEXT NOT NULL,
    metadata_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_events_scope_created
    ON audit_events(tenant_id, actor_subject, created_at);

CREATE TABLE IF NOT EXISTS orchestration_events (
    event_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    caller_bot_id TEXT NOT NULL DEFAULT '',
    target_bot_id TEXT NOT NULL DEFAULT '',
    record_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orchestration_events_scope_created
    ON orchestration_events(issuer, tenant_id, owner_subject, created_at);

CREATE INDEX IF NOT EXISTS idx_orchestration_events_edge
    ON orchestration_events(caller_bot_id, target_bot_id, created_at);

CREATE TABLE IF NOT EXISTS bots (
    bot_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT,
    visibility TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_memories (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    memory_key TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (
        bot_id, issuer, tenant_id, owner_subject, memory_key
    ),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_session_summaries (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, issuer, tenant_id, owner_subject),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_guidelines (
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    guideline_id TEXT NOT NULL,
    instruction TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (
        bot_id, issuer, tenant_id, owner_subject, guideline_id
    ),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_script_skills (
    skill_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    version TEXT,
    definition_json TEXT NOT NULL,
    code_uri TEXT,
    code_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (bot_id, issuer, tenant_id, owner_subject, name),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_script_skill_versions (
    bot_id TEXT NOT NULL, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
    definition_json TEXT NOT NULL, code_uri TEXT, code_sha256 TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY(bot_id,issuer,tenant_id,owner_subject,name,revision),
    FOREIGN KEY(bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

-- Highest revision a deleted script name reached. A recreated script continues
-- above it, so an editor or debugger holding an old revision cannot match.
CREATE TABLE IF NOT EXISTS bot_script_skill_revision_floors (
    bot_id TEXT NOT NULL, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(bot_id,issuer,tenant_id,owner_subject,name),
    FOREIGN KEY(bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_sessions (
    session_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_messages (
    message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (session_id, sequence),
    FOREIGN KEY (session_id) REFERENCES conversation_sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bot_memories_scope
    ON bot_memories(bot_id, issuer, tenant_id, owner_subject, updated_at);

CREATE INDEX IF NOT EXISTS idx_bot_script_skills_scope
    ON bot_script_skills(bot_id, issuer, tenant_id, owner_subject, updated_at);

CREATE INDEX IF NOT EXISTS idx_conversation_messages_session
    ON conversation_messages(session_id, sequence);

CREATE TABLE IF NOT EXISTS bot_files (
    file_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    blob_uri TEXT NOT NULL,
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    content_type TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_file_reservations (
    reservation_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bot_file_reservations_scope
    ON bot_file_reservations(bot_id, issuer, tenant_id, owner_subject, created_at);

CREATE TABLE IF NOT EXISTS rag_documents (
    document_key TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    blob_uri TEXT,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (document_id, bot_id, issuer, tenant_id, owner_subject),
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rag_chunks (
    document_key TEXT NOT NULL,
    document_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (document_key, chunk_index),
    FOREIGN KEY (document_key) REFERENCES rag_documents(document_key) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS shared_knowledge_bases (
    kb_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'shared',
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shared_kb_scope
    ON shared_knowledge_bases(issuer, tenant_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS shared_kb_documents (
    document_key TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    kb_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    blob_uri TEXT,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (document_id, kb_id, issuer, tenant_id, owner_subject),
    FOREIGN KEY (kb_id) REFERENCES shared_knowledge_bases(kb_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS shared_kb_chunks (
    document_key TEXT NOT NULL,
    document_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (document_key, chunk_index),
    FOREIGN KEY (document_key) REFERENCES shared_kb_documents(document_key) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_shared_kb_links (
    bot_id TEXT NOT NULL,
    kb_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, kb_id, issuer, tenant_id, owner_subject),
    FOREIGN KEY (kb_id) REFERENCES shared_knowledge_bases(kb_id) ON DELETE CASCADE,
    FOREIGN KEY (bot_id) REFERENCES bots(bot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS durable_approvals (
    approval_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    kind TEXT NOT NULL DEFAULT 'cloud_api',
    status TEXT NOT NULL DEFAULT 'PENDING',
    api_path TEXT NOT NULL DEFAULT '',
    api_id TEXT NOT NULL DEFAULT '',
    canonical_action TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    action_digest TEXT NOT NULL DEFAULT '',
    environment_id TEXT NOT NULL DEFAULT '',
    warning TEXT NOT NULL DEFAULT '',
    target_summary TEXT NOT NULL DEFAULT '',
    original_prompt TEXT NOT NULL DEFAULT '',
    context_summary TEXT NOT NULL DEFAULT '',
    decision TEXT,
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at REAL,
    resumed_run_id TEXT,
    execution_result_json TEXT,
    created_at REAL NOT NULL,
    expires_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_durable_approvals_scope
    ON durable_approvals(bot_id, issuer, tenant_id, owner_subject, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_issuer_tenant_created
    ON audit_events(issuer, tenant_id, created_at);

CREATE INDEX IF NOT EXISTS idx_audit_events_created_at
    ON audit_events(created_at);

CREATE TABLE IF NOT EXISTS workbench_presets (
    preset_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    service_id TEXT NOT NULL,
    api_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    request_options_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workbench_presets_scope
    ON workbench_presets(issuer, tenant_id, service_id, api_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS workbench_variables (
    var_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    scope_type TEXT NOT NULL DEFAULT 'env',
    service_id TEXT NOT NULL DEFAULT '',
    env_id TEXT NOT NULL DEFAULT '',
    var_key TEXT NOT NULL,
    var_value TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_workbench_variables_unique
    ON workbench_variables(issuer, tenant_id, scope_type, service_id, env_id, var_key);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_scope_created
    ON sync_jobs(kind, issuer, tenant_id, owner_subject, created_at);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_status_lease
    ON sync_jobs(status, lease_until);

CREATE INDEX IF NOT EXISTS idx_batch_task_tombstones_deleted_at
    ON batch_task_tombstones(deleted_at);

CREATE INDEX IF NOT EXISTS idx_durable_approvals_status_updated
    ON durable_approvals(status, updated_at);

CREATE TABLE IF NOT EXISTS api_keys (
    key_id TEXT PRIMARY KEY,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL,
    roles_json TEXT NOT NULL DEFAULT '[]',
    scopes_json TEXT NOT NULL DEFAULT '[]',
    rate_limit_rpm INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL,
    last_used_at REAL,
    revoked_at REAL
);

CREATE INDEX IF NOT EXISTS idx_api_keys_scope_owner
    ON api_keys(issuer, tenant_id, owner_subject, created_at DESC);

CREATE TABLE IF NOT EXISTS api_rate_limits (
    bucket_key TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_key, window_start)
);

CREATE INDEX IF NOT EXISTS idx_api_rate_limits_window
    ON api_rate_limits(window_start);

CREATE TABLE IF NOT EXISTS bot_secure_secrets (
    secret_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    bot_id TEXT NOT NULL,
    field_name TEXT NOT NULL,
    key_id TEXT NOT NULL,
    ciphertext BLOB NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (issuer, tenant_id, owner_subject, bot_id, field_name)
);

CREATE INDEX IF NOT EXISTS idx_bot_secure_secrets_scope
    ON bot_secure_secrets(issuer, tenant_id, owner_subject, bot_id);
"""


def _json_load_object(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _rag_document_key(
    document_id: str,
    *,
    bot_id: str,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "",
) -> str:
    """Return the stable internal key for one scoped logical document ID."""
    identity = "\0".join(
        (
            str(bot_id),
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or ""),
            str(document_id),
        )
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _json_load_value(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


_AUDIT_SENSITIVE_KEY_PARTS = (
    "secret",
    "password",
    "api_key",
    "usersig",
    "authorization",
    "private_key",
    "access_key",
)
_AUDIT_SENSITIVE_TOKEN_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer_token",
    }
)


def _strip_bot_definition_secrets(value: Any) -> Any:
    """Deep-copy a BOT definition while stripping secret values without truncating text."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if key == "model_override" and isinstance(raw_value, Mapping):
                cleaned_override: dict[str, Any] = {}
                for ov_key, ov_val in raw_value.items():
                    ov_name = str(ov_key)
                    lowered = ov_name.lower().replace("-", "_")
                    if (
                        any(part in lowered for part in _AUDIT_SENSITIVE_KEY_PARTS)
                        or lowered in _AUDIT_SENSITIVE_TOKEN_KEYS
                        or lowered.endswith("_token")
                    ):
                        continue
                    cleaned_override[ov_name] = _strip_bot_definition_secrets(ov_val)
                result[key] = cleaned_override
            else:
                result[key] = _strip_bot_definition_secrets(raw_value)
        return result
    if isinstance(value, (list, tuple)):
        return [_strip_bot_definition_secrets(item) for item in value]
    return value


def _sanitize_audit_metadata(value: Any, *, depth: int = 0) -> Any:
    """Keep audit metadata useful without turning it into a secret sink."""
    if depth > 3:
        return "[truncated]"
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, raw_value in list(value.items())[:50]:
            key = str(raw_key)[:128]
            lowered = key.lower().replace("-", "_")
            if (
                any(part in lowered for part in _AUDIT_SENSITIVE_KEY_PARTS)
                or lowered in _AUDIT_SENSITIVE_TOKEN_KEYS
                or lowered.endswith("_token")
            ):
                result[key] = "[redacted]"
            else:
                result[key] = _sanitize_audit_metadata(raw_value, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [
            _sanitize_audit_metadata(item, depth=depth + 1)
            for item in list(value)[:50]
        ]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    from core.agent.secret_redaction import redact_secrets

    return redact_secrets(str(value))[:512]



class SqliteBotMetadataStore:
    """SQLite-first runtime adapter for BOT, conversation and RAG metadata.

    The adapter deliberately keeps large bodies in the local file layer:
    conversation metadata, RAG chunks, ownership facts, status fields and
    integrity references live in SQLite, while uploaded documents and skill
    source code remain addressed through ``blob_uri``/``code_uri``.
    """

    def __init__(self, path: str | None = None):
        self.path = database_path(path)

    def _open(self) -> sqlite3.Connection:
        return open_database(self.path)

    @staticmethod
    def _rag_document_key(
        document_id: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> str:
        return _rag_document_key(
            document_id,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    @staticmethod
    def _scope(
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
    ) -> tuple[str, str, str]:
        return (
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or ""),
        )

    @staticmethod
    def session_id(
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> str:
        identity = "\0".join(
            (str(bot_id), str(issuer), str(tenant_id), str(owner_subject))
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _encode(value: Any) -> str:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )

    @staticmethod
    def _decode_message(row: sqlite3.Row) -> dict[str, Any]:
        message = {
            "id": str(row["message_id"]),
            "role": str(row["role"]),
            "content": str(row["content"]),
            "timestamp": str(row["created_at"]),
        }
        metadata = _json_load_object(row["metadata_json"])
        message["metadata"] = metadata
        return message

    @staticmethod
    def _decode_document(
        row: sqlite3.Row,
        *,
        chunks_count: int | None = None,
    ) -> dict[str, Any]:
        metadata = _json_load_object(row["metadata_json"])
        document = dict(metadata)
        status_str = str(row["status"] or "").upper()
        if status_str == "INDEXING":
            index_status = "indexing"
        elif status_str == "FAILED":
            index_status = "failed"
        else:
            index_status = "ready"
        document["id"] = str(row["document_id"])
        document["name"] = str(row["name"])
        document["enabled"] = status_str == "ENABLED"
        document["index_status"] = index_status
        document["error_message"] = str(metadata.get("error_message") or "")
        document["version"] = int(row["version"] or 1)
        document["created_at"] = str(row["created_at"])
        document["updated_at"] = str(row["updated_at"])
        if row["blob_uri"]:
            document["blob_uri"] = str(row["blob_uri"])
        if chunks_count is not None:
            document["chunks_count"] = int(chunks_count)
        return document

    @staticmethod
    def _decode_chunk(row: sqlite3.Row) -> dict[str, Any]:
        metadata = _json_load_object(row["metadata_json"])
        tokens = metadata.get("tokens")
        if not isinstance(tokens, list):
            tokens = []
        content = str(row["content"])
        title = str(metadata.get("title") or row["name"])
        return {
            "chunk_id": str(
                metadata.get("chunk_id")
                or f"{row['document_id']}_c{row['chunk_index']}"
            ),
            "doc_id": str(row["document_id"]),
            "doc_name": str(metadata.get("doc_name") or row["name"]),
            "index": int(row["chunk_index"]),
            "title": title,
            "content": content,
            "tokens": tokens,
            "token_count": int(metadata.get("token_count") or len(tokens)),
            "enabled": metadata.get("enabled") is not False,
            **(
                {"source_type": str(metadata["source_type"])}
                if metadata.get("source_type")
                else {}
            ),
            **(
                {"negative_questions": list(metadata["negative_questions"])}
                if isinstance(metadata.get("negative_questions"), list) and metadata.get("negative_questions")
                else {}
            ),
            **(
                {
                    "embedding_b64": str(metadata["embedding_b64"]),
                    "embedding_model": str(metadata.get("embedding_model") or ""),
                    "embedding_dim": int(metadata.get("embedding_dim") or 0),
                }
                if metadata.get("embedding_b64")
                else {}
            ),
        }

    @staticmethod
    def _decode_guideline(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["guideline_id"]),
            "instruction": str(row["instruction"]),
            "reason": str(row["reason"] or ""),
            "created_at": str(row["created_at"]),
        }

    def list_guidelines(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT guideline_id, instruction, reason, created_at
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY created_at ASC, guideline_id ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return self._decode_guidelines(rows)
        finally:
            connection.close()

    @classmethod
    def _decode_guidelines(cls, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            instruction_key = _normalize_guideline_instruction(row["instruction"])
            if instruction_key in seen:
                continue
            seen.add(instruction_key)
            result.append(cls._decode_guideline(row))
        return result

    def insert_guideline(
        self,
        *,
        bot_id: str,
        guideline: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        max_scope_items: int | None = None,
    ) -> bool:
        guideline_id = str(guideline.get("id") or "").strip()
        instruction = str(guideline.get("instruction") or "").strip()
        if not guideline_id or not instruction:
            raise ValueError("准则 ID 和 instruction 不能为空")
        created_at = str(
            guideline.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing_rows = connection.execute(
                """
                SELECT guideline_id, instruction
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY created_at ASC, guideline_id ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            instruction_key = _normalize_guideline_instruction(instruction)
            unique_keys: set[str] = set()
            duplicate_ids: list[str] = []
            for row in existing_rows:
                row_key = _normalize_guideline_instruction(row["instruction"])
                if row_key in unique_keys:
                    duplicate_ids.append(str(row["guideline_id"]))
                    continue
                unique_keys.add(row_key)
            if duplicate_ids:
                placeholders = ", ".join("?" for _ in duplicate_ids)
                connection.execute(
                    f"""
                    DELETE FROM bot_guidelines
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                      AND owner_subject = ? AND guideline_id IN ({placeholders})
                    """,
                    (
                        str(bot_id),
                        issuer,
                        tenant_id,
                        owner_subject,
                        *duplicate_ids,
                    ),
                )
            if instruction_key in unique_keys:
                connection.commit()
                return False
            if max_scope_items is not None and len(unique_keys) >= max_scope_items:
                raise MetadataQuotaExceeded("元数据作用域配额已达到上限")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO bot_guidelines (
                    bot_id, issuer, tenant_id, owner_subject, guideline_id,
                    instruction, reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    guideline_id,
                    instruction,
                    str(guideline.get("reason") or "").strip(),
                    created_at,
                    created_at,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_guideline(
        self,
        bot_id: str,
        guideline_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id = ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def update_guideline(
        self,
        bot_id: str,
        guideline_id: str,
        instruction: str,
        reason: str,
        *,
        expected_instruction: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                """
                SELECT instruction, created_at
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id = ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            ).fetchone()
            if current is None:
                connection.commit()
                return False
            if (
                expected_instruction is not None
                and str(current["instruction"]) != expected_instruction
            ):
                raise ValueError("行为准则已变更，请重新读取后替换")
            target_key = _normalize_guideline_instruction(instruction)
            siblings = connection.execute(
                """
                SELECT instruction
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id <> ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            ).fetchall()
            if any(
                _normalize_guideline_instruction(row["instruction"]) == target_key
                for row in siblings
            ):
                raise ValueError("当前作用域已存在相同的行为准则")
            cursor = connection.execute(
                """
                UPDATE bot_guidelines
                SET instruction = ?, reason = ?, updated_at = ?
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND guideline_id = ?
                """,
                (
                    instruction,
                    reason,
                    datetime.now(timezone.utc).isoformat(),
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(guideline_id),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # BOT definitions
    # ------------------------------------------------------------------
    def get_bot(self, bot_id: str) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                "SELECT * FROM bots WHERE bot_id = ?",
                (str(bot_id),),
            ).fetchone()
            if row is None:
                return None
            definition = _json_load_object(row["definition_json"])
            definition["id"] = str(row["bot_id"])
            definition["visibility"] = str(row["visibility"])
            definition["owner_id"] = row["owner_subject"] or None
            definition["issuer"] = str(row["issuer"] or "")
            definition["tenant_id"] = str(row["tenant_id"] or "")
            definition["created_at"] = str(row["created_at"])
            definition["updated_at"] = str(row["updated_at"])
            guideline_owner = "" if row["visibility"] != "public" and row["owner_subject"] == "local" and not row["issuer"] and not row["tenant_id"] else str(row["owner_subject"] or "")
            guideline_rows = connection.execute(
                """
                SELECT guideline_id, instruction, reason, created_at
                FROM bot_guidelines
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY created_at ASC, guideline_id ASC
                """,
                (
                    str(row["bot_id"]),
                    str(row["issuer"] or ""),
                    str(row["tenant_id"] or ""),
                    guideline_owner,
                ),
            ).fetchall()
            definition["learned_guidelines"] = self._decode_guidelines(guideline_rows)
            return definition
        finally:
            connection.close()

    def list_bots(self) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                "SELECT * FROM bots ORDER BY updated_at DESC, bot_id ASC"
            ).fetchall()
            if not rows:
                return []
            bot_ids = sorted({str(row["bot_id"]) for row in rows})
            placeholders = ", ".join("?" for _ in bot_ids)
            guideline_map: dict[tuple[str, str, str, str], list[sqlite3.Row]] = {}
            all_guideline_rows = connection.execute(
                f"""
                SELECT bot_id, issuer, tenant_id, owner_subject,
                       guideline_id, instruction, reason, created_at
                FROM bot_guidelines
                WHERE bot_id IN ({placeholders})
                ORDER BY created_at ASC, guideline_id ASC
                """,
                tuple(bot_ids),
            ).fetchall()
            for g_row in all_guideline_rows:
                g_key = (
                    str(g_row["bot_id"]),
                    str(g_row["issuer"] or ""),
                    str(g_row["tenant_id"] or ""),
                    str(g_row["owner_subject"] or ""),
                )
                guideline_map.setdefault(g_key, []).append(g_row)

            result: list[dict[str, Any]] = []
            for row in rows:
                definition = _json_load_object(row["definition_json"])
                definition["id"] = str(row["bot_id"])
                definition["visibility"] = str(row["visibility"])
                definition["owner_id"] = row["owner_subject"] or None
                definition["issuer"] = str(row["issuer"] or "")
                definition["tenant_id"] = str(row["tenant_id"] or "")
                definition["created_at"] = str(row["created_at"])
                definition["updated_at"] = str(row["updated_at"])
                guideline_owner = (
                    ""
                    if row["visibility"] != "public"
                    and row["owner_subject"] == "local"
                    and not row["issuer"]
                    and not row["tenant_id"]
                    else str(row["owner_subject"] or "")
                )
                g_rows = guideline_map.get(
                    (
                        str(row["bot_id"]),
                        str(row["issuer"] or ""),
                        str(row["tenant_id"] or ""),
                        guideline_owner,
                    ),
                    [],
                )
                definition["learned_guidelines"] = self._decode_guidelines(g_rows)
                result.append(definition)
            return result
        finally:
            connection.close()

    def increment_bot_stats(self, bot_id: str, metrics: Mapping[str, Any]) -> None:
        """Atomically update counters without rewriting a stale BOT definition."""
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "bot_stats", str(bot_id))
            row = connection.execute(
                "SELECT definition_json FROM bots WHERE bot_id = ?",
                (str(bot_id),),
            ).fetchone()
            if row is not None:
                definition = _json_load_object(row["definition_json"])
                stats = definition.get("stats")
                if not isinstance(stats, dict):
                    stats = {}
                stats["total_runs"] = int(stats.get("total_runs") or 0) + 1
                stats["total_tokens"] = int(stats.get("total_tokens") or 0) + max(
                    0, int(metrics.get("total_tokens", 0))
                )
                stats["total_code_executions"] = int(
                    stats.get("total_code_executions") or 0
                ) + max(0, int(metrics.get("code_executions", 0)))
                stats["total_duration_seconds"] = round(
                    float(stats.get("total_duration_seconds") or 0.0)
                    + max(0.0, float(metrics.get("elapsed_seconds", 0.0))),
                    2,
                )
                definition["stats"] = stats
                connection.execute(
                    "UPDATE bots SET definition_json = ?, updated_at = ? WHERE bot_id = ?",
                    (
                        self._encode(definition),
                        datetime.now(timezone.utc).isoformat(),
                        str(bot_id),
                    ),
                )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def upsert_bot(self, record: Mapping[str, Any]) -> None:
        now = str(record.get("updated_at") or datetime.now(timezone.utc).isoformat())
        created = str(record.get("created_at") or now)
        definition = dict(_strip_bot_definition_secrets(record.get("definition") or {}))
        # Guidelines are a child table so independent processes can append or
        # remove one row without replacing the complete BOT definition.
        definition.pop("learned_guidelines", None)
        owner_subject = record.get("owner_subject")
        connection = self._open()
        try:
            connection.execute(
                """
                INSERT INTO bots (
                    bot_id, issuer, tenant_id, owner_subject, visibility,
                    definition_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id) DO UPDATE SET
                    issuer = excluded.issuer,
                    tenant_id = excluded.tenant_id,
                    owner_subject = excluded.owner_subject,
                    visibility = excluded.visibility,
                    definition_json = excluded.definition_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(record["bot_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    owner_subject,
                    str(record.get("visibility") or "private"),
                    self._encode(definition),
                    created,
                    now,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def insert_bot(
        self,
        record: Mapping[str, Any],
        *,
        max_scope_items: int | None = None,
    ) -> bool:
        """Insert a new BOT without allowing a concurrent creator to overwrite it."""
        now = str(record.get("updated_at") or datetime.now(timezone.utc).isoformat())
        created = str(record.get("created_at") or now)
        definition = dict(_strip_bot_definition_secrets(record.get("definition") or {}))
        definition.pop("learned_guidelines", None)
        owner_subject = record.get("owner_subject")
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if max_scope_items is not None:
                scope_owner = str(owner_subject or "")
                count = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM bots
                    WHERE issuer = ? AND tenant_id = ?
                      AND COALESCE(owner_subject, '') = ?
                      AND visibility <> 'public'
                      AND bot_id <> ?
                    """,
                    (
                        str(record.get("issuer") or ""),
                        str(record.get("tenant_id") or ""),
                        scope_owner,
                        str(record["bot_id"]),
                    ),
                ).fetchone()[0]
                if int(count) >= max_scope_items:
                    raise MetadataQuotaExceeded("BOT 作用域配额已达到上限")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO bots (
                    bot_id, issuer, tenant_id, owner_subject, visibility,
                    definition_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["bot_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    owner_subject,
                    str(record.get("visibility") or "private"),
                    self._encode(definition),
                    created,
                    now,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_bot(self, bot_id: str) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM bots WHERE bot_id = ?",
                (str(bot_id),),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Long-term memory and running summaries
    # ------------------------------------------------------------------
    def list_memories(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT memory_key, content, metadata_json, created_at, updated_at
                FROM bot_memories
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY updated_at DESC, memory_key ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                metadata = _json_load_object(row["metadata_json"])
                if metadata.get("_deleted") is True:
                    continue
                metadata["key"] = str(row["memory_key"])
                metadata["content"] = str(row["content"])
                metadata["created_at"] = str(row["created_at"])
                metadata["updated_at"] = str(row["updated_at"])
                result.append(metadata)
            return result
        finally:
            connection.close()

    def has_memory_scope(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        """Return whether SQLite has ever owned this scope.

        A deleted memory is represented by a tombstone.  Callers need this
        distinction so an old JSON snapshot is not imported again merely
        because the visible memory list is empty.
        """
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT 1
                FROM bot_memories
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                LIMIT 1
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            return row is not None
        finally:
            connection.close()

    def upsert_memory(
        self,
        *,
        bot_id: str,
        memory: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        max_scope_items: int | None = None,
    ) -> None:
        now = str(
            memory.get("updated_at")
            or memory.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        key = str(memory.get("key") or memory.get("name") or "")
        if not key:
            raise ValueError("memory key cannot be empty")
        content = str(memory.get("content") or "")
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if max_scope_items is not None:
                existing_rows = connection.execute(
                    """
                    SELECT memory_key, metadata_json
                    FROM bot_memories
                    WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                      AND owner_subject = ?
                    """,
                    (str(bot_id), issuer, tenant_id, owner_subject),
                ).fetchall()
                active_keys = {
                    str(row["memory_key"])
                    for row in existing_rows
                    if not _json_load_object(row["metadata_json"]).get("_deleted")
                }
                if key not in active_keys and len(active_keys) >= max_scope_items:
                    raise MetadataQuotaExceeded("记忆作用域配额已达到上限")
            connection.execute(
                """
                INSERT INTO bot_memories (
                    bot_id, issuer, tenant_id, owner_subject, memory_key,
                    content, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, issuer, tenant_id, owner_subject, memory_key)
                DO UPDATE SET
                    content = excluded.content,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    key,
                    content,
                    self._encode(dict(memory)),
                    str(memory.get("created_at") or now),
                    now,
                ),
            )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_memory(
        self,
        bot_id: str,
        key: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            now = datetime.now(timezone.utc).isoformat()
            cursor = connection.execute(
                """
                UPDATE bot_memories
                SET content = '', metadata_json = ?, updated_at = ?
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND memory_key = ?
                """,
                (
                    self._encode({"_deleted": True, "key": str(key)}),
                    now,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(key),
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def get_summary(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT summary_json
                FROM bot_session_summaries
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            if row is None:
                return None
            return _json_load_object(row["summary_json"])
        finally:
            connection.close()

    def upsert_summary(
        self,
        *,
        bot_id: str,
        summary: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        now = str(
            summary.get("updated_at")
            or datetime.now(timezone.utc).isoformat()
        )
        connection = self._open()
        try:
            connection.execute(
                """
                INSERT INTO bot_session_summaries (
                    bot_id, issuer, tenant_id, owner_subject,
                    summary_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, issuer, tenant_id, owner_subject)
                DO UPDATE SET
                    summary_json = excluded.summary_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    self._encode(dict(summary)),
                    now,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def clear_summary(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        # Keep an explicit cleared row so an empty summary is distinguishable
        # from a summary that has never been created.
        self.upsert_summary(
            bot_id=bot_id,
            summary={"summary": "", "_cleared": True},
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    # ------------------------------------------------------------------
    # Skill metadata; source code stays in the Blob/file layer.
    # ------------------------------------------------------------------
    def list_script_skills(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM bot_script_skills
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                ORDER BY name ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                metadata = _json_load_object(row["definition_json"])
                metadata.update(
                    {
                        "name": str(row["name"]),
                        "version": row["version"] or "",
                        "code_uri": row["code_uri"],
                        "code_sha256": row["code_sha256"],
                        "created_at": str(row["created_at"]),
                        "updated_at": str(row["updated_at"]),
                    }
                )
                result.append(metadata)
            return result
        finally:
            connection.close()

    def get_script_skill(
        self,
        bot_id: str,
        name: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT *
                FROM bot_script_skills
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND name = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject, str(name)),
            ).fetchone()
            if row is None:
                return None
            metadata = _json_load_object(row["definition_json"])
            metadata.update(
                {
                    "name": str(row["name"]),
                    "version": row["version"] or "",
                    "code_uri": row["code_uri"],
                    "code_sha256": row["code_sha256"],
                    "created_at": str(row["created_at"]),
                    "updated_at": str(row["updated_at"]),
                }
            )
            return metadata
        finally:
            connection.close()

    def upsert_script_skill(
        self,
        *,
        bot_id: str,
        skill: Mapping[str, Any],
        code_uri: str | None,
        code_sha256: str | None,
        expected_revision: int | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> int:
        name = str(skill.get("name") or "")
        if not name:
            raise ValueError("skill name cannot be empty")
        now = str(
            skill.get("updated_at")
            or skill.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        skill_id = hashlib.sha256(
            f"{bot_id}\0{issuer}\0{tenant_id}\0{owner_subject}\0{name}".encode(
                "utf-8"
            )
        ).hexdigest()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            identity = (str(bot_id), issuer, tenant_id, owner_subject, name)
            previous = connection.execute(
                "SELECT * FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()
            revision = int(_json_load_object(previous["definition_json"]).get("revision") or 1) if previous else 0
            if expected_revision is not None and revision != expected_revision:
                from core.extensions.store import ExtensionConflict
                raise ExtensionConflict("技能已变更，请重新载入后保存")
            if previous:
                next_revision = revision + 1
            else:
                floor = connection.execute(
                    "SELECT revision FROM bot_script_skill_revision_floors WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                    identity,
                ).fetchone()
                next_revision = (int(floor[0]) if floor else 0) + 1
            retained = int(connection.execute(
                "SELECT COUNT(*) FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()[0])
            if retained >= 100:
                raise ValueError("每个脚本技能最多保留 100 个版本，请先归档")
            if previous:
                connection.execute(
                    "INSERT OR IGNORE INTO bot_script_skill_versions(bot_id,issuer,tenant_id,owner_subject,name,revision,"
                    "definition_json,code_uri,code_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*identity, revision, previous["definition_json"], previous["code_uri"], previous["code_sha256"], previous["updated_at"]),
                )
            definition = {**dict(skill), "revision": next_revision}
            connection.execute(
                """
                INSERT INTO bot_script_skills (
                    skill_id, bot_id, issuer, tenant_id, owner_subject,
                    name, version, definition_json, code_uri, code_sha256,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bot_id, issuer, tenant_id, owner_subject, name)
                DO UPDATE SET
                    version = excluded.version,
                    definition_json = excluded.definition_json,
                    code_uri = excluded.code_uri,
                    code_sha256 = excluded.code_sha256,
                    updated_at = excluded.updated_at
                """,
                (
                    skill_id,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    name,
                    str(skill.get("version") or ""),
                    self._encode(definition),
                    code_uri,
                    code_sha256,
                    str(skill.get("created_at") or now),
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO bot_script_skill_versions(bot_id,issuer,tenant_id,owner_subject,name,revision,"
                "definition_json,code_uri,code_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (*identity, next_revision, self._encode(definition), code_uri, code_sha256, now),
            )
            connection.commit()
            return next_revision
        finally:
            connection.close()

    def list_script_skill_versions(self, bot_id: str, name: str, *, issuer: str = "", tenant_id: str = "", owner_subject: str = "") -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                "SELECT * FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=? ORDER BY revision DESC",
                (str(bot_id), issuer, tenant_id, owner_subject, name),
            ).fetchall()
            if not rows:
                # Pre-versioning scripts already have a current immutable
                # source. Expose that baseline without mutating on a GET.
                row = connection.execute(
                    "SELECT * FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                    (str(bot_id), issuer, tenant_id, owner_subject, name),
                ).fetchone()
                if row is not None:
                    definition = _json_load_object(row["definition_json"])
                    return [{**definition, "code_uri": row["code_uri"], "code_sha256": row["code_sha256"],
                             "revision": int(definition.get("revision") or 1)}]
            return [{**_json_load_object(row["definition_json"]), "code_uri": row["code_uri"], "code_sha256": row["code_sha256"], "revision": row["revision"]} for row in rows]
        finally:
            connection.close()

    def archive_script_skill_version(self, bot_id: str, name: str, revision: int, *,
                              issuer: str = "", tenant_id: str = "", owner_subject: str = "") -> str | None:
        connection = self._open()
        identity = (str(bot_id), issuer, tenant_id, owner_subject, name)
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT definition_json FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()
            if current is None:
                raise ValueError("技能不存在")
            if int(_json_load_object(current[0]).get("revision") or 1) == revision:
                raise ValueError("不能归档当前技能版本")
            row = connection.execute(
                "SELECT code_sha256 FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=? AND revision=?",
                (*identity, revision),
            ).fetchone()
            if row is None:
                raise ValueError("技能历史版本不存在")
            connection.execute(
                "DELETE FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=? AND revision=?",
                (*identity, revision),
            )
            connection.commit()
            return row[0]
        finally:
            connection.close()

    def delete_script_skill(
        self,
        bot_id: str,
        name: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        identity = (str(bot_id), issuer, tenant_id, owner_subject, str(name))
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT definition_json FROM bot_script_skills WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                identity,
            ).fetchone()
            if current is not None:
                retained = connection.execute(
                    "SELECT COALESCE(MAX(revision), 0) FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                    identity,
                ).fetchone()[0]
                latest = max(int(_json_load_object(current[0]).get("revision") or 1), int(retained or 0))
                connection.execute(
                    "INSERT INTO bot_script_skill_revision_floors(bot_id,issuer,tenant_id,owner_subject,name,revision) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(bot_id,issuer,tenant_id,owner_subject,name) "
                    "DO UPDATE SET revision=CASE WHEN bot_script_skill_revision_floors.revision >= excluded.revision THEN bot_script_skill_revision_floors.revision ELSE excluded.revision END",
                    (*identity, latest),
                )
            cursor = connection.execute(
                """
                DELETE FROM bot_script_skills
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND name = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject, str(name)),
            )
            connection.execute(
                "DELETE FROM bot_script_skill_versions WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? AND name=?",
                (str(bot_id), issuer, tenant_id, owner_subject, str(name)),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Conversation history
    # ------------------------------------------------------------------
    def _ensure_session(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        bot_id: str,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO conversation_sessions (
                session_id, bot_id, issuer, tenant_id, owner_subject,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (
                session_id,
                str(bot_id),
                issuer,
                tenant_id,
                owner_subject,
                now,
                now,
            ),
        )

    def append_message(
        self,
        *,
        bot_id: str,
        message: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> int:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        now = str(message.get("timestamp") or datetime.now(timezone.utc).isoformat())
        message_id = str(message.get("id") or uuid.uuid4().hex)
        metadata = dict(message.get("metadata") or {})
        metadata.update(
            {
                key: value
                for key, value in message.items()
                if key not in {"id", "role", "content", "timestamp", "metadata"}
            }
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "conversation_messages", str(session_id))
            self._ensure_session(
                connection,
                session_id=session_id,
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                now=now,
            )
            row = connection.execute(
                """
                SELECT COALESCE(MAX(sequence), -1) + 1
                FROM conversation_messages
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            sequence = int(row[0])
            connection.execute(
                """
                INSERT INTO conversation_messages (
                    message_id, session_id, sequence, role, content,
                    metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    session_id,
                    sequence,
                    str(message.get("role") or "assistant"),
                    str(message.get("content") or ""),
                    self._encode(metadata),
                    now,
                ),
            )
            connection.commit()
            return sequence
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def replace_conversation(
        self,
        *,
        session_id: str,
        bot_id: str,
        messages: list[Mapping[str, Any]],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "conversation_messages", str(session_id))
            self._ensure_session(
                connection,
                session_id=session_id,
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                now=now,
            )
            connection.execute(
                "DELETE FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            )
            for sequence, message in enumerate(messages):
                message_id = str(
                    message.get("id")
                    or hashlib.sha256(
                        f"{session_id}:{sequence}".encode("utf-8")
                    ).hexdigest()[:32]
                )
                created_at = str(message.get("timestamp") or now)
                metadata = dict(message.get("metadata") or {})
                metadata.update(
                    {
                        key: value
                        for key, value in message.items()
                        if key not in {"id", "role", "content", "timestamp", "metadata"}
                    }
                )
                connection.execute(
                    """
                    INSERT INTO conversation_messages (
                        message_id, session_id, sequence, role, content,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        message_id,
                        session_id,
                        sequence,
                        str(message.get("role") or "assistant"),
                        str(message.get("content") or ""),
                        self._encode(metadata),
                        created_at,
                    ),
                )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def read_conversation(
        self,
        *,
        bot_id: str,
        limit: int,
        before_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any]:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        page_limit = max(1, min(int(limit), 5000))
        connection = self._open()
        try:
            session_row = connection.execute(
                """
                SELECT 1
                FROM conversation_sessions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            total_row = connection.execute(
                "SELECT COUNT(*) FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            total = int(total_row[0] if total_row is not None else 0)
            if before_id:
                target = connection.execute(
                    """
                    SELECT sequence FROM conversation_messages
                    WHERE session_id = ? AND message_id = ?
                    """,
                    (session_id, str(before_id)),
                ).fetchone()
                if target is None:
                    return {"history": [], "total": total, "has_more": False}
                rows = connection.execute(
                    """
                    SELECT m.*, s.bot_id, s.issuer, s.tenant_id, s.owner_subject
                    FROM conversation_messages m
                    JOIN conversation_sessions s ON s.session_id = m.session_id
                    WHERE m.session_id = ? AND m.sequence < ?
                    ORDER BY m.sequence DESC
                    LIMIT ?
                    """,
                    (session_id, int(target["sequence"]), page_limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT m.*, s.bot_id, s.issuer, s.tenant_id, s.owner_subject
                    FROM conversation_messages m
                    JOIN conversation_sessions s ON s.session_id = m.session_id
                    WHERE m.session_id = ?
                    ORDER BY m.sequence DESC
                    LIMIT ?
                    """,
                    (session_id, page_limit),
                ).fetchall()
            messages = [self._decode_message(row) for row in reversed(rows)]
            has_more = bool(rows and int(rows[-1]["sequence"]) > 0)
            return {
                "history": messages,
                "total": total,
                "has_more": has_more,
                "storage_exists": session_row is not None,
            }
        finally:
            connection.close()

    def pop_last_assistant(
        self,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT *
                FROM conversation_messages
                WHERE session_id = ?
                ORDER BY sequence DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if row is None or str(row["role"]) != "assistant":
                connection.rollback()
                return None
            connection.execute(
                "DELETE FROM conversation_messages WHERE message_id = ?",
                (str(row["message_id"]),),
            )
            connection.commit()
            return self._decode_message(row)
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def get_latest_topic_id(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> tuple[int, str]:
        """Return (total_message_count, latest_topic_id) for the conversation session."""
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            count_row = connection.execute(
                "SELECT COUNT(*) FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            total_count = int(count_row[0] or 0) if count_row is not None else 0
            if total_count == 0:
                return 0, ""
            rows = connection.execute(
                """
                SELECT metadata_json
                FROM conversation_messages
                WHERE session_id = ? AND role = 'system'
                ORDER BY sequence DESC
                """,
                (session_id,),
            ).fetchall()
            for row in rows:
                meta = _json_load_value(row["metadata_json"], default={})
                if isinstance(meta, dict) and meta.get("kind") == "topic_boundary":
                    return total_count, str(meta.get("topic_id") or "")
            return total_count, ""
        finally:
            connection.close()

    def truncate_conversation(
        self,
        *,
        bot_id: str,
        message_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT sequence
                FROM conversation_messages
                WHERE session_id = ? AND message_id = ?
                """,
                (session_id, str(message_id)),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            connection.execute(
                """
                DELETE FROM conversation_messages
                WHERE session_id = ? AND sequence > ?
                """,
                (session_id, int(row["sequence"])),
            )
            connection.commit()
            return True
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def preview_rewind_conversation(
        self,
        *,
        bot_id: str,
        message_id: str | None = None,
        turns: int = 1,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT sequence, message_id, role, created_at
                FROM conversation_messages
                WHERE session_id = ?
                ORDER BY sequence ASC
                """,
                (session_id,),
            ).fetchall()
            if not rows:
                return None

            target = None
            if message_id:
                target_id = str(message_id)
                target = next((r for r in rows if str(r["message_id"]) == target_id), None)
                if target is None:
                    return None
            else:
                user_rows = [r for r in rows if str(r["role"]) == "user"]
                if not user_rows:
                    return None
                n_turns = max(1, min(int(turns or 1), len(user_rows)))
                target = user_rows[-n_turns]

            return {
                "target_message_id": str(target["message_id"]),
                "target_role": str(target["role"]),
                "target_created_at": str(target["created_at"] or ""),
            }
        finally:
            connection.close()

    def rewind_conversation(
        self,
        *,
        bot_id: str,
        message_id: str | None = None,
        turns: int = 1,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT sequence, message_id, role, content, metadata_json, created_at
                FROM conversation_messages
                WHERE session_id = ?
                ORDER BY sequence ASC
                """,
                (session_id,),
            ).fetchall()
            if not rows:
                connection.rollback()
                return None

            target = None
            if message_id:
                target_id = str(message_id)
                target = next((r for r in rows if str(r["message_id"]) == target_id), None)
                if target is None:
                    connection.rollback()
                    return None
            else:
                user_rows = [r for r in rows if str(r["role"]) == "user"]
                if not user_rows:
                    connection.rollback()
                    return None
                n_turns = max(1, min(int(turns or 1), len(user_rows)))
                target = user_rows[-n_turns]

            cut_seq = int(target["sequence"])
            removed_rows = [r for r in rows if int(r["sequence"]) >= cut_seq]
            connection.execute(
                """
                DELETE FROM conversation_messages
                WHERE session_id = ? AND sequence >= ?
                """,
                (session_id, cut_seq),
            )
            connection.execute(
                """
                UPDATE conversation_sessions
                SET updated_at = ?
                WHERE session_id = ?
                """,
                (datetime.now(timezone.utc).isoformat(), session_id),
            )
            connection.commit()
            meta = _json_load_value(target["metadata_json"], default={})
            if not isinstance(meta, dict):
                meta = {}
            return {
                "target_message_id": str(target["message_id"]),
                "target_role": str(target["role"]),
                "target_created_at": str(target["created_at"] or ""),
                "removed_count": len(removed_rows),
                "removed_message_ids": [str(r["message_id"]) for r in removed_rows],
                "remaining_count": len(rows) - len(removed_rows),
                "restored_prompt": str(target["content"] or "") if str(target["role"]) == "user" else "",
                "restored_attachments": list(meta.get("attachments") or []) if isinstance(meta.get("attachments"), list) else [],
                "restored_command": meta.get("command") if isinstance(meta.get("command"), dict) else None,
            }
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_conversation_turn(
        self,
        *,
        bot_id: str,
        message_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT sequence, message_id, role, content
                FROM conversation_messages
                WHERE session_id = ?
                ORDER BY sequence ASC
                """,
                (session_id,),
            ).fetchall()
            target_id = str(message_id)
            idx = next((i for i, r in enumerate(rows) if str(r["message_id"]) == target_id), -1)
            if idx < 0:
                connection.rollback()
                return None

            role = str(rows[idx]["role"])
            start_idx = idx
            end_idx = idx
            if role == "user":
                while end_idx + 1 < len(rows) and str(rows[end_idx + 1]["role"]) == "assistant":
                    end_idx += 1
            elif role == "assistant":
                scan = idx - 1
                while scan >= 0 and str(rows[scan]["role"]) == "assistant":
                    scan -= 1
                if scan >= 0 and str(rows[scan]["role"]) == "user":
                    start_idx = scan
                while end_idx + 1 < len(rows) and str(rows[end_idx + 1]["role"]) == "assistant":
                    end_idx += 1

            removed_rows = rows[start_idx : end_idx + 1]
            removed_ids = [str(r["message_id"]) for r in removed_rows]
            placeholders = ",".join("?" for _ in removed_ids)
            connection.execute(
                f"DELETE FROM conversation_messages WHERE session_id = ? AND message_id IN ({placeholders})",
                (session_id, *removed_ids),
            )
            connection.execute(
                """
                UPDATE conversation_sessions
                SET updated_at = ?
                WHERE session_id = ?
                """,
                (datetime.now(timezone.utc).isoformat(), session_id),
            )
            connection.commit()
            user_row = next((r for r in removed_rows if str(r["role"]) == "user"), None)
            return {
                "removed_count": len(removed_rows),
                "removed_message_ids": removed_ids,
                "remaining_count": len(rows) - len(removed_rows),
                "removed_tail": end_idx == len(rows) - 1,
                "removed_prompt": str(user_row["content"] or "") if user_row is not None else "",
            }
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def clear_conversation(
        self,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> None:
        session_id = self.session_id(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM conversation_messages WHERE session_id = ?",
                (session_id,),
            )
            connection.execute(
                """
                UPDATE conversation_sessions
                SET updated_at = ?
                WHERE session_id = ?
                """,
                (datetime.now(timezone.utc).isoformat(), session_id),
            )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def search_conversation_messages(
        self,
        *,
        bot_ids: list[str],
        query: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search historical user/assistant messages within strict tenant+user scope."""
        clean_bot_ids = [str(bid or "").strip() for bid in (bot_ids or []) if str(bid or "").strip()]
        raw_query = str(query or "").strip()
        max_results = max(1, min(20, int(limit or 10)))
        if not clean_bot_ids or not raw_query:
            return []

        from core.agent.context_assembly import tokenize_for_relevance
        from core.agent.secret_redaction import redact_secrets

        q_tokens = tokenize_for_relevance(raw_query)
        sql_terms = sorted(
            [tok for tok in q_tokens if len(tok) >= 2],
            key=lambda tok: (-len(tok), tok),
        )[:6]
        if not sql_terms:
            sql_terms = sorted(q_tokens)[:6]
        if not sql_terms:
            sql_terms = [raw_query.lower()]

        def _escape_like(term: str) -> str:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            return f"%{escaped}%"

        bot_placeholders = ", ".join("?" for _ in clean_bot_ids)
        like_clauses = " OR ".join("LOWER(m.content) LIKE ? ESCAPE '\\'" for _ in sql_terms)
        params: list[Any] = [
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or ""),
            *clean_bot_ids,
            *(_escape_like(t) for t in sql_terms),
        ]

        connection = self._open()
        try:
            rows = connection.execute(
                f"""
                SELECT m.message_id, m.role, m.content, m.created_at, s.bot_id
                FROM conversation_messages m
                JOIN conversation_sessions s ON s.session_id = m.session_id
                WHERE s.issuer = ?
                  AND s.tenant_id = ?
                  AND s.owner_subject = ?
                  AND s.bot_id IN ({bot_placeholders})
                  AND m.role IN ('user', 'assistant')
                  AND ({like_clauses})
                ORDER BY m.created_at DESC, m.sequence DESC
                LIMIT 200
                """,
                tuple(params),
            ).fetchall()
        finally:
            connection.close()

        lowered_query = raw_query.lower()
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for row in rows:
            raw_content = str(row["content"] or "")
            if not raw_content.strip():
                continue
            item_tokens = tokenize_for_relevance(raw_content)
            matched = q_tokens & item_tokens
            if not matched and lowered_query not in raw_content.lower():
                continue
            score = sum(2.0 if len(tok) >= 2 else 0.5 for tok in matched)
            if lowered_query in raw_content.lower():
                score += 4.0

            safe_content = redact_secrets(raw_content)
            lowered_safe = safe_content.lower()
            hit_pos = lowered_safe.find(lowered_query)
            if hit_pos == -1:
                for term in sql_terms:
                    pos = lowered_safe.find(term)
                    if pos != -1:
                        hit_pos = pos
                        break
            if hit_pos == -1 or len(safe_content) <= 280:
                snippet = safe_content[:280]
                if len(safe_content) > 280:
                    snippet += "..."
            else:
                start = max(0, hit_pos - 90)
                end = min(len(safe_content), start + 280)
                if start > 0 and end - start < 280:
                    start = max(0, end - 280)
                snippet = ("..." if start > 0 else "") + safe_content[start:end] + ("..." if end < len(safe_content) else "")

            created_at = str(row["created_at"] or "")
            scored.append(
                (
                    score,
                    created_at,
                    {
                        "bot_id": str(row["bot_id"] or ""),
                        "message_id": str(row["message_id"] or ""),
                        "role": str(row["role"] or ""),
                        "created_at": created_at,
                        "score": round(score, 2),
                        "snippet": snippet.strip(),
                    },
                )
            )

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:max_results]]

    # ------------------------------------------------------------------
    # File metadata and Blob references
    # ------------------------------------------------------------------
    def reserve_file_slot(
        self,
        *,
        reservation_id: str,
        bot_id: str,
        max_files: int,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        """Atomically reserve one file-count slot across local processes."""
        maximum = max(1, int(max_files))
        now = time.time()
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "bot_file_slot", f"{issuer}:{tenant_id}:{owner_subject}:{bot_id}")
            # A crashed upload must not consume capacity forever.
            connection.execute(
                "DELETE FROM bot_file_reservations WHERE created_at < ?",
                (now - 60 * 60,),
            )
            row = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*)
                     FROM bot_files
                     WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                       AND owner_subject = ? AND deleted_at IS NULL)
                    +
                    (SELECT COUNT(*)
                     FROM bot_file_reservations
                     WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                       AND owner_subject = ?)
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                ),
            ).fetchone()
            current = int(row[0] if row is not None else 0)
            if current >= maximum:
                connection.rollback()
                return False
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO bot_file_reservations (
                    reservation_id, bot_id, issuer, tenant_id,
                    owner_subject, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(reservation_id),
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    now,
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def release_file_slot(
        self,
        reservation_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_file_reservations
                WHERE reservation_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (str(reservation_id), issuer, tenant_id, owner_subject),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def upsert_file(self, record: Mapping[str, Any]) -> None:
        now = str(record.get("created_at") or datetime.now(timezone.utc).isoformat())
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO bot_files (
                    file_id, bot_id, issuer, tenant_id, owner_subject,
                    blob_uri, original_name, stored_name, content_type,
                    size_bytes, sha256, deleted_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(file_id) DO UPDATE SET
                    blob_uri = excluded.blob_uri,
                    original_name = excluded.original_name,
                    stored_name = excluded.stored_name,
                    content_type = excluded.content_type,
                    size_bytes = excluded.size_bytes,
                    sha256 = excluded.sha256,
                    deleted_at = NULL
                """,
                (
                    str(record["file_id"]),
                    str(record["bot_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    str(record.get("owner_subject") or ""),
                    str(record["blob_uri"]),
                    str(record.get("original_name") or ""),
                    str(record["stored_name"]),
                    record.get("content_type"),
                    int(record.get("size_bytes") or 0),
                    record.get("sha256"),
                    now,
                ),
            )
            connection.execute(
                """
                DELETE FROM bot_file_reservations
                WHERE reservation_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (
                    str(record["file_id"]),
                    str(record.get("issuer") or ""),
                    str(record.get("tenant_id") or ""),
                    str(record.get("owner_subject") or ""),
                ),
            )
            connection.commit()
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def list_files(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT *
                FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND deleted_at IS NULL
                ORDER BY created_at DESC, stored_name ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def find_file(
        self,
        bot_id: str,
        filename: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT *
                FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND deleted_at IS NULL
                  AND stored_name = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(filename),
                ),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            connection.close()

    def delete_file(
        self,
        bot_id: str,
        filename: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        record = self.find_file(bot_id, filename, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject)
        if record is None:
            return False
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND file_id = ?
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    record["file_id"],
                ),
            )
            connection.commit()
            return cursor.rowcount > 0
        finally:
            connection.close()

    def delete_files_for_scope(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> int:
        connection = self._open()
        try:
            cursor = connection.execute(
                """
                DELETE FROM bot_files
                WHERE bot_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ?
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            )
            connection.commit()
            return int(cursor.rowcount)
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # RAG documents and chunks
    # ------------------------------------------------------------------
    def list_rag_documents(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            rows = connection.execute(
                """
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ?
                GROUP BY d.document_key
                ORDER BY d.created_at DESC, d.document_id DESC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return [
                self._decode_document(row, chunks_count=int(row["chunks_count"]))
                for row in rows
            ]
        finally:
            connection.close()

    def get_rag_document(
        self,
        bot_id: str,
        document_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            row = connection.execute(
                """
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.document_id = ? AND d.bot_id = ?
                  AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ?
                GROUP BY d.document_key
                """,
                (
                    str(document_id),
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                ),
            ).fetchone()
            return (
                self._decode_document(row, chunks_count=int(row["chunks_count"]))
                if row is not None
                else None
            )
        finally:
            connection.close()

    def list_rag_chunks(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        connection = self._open()
        try:
            enabled_clause = " AND d.status = 'ENABLED'" if enabled_only else ""
            rows = connection.execute(
                f"""
                SELECT c.*, d.name
                FROM rag_chunks c
                JOIN rag_documents d ON d.document_key = c.document_key
                WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ?{enabled_clause}
                ORDER BY d.document_id ASC, c.chunk_index ASC
                """,
                (str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchall()
            return [self._decode_chunk(row) for row in rows]
        finally:
            connection.close()

    def update_rag_document_metadata(
        self,
        *,
        bot_id: str,
        doc_id: str,
        status: str,
        document: Mapping[str, Any],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        """Update rag_documents status/metadata/version without deleting existing chunks."""
        now = str(document.get("updated_at") or datetime.now(timezone.utc).isoformat())
        document_key = self._rag_document_key(
            str(doc_id),
            bot_id=str(bot_id),
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                """
                UPDATE rag_documents
                SET status = ?, version = COALESCE(version, 1) + 1, metadata_json = ?, updated_at = ?
                WHERE document_key = ?
                """,
                (
                    str(status),
                    json.dumps(dict(document), ensure_ascii=False),
                    now,
                    document_key,
                ),
            )
            connection.commit()
            return (cur.rowcount or 0) > 0
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def replace_rag_document(
        self,
        *,
        bot_id: str,
        document: Mapping[str, Any],
        chunks: list[Mapping[str, Any]],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
        blob_uri: str | None = None,
    ) -> int:
        now = str(
            document.get("updated_at")
            or document.get("created_at")
            or datetime.now(timezone.utc).isoformat()
        )
        created = str(document.get("created_at") or now)
        document_id = str(document["id"])
        document_key = self._rag_document_key(
            document_id,
            bot_id=str(bot_id),
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Standalone RagManager instances used by migration/tests may not
            # have a BotManager row yet; create a minimal owner-scoped parent.
            connection.execute(
                """
                INSERT INTO bots (
                    bot_id, issuer, tenant_id, owner_subject, visibility,
                    definition_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'private', '{}', ?, ?)
                ON CONFLICT(bot_id) DO NOTHING
                """,
                (
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject or None,
                    created,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO rag_documents (
                    document_key, document_id, bot_id, issuer, tenant_id,
                    owner_subject, name, blob_uri, status, version,
                    metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id, bot_id, issuer, tenant_id, owner_subject)
                DO UPDATE SET
                    name = excluded.name,
                    blob_uri = excluded.blob_uri,
                    status = excluded.status,
                    version = excluded.version,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    document_key,
                    document_id,
                    str(bot_id),
                    issuer,
                    tenant_id,
                    owner_subject,
                    str(document.get("name") or document_id),
                    blob_uri,
                    (
                        str(document.get("status")).upper()
                        if str(document.get("status") or "").upper()
                        in {"INDEXING", "FAILED", "ENABLED", "DISABLED"}
                        else ("ENABLED" if document.get("enabled", True) else "DISABLED")
                    ),
                    int(document.get("version") or 1),
                    self._encode(dict(document)),
                    created,
                    now,
                ),
            )
            connection.execute(
                "DELETE FROM rag_chunks WHERE document_key = ?",
                (document_key,),
            )
            used_indexes: set[int] = set()
            next_index = 0
            collisions = 0
            for position, chunk in enumerate(chunks):
                raw_index = chunk.get("index", position)
                try:
                    requested_index = int(raw_index)
                except (TypeError, ValueError):
                    requested_index = position
                chunk_index = requested_index
                if chunk_index < 0 or chunk_index in used_indexes:
                    collisions += 1
                    chunk_index = max(0, next_index)
                    while chunk_index in used_indexes:
                        chunk_index += 1
                used_indexes.add(chunk_index)
                next_index = max(next_index, chunk_index + 1)
                metadata = {
                    key: value
                    for key, value in chunk.items()
                    if key not in {"content", "index"}
                }
                if chunk_index != requested_index:
                    metadata["source_chunk_index"] = raw_index
                connection.execute(
                    """
                    INSERT INTO rag_chunks (
                        document_key, document_id, chunk_index, content,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        document_key,
                        document_id,
                        chunk_index,
                        str(chunk.get("content") or ""),
                        self._encode(metadata),
                        now,
                    ),
                )
            connection.commit()
            return collisions
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def toggle_rag_document(
        self,
        bot_id: str,
        document_id: str,
        enabled: bool | None,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> bool:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT metadata_json, status
                FROM rag_documents
                WHERE document_id = ? AND bot_id = ? AND issuer = ?
                  AND tenant_id = ? AND owner_subject = ?
                """,
                (str(document_id), str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            current_status = str(row["status"] or "").upper()
            if current_status in {"INDEXING", "FAILED"}:
                connection.rollback()
                raise ValueError("文档尚未完成索引，无法切换启用状态")
            current = current_status == "ENABLED"
            next_enabled = (not current) if enabled is None else bool(enabled)
            metadata = _json_load_object(row["metadata_json"])
            metadata["enabled"] = next_enabled
            connection.execute(
                """
                UPDATE rag_documents
                SET status = ?, metadata_json = ?, updated_at = ?
                WHERE document_key = ?
                """,
                (
                    "ENABLED" if next_enabled else "DISABLED",
                    self._encode(metadata),
                    datetime.now(timezone.utc).isoformat(),
                    self._rag_document_key(
                        document_id,
                        bot_id=str(bot_id),
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=owner_subject,
                    ),
                ),
            )
            connection.commit()
            return True
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def delete_rag_document(
        self,
        bot_id: str,
        document_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> dict[str, Any] | None:
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.document_id = ? AND d.bot_id = ? AND d.issuer = ?
                  AND d.tenant_id = ? AND d.owner_subject = ?
                GROUP BY d.document_key
                """,
                (str(document_id), str(bot_id), issuer, tenant_id, owner_subject),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            document = self._decode_document(row, chunks_count=int(row["chunks_count"]))
            connection.execute(
                "DELETE FROM rag_documents WHERE document_key = ?",
                (
                    self._rag_document_key(
                        document_id,
                        bot_id=str(bot_id),
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=owner_subject,
                    ),
                ),
            )
            connection.commit()
            return document
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def batch_delete_rag_documents(
        self,
        bot_id: str,
        document_ids: list[str],
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "",
    ) -> list[dict[str, Any]]:
        clean_ids = list(dict.fromkeys(str(item).strip() for item in document_ids if str(item).strip()))
        if not clean_ids:
            return []
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in clean_ids)
            rows = connection.execute(
                f"""
                SELECT d.*, COUNT(c.chunk_index) AS chunks_count
                FROM rag_documents d
                LEFT JOIN rag_chunks c ON c.document_key = d.document_key
                WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                  AND d.owner_subject = ? AND d.document_id IN ({placeholders})
                GROUP BY d.document_key
                """,
                (str(bot_id), issuer, tenant_id, owner_subject, *clean_ids),
            ).fetchall()
            deleted_docs = [
                self._decode_document(row, chunks_count=int(row["chunks_count"]))
                for row in rows
            ]
            if deleted_docs:
                keys = [str(row["document_key"]) for row in rows]
                key_placeholders = ",".join("?" for _ in keys)
                connection.execute(
                    f"DELETE FROM rag_documents WHERE document_key IN ({key_placeholders})",
                    tuple(keys),
                )
            connection.commit()
            return deleted_docs
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()

    def reconcile_orphaned_rag_indexing(
        self,
        *,
        min_age_seconds: float | None = None,
    ) -> int:
        """Mark interrupted in-flight INDEXING documents as FAILED on process startup."""
        age_threshold = (
            float(min_age_seconds)
            if min_age_seconds is not None
            else (300.0 if is_postgres_url(self.path) else 0.0)
        )
        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            private_rows = connection.execute(
                "SELECT document_key, metadata_json, updated_at FROM rag_documents WHERE status = 'INDEXING'"
            ).fetchall()
            shared_rows = connection.execute(
                "SELECT document_key, metadata_json, updated_at FROM shared_kb_documents WHERE status = 'INDEXING'"
            ).fetchall()
            if not private_rows and not shared_rows:
                connection.rollback()
                return 0
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat()
            reconciled = 0

            def _is_stale(raw_updated: Any) -> bool:
                if age_threshold <= 0:
                    return True
                text = str(raw_updated or "").strip()
                if not text:
                    return True
                try:
                    updated_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    if updated_dt.tzinfo is None:
                        updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                    return (now_dt - updated_dt).total_seconds() >= age_threshold
                except ValueError:
                    return True

            for table_name, rows in (
                ("rag_documents", private_rows),
                ("shared_kb_documents", shared_rows),
            ):
                for row in rows:
                    if not _is_stale(row["updated_at"]):
                        continue
                    metadata = _json_load_object(row["metadata_json"])
                    metadata["status"] = "FAILED"
                    metadata["index_status"] = "failed"
                    metadata["enabled"] = False
                    metadata["error_message"] = "服务重启导致索引任务中断，请点击重试"
                    connection.execute(
                        f"""
                        UPDATE {table_name}
                        SET status = 'FAILED', metadata_json = ?, updated_at = ?
                        WHERE document_key = ?
                        """,
                        (self._encode(metadata), now, str(row["document_key"])),
                    )
                    reconciled += 1
            connection.commit()
            return reconciled
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()



def _read_retention_int(env_name: str, default: int, *, minimum: int = 0) -> int:
    raw = get_env(env_name, default=None)
    if raw is None or str(raw).strip() == "":
        return max(minimum, int(default))
    try:
        parsed = int(str(raw).strip())
    except (TypeError, ValueError):
        return max(minimum, int(default))
    return max(minimum, parsed)


def load_retention_policy() -> dict[str, int]:
    """Load bounded retention windows and sweep cadence from environment variables."""
    return {
        "audit_retention_days": _read_retention_int("NOVA_STUDIO_AUDIT_RETENTION_DAYS", 90, minimum=0),
        "sync_job_retention_days": _read_retention_int("NOVA_STUDIO_SYNC_JOB_RETENTION_DAYS", 30, minimum=0),
        "approval_retention_days": _read_retention_int("NOVA_STUDIO_APPROVAL_RETENTION_DAYS", 90, minimum=0),
        "tombstone_retention_days": _read_retention_int("NOVA_STUDIO_TOMBSTONE_RETENTION_DAYS", 30, minimum=0),
        "memory_tombstone_retention_days": _read_retention_int(
            "NOVA_STUDIO_MEMORY_TOMBSTONE_RETENTION_DAYS",
            90,
            minimum=0,
        ),
        "sweep_interval_seconds": _read_retention_int(
            "NOVA_STUDIO_RETENTION_SWEEP_INTERVAL_SECONDS",
            86400,
            minimum=60,
        ),
    }


def cleanup_retention_records(
    path: str | None = None,
    *,
    audit_retention_days: int | None = None,
    sync_job_retention_days: int | None = None,
    approval_retention_days: int | None = None,
    tombstone_retention_days: int | None = None,
) -> dict[str, int]:
    """Prune expired terminal metadata/audit rows under bounded retention windows."""
    policy = load_retention_policy()
    eff_audit_days = policy["audit_retention_days"] if audit_retention_days is None else int(audit_retention_days)
    eff_sync_days = policy["sync_job_retention_days"] if sync_job_retention_days is None else int(sync_job_retention_days)
    eff_approval_days = (
        policy["approval_retention_days"] if approval_retention_days is None else int(approval_retention_days)
    )
    eff_tombstone_days = (
        policy["tombstone_retention_days"] if tombstone_retention_days is None else int(tombstone_retention_days)
    )
    now = time.time()
    deleted: dict[str, int] = {
        "audit_events": 0,
        "sync_jobs": 0,
        "durable_approvals": 0,
        "batch_task_tombstones": 0,
    }
    connection = open_database(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if eff_audit_days > 0:
            cur = connection.execute(
                "DELETE FROM audit_events WHERE created_at < ?",
                (now - eff_audit_days * 86400.0,),
            )
            deleted["audit_events"] = int(cur.rowcount or 0)
        if eff_sync_days > 0:
            cur = connection.execute(
                """
                DELETE FROM sync_jobs
                WHERE status IN ('COMPLETED', 'FAILED', 'CANCELLED', 'UNKNOWN')
                  AND updated_at < ?
                """,
                (now - eff_sync_days * 86400.0,),
            )
            deleted["sync_jobs"] = int(cur.rowcount or 0)
        if eff_approval_days > 0:
            cur = connection.execute(
                """
                DELETE FROM durable_approvals
                WHERE status IN ('EXECUTED', 'FAILED', 'REJECTED', 'CANCELLED', 'EXPIRED')
                  AND updated_at < ?
                """,
                (now - eff_approval_days * 86400.0,),
            )
            deleted["durable_approvals"] = int(cur.rowcount or 0)
        if eff_tombstone_days > 0:
            cur = connection.execute(
                "DELETE FROM batch_task_tombstones WHERE deleted_at < ?",
                (now - eff_tombstone_days * 86400.0,),
            )
            deleted["batch_task_tombstones"] = int(cur.rowcount or 0)
        cur = connection.execute(
            "DELETE FROM api_rate_limits WHERE window_start < ?",
            (int(now) - 3600,),
        )
        deleted["api_rate_limits"] = int(cur.rowcount or 0)
        connection.commit()
        return deleted
    except Exception:
        with _safe_rollback(connection):
            pass
        raise
    finally:
        connection.close()


def _database_file_identity(path: str) -> tuple[int, int, int] | None:
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    if stat.st_size < 100:
        return None
    return stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime_ns", 0)


def initialize_database(path: str | None = None) -> str:
    """Create the unified database schema once (SQLite or PostgreSQL)."""
    target_path = database_path(path)
    if is_postgres_url(target_path):
        pg_key = f"pg::{target_path}"
        with _initialization_lock:
            if _initialized_paths.get(pg_key) == (1, 1, 1):
                return target_path
            connection = _connection(target_path, configure_wal=False)
            try:
                from .db_backend import acquire_tx_lock

                connection.execute("BEGIN")
                acquire_tx_lock(connection, "schema_init", "core_persistence")
                connection.executescript(SCHEMA_SQL)
                batch_cols = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(batch_tasks)").fetchall()
                }
                if "delay_sec" not in batch_cols:
                    connection.execute("ALTER TABLE batch_tasks ADD COLUMN delay_sec REAL")
                skb_cols = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(shared_knowledge_bases)").fetchall()
                }
                if skb_cols and "config_json" not in skb_cols:
                    connection.execute("ALTER TABLE shared_knowledge_bases ADD COLUMN config_json TEXT NOT NULL DEFAULT '{}'")
                connection.commit()
            except Exception:
                with _safe_rollback(connection):
                    pass
                raise
            finally:
                connection.close()
            _initialized_paths[pg_key] = (1, 1, 1)
        return target_path

    with _initialization_lock:
        identity = _database_file_identity(target_path)
        if identity is not None and _initialized_paths.get(target_path) == identity:
            return target_path
        connection = _connection(target_path, configure_wal=True)
        try:
            connection.executescript(SCHEMA_SQL)
            batch_cols = {
                row[1]
                for row in connection.execute("PRAGMA table_info(batch_tasks)").fetchall()
            }
            if "delay_sec" not in batch_cols:
                connection.execute("ALTER TABLE batch_tasks ADD COLUMN delay_sec REAL")
            skb_cols = {
                row[1]
                for row in connection.execute("PRAGMA table_info(shared_knowledge_bases)").fetchall()
            }
            if skb_cols and "config_json" not in skb_cols:
                connection.execute("ALTER TABLE shared_knowledge_bases ADD COLUMN config_json TEXT NOT NULL DEFAULT '{}'")
            connection.commit()
            _secure_file(Path(target_path))
            _secure_file(Path(f"{target_path}-wal"))
            _secure_file(Path(f"{target_path}-shm"))
        except Exception:
            with _safe_rollback(connection):
                pass
            raise
        finally:
            connection.close()
        _initialized_paths[target_path] = _database_file_identity(target_path)
    return target_path


@contextmanager
def _safe_rollback(connection: Any) -> Iterator[None]:
    try:
        yield
    finally:
        try:
            connection.rollback()
        except Exception:
            pass


def open_database(path: str | None = None) -> Any:
    """Return a configured connection to the unified database (SQLite or PostgreSQL)."""
    target_path = initialize_database(path)
    return _connection(target_path, configure_wal=False)


# Backward-compatible facade re-exports (ARCH-1 split)
from .persistence_platform import (  # noqa: E402, F401
    SqliteAppSettingsStore,
    SqliteAuditStore,
    SqliteOrchestrationStore,
    SqliteWebRequestLimiter,
    WebRequestLimitError,
)
from .persistence_tasks import (  # noqa: E402, F401
    SqliteSyncJobStore,
    SqliteTaskStore,
)
