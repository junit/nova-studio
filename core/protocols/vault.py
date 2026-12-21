"""Unified two-tier AES-256-GCM credential & environment Vault across all protocols."""

from __future__ import annotations

import json
import os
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
                if connection.in_transaction:
                    connection.execute("COMMIT")
                _initialized_files.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _is_masked_secret(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return "*" in value or "•" in value or value.startswith("...")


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


class UnifiedCredentialVault:
    """Two-tier AES-256-GCM encrypted store unifying provider-shared and service-scoped credentials."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def _keyring(self) -> VaultKeyring:
        return VaultKeyring(db_path=self.db_path)

    @staticmethod
    def _commit(connection: Any) -> None:
        if connection.in_transaction:
            connection.execute("COMMIT")

    @staticmethod
    def _rollback(connection: Any) -> None:
        if connection.in_transaction:
            connection.execute("ROLLBACK")

    @staticmethod
    def _resolve_scope(scope: AuthScope | None) -> AuthScope:
        return scope or runtime_auth_scope.get()

    @staticmethod
    def _tenant_scope(scope: AuthScope) -> AuthScope:
        return AuthScope(issuer=scope.issuer, tenant_id=scope.tenant_id, subject="")

    def _unseal_provider_row(
        self,
        keyring: VaultKeyring,
        scope: AuthScope,
        row: Any,
        *,
        include_secrets: bool,
    ) -> dict[str, Any]:
        visibility = str(row["visibility"] or "tenant")
        owner_subject = str(row["owner_subject"] or "")
        if visibility == "personal" and owner_subject != scope.subject:
            raise EnvVaultPermissionError("无权访问其他用户的个人凭据档案")
        unseal_scope = AuthScope(
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            subject=owner_subject if visibility == "personal" else "",
        )
        raw_cipher = bytes(row["secrets_ciphertext"] or b"")
        secrets_map: dict[str, Any] = {}
        if include_secrets and raw_cipher:
            secrets_map = keyring.unseal_json(
                unseal_scope,
                visibility=visibility,
                record_kind="protocol_provider_profile",
                record_id=str(row["profile_id"]),
                key_id=str(row["secrets_key_id"] or ""),
                ciphertext=raw_cipher,
            )
        has_creds = bool(raw_cipher)
        if include_secrets:
            has_creds = _has_nonempty_secret(secrets_map)
        out: dict[str, Any] = {
            "profile_id": str(row["profile_id"]),
            "provider": str(row["provider"]),
            "name": str(row["name"]),
            "tag": str(row["tag"] or "PROD"),
            "visibility": visibility,
            "owner_subject": owner_subject,
            "region": str(row["region"] or ""),
            "endpoint": str(row["endpoint"] or ""),
            "auth_scheme": str(row["auth_scheme"] or "none"),
            "auth_config": _json_dict(row["auth_config_json"]),
            "extra": _json_dict(row["extra_json"]),
            "is_active": bool(row["is_active"]),
            "has_credentials": has_creds,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        if include_secrets:
            out["auth_secrets"] = secrets_map
        return out

    def _unseal_service_row(
        self,
        keyring: VaultKeyring,
        t_scope: AuthScope,
        row: Any,
        *,
        include_secrets: bool,
    ) -> dict[str, Any]:
        service_id = str(row["service_id"])
        env_id = str(row["env_id"])
        raw_cipher = bytes(row["secrets_ciphertext"] or b"")
        secrets_map: dict[str, Any] = {}
        if include_secrets and raw_cipher:
            secrets_map = keyring.unseal_json(
                t_scope,
                visibility="tenant",
                record_kind="protocol_service_env",
                record_id=f"{service_id}:{env_id}",
                key_id=str(row["secrets_key_id"] or ""),
                ciphertext=raw_cipher,
            )
        has_creds = bool(raw_cipher)
        if include_secrets:
            has_creds = _has_nonempty_secret(secrets_map)
        out: dict[str, Any] = {
            "service_id": service_id,
            "env_id": env_id,
            "protocol_id": str(row["protocol_id"]),
            "name": str(row["name"]),
            "tag": str(row["tag"] or "PROD"),
            "provider_profile_id": str(row["provider_profile_id"] or ""),
            "endpoint": str(row["endpoint"] or ""),
            "region": str(row["region"] or ""),
            "auth_scheme": str(row["auth_scheme"] or ""),
            "auth_config": _json_dict(row["auth_config_json"]),
            "extra": _json_dict(row["extra_json"]),
            "is_active": bool(row["is_active"]),
            "has_credentials": has_creds,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        if include_secrets:
            out["auth_secrets"] = secrets_map
        return out

    # ---------------- Tier 1: Provider-Shared Profiles ----------------

    def upsert_provider_profile(
        self,
        *,
        profile_id: str,
        provider: str,
        name: str,
        auth_scheme: str,
        tag: str = "PROD",
        visibility: str = "tenant",
        region: str = "",
        endpoint: str = "",
        auth_config: dict[str, Any] | None = None,
        auth_secrets: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
        activate: bool = False,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        active_scope = self._resolve_scope(scope)
        clean_pid = str(profile_id or "").strip()
        clean_provider = str(provider or "").strip().lower()
        clean_name = str(name or clean_pid).strip()
        if not clean_pid or not clean_provider:
            raise ValueError("profile_id 与 provider 不能为空")
        vis = _normalize_visibility(visibility)
        owner = active_scope.subject if vis == "personal" else ""
        seal_scope = AuthScope(
            issuer=active_scope.issuer,
            tenant_id=active_scope.tenant_id,
            subject=owner,
        )
        now = time.time()
        keyring = self._keyring()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT * FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            ).fetchone()

            existing_secrets: dict[str, Any] = {}
            created_at = now
            was_active = False
            if existing is not None:
                old_vis = str(existing["visibility"] or "tenant")
                old_owner = str(existing["owner_subject"] or "")
                if old_vis == "personal" and old_owner != active_scope.subject:
                    raise EnvVaultPermissionError("无权修改其他用户的个人凭据档案")
                created_at = float(existing["created_at"])
                was_active = bool(existing["is_active"])
                old_cipher = bytes(existing["secrets_ciphertext"] or b"")
                if old_cipher:
                    old_seal_scope = AuthScope(
                        issuer=active_scope.issuer,
                        tenant_id=active_scope.tenant_id,
                        subject=old_owner if old_vis == "personal" else "",
                    )
                    existing_secrets = keyring.unseal_json(
                        old_seal_scope,
                        visibility=old_vis,
                        record_kind="protocol_provider_profile",
                        record_id=clean_pid,
                        key_id=str(existing["secrets_key_id"] or ""),
                        ciphertext=old_cipher,
                    )

            merged_secrets = _merge_secrets_preserving_masked(auth_secrets, existing_secrets)
            if _has_nonempty_secret(merged_secrets):
                key_id, ciphertext = keyring.seal_json(
                    seal_scope,
                    visibility=vis,
                    record_kind="protocol_provider_profile",
                    record_id=clean_pid,
                    secret_dict=merged_secrets,
                )
            else:
                key_id, ciphertext = "", b""

            sibling_count_row = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND provider=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_provider),
            ).fetchone()
            sibling_count = int(sibling_count_row["cnt"] or 0) if sibling_count_row else 0
            should_activate = bool(activate or was_active or (existing is None and sibling_count == 0))
            if should_activate:
                connection.execute(
                    """
                    UPDATE protocol_credential_profiles
                    SET is_active=0
                    WHERE issuer=? AND tenant_id=? AND provider=?
                    """,
                    (active_scope.issuer, active_scope.tenant_id, clean_provider),
                )

            connection.execute(
                """
                INSERT INTO protocol_credential_profiles (
                    issuer, tenant_id, profile_id, provider, name, tag,
                    visibility, owner_subject, region, endpoint, auth_scheme,
                    auth_config_json, extra_json, secrets_key_id, secrets_ciphertext,
                    is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, profile_id) DO UPDATE SET
                    provider=excluded.provider,
                    name=excluded.name,
                    tag=excluded.tag,
                    visibility=excluded.visibility,
                    owner_subject=excluded.owner_subject,
                    region=excluded.region,
                    endpoint=excluded.endpoint,
                    auth_scheme=excluded.auth_scheme,
                    auth_config_json=excluded.auth_config_json,
                    extra_json=excluded.extra_json,
                    secrets_key_id=excluded.secrets_key_id,
                    secrets_ciphertext=excluded.secrets_ciphertext,
                    is_active=excluded.is_active,
                    updated_at=excluded.updated_at
                """,
                (
                    active_scope.issuer,
                    active_scope.tenant_id,
                    clean_pid,
                    clean_provider,
                    clean_name,
                    str(tag or "PROD").strip().upper()[:12] or "PROD",
                    vis,
                    owner,
                    str(region or "").strip(),
                    str(endpoint or "").strip(),
                    str(auth_scheme or "none").strip().lower(),
                    json.dumps(dict(auth_config or {}), ensure_ascii=False),
                    json.dumps(dict(extra or {}), ensure_ascii=False),
                    key_id,
                    ciphertext,
                    1 if should_activate else 0,
                    created_at,
                    now,
                ),
            )
            saved = connection.execute(
                """
                SELECT * FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            ).fetchone()
            self._commit(connection)
            assert saved is not None
            return self._unseal_provider_row(keyring, active_scope, saved, include_secrets=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def list_provider_profiles(
        self,
        provider: str | None = None,
        *,
        scope: AuthScope | None = None,
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        active_scope = self._resolve_scope(scope)
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            if provider:
                rows = connection.execute(
                    """
                    SELECT * FROM protocol_credential_profiles
                    WHERE issuer=? AND tenant_id=? AND provider=?
                      AND (visibility='tenant' OR owner_subject=?)
                    ORDER BY is_active DESC, created_at ASC, profile_id ASC
                    """,
                    (
                        active_scope.issuer,
                        active_scope.tenant_id,
                        str(provider).strip().lower(),
                        active_scope.subject,
                    ),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM protocol_credential_profiles
                    WHERE issuer=? AND tenant_id=?
                      AND (visibility='tenant' OR owner_subject=?)
                    ORDER BY provider ASC, is_active DESC, created_at ASC, profile_id ASC
                    """,
                    (active_scope.issuer, active_scope.tenant_id, active_scope.subject),
                ).fetchall()
            keyring = self._keyring() if include_secrets else None
            return [
                self._unseal_provider_row(
                    keyring or VaultKeyring(key=b"\x00" * 32),  # unused when include_secrets=False
                    active_scope,
                    row,
                    include_secrets=include_secrets,
                )
                for row in rows
            ]
        finally:
            connection.close()

    def get_provider_profile(
        self,
        profile_id: str,
        *,
        scope: AuthScope | None = None,
        include_secrets: bool = False,
    ) -> dict[str, Any] | None:
        active_scope = self._resolve_scope(scope)
        clean_pid = str(profile_id or "").strip()
        if not clean_pid:
            return None
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            row = connection.execute(
                """
                SELECT * FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            ).fetchone()
            if row is None:
                return None
            keyring = self._keyring() if include_secrets else VaultKeyring(key=b"\x00" * 32)
            return self._unseal_provider_row(
                keyring, active_scope, row, include_secrets=include_secrets
            )
        finally:
            connection.close()

    def activate_provider_profile(
        self,
        profile_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        active_scope = self._resolve_scope(scope)
        clean_pid = str(profile_id or "").strip()
        now = time.time()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            ).fetchone()
            if row is None:
                raise KeyError(f"凭据档案 '{profile_id}' 不存在")
            if str(row["visibility"] or "tenant") == "personal" and str(row["owner_subject"] or "") != active_scope.subject:
                raise EnvVaultPermissionError("无权激活其他用户的个人凭据档案")
            provider = str(row["provider"])
            connection.execute(
                """
                UPDATE protocol_credential_profiles SET is_active=0
                WHERE issuer=? AND tenant_id=? AND provider=?
                """,
                (active_scope.issuer, active_scope.tenant_id, provider),
            )
            connection.execute(
                """
                UPDATE protocol_credential_profiles SET is_active=1, updated_at=?
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (now, active_scope.issuer, active_scope.tenant_id, clean_pid),
            )
            saved = connection.execute(
                """
                SELECT * FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            ).fetchone()
            self._commit(connection)
            assert saved is not None
            return self._unseal_provider_row(
                VaultKeyring(key=b"\x00" * 32), active_scope, saved, include_secrets=False
            )
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def delete_provider_profile(
        self,
        profile_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> bool:
        active_scope = self._resolve_scope(scope)
        clean_pid = str(profile_id or "").strip()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            ).fetchone()
            if row is None:
                self._rollback(connection)
                return False
            if str(row["visibility"] or "tenant") == "personal" and str(row["owner_subject"] or "") != active_scope.subject:
                raise EnvVaultPermissionError("无权删除其他用户的个人凭据档案")
            provider = str(row["provider"])
            was_active = bool(row["is_active"])
            connection.execute(
                """
                DELETE FROM protocol_credential_profiles
                WHERE issuer=? AND tenant_id=? AND profile_id=?
                """,
                (active_scope.issuer, active_scope.tenant_id, clean_pid),
            )
            if was_active:
                next_row = connection.execute(
                    """
                    SELECT profile_id FROM protocol_credential_profiles
                    WHERE issuer=? AND tenant_id=? AND provider=?
                      AND (visibility='tenant' OR owner_subject=?)
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (active_scope.issuer, active_scope.tenant_id, provider, active_scope.subject),
                ).fetchone()
                if next_row is not None:
                    connection.execute(
                        """
                        UPDATE protocol_credential_profiles SET is_active=1
                        WHERE issuer=? AND tenant_id=? AND profile_id=?
                        """,
                        (active_scope.issuer, active_scope.tenant_id, str(next_row["profile_id"])),
                    )
            self._commit(connection)
            return True
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    # ---------------- Tier 2: Service-Scoped Environments ----------------

    def upsert_service_environment(
        self,
        *,
        service_id: str,
        env_id: str,
        protocol_id: str,
        name: str,
        tag: str = "PROD",
        provider_profile_id: str = "",
        endpoint: str = "",
        region: str = "",
        auth_scheme: str = "",
        auth_config: dict[str, Any] | None = None,
        auth_secrets: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
        activate: bool = False,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        clean_sid = str(service_id or "").strip().lower()
        clean_eid = str(env_id or "").strip()
        clean_proto = str(protocol_id or "").strip().lower()
        clean_name = str(name or clean_eid).strip()
        if not clean_sid or not clean_eid or not clean_proto:
            raise ValueError("service_id、env_id 与 protocol_id 不能为空")

        now = time.time()
        keyring = self._keyring()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT * FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            ).fetchone()

            existing_secrets: dict[str, Any] = {}
            created_at = now
            was_active = False
            if existing is not None:
                created_at = float(existing["created_at"])
                was_active = bool(existing["is_active"])
                old_cipher = bytes(existing["secrets_ciphertext"] or b"")
                if old_cipher:
                    existing_secrets = keyring.unseal_json(
                        t_scope,
                        visibility="tenant",
                        record_kind="protocol_service_env",
                        record_id=f"{clean_sid}:{clean_eid}",
                        key_id=str(existing["secrets_key_id"] or ""),
                        ciphertext=old_cipher,
                    )

            merged_secrets = _merge_secrets_preserving_masked(auth_secrets, existing_secrets)
            if _has_nonempty_secret(merged_secrets):
                key_id, ciphertext = keyring.seal_json(
                    t_scope,
                    visibility="tenant",
                    record_kind="protocol_service_env",
                    record_id=f"{clean_sid}:{clean_eid}",
                    secret_dict=merged_secrets,
                )
            else:
                key_id, ciphertext = "", b""

            cnt_row = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            existing_count = int(cnt_row["cnt"] or 0) if cnt_row else 0
            should_activate = bool(activate or was_active or (existing is None and existing_count == 0))
            if should_activate:
                connection.execute(
                    """
                    UPDATE protocol_service_environments SET is_active=0
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid),
                )

            connection.execute(
                """
                INSERT INTO protocol_service_environments (
                    issuer, tenant_id, service_id, env_id, protocol_id, name, tag,
                    provider_profile_id, endpoint, region, auth_scheme,
                    auth_config_json, extra_json, secrets_key_id, secrets_ciphertext,
                    is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, service_id, env_id) DO UPDATE SET
                    protocol_id=excluded.protocol_id,
                    name=excluded.name,
                    tag=excluded.tag,
                    provider_profile_id=excluded.provider_profile_id,
                    endpoint=excluded.endpoint,
                    region=excluded.region,
                    auth_scheme=excluded.auth_scheme,
                    auth_config_json=excluded.auth_config_json,
                    extra_json=excluded.extra_json,
                    secrets_key_id=excluded.secrets_key_id,
                    secrets_ciphertext=excluded.secrets_ciphertext,
                    is_active=excluded.is_active,
                    updated_at=excluded.updated_at
                """,
                (
                    t_scope.issuer,
                    t_scope.tenant_id,
                    clean_sid,
                    clean_eid,
                    clean_proto,
                    clean_name,
                    str(tag or "PROD").strip().upper()[:12] or "PROD",
                    str(provider_profile_id or "").strip(),
                    str(endpoint or "").strip(),
                    str(region or "").strip(),
                    str(auth_scheme or "").strip().lower(),
                    json.dumps(dict(auth_config or {}), ensure_ascii=False),
                    json.dumps(dict(extra or {}), ensure_ascii=False),
                    key_id,
                    ciphertext,
                    1 if should_activate else 0,
                    created_at,
                    now,
                ),
            )
            saved = connection.execute(
                """
                SELECT * FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            ).fetchone()
            self._commit(connection)
            assert saved is not None
            return self._unseal_service_row(keyring, t_scope, saved, include_secrets=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def service_env_version_stamp(
        self,
        scope: AuthScope | None = None,
    ) -> tuple[str, str, str, int, float, tuple[tuple[str, str], ...]]:
        """Return lightweight version stamp for service env cache invalidation."""
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            row = connection.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), 0.0) AS max_ts
                FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchone()
            active_rows = connection.execute(
                """
                SELECT service_id, env_id
                FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND is_active=1
                ORDER BY service_id, env_id
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchall()
            return (
                self.db_path,
                t_scope.issuer,
                t_scope.tenant_id,
                int(row["cnt"] or 0),
                float(row["max_ts"] or 0.0),
                tuple((str(r["service_id"]), str(r["env_id"])) for r in active_rows),
            )
        finally:
            connection.close()

    def list_service_environments(
        self,
        service_id: str | None = None,
        *,
        scope: AuthScope | None = None,
        include_secrets: bool = False,
        auto_migrate: bool = False,
    ) -> list[dict[str, Any]]:
        active_scope = self._resolve_scope(scope)
        if auto_migrate:
            self._ensure_legacy_migrated(active_scope)
        t_scope = self._tenant_scope(active_scope)
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            if service_id:
                rows = connection.execute(
                    """
                    SELECT * FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                    ORDER BY is_active DESC, created_at ASC, env_id ASC
                    """,
                    (t_scope.issuer, t_scope.tenant_id, str(service_id).strip().lower()),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=?
                    ORDER BY service_id ASC, is_active DESC, created_at ASC, env_id ASC
                    """,
                    (t_scope.issuer, t_scope.tenant_id),
                ).fetchall()
            keyring = self._keyring() if include_secrets else VaultKeyring(key=b"\x00" * 32)
            return [
                self._unseal_service_row(keyring, t_scope, row, include_secrets=include_secrets)
                for row in rows
            ]
        finally:
            connection.close()

    def get_service_environment(
        self,
        service_id: str,
        env_id: str | None = None,
        *,
        scope: AuthScope | None = None,
        include_secrets: bool = False,
    ) -> dict[str, Any] | None:
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        clean_sid = str(service_id or "").strip().lower()
        if not clean_sid:
            return None
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            if env_id:
                row = connection.execute(
                    """
                    SELECT * FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid, str(env_id).strip()),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                    ORDER BY is_active DESC, created_at ASC LIMIT 1
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid),
                ).fetchone()
            if row is None:
                return None
            keyring = self._keyring() if include_secrets else VaultKeyring(key=b"\x00" * 32)
            return self._unseal_service_row(keyring, t_scope, row, include_secrets=include_secrets)
        finally:
            connection.close()

    def activate_service_environment(
        self,
        service_id: str,
        env_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        clean_sid = str(service_id or "").strip().lower()
        clean_eid = str(env_id or "").strip()
        now = time.time()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            ).fetchone()
            if row is None:
                raise KeyError(f"服务 '{service_id}' 下不存在环境 '{env_id}'")
            connection.execute(
                """
                UPDATE protocol_service_environments SET is_active=0
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            )
            connection.execute(
                """
                UPDATE protocol_service_environments SET is_active=1, updated_at=?
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (now, t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            )
            saved = connection.execute(
                """
                SELECT * FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            ).fetchone()
            self._commit(connection)
            assert saved is not None
            return self._unseal_service_row(
                VaultKeyring(key=b"\x00" * 32), t_scope, saved, include_secrets=False
            )
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def delete_service_environment(
        self,
        service_id: str,
        env_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> bool:
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        clean_sid = str(service_id or "").strip().lower()
        clean_eid = str(env_id or "").strip()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            ).fetchone()
            if row is None:
                self._rollback(connection)
                return False
            was_active = bool(row["is_active"])
            connection.execute(
                """
                DELETE FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            )
            if was_active:
                next_row = connection.execute(
                    """
                    SELECT env_id FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid),
                ).fetchone()
                if next_row is not None:
                    connection.execute(
                        """
                        UPDATE protocol_service_environments SET is_active=1
                        WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                        """,
                        (t_scope.issuer, t_scope.tenant_id, clean_sid, str(next_row["env_id"])),
                    )
            self._commit(connection)
            return True
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    # ---------------- Unified Resolution & ExecutionContext ----------------

    def resolve_credential_profile(
        self,
        service_id: str,
        protocol_id: str,
        *,
        env_id: str | None = None,
        scope: AuthScope | None = None,
        include_secrets: bool = True,
        legacy_config: dict[str, Any] | None = None,
    ) -> ResolvedCredentialProfile:
        active_scope = self._resolve_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        clean_proto = str(protocol_id or "").strip().lower()
        requested_eid = str(env_id or "").strip() or None
        if legacy_config is None:
            self._ensure_legacy_migrated(active_scope)

        # Step A: Check Tier 2 service-level environment (exact match or active)
        svc_env = self.get_service_environment(
            clean_sid,
            env_id=requested_eid,
            scope=active_scope,
            include_secrets=include_secrets,
        )
        if svc_env is not None:
            provider_pid = str(svc_env.get("provider_profile_id") or "").strip()
            base_profile: dict[str, Any] | None = None
            if provider_pid:
                base_profile = self.get_provider_profile(
                    provider_pid,
                    scope=active_scope,
                    include_secrets=include_secrets,
                )
                if base_profile is None:
                    raise KeyError(f"关联的厂商凭据档案 '{provider_pid}' 不存在")

            merged_cfg = {
                **(base_profile.get("auth_config") or {} if base_profile else {}),
                **(svc_env.get("auth_config") or {}),
            }
            merged_sec = {
                **(base_profile.get("auth_secrets") or {} if base_profile else {}),
                **(svc_env.get("auth_secrets") or {}),
            }
            merged_extra = {
                **(base_profile.get("extra") or {} if base_profile else {}),
                **(svc_env.get("extra") or {}),
            }
            merged_defaults: dict[str, Any] = {}
            if base_profile and isinstance((base_profile.get("extra") or {}).get("default_params"), dict):
                merged_defaults.update((base_profile.get("extra") or {})["default_params"])
            if isinstance((svc_env.get("extra") or {}).get("default_params"), dict):
                merged_defaults.update((svc_env.get("extra") or {})["default_params"])
            raw_svc_scheme = str(svc_env.get("auth_scheme") or "").strip().lower()
            inherited_scheme = (
                str(base_profile.get("auth_scheme") or "").strip().lower()
                if base_profile is not None
                else ""
            )
            resolved_scheme = (
                raw_svc_scheme
                if raw_svc_scheme and not (raw_svc_scheme == "none" and inherited_scheme)
                else (inherited_scheme or "none")
            )
            return ResolvedCredentialProfile(
                env_id=str(svc_env["env_id"]),
                env_name=str(svc_env["name"]),
                env_tag=str(svc_env.get("tag") or "PROD"),
                endpoint=str(
                    svc_env.get("endpoint")
                    or (base_profile.get("endpoint") if base_profile else "")
                    or ""
                ),
                region=str(
                    svc_env.get("region")
                    or (base_profile.get("region") if base_profile else "")
                    or ""
                ),
                auth_scheme=resolved_scheme,
                auth_config=merged_cfg,
                auth_secrets=merged_sec if include_secrets else {},
                default_params=merged_defaults,
                extra=merged_extra,
            )

        # Step B: Check Tier 1 provider-shared credential profiles
        driver = protocol_registry.get(clean_proto)
        if driver is not None and driver.capabilities.credential_scope_mode == "provider_shared":
            provider = driver.capabilities.provider
            if requested_eid:
                prof = self.get_provider_profile(
                    requested_eid,
                    scope=active_scope,
                    include_secrets=include_secrets,
                )
                if prof is not None and prof.get("provider") == provider:
                    prof_extra = dict(prof.get("extra") or {})
                    prof_defaults = (
                        dict(prof_extra["default_params"])
                        if isinstance(prof_extra.get("default_params"), dict)
                        else {}
                    )
                    return ResolvedCredentialProfile(
                        env_id=str(prof["profile_id"]),
                        env_name=str(prof["name"]),
                        env_tag=str(prof.get("tag") or "PROD"),
                        endpoint=str(prof.get("endpoint") or ""),
                        region=str(prof.get("region") or ""),
                        auth_scheme=str(prof.get("auth_scheme") or "none"),
                        auth_config=dict(prof.get("auth_config") or {}),
                        auth_secrets=dict(prof.get("auth_secrets") or {}) if include_secrets else {},
                        default_params=prof_defaults,
                        extra=prof_extra,
                    )
            else:
                profiles = self.list_provider_profiles(
                    provider=provider,
                    scope=active_scope,
                    include_secrets=include_secrets,
                )
                if profiles:
                    prof = next((p for p in profiles if p.get("is_active")), profiles[0])
                    prof_extra = dict(prof.get("extra") or {})
                    prof_defaults = (
                        dict(prof_extra["default_params"])
                        if isinstance(prof_extra.get("default_params"), dict)
                        else {}
                    )
                    return ResolvedCredentialProfile(
                        env_id=str(prof["profile_id"]),
                        env_name=str(prof["name"]),
                        env_tag=str(prof.get("tag") or "PROD"),
                        endpoint=str(prof.get("endpoint") or ""),
                        region=str(prof.get("region") or ""),
                        auth_scheme=str(prof.get("auth_scheme") or "none"),
                        auth_config=dict(prof.get("auth_config") or {}),
                        auth_secrets=dict(prof.get("auth_secrets") or {}) if include_secrets else {},
                        default_params=prof_defaults,
                        extra=prof_extra,
                    )

        # Step C: Transitional fallback to legacy stores
        if clean_proto == "openapi_http":
            from core.openapi_store import OpenApiServiceStore

            oa_rec = OpenApiServiceStore(db_path=self.db_path).get_service_environment_runtime(
                clean_sid,
                env_id=requested_eid,
                scope=active_scope,
                include_secrets=include_secrets,
            )
            if oa_rec is None:
                raise KeyError(f"当前租户下未找到 OpenAPI 服务 '{clean_sid}'")
            return ResolvedCredentialProfile(
                env_id=str(oa_rec.get("env_id") or oa_rec.get("active_env_id") or "default"),
                env_name=str(oa_rec.get("env_name") or oa_rec.get("active_env_name") or "默认环境"),
                env_tag=str(oa_rec.get("env_tag") or oa_rec.get("active_env_tag") or "PROD"),
                endpoint=str(oa_rec.get("base_url") or ""),
                region="",
                auth_scheme=str(oa_rec.get("auth_type") or "none").lower(),
                auth_config=dict(oa_rec.get("auth_config") or {}),
                auth_secrets=dict(oa_rec.get("auth_secrets") or {}) if include_secrets else {},
                extra={},
            )

        if clean_proto in {"tc_im_v4", "tc_api3"}:
            from core.config import (
                DEFAULT_ADMIN_USER,
                DEFAULT_SDK_APP_ID,
                DEFAULT_TC_REGION,
                DEFAULT_TIM_DOMAIN,
                load_config,
                load_config_for_env,
            )

            cfg = (
                dict(legacy_config)
                if legacy_config is not None
                else (load_config_for_env(requested_eid) if requested_eid else load_config())
            )
            resolved_eid = str(cfg.get("id") or cfg.get("active_env_id") or "default")
            resolved_name = str(cfg.get("name") or resolved_eid)
            resolved_tag = str(cfg.get("tag") or "PROD")
            if clean_proto == "tc_im_v4":
                return ResolvedCredentialProfile(
                    env_id=resolved_eid,
                    env_name=resolved_name,
                    env_tag=resolved_tag,
                    endpoint=str(cfg.get("domain") or DEFAULT_TIM_DOMAIN),
                    region="",
                    auth_scheme="tc_im_usersig",
                    auth_config={
                        "sdkappid": cfg.get("sdkappid") or DEFAULT_SDK_APP_ID,
                        "admin_user": cfg.get("admin_user") or DEFAULT_ADMIN_USER,
                    },
                    auth_secrets={"secret_key": str(cfg.get("secret_key") or "")}
                    if include_secrets
                    else {},
                    extra={},
                )
            endpoint_key = f"tc_{clean_sid}_endpoint"
            ep = cfg.get(endpoint_key) or (cfg.get("tc_endpoint") if clean_sid == "live" else "") or ""
            secret_id = cfg.get("tc_secret_id") or cfg.get("secret_id") or ""
            secret_key = cfg.get("tc_secret_key") or cfg.get("secret_key") or ""
            return ResolvedCredentialProfile(
                env_id=resolved_eid,
                env_name=resolved_name,
                env_tag=resolved_tag,
                endpoint=str(ep),
                region=str(cfg.get("tc_region") or cfg.get("region") or DEFAULT_TC_REGION),
                auth_scheme="tc3_hmac_sha256",
                auth_config={},
                auth_secrets={
                    "secret_id": str(secret_id),
                    "secret_key": str(secret_key),
                }
                if include_secrets
                else {},
                extra={},
            )

        raise KeyError(
            f"未找到服务 '{clean_sid}' (协议 '{clean_proto}') 对应的环境凭据 '{requested_eid or 'active'}'"
        )

    def build_execution_context(
        self,
        *,
        service_id: str,
        protocol_id: str,
        env_id: str | None = None,
        auth_scope: AuthScope | None = None,
        actor_subject: str | None = None,
        is_operator: bool = True,
        is_admin: bool = False,
        include_secrets: bool = True,
        legacy_config: dict[str, Any] | None = None,
    ) -> ExecutionContext:
        active_scope = self._resolve_scope(auth_scope)
        clean_sid = str(service_id or "").strip().lower()
        profile = self.resolve_credential_profile(
            clean_sid,
            protocol_id,
            env_id=env_id,
            scope=active_scope,
            include_secrets=include_secrets,
            legacy_config=legacy_config,
        )
        return ExecutionContext(
            auth_scope=active_scope,
            actor_subject=actor_subject if actor_subject is not None else (active_scope.subject or "local"),
            is_operator=bool(is_operator),
            is_admin=bool(is_admin),
            service_env_bindings={clean_sid: profile.env_id},
            credential_profiles={clean_sid: profile},
        )

    # ---------------- Idempotent Migration & Unified Listing ----------------

    def _ensure_legacy_migrated(self, scope: AuthScope) -> None:
        """Auto-migrate legacy EnvVault/OpenAPI records at most once per tenant scope."""
        t_scope = self._tenant_scope(scope)
        stamp = (self.db_path, t_scope.issuer, t_scope.tenant_id)
        with _schema_lock:
            if stamp in _migrated_scopes:
                return
        conn = _ensure_unified_vault_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT 1 FROM protocol_vault_migrations
                WHERE issuer=? AND tenant_id=? AND source_kind='legacy_stores'
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchone()
        finally:
            conn.close()
        if row is not None:
            with _schema_lock:
                _migrated_scopes.add(stamp)
            return
        self.migrate_legacy_stores(scope=scope)
        with _schema_lock:
            _migrated_scopes.add(stamp)

    def migrate_legacy_stores(self, scope: AuthScope | None = None) -> dict[str, int]:
        """Idempotently copy legacy EnvVaultStore & OpenApiServiceStore records into unified tables."""
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        counts = {"provider_profiles": 0, "service_environments": 0, "skipped": 0}

        # 1. Legacy EnvVaultStore (Tencent Cloud IM + API 3.0)
        from core.config import is_field_sensitive
        from core.env_vault import EnvVaultStore

        legacy_raw = EnvVaultStore(db_path=self.db_path).load_raw(
            scope=active_scope,
            is_sensitive_fn=is_field_sensitive,
        )
        legacy_active_id = str(legacy_raw.get("active_env_id") or "")
        for raw_env in legacy_raw.get("environments") or []:
            if not isinstance(raw_env, dict):
                continue
            eid = str(raw_env.get("id") or "").strip()
            if not eid:
                continue
            is_active = eid == legacy_active_id
            vis = str(raw_env.get("visibility") or "tenant").lower()
            name = str(raw_env.get("name") or eid)
            tag = str(raw_env.get("tag") or "PROD")

            if raw_env.get("tc_secret_id") or raw_env.get("tc_secret_key"):
                pid = f"tc__{eid}"
                if self.get_provider_profile(pid, scope=active_scope, include_secrets=False) is not None:
                    counts["skipped"] += 1
                else:
                    self.upsert_provider_profile(
                        profile_id=pid,
                        provider="tencent_cloud",
                        name=name,
                        tag=tag,
                        visibility=vis,
                        region=str(raw_env.get("tc_region") or "ap-guangzhou"),
                        endpoint=str(raw_env.get("tc_endpoint") or ""),
                        auth_scheme="tc3_hmac_sha256",
                        auth_config={"secret_id": str(raw_env.get("tc_secret_id") or "")},
                        auth_secrets={
                            "secret_id": str(raw_env.get("tc_secret_id") or ""),
                            "secret_key": str(raw_env.get("tc_secret_key") or ""),
                        },
                        activate=is_active,
                        scope=active_scope,
                    )
                    counts["provider_profiles"] += 1

                if (
                    self.get_service_environment("live", env_id=eid, scope=active_scope, include_secrets=False)
                    is None
                ):
                    live_secrets: dict[str, str] = {}
                    if raw_env.get("live_push_key"):
                        live_secrets["live_push_key"] = str(raw_env.get("live_push_key"))
                    if raw_env.get("live_play_key"):
                        live_secrets["live_play_key"] = str(raw_env.get("live_play_key"))
                    self.upsert_service_environment(
                        service_id="live",
                        env_id=eid,
                        protocol_id="tc_api3",
                        name=name,
                        tag=tag,
                        provider_profile_id=pid,
                        endpoint=str(raw_env.get("tc_endpoint") or "live.tencentcloudapi.com"),
                        region=str(raw_env.get("tc_region") or "ap-guangzhou"),
                        auth_scheme="tc3_hmac_sha256",
                        auth_secrets=live_secrets or None,
                        extra={
                            "remark": str(raw_env.get("remark") or ""),
                            "visibility": vis,
                            "live_push_domain": str(raw_env.get("live_push_domain") or ""),
                            "live_play_domain": str(raw_env.get("live_play_domain") or ""),
                            "has_live_push_key": bool(live_secrets.get("live_push_key")),
                            "has_live_play_key": bool(live_secrets.get("live_play_key")),
                        },
                        activate=is_active,
                        scope=active_scope,
                    )
                    counts["service_environments"] += 1

            if raw_env.get("sdkappid") or raw_env.get("secret_key"):
                if (
                    self.get_service_environment("im", env_id=eid, scope=active_scope, include_secrets=False)
                    is not None
                ):
                    counts["skipped"] += 1
                else:
                    self.upsert_service_environment(
                        service_id="im",
                        env_id=eid,
                        protocol_id="tc_im_v4",
                        name=name,
                        tag=tag,
                        endpoint=str(raw_env.get("domain") or "console.tim.qq.com"),
                        auth_scheme="tc_im_usersig",
                        auth_config={
                            "sdkappid": raw_env.get("sdkappid"),
                            "admin_user": str(raw_env.get("admin_user") or "administrator"),
                        },
                        auth_secrets={"secret_key": str(raw_env.get("secret_key") or "")},
                        extra={
                            "remark": str(raw_env.get("remark") or ""),
                            "visibility": vis,
                            "delay_sec": float(raw_env.get("delay_sec") or 0.05),
                        },
                        activate=is_active,
                        scope=active_scope,
                    )
                    counts["service_environments"] += 1

        # 2. Legacy OpenApiServiceStore
        from core.openapi_store import OpenApiServiceStore

        oa_store = OpenApiServiceStore(db_path=self.db_path)
        for svc in oa_store.list_services(scope=active_scope, include_catalog=False):
            sid = str(svc.get("service_id") or "").strip().lower()
            if not sid:
                continue
            active_oa_eid = str(svc.get("active_env_id") or "default")
            for env_entry in svc.get("environments") or []:
                if not isinstance(env_entry, dict):
                    continue
                eid = str(env_entry.get("id") or "").strip()
                if not eid:
                    continue
                if (
                    self.get_service_environment(sid, env_id=eid, scope=active_scope, include_secrets=False)
                    is not None
                ):
                    counts["skipped"] += 1
                    continue
                runtime_rec = oa_store.get_service_environment_runtime(
                    sid,
                    env_id=eid,
                    scope=active_scope,
                    include_secrets=True,
                )
                if runtime_rec is None:
                    continue
                self.upsert_service_environment(
                    service_id=sid,
                    env_id=eid,
                    protocol_id="openapi_http",
                    name=str(runtime_rec.get("env_name") or eid),
                    tag=str(runtime_rec.get("env_tag") or "PROD"),
                    endpoint=str(runtime_rec.get("base_url") or ""),
                    auth_scheme=str(runtime_rec.get("auth_type") or "none").lower(),
                    auth_config=dict(runtime_rec.get("auth_config") or {}),
                    auth_secrets=dict(runtime_rec.get("auth_secrets") or {}),
                    activate=(eid == active_oa_eid),
                    scope=active_scope,
                )
                counts["service_environments"] += 1

        now = time.time()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO protocol_vault_migrations (
                    issuer, tenant_id, source_kind, migrated_at, migrated_count
                ) VALUES (?, ?, 'legacy_stores', ?, ?)
                ON CONFLICT(issuer, tenant_id, source_kind) DO UPDATE SET
                    migrated_at=excluded.migrated_at,
                    migrated_count=excluded.migrated_count
                """,
                (
                    t_scope.issuer,
                    t_scope.tenant_id,
                    now,
                    counts["provider_profiles"] + counts["service_environments"],
                ),
            )
            self._commit(connection)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()
        return counts

    def sync_openapi_service_environments(
        self,
        service_id: str,
        *,
        scope: AuthScope | None = None,
    ) -> None:
        """Keep migrated OpenAPI service environments synced with OpenApiServiceStore."""
        active_scope = self._resolve_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        if not clean_sid:
            return
        from core.openapi_store import OpenApiServiceStore

        oa_store = OpenApiServiceStore(db_path=self.db_path)
        svc = oa_store.get_service(clean_sid, scope=active_scope, include_catalog=False)
        existing = self.list_service_environments(
            service_id=clean_sid, scope=active_scope, include_secrets=False
        )
        if svc is None:
            for item in existing:
                if item.get("protocol_id") == "openapi_http":
                    self.delete_service_environment(clean_sid, str(item["env_id"]), scope=active_scope)
            return

        # Only sync if this service already has rows in unified vault
        if not existing:
            return
        oa_envs = svc.get("environments") or []
        oa_ids = {str(e.get("id") or "").strip() for e in oa_envs if isinstance(e, dict)}
        for item in existing:
            eid = str(item["env_id"])
            if item.get("protocol_id") == "openapi_http" and not item.get("provider_profile_id") and eid not in oa_ids:
                self.delete_service_environment(clean_sid, eid, scope=active_scope)

        active_oa_eid = str(svc.get("active_env_id") or "default")
        for env_entry in oa_envs:
            if not isinstance(env_entry, dict):
                continue
            eid = str(env_entry.get("id") or "").strip()
            if not eid:
                continue
            runtime_rec = oa_store.get_service_environment_runtime(
                clean_sid,
                env_id=eid,
                scope=active_scope,
                include_secrets=True,
            )
            if runtime_rec is None:
                continue
            self.upsert_service_environment(
                service_id=clean_sid,
                env_id=eid,
                protocol_id="openapi_http",
                name=str(runtime_rec.get("env_name") or eid),
                tag=str(runtime_rec.get("env_tag") or "PROD"),
                endpoint=str(runtime_rec.get("base_url") or ""),
                auth_scheme=str(runtime_rec.get("auth_type") or "none").lower(),
                auth_config=dict(runtime_rec.get("auth_config") or {}),
                auth_secrets=dict(runtime_rec.get("auth_secrets") or {}),
                activate=(eid == active_oa_eid),
                scope=active_scope,
            )

    def list_all_environments(self, scope: AuthScope | None = None) -> dict[str, list[dict[str, Any]]]:
        """List non-secret provider profiles and service environments across unified + OpenAPI stores."""
        active_scope = self._resolve_scope(scope)
        provider_profiles = self.list_provider_profiles(scope=active_scope, include_secrets=False)
        service_envs = self.list_service_environments(scope=active_scope, include_secrets=False)
        seen_svc_envs = {
            (str(item["service_id"]).lower(), str(item["env_id"]))
            for item in service_envs
        }

        try:
            from core.openapi_store import OpenApiServiceStore

            for svc in OpenApiServiceStore(db_path=self.db_path).list_services(
                scope=active_scope, include_catalog=False
            ):
                sid = str(svc.get("service_id") or "").strip().lower()
                if not sid:
                    continue
                for env in svc.get("environments") or []:
                    if not isinstance(env, dict):
                        continue
                    eid = str(env.get("id") or "").strip()
                    if not eid or (sid, eid) in seen_svc_envs:
                        continue
                    seen_svc_envs.add((sid, eid))
                    service_envs.append(
                        {
                            "service_id": sid,
                            "env_id": eid,
                            "protocol_id": "openapi_http",
                            "name": str(env.get("name") or eid),
                            "tag": str(env.get("tag") or "PROD"),
                            "provider_profile_id": "",
                            "endpoint": str(env.get("base_url") or ""),
                            "region": "",
                            "auth_scheme": str(env.get("auth_type") or "none").lower(),
                            "auth_config": dict(env.get("auth_config") or {}),
                            "extra": {},
                            "is_active": bool(env.get("is_active")),
                            "has_credentials": bool(env.get("has_credentials")),
                        }
                    )
        except Exception:
            pass

        return {
            "provider_profiles": provider_profiles,
            "service_environments": service_envs,
        }

    def snapshot_active_env_pins(self, scope: AuthScope | None = None) -> dict[str, str]:
        """Return ``{service_id: active_env_id}`` across Unified Vault + OpenAPI stores."""
        active_scope = self._resolve_scope(scope)
        t_scope = self._tenant_scope(active_scope)
        self._ensure_legacy_migrated(active_scope)
        pins: dict[str, str] = {}
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            rows = connection.execute(
                """
                SELECT service_id, env_id
                FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND is_active=1
                ORDER BY updated_at DESC, env_id ASC
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchall()
            for row in rows:
                sid = str(row["service_id"] or "").strip().lower()
                eid = str(row["env_id"] or "").strip()
                if sid and eid and sid not in pins:
                    pins[sid] = eid
        finally:
            connection.close()

        try:
            from core.openapi_store import OpenApiServiceStore

            legacy_pins = OpenApiServiceStore(db_path=self.db_path).snapshot_active_env_pins(
                active_scope
            )
            for sid, eid in (legacy_pins or {}).items():
                if sid and eid:
                    pins.setdefault(str(sid).strip().lower(), str(eid).strip())
        except Exception:
            pass
        return pins

    # ---------------- Unified Service UI Metadata (for built-in & any service) ----------------

    def ensure_legacy_migrated(self, scope: AuthScope | None = None) -> None:
        self._ensure_legacy_migrated(self._resolve_scope(scope))

    def list_service_ui_metadata(self, scope: AuthScope | None = None) -> dict[str, dict[str, Any]]:
        t_scope = self._tenant_scope(self._resolve_scope(scope))
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            rows = connection.execute(
                "SELECT * FROM service_ui_metadata WHERE issuer=? AND tenant_id=?",
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                try:
                    tags = json.loads(str(r["tags_json"] or "[]"))
                except (TypeError, ValueError):
                    tags = []
                try:
                    sf = json.loads(str(r["summary_fields_json"] or "[]"))
                except (TypeError, ValueError):
                    sf = []
                out[str(r["service_id"])] = {
                    "business_group": str(r["business_group"] or ""),
                    "tags": tags if isinstance(tags, list) else [],
                    "summary_fields": sf if isinstance(sf, list) else [],
                }
            return out
        finally:
            connection.close()

    def get_service_ui_metadata(self, service_id: str, scope: AuthScope | None = None) -> dict[str, Any]:
        return self.list_service_ui_metadata(scope=scope).get(
            str(service_id or "").strip().lower(),
            {"business_group": "", "tags": [], "summary_fields": []},
        )

    def upsert_service_ui_metadata(
        self,
        service_id: str,
        *,
        business_group: str | None = None,
        tags: list[str] | None = None,
        summary_fields: list[list[str]] | None = None,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(self._resolve_scope(scope))
        clean_sid = str(service_id or "").strip().lower()
        now = time.time()
        connection = _ensure_unified_vault_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM service_ui_metadata WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            next_group = (
                str(business_group).strip()
                if business_group is not None
                else (str(existing["business_group"] or "") if existing else "")
            )
            next_tags = (
                [str(t).strip() for t in tags if str(t).strip()]
                if tags is not None
                else (json.loads(str(existing["tags_json"] or "[]")) if existing else [])
            )
            if summary_fields is not None:
                next_sf = [
                    [str(pair[0]).strip(), str(pair[1]).strip() if len(pair) > 1 and str(pair[1]).strip() else str(pair[0]).strip()]
                    for pair in summary_fields
                    if isinstance(pair, (list, tuple)) and len(pair) >= 1 and str(pair[0]).strip()
                ]
            else:
                next_sf = json.loads(str(existing["summary_fields_json"] or "[]")) if existing else []

            connection.execute(
                """
                INSERT INTO service_ui_metadata (
                    issuer, tenant_id, service_id, business_group, tags_json, summary_fields_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, service_id) DO UPDATE SET
                    business_group=excluded.business_group,
                    tags_json=excluded.tags_json,
                    summary_fields_json=excluded.summary_fields_json,
                    updated_at=excluded.updated_at
                """,
                (
                    t_scope.issuer,
                    t_scope.tenant_id,
                    clean_sid,
                    next_group,
                    json.dumps(next_tags, ensure_ascii=False),
                    json.dumps(next_sf, ensure_ascii=False),
                    now,
                ),
            )
            self._commit(connection)
            return {
                "business_group": next_group,
                "tags": next_tags,
                "summary_fields": next_sf,
            }
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()
