"""Legacy store migration and OpenAPI environment synchronization mixin for UnifiedCredentialVault."""

from __future__ import annotations

from contextlib import suppress
import json
import time
from typing import Any

from core.runtime_context import AuthScope
from .vault_schema import (
    _ensure_unified_vault_schema,
    _has_nonempty_secret,
    _json_dict,
    _migrated_scopes,
    _normalize_visibility,
    _schema_lock,
)


class VaultMigrationMixin:
    """Legacy credential migration and OpenAPI catalog environment sync methods."""

    def _ensure_legacy_migrated(self, scope: AuthScope) -> None:
        """Auto-migrate legacy EnvVault/OpenAPI records at most once per (tenant, subject) scope."""
        t_scope = self._tenant_scope(scope)
        personal_kind = f"legacy_stores:{scope.subject or ''}"
        stamp = (self.db_path, t_scope.issuer, t_scope.tenant_id, scope.subject or "")
        with _schema_lock:
            if stamp in _migrated_scopes:
                return
        conn = _ensure_unified_vault_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT 1 FROM protocol_vault_migrations
                WHERE issuer=? AND tenant_id=? AND source_kind=?
                """,
                (t_scope.issuer, t_scope.tenant_id, personal_kind),
            ).fetchone()
        finally:
            conn.close()
        if row is not None:
            with _schema_lock:
                _migrated_scopes.add(stamp)
            return
        self.migrate_legacy_stores(scope=scope)
        conn2 = _ensure_unified_vault_schema(self.db_path)
        try:
            conn2.execute("BEGIN IMMEDIATE")
            conn2.execute(
                """
                INSERT INTO protocol_vault_migrations (issuer, tenant_id, source_kind, migrated_at, migrated_count)
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(issuer, tenant_id, source_kind) DO NOTHING
                """,
                (t_scope.issuer, t_scope.tenant_id, personal_kind, time.time()),
            )
            self._commit(conn2)
        except BaseException:
            self._rollback(conn2)
            raise
        finally:
            conn2.close()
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
                        visibility=vis,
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
                        visibility=vis,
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
        existing_by_id = {str(item["env_id"]): item for item in existing}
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
            prev_vault = existing_by_id.get(eid)
            prev_auth_scheme = str((prev_vault or {}).get("auth_scheme") or "").strip().lower()
            prev_provider_pid = str((prev_vault or {}).get("provider_profile_id") or "").strip()
            prev_extra = dict((prev_vault or {}).get("extra") or {})
            oa_auth_type = str(runtime_rec.get("auth_type") or "none").lower()
            legacy_oa_schemes = {"none", "bearer", "api_key", "basic", "headers"}
            preserve_extended_auth = bool(
                prev_vault is not None
                and oa_auth_type == "none"
                and (prev_auth_scheme not in legacy_oa_schemes or prev_provider_pid)
            )
            if preserve_extended_auth:
                eff_auth_scheme = prev_auth_scheme or "none"
                eff_auth_cfg = dict((prev_vault or {}).get("auth_config") or {})
                eff_auth_sec = None  # preserve existing sealed Vault secrets
            else:
                eff_auth_scheme = oa_auth_type
                eff_auth_cfg = dict(runtime_rec.get("auth_config") or {})
                eff_auth_sec = dict(runtime_rec.get("auth_secrets") or {})
            self.upsert_service_environment(
                service_id=clean_sid,
                env_id=eid,
                protocol_id="openapi_http",
                name=str(runtime_rec.get("env_name") or eid),
                tag=str(runtime_rec.get("env_tag") or "PROD"),
                provider_profile_id=prev_provider_pid,
                endpoint=str(runtime_rec.get("base_url") or ""),
                auth_scheme=eff_auth_scheme,
                auth_config=eff_auth_cfg,
                auth_secrets=eff_auth_sec,
                extra=prev_extra,
                activate=(eid == active_oa_eid),
                scope=active_scope,
            )
