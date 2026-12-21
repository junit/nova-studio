"""Tenant-scoped storage for dynamically imported protocol catalog services (Alibaba Cloud, etc.)."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from core.db_backend import is_postgres_url
from core.persistence import database_path, open_database
from core.runtime_context import AuthScope, runtime_auth_scope

PROTOCOL_CATALOG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS protocol_catalog_services (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    service_id TEXT NOT NULL,
    protocol_id TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    product TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    short_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    default_version TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    doc_url TEXT NOT NULL DEFAULT '',
    spec_hash TEXT NOT NULL DEFAULT '',
    business_group TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    summary_fields_json TEXT NOT NULL DEFAULT '[]',
    catalog_json TEXT NOT NULL DEFAULT '[]',
    api_count INTEGER NOT NULL DEFAULT 0,
    high_risk_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (issuer, tenant_id, service_id)
);

CREATE INDEX IF NOT EXISTS idx_protocol_catalog_services_scope
    ON protocol_catalog_services(issuer, tenant_id, updated_at);
"""

_schema_lock = threading.RLock()
_initialized_files: set[tuple[str, int, int]] = set()


def reset_protocol_catalog_schema_cache() -> None:
    with _schema_lock:
        _initialized_files.clear()


def _ensure_catalog_schema(db_path: str) -> Any:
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
                connection.executescript(PROTOCOL_CATALOG_SCHEMA_SQL)
                is_pg = is_postgres_url(db_path)
                if is_pg:
                    col_rows = connection.execute(
                        "SELECT column_name FROM information_schema.columns WHERE table_name='protocol_catalog_services'"
                    ).fetchall()
                    cols = {str(r[0]) for r in col_rows}
                else:
                    col_rows = connection.execute("PRAGMA table_info(protocol_catalog_services)").fetchall()
                    cols = {str(r[1]) for r in col_rows}
                for col_name, col_def in (
                    ("business_group", "TEXT NOT NULL DEFAULT ''"),
                    ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("summary_fields_json", "TEXT NOT NULL DEFAULT '[]'"),
                ):
                    if col_name not in cols:
                        connection.execute(
                            f"ALTER TABLE protocol_catalog_services ADD COLUMN {col_name} {col_def}"
                        )
                if connection.in_transaction:
                    connection.execute("COMMIT")
                _initialized_files.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


class ProtocolCatalogStore:
    """Tenant-isolated SQLite/PostgreSQL storage for imported protocol catalogs."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    @staticmethod
    def _tenant_scope(scope: AuthScope | None) -> AuthScope:
        active = scope or runtime_auth_scope.get()
        return AuthScope(issuer=active.issuer, tenant_id=active.tenant_id, subject="")

    @staticmethod
    def _commit(connection: Any) -> None:
        if connection.in_transaction:
            connection.execute("COMMIT")

    @staticmethod
    def _rollback(connection: Any) -> None:
        if connection.in_transaction:
            connection.execute("ROLLBACK")

    def scope_version_stamp(self, scope: AuthScope | None = None) -> tuple[str, str, str, int, float]:
        t_scope = self._tenant_scope(scope)
        connection = _ensure_catalog_schema(self.db_path)
        try:
            row = connection.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), 0.0) AS max_ts
                FROM protocol_catalog_services
                WHERE issuer=? AND tenant_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchone()
            return (
                self.db_path,
                t_scope.issuer,
                t_scope.tenant_id,
                int(row["cnt"] or 0),
                float(row["max_ts"] or 0.0),
            )
        finally:
            connection.close()

    @staticmethod
    def _row_to_dict(row: Any, *, include_catalog: bool) -> dict[str, Any]:
        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
        raw_tags = str(row["tags_json"] or "[]") if "tags_json" in row_keys else "[]"
        raw_sum = str(row["summary_fields_json"] or "[]") if "summary_fields_json" in row_keys else "[]"
        try:
            tags = json.loads(raw_tags)
            if not isinstance(tags, list):
                tags = []
        except (TypeError, ValueError):
            tags = []
        try:
            summary_fields = json.loads(raw_sum)
            if not isinstance(summary_fields, list):
                summary_fields = []
        except (TypeError, ValueError):
            summary_fields = []
        out: dict[str, Any] = {
            "service_id": str(row["service_id"]),
            "protocol_id": str(row["protocol_id"]),
            "provider": str(row["provider"] or ""),
            "product": str(row["product"] or ""),
            "name": str(row["name"]),
            "short_name": str(row["short_name"]),
            "description": str(row["description"] or ""),
            "default_version": str(row["default_version"] or ""),
            "endpoint": str(row["endpoint"] or ""),
            "doc_url": str(row["doc_url"] or ""),
            "spec_hash": str(row["spec_hash"] or ""),
            "business_group": str(row["business_group"] or "") if "business_group" in row_keys else "",
            "tags": tags,
            "summary_fields": summary_fields,
            "api_count": int(row["api_count"] or 0),
            "high_risk_count": int(row["high_risk_count"] or 0),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        if include_catalog:
            try:
                parsed = json.loads(str(row["catalog_json"] or "[]"))
                out["catalog"] = parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                out["catalog"] = []
        return out

    def upsert_service(
        self,
        *,
        service_id: str,
        protocol_id: str,
        provider: str,
        product: str,
        name: str,
        short_name: str,
        description: str,
        default_version: str,
        endpoint: str,
        doc_url: str,
        spec_hash: str,
        catalog: list[dict[str, Any]],
        high_risk_count: int = 0,
        scope: AuthScope | None = None,
    ) -> dict[str, Any]:
        t_scope = self._tenant_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        clean_proto = str(protocol_id or "").strip().lower()
        if not clean_sid or not clean_proto:
            raise ValueError("service_id 与 protocol_id 不能为空")

        now = time.time()
        connection = _ensure_catalog_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT created_at FROM protocol_catalog_services
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            created_at = float(existing["created_at"]) if existing is not None else now

            connection.execute(
                """
                INSERT INTO protocol_catalog_services (
                    issuer, tenant_id, service_id, protocol_id, provider, product,
                    name, short_name, description, default_version, endpoint,
                    doc_url, spec_hash, catalog_json, api_count, high_risk_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, service_id) DO UPDATE SET
                    protocol_id=excluded.protocol_id,
                    provider=excluded.provider,
                    product=excluded.product,
                    name=excluded.name,
                    short_name=excluded.short_name,
                    description=excluded.description,
                    default_version=excluded.default_version,
                    endpoint=excluded.endpoint,
                    doc_url=excluded.doc_url,
                    spec_hash=excluded.spec_hash,
                    catalog_json=excluded.catalog_json,
                    api_count=excluded.api_count,
                    high_risk_count=excluded.high_risk_count,
                    updated_at=excluded.updated_at
                """,
                (
                    t_scope.issuer,
                    t_scope.tenant_id,
                    clean_sid,
                    clean_proto,
                    str(provider or "").strip().lower(),
                    str(product or "").strip().lower(),
                    str(name or clean_sid).strip(),
                    str(short_name or clean_sid.upper()).strip(),
                    str(description or "").strip(),
                    str(default_version or "").strip(),
                    str(endpoint or "").strip(),
                    str(doc_url or "").strip(),
                    str(spec_hash or "").strip(),
                    json.dumps(catalog, ensure_ascii=False),
                    len(catalog),
                    int(high_risk_count),
                    created_at,
                    now,
                ),
            )
            saved = connection.execute(
                """
                SELECT * FROM protocol_catalog_services
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            self._commit(connection)
            assert saved is not None
            return self._row_to_dict(saved, include_catalog=False)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def list_services(
        self,
        scope: AuthScope | None = None,
        *,
        include_catalog: bool = False,
    ) -> list[dict[str, Any]]:
        t_scope = self._tenant_scope(scope)
        connection = _ensure_catalog_schema(self.db_path)
        try:
            rows = connection.execute(
                """
                SELECT * FROM protocol_catalog_services
                WHERE issuer=? AND tenant_id=?
                ORDER BY updated_at DESC, service_id ASC
                """,
                (t_scope.issuer, t_scope.tenant_id),
            ).fetchall()
            return [self._row_to_dict(row, include_catalog=include_catalog) for row in rows]
        finally:
            connection.close()

    def get_service(
        self,
        service_id: str,
        scope: AuthScope | None = None,
        *,
        include_catalog: bool = True,
    ) -> dict[str, Any] | None:
        t_scope = self._tenant_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        if not clean_sid:
            return None
        connection = _ensure_catalog_schema(self.db_path)
        try:
            row = connection.execute(
                """
                SELECT * FROM protocol_catalog_services
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            return self._row_to_dict(row, include_catalog=include_catalog) if row is not None else None
        finally:
            connection.close()

    def delete_service(self, service_id: str, scope: AuthScope | None = None) -> bool:
        t_scope = self._tenant_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        connection = _ensure_catalog_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                """
                DELETE FROM protocol_catalog_services
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            )
            self._commit(connection)
            return int(cur.rowcount or 0) > 0
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def update_service_metadata(
        self,
        service_id: str,
        *,
        name: str | None = None,
        business_group: str | None = None,
        tags: list[str] | None = None,
        summary_fields: list[list[str]] | None = None,
        scope: AuthScope | None = None,
    ) -> dict[str, Any] | None:
        t_scope = self._tenant_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        now = time.time()
        connection = _ensure_catalog_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM protocol_catalog_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            if row is None:
                return None
            next_name = str(name).strip() if name is not None and str(name).strip() else str(row["name"])
            next_group = (
                str(business_group).strip() if business_group is not None else str(row["business_group"] or "")
            )
            next_tags = (
                json.dumps([str(t).strip() for t in tags if str(t).strip()], ensure_ascii=False)
                if tags is not None
                else str(row["tags_json"] or "[]")
            )
            next_summary_raw = str(row["summary_fields_json"] or "[]")
            catalog_raw = str(row["catalog_json"] or "[]")
            if summary_fields is not None:
                norm_sf = [
                    [str(pair[0]).strip(), str(pair[1]).strip() if len(pair) > 1 and str(pair[1]).strip() else str(pair[0]).strip()]
                    for pair in summary_fields
                    if isinstance(pair, (list, tuple)) and len(pair) >= 1 and str(pair[0]).strip()
                ]
                next_summary_raw = json.dumps(norm_sf, ensure_ascii=False)
                try:
                    cat_list = json.loads(catalog_raw)
                    if isinstance(cat_list, list):
                        for ep in cat_list:
                            if isinstance(ep, dict):
                                ep["summary_fields"] = norm_sf
                        catalog_raw = json.dumps(cat_list, ensure_ascii=False)
                except (TypeError, ValueError):
                    pass

            connection.execute(
                """
                UPDATE protocol_catalog_services
                SET name=?, business_group=?, tags_json=?, summary_fields_json=?, catalog_json=?, updated_at=?
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (next_name, next_group, next_tags, next_summary_raw, catalog_raw, now, t_scope.issuer, t_scope.tenant_id, clean_sid),
            )
            saved = connection.execute(
                "SELECT * FROM protocol_catalog_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            self._commit(connection)
            return self._row_to_dict(saved, include_catalog=True) if saved is not None else None
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def batch_update_endpoint_risk(
        self,
        service_id: str,
        api_ids: list[str],
        access_level: str,
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any] | None:
        clean_level = str(access_level or "").strip().lower()
        if clean_level not in {"read", "write", "high_risk"}:
            raise ValueError("access_level 必须是 'read'、'write' 或 'high_risk'")
        target_ids = {str(aid).strip().lower() for aid in api_ids if str(aid).strip()}
        if not target_ids:
            return self.get_service(service_id, scope=scope, include_catalog=True)
        t_scope = self._tenant_scope(scope)
        clean_sid = str(service_id or "").strip().lower()
        now = time.time()
        connection = _ensure_catalog_schema(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM protocol_catalog_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            if row is None:
                return None
            cat_list = json.loads(str(row["catalog_json"] or "[]"))
            if not isinstance(cat_list, list):
                cat_list = []
            high_risk_count = 0
            for ep in cat_list:
                if not isinstance(ep, dict):
                    continue
                ep_keys = {
                    str(ep.get("api_id") or "").strip().lower(),
                    str(ep.get("command") or "").strip().lower(),
                    str(ep.get("action") or "").strip().lower(),
                }
                if ep_keys & target_ids:
                    ep["access_level"] = clean_level
                    ep["is_destructive"] = clean_level == "high_risk"
                if ep.get("access_level") == "high_risk" or ep.get("is_destructive"):
                    high_risk_count += 1
            connection.execute(
                """
                UPDATE protocol_catalog_services
                SET catalog_json=?, high_risk_count=?, updated_at=?
                WHERE issuer=? AND tenant_id=? AND service_id=?
                """,
                (json.dumps(cat_list, ensure_ascii=False), high_risk_count, now, t_scope.issuer, t_scope.tenant_id, clean_sid),
            )
            saved = connection.execute(
                "SELECT * FROM protocol_catalog_services WHERE issuer=? AND tenant_id=? AND service_id=?",
                (t_scope.issuer, t_scope.tenant_id, clean_sid),
            ).fetchone()
            self._commit(connection)
            return self._row_to_dict(saved, include_catalog=True) if saved is not None else None
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            connection.close()

    def update_endpoint_risk(
        self,
        service_id: str,
        api_id: str,
        access_level: str,
        *,
        scope: AuthScope | None = None,
    ) -> dict[str, Any] | None:
        return self.batch_update_endpoint_risk(service_id, [api_id], access_level, scope=scope)
