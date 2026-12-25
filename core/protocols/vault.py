"""Unified two-tier credential vault with AES-256-GCM encryption and tenant/owner AAD binding."""

from __future__ import annotations

from contextlib import suppress
import json
import sqlite3
import time
import uuid
from typing import Any

from core.db_backend import DbIntegrityError, acquire_tx_lock, is_postgres_url
from core.env_vault import EnvVaultPermissionError, VaultKeyring
from core.persistence import database_path
from core.runtime_context import AuthScope, runtime_auth_scope
from .models import ResolvedCredentialProfile, ExecutionContext
from .registry import protocol_registry
from .vault_migration import VaultMigrationMixin
from .vault_schema import (
    UNIFIED_VAULT_SCHEMA_SQL,
    _ALL_MASK_RE,
    _KNOWN_MASKS,
    _PARTIAL_MASK_RE,
    _PREFIX_MASK_RE,
    _ensure_unified_vault_schema,
    _has_nonempty_secret,
    _is_masked_secret,
    _json_dict,
    _merge_secrets_preserving_masked,
    _normalize_visibility,
    reset_unified_vault_schema_cache,
    is_masked_secret_placeholder,
)

class UnifiedCredentialVault(VaultMigrationMixin):
    """Two-tier AES-256-GCM encrypted store unifying provider-shared and service-scoped credentials."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def _keyring(self) -> VaultKeyring:
        return VaultKeyring(db_path=self.db_path)

    @staticmethod
    def _commit(connection: Any) -> None:
        from core.db_backend import commit_if_needed

        commit_if_needed(connection)

    @staticmethod
    def _rollback(connection: Any) -> None:
        from core.db_backend import rollback_if_needed

        rollback_if_needed(connection)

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
        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
        visibility = _normalize_visibility(row["visibility"]) if "visibility" in row_keys else "tenant"
        owner_subject = str(row["owner_subject"] or "") if "owner_subject" in row_keys else ""
        unseal_scope = AuthScope(
            issuer=t_scope.issuer,
            tenant_id=t_scope.tenant_id,
            subject=owner_subject if visibility == "personal" else "",
        )
        raw_cipher = bytes(row["secrets_ciphertext"] or b"")
        secrets_map: dict[str, Any] = {}
        if include_secrets and raw_cipher:
            try:
                secrets_map = keyring.unseal_json(
                    unseal_scope,
                    visibility=visibility,
                    record_kind="protocol_service_env",
                    record_id=f"{service_id}:{env_id}",
                    key_id=str(row["secrets_key_id"] or ""),
                    ciphertext=raw_cipher,
                )
            except Exception:
                # Backward-compat fallback for pre-migration rows sealed with tenant-only AAD.
                if visibility == "personal":
                    secrets_map = keyring.unseal_json(
                        t_scope,
                        visibility="tenant",
                        record_kind="protocol_service_env",
                        record_id=f"{service_id}:{env_id}",
                        key_id=str(row["secrets_key_id"] or ""),
                        ciphertext=raw_cipher,
                    )
                else:
                    raise
        has_creds = bool(raw_cipher)
        if include_secrets:
            has_creds = _has_nonempty_secret(secrets_map)
        out: dict[str, Any] = {
            "service_id": service_id,
            "env_id": env_id,
            "protocol_id": str(row["protocol_id"]),
            "name": str(row["name"]),
            "tag": str(row["tag"] or "PROD"),
            "visibility": visibility,
            "owner_subject": owner_subject,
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

            if vis == "personal":
                sibling_count_row = connection.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM protocol_credential_profiles
                    WHERE issuer=? AND tenant_id=? AND provider=?
                      AND visibility='personal' AND owner_subject=?
                    """,
                    (active_scope.issuer, active_scope.tenant_id, clean_provider, active_scope.subject),
                ).fetchone()
            else:
                sibling_count_row = connection.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM protocol_credential_profiles
                    WHERE issuer=? AND tenant_id=? AND provider=?
                      AND visibility='tenant'
                    """,
                    (active_scope.issuer, active_scope.tenant_id, clean_provider),
                ).fetchone()
            sibling_count = int(sibling_count_row["cnt"] or 0) if sibling_count_row else 0
            should_activate = bool(activate or was_active or (existing is None and sibling_count == 0))
            if should_activate:
                if vis == "personal":
                    connection.execute(
                        """
                        UPDATE protocol_credential_profiles
                        SET is_active=0
                        WHERE issuer=? AND tenant_id=? AND provider=?
                          AND visibility='personal' AND owner_subject=?
                        """,
                        (active_scope.issuer, active_scope.tenant_id, clean_provider, active_scope.subject),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE protocol_credential_profiles
                        SET is_active=0
                        WHERE issuer=? AND tenant_id=? AND provider=?
                          AND visibility='tenant'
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
                    ORDER BY created_at ASC, profile_id ASC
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
                    ORDER BY provider ASC, created_at ASC, profile_id ASC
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
            row_vis = _normalize_visibility(row["visibility"])
            if row_vis == "personal" and str(row["owner_subject"] or "") != active_scope.subject:
                raise EnvVaultPermissionError("无权激活其他用户的个人凭据档案")
            provider = str(row["provider"])
            if row_vis == "personal":
                connection.execute(
                    """
                    UPDATE protocol_credential_profiles SET is_active=0
                    WHERE issuer=? AND tenant_id=? AND provider=?
                      AND visibility='personal' AND owner_subject=?
                    """,
                    (active_scope.issuer, active_scope.tenant_id, provider, active_scope.subject),
                )
            else:
                connection.execute(
                    """
                    UPDATE protocol_credential_profiles SET is_active=0
                    WHERE issuer=? AND tenant_id=? AND provider=?
                      AND visibility='tenant'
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
                row_vis = _normalize_visibility(row["visibility"]) if "visibility" in row.keys() else "tenant"
                if row_vis == "personal":
                    next_row = connection.execute(
                        """
                        SELECT profile_id FROM protocol_credential_profiles
                        WHERE issuer=? AND tenant_id=? AND provider=?
                          AND visibility='personal' AND owner_subject=?
                        ORDER BY created_at ASC LIMIT 1
                        """,
                        (active_scope.issuer, active_scope.tenant_id, provider, active_scope.subject),
                    ).fetchone()
                else:
                    next_row = connection.execute(
                        """
                        SELECT profile_id FROM protocol_credential_profiles
                        WHERE issuer=? AND tenant_id=? AND provider=?
                          AND visibility='tenant'
                        ORDER BY created_at ASC LIMIT 1
                        """,
                        (active_scope.issuer, active_scope.tenant_id, provider),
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
        visibility: str = "tenant",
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
        clean_vis = _normalize_visibility(visibility)
        owner_subject = active_scope.subject if clean_vis == "personal" else ""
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
                existing_vis = _normalize_visibility(existing["visibility"]) if "visibility" in existing.keys() else "tenant"
                existing_owner = str(existing["owner_subject"] or "") if "owner_subject" in existing.keys() else ""
                if existing_vis == "personal" and existing_owner != active_scope.subject:
                    raise EnvVaultPermissionError("无权修改其他用户的个人服务环境")
                created_at = float(existing["created_at"])
                was_active = bool(existing["is_active"])
                old_cipher = bytes(existing["secrets_ciphertext"] or b"")
                if old_cipher:
                    old_scope = AuthScope(
                        issuer=t_scope.issuer,
                        tenant_id=t_scope.tenant_id,
                        subject=existing_owner if existing_vis == "personal" else "",
                    )
                    try:
                        existing_secrets = keyring.unseal_json(
                            old_scope,
                            visibility=existing_vis,
                            record_kind="protocol_service_env",
                            record_id=f"{clean_sid}:{clean_eid}",
                            key_id=str(existing["secrets_key_id"] or ""),
                            ciphertext=old_cipher,
                        )
                    except Exception:
                        if existing_vis == "personal":
                            existing_secrets = keyring.unseal_json(
                                t_scope,
                                visibility="tenant",
                                record_kind="protocol_service_env",
                                record_id=f"{clean_sid}:{clean_eid}",
                                key_id=str(existing["secrets_key_id"] or ""),
                                ciphertext=old_cipher,
                            )
                        else:
                            raise

            seal_scope = AuthScope(
                issuer=t_scope.issuer,
                tenant_id=t_scope.tenant_id,
                subject=owner_subject if clean_vis == "personal" else "",
            )
            merged_secrets = _merge_secrets_preserving_masked(auth_secrets, existing_secrets)
            if _has_nonempty_secret(merged_secrets):
                key_id, ciphertext = keyring.seal_json(
                    seal_scope,
                    visibility=clean_vis,
                    record_kind="protocol_service_env",
                    record_id=f"{clean_sid}:{clean_eid}",
                    secret_dict=merged_secrets,
                )
            else:
                key_id, ciphertext = "", b""

            if clean_vis == "personal":
                cnt_row = connection.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                      AND visibility='personal' AND owner_subject=?
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid, active_scope.subject),
                ).fetchone()
            else:
                cnt_row = connection.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                      AND visibility='tenant'
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid),
                ).fetchone()
            existing_count = int(cnt_row["cnt"] or 0) if cnt_row else 0
            should_activate = bool(activate or was_active or (existing is None and existing_count == 0))
            if should_activate:
                if clean_vis == "personal":
                    connection.execute(
                        """
                        UPDATE protocol_service_environments SET is_active=0
                        WHERE issuer=? AND tenant_id=? AND service_id=?
                          AND visibility='personal' AND owner_subject=?
                        """,
                        (t_scope.issuer, t_scope.tenant_id, clean_sid, active_scope.subject),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE protocol_service_environments SET is_active=0
                        WHERE issuer=? AND tenant_id=? AND service_id=?
                          AND visibility='tenant'
                        """,
                        (t_scope.issuer, t_scope.tenant_id, clean_sid),
                    )

            connection.execute(
                """
                INSERT INTO protocol_service_environments (
                    issuer, tenant_id, service_id, env_id, protocol_id, name, tag,
                    visibility, owner_subject,
                    provider_profile_id, endpoint, region, auth_scheme,
                    auth_config_json, extra_json, secrets_key_id, secrets_ciphertext,
                    is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, service_id, env_id) DO UPDATE SET
                    protocol_id=excluded.protocol_id,
                    name=excluded.name,
                    tag=excluded.tag,
                    visibility=excluded.visibility,
                    owner_subject=excluded.owner_subject,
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
                    clean_vis,
                    owner_subject,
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
                      AND (visibility='tenant' OR owner_subject=?)
                    ORDER BY CASE WHEN visibility='personal' THEN 0 ELSE 1 END, created_at ASC, env_id ASC
                    """,
                    (t_scope.issuer, t_scope.tenant_id, str(service_id).strip().lower(), active_scope.subject),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=?
                      AND (visibility='tenant' OR owner_subject=?)
                    ORDER BY service_id ASC, CASE WHEN visibility='personal' THEN 0 ELSE 1 END, created_at ASC, env_id ASC
                    """,
                    (t_scope.issuer, t_scope.tenant_id, active_scope.subject),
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
                      AND (visibility='tenant' OR owner_subject=?)
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid, str(env_id).strip(), active_scope.subject),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM protocol_service_environments
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                      AND (visibility='tenant' OR owner_subject=?)
                    ORDER BY CASE WHEN visibility='personal' AND is_active=1 THEN 0 WHEN visibility='tenant' AND is_active=1 THEN 1 WHEN visibility='personal' THEN 2 ELSE 3 END, created_at ASC LIMIT 1
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid, active_scope.subject),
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
            row_vis = _normalize_visibility(row["visibility"]) if "visibility" in row.keys() else "tenant"
            row_owner = str(row["owner_subject"] or "") if "owner_subject" in row.keys() else ""
            if row_vis == "personal" and row_owner != active_scope.subject:
                raise EnvVaultPermissionError("无权激活其他用户的个人服务环境")
            if row_vis == "personal":
                connection.execute(
                    """
                    UPDATE protocol_service_environments SET is_active=0
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                      AND visibility='personal' AND owner_subject=?
                    """,
                    (t_scope.issuer, t_scope.tenant_id, clean_sid, active_scope.subject),
                )
            else:
                connection.execute(
                    """
                    UPDATE protocol_service_environments SET is_active=0
                    WHERE issuer=? AND tenant_id=? AND service_id=?
                      AND visibility='tenant'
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
            row_vis = _normalize_visibility(row["visibility"]) if "visibility" in row.keys() else "tenant"
            row_owner = str(row["owner_subject"] or "") if "owner_subject" in row.keys() else ""
            if row_vis == "personal" and row_owner != active_scope.subject:
                raise EnvVaultPermissionError("无权删除其他用户的个人服务环境")
            was_active = bool(row["is_active"])
            connection.execute(
                """
                DELETE FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND service_id=? AND env_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid, clean_eid),
            )
            if was_active:
                if row_vis == "personal":
                    next_row = connection.execute(
                        """
                        SELECT env_id FROM protocol_service_environments
                        WHERE issuer=? AND tenant_id=? AND service_id=?
                          AND visibility='personal' AND owner_subject=?
                        ORDER BY created_at ASC LIMIT 1
                        """,
                        (t_scope.issuer, t_scope.tenant_id, clean_sid, active_scope.subject),
                    ).fetchone()
                else:
                    next_row = connection.execute(
                        """
                        SELECT env_id FROM protocol_service_environments
                        WHERE issuer=? AND tenant_id=? AND service_id=?
                          AND visibility='tenant'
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
                service_id=clean_sid,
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
                        service_id=clean_sid,
                    )
            else:
                profiles = self.list_provider_profiles(
                    provider=provider,
                    scope=active_scope,
                    include_secrets=include_secrets,
                )
                if profiles:
                    prof = next(
                        (p for p in profiles if p.get("visibility") == "personal" and p.get("is_active")),
                        next(
                            (p for p in profiles if p.get("visibility") == "tenant" and p.get("is_active")),
                            next((p for p in profiles if p.get("is_active")), profiles[0]),
                        ),
                    )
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
                        service_id=clean_sid,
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
                SELECT service_id, env_id, visibility
                FROM protocol_service_environments
                WHERE issuer=? AND tenant_id=? AND is_active=1
                  AND (visibility='tenant' OR owner_subject=?)
                ORDER BY CASE WHEN visibility='personal' THEN 0 ELSE 1 END, updated_at DESC, env_id ASC
                """,
                (t_scope.issuer, t_scope.tenant_id, active_scope.subject),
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
