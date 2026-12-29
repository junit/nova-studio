"""SQLite & PostgreSQL store for published multi-endpoint MCP gateways (/mcp/{slug})."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Sequence
from pathlib import PurePath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.db_backend import acquire_tx_lock, commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from .policy import CloudMcpPolicy

ENDPOINT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
RESERVED_ENDPOINT_SLUGS = frozenset(
    {"default", "policy", "endpoints", "health", "healthz", "admin", "status"}
)

MCP_ENDPOINTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS mcp_published_endpoints (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    policy_json TEXT NOT NULL,
    allowed_api_key_ids_json TEXT NOT NULL DEFAULT '[]',
    allowed_subjects_json TEXT NOT NULL DEFAULT '[]',
    require_api_key INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, slug)
);

CREATE INDEX IF NOT EXISTS idx_mcp_published_endpoints_scope
    ON mcp_published_endpoints(issuer, tenant_id, updated_at DESC);
"""

_schema_lock = threading.RLock()
_initialized_targets: set[tuple[str, int, int]] = set()


class McpEndpointConflictError(ValueError):
    """Raised when attempting to create a published MCP endpoint with an existing slug."""


def reset_mcp_endpoints_schema_cache() -> None:
    with _schema_lock:
        _initialized_targets.clear()


def _safe_db_target(db_path: Any = None) -> str:
    if isinstance(db_path, (str, PurePath)):
        clean = str(db_path).strip()
        if clean:
            return database_path(clean)
    return database_path(None)


def _ensure_schema(db_path: Any = None) -> tuple[Any, str]:
    target = _safe_db_target(db_path)
    conn = open_database(target)
    try:
        if is_postgres_url(target):
            stamp: tuple[str, int, int] = (f"pg::{target}", 0, 0)
        else:
            resolved = os.path.abspath(target)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _initialized_targets:
                conn.executescript(MCP_ENDPOINTS_SCHEMA_SQL)
                commit_if_needed(conn)
                _initialized_targets.add(stamp)
        return conn, target
    except BaseException:
        conn.close()
        raise


def validate_endpoint_slug(raw_slug: str) -> str:
    slug = str(raw_slug or "").strip().lower()
    if not ENDPOINT_SLUG_RE.fullmatch(slug):
        raise ValueError("端点 slug 需为 2-48 位小写字母、数字、连字符或下划线，且以字母或数字开头")
    if slug in RESERVED_ENDPOINT_SLUGS:
        raise ValueError(f"端点 slug `{slug}` 为系统保留名称")
    return slug


def _dedupe_str_list(raw: Any, *, limit: int = 64, item_max: int = 128) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("列表字段格式无效")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        val = str(item or "").strip()
        if not val or len(val) > item_max or "\0" in val:
            continue
        if val not in seen:
            seen.add(val)
            out.append(val)
        if len(out) > limit:
            raise ValueError(f"列表项最多支持 {limit} 个")
    return out


class PublishedMcpEndpointConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(..., min_length=2, max_length=48)
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    enabled: bool = True
    policy: CloudMcpPolicy = Field(default_factory=lambda: CloudMcpPolicy(enabled=True))
    require_api_key: bool = False
    allowed_api_key_ids: list[str] = Field(default_factory=list, max_length=64)
    allowed_subjects: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("slug", mode="before")
    @classmethod
    def _clean_slug(cls, value: Any) -> str:
        return validate_endpoint_slug(str(value or ""))

    @field_validator("name", mode="before")
    @classmethod
    def _clean_name(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("端点名称不能为空")
        return text[:120]

    @field_validator("description", mode="before")
    @classmethod
    def _clean_desc(cls, value: Any) -> str:
        return str(value or "").strip()[:500]

    @field_validator("allowed_api_key_ids", mode="before")
    @classmethod
    def _clean_key_ids(cls, value: Any) -> list[str]:
        return _dedupe_str_list(value, limit=64, item_max=128)

    @field_validator("allowed_subjects", mode="before")
    @classmethod
    def _clean_subjects(cls, value: Any) -> list[str]:
        return _dedupe_str_list(value, limit=64, item_max=256)


def _decode_row(row: Any) -> dict[str, Any]:
    def _load_json(raw: Any, fallback: Any) -> Any:
        try:
            parsed = json.loads(str(raw or ""))
            return parsed if type(parsed) is type(fallback) else fallback
        except (TypeError, ValueError):
            return fallback

    raw_policy = _load_json(row["policy_json"], {})
    try:
        policy = CloudMcpPolicy.model_validate(raw_policy).model_dump(mode="json")
    except Exception:
        policy = CloudMcpPolicy(enabled=False).model_dump(mode="json")

    slug = str(row["slug"])
    return {
        "slug": slug,
        "name": str(row["name"]),
        "description": str(row["description"] or ""),
        "enabled": bool(int(row["enabled"] or 0)),
        "policy": policy,
        "require_api_key": bool(int(row["require_api_key"] or 0)),
        "allowed_api_key_ids": _load_json(row["allowed_api_key_ids_json"], []),
        "allowed_subjects": _load_json(row["allowed_subjects_json"], []),
        "version": int(row["version"] or 1),
        "updated_by": str(row["updated_by"] or ""),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
        "url": f"/mcp/{slug}",
    }


def check_endpoint_caller_access(endpoint: dict[str, Any] | None, user: Any | None) -> tuple[bool, str]:
    """Fail-closed access guard evaluated on every /mcp/{slug} request."""
    if not endpoint:
        return False, "MCP 端点不存在"
    policy = endpoint.get("policy") if isinstance(endpoint.get("policy"), dict) else {}
    if not endpoint.get("enabled") or not policy.get("enabled", True):
        return False, "该 MCP 端点已停用"
    auth_method = str(getattr(user, "auth_method", "") or "")
    api_key_id = str(getattr(user, "api_key_id", "") or "")
    subject = str(getattr(user, "subject", "") or "")
    if endpoint.get("require_api_key") and (user is None or auth_method != "api_key"):
        return False, "此 MCP 端点要求使用 API Key 认证访问"
    allowed_keys = list(endpoint.get("allowed_api_key_ids") or [])
    if allowed_keys and (user is None or auth_method != "api_key" or api_key_id not in allowed_keys):
        return False, "当前 API Key 无权访问此 MCP 端点"
    allowed_subjects = list(endpoint.get("allowed_subjects") or [])
    if allowed_subjects and (user is None or subject not in allowed_subjects):
        return False, "当前账号无权访问此 MCP 端点"
    return True, ""


class McpEndpointStore:
    """Persistent multi-endpoint MCP gateway registry isolated by (issuer, tenant_id)."""

    def __init__(self, db_path: Any = None) -> None:
        self.db_path = _safe_db_target(db_path)

    def list_endpoints(self, *, issuer: str = "", tenant_id: str = "") -> list[dict[str, Any]]:
        conn, _ = _ensure_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ?
                ORDER BY updated_at DESC, slug ASC
                """,
                (str(issuer or ""), str(tenant_id or "")),
            ).fetchall()
            return [_decode_row(r) for r in rows]
        finally:
            conn.close()

    def get_endpoint(self, slug: str, *, issuer: str = "", tenant_id: str = "") -> dict[str, Any] | None:
        clean_slug = str(slug or "").strip().lower()
        if not ENDPOINT_SLUG_RE.fullmatch(clean_slug) or clean_slug in RESERVED_ENDPOINT_SLUGS:
            return None
        conn, _ = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                LIMIT 1
                """,
                (str(issuer or ""), str(tenant_id or ""), clean_slug),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def get_endpoint_version(self, slug: str, *, issuer: str = "", tenant_id: str = "") -> int:
        clean_slug = str(slug or "").strip().lower()
        if not clean_slug:
            return -1
        conn, _ = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT version FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                LIMIT 1
                """,
                (str(issuer or ""), str(tenant_id or ""), clean_slug),
            ).fetchone()
            return int(row["version"] or 0) if row is not None else -1
        finally:
            conn.close()

    def create_endpoint(
        self,
        cfg: PublishedMcpEndpointConfig,
        *,
        actor_subject: str,
        issuer: str = "",
        tenant_id: str = "",
    ) -> dict[str, Any]:
        iss = str(issuer or "")
        tid = str(tenant_id or "")
        now = time.time()
        conn, _ = _ensure_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(conn, "mcp_endpoints", f"{iss}:{tid}:{cfg.slug}")
            existing = conn.execute(
                """
                SELECT 1 FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                """,
                (iss, tid, cfg.slug),
            ).fetchone()
            if existing is not None:
                rollback_if_needed(conn)
                raise McpEndpointConflictError(f"端点 slug `{cfg.slug}` 已存在")
            conn.execute(
                """
                INSERT INTO mcp_published_endpoints (
                    issuer, tenant_id, slug, name, description, enabled,
                    policy_json, allowed_api_key_ids_json, allowed_subjects_json,
                    require_api_key, version, updated_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    iss,
                    tid,
                    cfg.slug,
                    cfg.name,
                    cfg.description,
                    1 if cfg.enabled else 0,
                    json.dumps(cfg.policy.model_dump(mode="json"), ensure_ascii=False),
                    json.dumps(cfg.allowed_api_key_ids, ensure_ascii=False),
                    json.dumps(cfg.allowed_subjects, ensure_ascii=False),
                    1 if cfg.require_api_key else 0,
                    str(actor_subject or ""),
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                """
                SELECT * FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                """,
                (iss, tid, cfg.slug),
            ).fetchone()
            return _decode_row(row)
        except McpEndpointConflictError:
            raise
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def update_endpoint(
        self,
        slug: str,
        cfg: PublishedMcpEndpointConfig,
        *,
        actor_subject: str,
        issuer: str = "",
        tenant_id: str = "",
    ) -> dict[str, Any] | None:
        clean_slug = validate_endpoint_slug(slug)
        if cfg.slug != clean_slug:
            raise ValueError("不可修改已有端点的 slug")
        iss = str(issuer or "")
        tid = str(tenant_id or "")
        now = time.time()
        conn, _ = _ensure_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(conn, "mcp_endpoints", f"{iss}:{tid}:{clean_slug}")
            existing = conn.execute(
                """
                SELECT version FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                """,
                (iss, tid, clean_slug),
            ).fetchone()
            if existing is None:
                rollback_if_needed(conn)
                return None
            next_version = int(existing["version"] or 1) + 1
            conn.execute(
                """
                UPDATE mcp_published_endpoints
                SET name = ?, description = ?, enabled = ?,
                    policy_json = ?, allowed_api_key_ids_json = ?, allowed_subjects_json = ?,
                    require_api_key = ?, version = ?, updated_by = ?, updated_at = ?
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                """,
                (
                    cfg.name,
                    cfg.description,
                    1 if cfg.enabled else 0,
                    json.dumps(cfg.policy.model_dump(mode="json"), ensure_ascii=False),
                    json.dumps(cfg.allowed_api_key_ids, ensure_ascii=False),
                    json.dumps(cfg.allowed_subjects, ensure_ascii=False),
                    1 if cfg.require_api_key else 0,
                    next_version,
                    str(actor_subject or ""),
                    now,
                    iss,
                    tid,
                    clean_slug,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                """
                SELECT * FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                """,
                (iss, tid, clean_slug),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def delete_endpoint(self, slug: str, *, issuer: str = "", tenant_id: str = "") -> bool:
        clean_slug = str(slug or "").strip().lower()
        if not ENDPOINT_SLUG_RE.fullmatch(clean_slug) or clean_slug in RESERVED_ENDPOINT_SLUGS:
            return False
        iss = str(issuer or "")
        tid = str(tenant_id or "")
        conn, _ = _ensure_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                DELETE FROM mcp_published_endpoints
                WHERE issuer = ? AND tenant_id = ? AND slug = ?
                """,
                (iss, tid, clean_slug),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "ENDPOINT_SLUG_RE",
    "MCP_ENDPOINTS_SCHEMA_SQL",
    "McpEndpointConflictError",
    "McpEndpointStore",
    "PublishedMcpEndpointConfig",
    "RESERVED_ENDPOINT_SLUGS",
    "check_endpoint_caller_access",
    "reset_mcp_endpoints_schema_cache",
    "validate_endpoint_slug",
]
