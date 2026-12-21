"""Unified two-tier AES-256-GCM credential & environment Vault across all protocols."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

from core.db_backend import is_postgres_url
from core.env_vault import EnvVaultPermissionError, VaultKeyring
from core.persistence import database_path, open_database
from core.runtime_context import AuthScope, runtime_auth_scope

from .models import ExecutionContext, ResolvedCredentialProfile
from .registry import protocol_registry

UNIFIED_VAULT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS protocol_credential_profiles (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    profile_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    name TEXT NOT NULL,
    tag TEXT NOT NULL DEFAULT 'PROD',
    visibility TEXT NOT NULL DEFAULT 'tenant' CHECK(visibility IN ('tenant', 'personal')),
    owner_subject TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    auth_scheme TEXT NOT NULL DEFAULT 'none',
    auth_config_json TEXT NOT NULL DEFAULT '{}',
    extra_json TEXT NOT NULL DEFAULT '{}',
    secrets_key_id TEXT NOT NULL DEFAULT '',
    secrets_ciphertext BLOB NOT NULL DEFAULT X'',
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, profile_id)
);

CREATE INDEX IF NOT EXISTS idx_proto_cred_profiles_scope
    ON protocol_credential_profiles(issuer, tenant_id, provider, is_active);

CREATE TABLE IF NOT EXISTS protocol_service_environments (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    service_id TEXT NOT NULL,
    env_id TEXT NOT NULL,
    protocol_id TEXT NOT NULL,
    name TEXT NOT NULL,
    tag TEXT NOT NULL DEFAULT 'PROD',
    visibility TEXT NOT NULL DEFAULT 'tenant' CHECK(visibility IN ('tenant', 'personal')),
    owner_subject TEXT NOT NULL DEFAULT '',
    provider_profile_id TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    auth_scheme TEXT NOT NULL DEFAULT '',
    auth_config_json TEXT NOT NULL DEFAULT '{}',
    extra_json TEXT NOT NULL DEFAULT '{}',
    secrets_key_id TEXT NOT NULL DEFAULT '',
    secrets_ciphertext BLOB NOT NULL DEFAULT X'',
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, service_id, env_id)
);

CREATE INDEX IF NOT EXISTS idx_proto_svc_envs_scope
    ON protocol_service_environments(issuer, tenant_id, service_id, is_active);

CREATE TABLE IF NOT EXISTS protocol_vault_migrations (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL,
    migrated_at REAL NOT NULL,
    migrated_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (issuer, tenant_id, source_kind)
);

CREATE TABLE IF NOT EXISTS service_ui_metadata (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    service_id TEXT NOT NULL,
    business_group TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    summary_fields_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, service_id)
);
"""

_schema_lock = threading.RLock()
_initialized_files: set[tuple[str, int, int]] = set()
_migrated_scopes: set[tuple[str, str, str]] = set()


def reset_unified_vault_schema_cache() -> None:
    """Clear cached schema and auto-migration stamps (mainly for isolated tests)."""
    with _schema_lock:
        _initialized_files.clear()
        _migrated_scopes.clear()


def _ensure_unified_vault_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            stat = os.stat(resolved)
            stamp = (resolved, stat.st_dev, stat.st_ino)
        with _schema_lock:
            if stamp not in _initialized_files:
                connection.executescript(UNIFIED_VAULT_SCHEMA_SQL)
                env_cols = {
                    str(r[1]).lower()
                    for r in connection.execute("PRAGMA table_info(protocol_service_environments)").fetchall()
                }
                if "visibility" not in env_cols:
                    connection.execute(
                        "ALTER TABLE protocol_service_environments "
                        "ADD COLUMN visibility TEXT NOT NULL DEFAULT 'tenant'"
                    )
                if "owner_subject" not in env_cols:
                    connection.execute(
                        "ALTER TABLE protocol_service_environments "
                        "ADD COLUMN owner_subject TEXT NOT NULL DEFAULT ''"
                    )
                if connection.in_transaction:
                    connection.execute("COMMIT")
                _initialized_files.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


_ALL_MASK_RE = re.compile(r"^[*•]{4,}$")
_PARTIAL_MASK_RE = re.compile(r"^.{1,6}(?:\*{3,32}|•{3,32}).{1,6}$")
_PREFIX_MASK_RE = re.compile(r"^\.\.\.")
_KNOWN_MASKS = frozenset({"******", "***REDACTED***", "[REDACTED]", "••••••••"})


def is_masked_secret_placeholder(value: Any) -> bool:
    """Return True only for actual UI mask placeholders, not real secrets containing '*'."""
    if not isinstance(value, str) or not value:
        return False
    if value in _KNOWN_MASKS:
        return True
    if _PREFIX_MASK_RE.match(value):
        return True
    if _ALL_MASK_RE.match(value):
        return True
    if _PARTIAL_MASK_RE.match(value):
        return True
    return False


def _is_masked_secret(value: Any) -> bool:
    return is_masked_secret_placeholder(value)


def _merge_secrets_preserving_masked(
    incoming: dict[str, Any] | None,
    existing: dict[str, Any] | None,
) -> dict[str, Any]:
    prev = dict(existing or {})
    if incoming is None:
        return prev
    merged: dict[str, Any] = {}
    for key, val in incoming.items():
        if isinstance(val, dict):
            prev_nested = prev.get(key) if isinstance(prev.get(key), dict) else {}
            merged[key] = _merge_secrets_preserving_masked(val, prev_nested)
        elif val is None or (isinstance(val, str) and (not val.strip() or _is_masked_secret(val))):
            if key in prev:
                merged[key] = prev[key]
        else:
            merged[key] = str(val).strip() if isinstance(val, str) else val
    return merged


def _normalize_visibility(value: Any) -> str:
    vis = str(value or "tenant").strip().lower()
    if vis not in {"tenant", "personal"}:
        raise ValueError("环境 visibility 必须是 'tenant' 或 'personal'")
    return vis


def _has_nonempty_secret(secrets_map: dict[str, Any]) -> bool:
    for val in (secrets_map or {}).values():
        if isinstance(val, dict) and _has_nonempty_secret(val):
            return True
        if val not in (None, ""):
            return True
    return False


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return dict(parsed) if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}
