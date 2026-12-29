"""Scoped API key persistence, verification, and request-scope mapping."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import Any

from core.persistence import database_path, open_database

API_KEY_PREFIX = "nsk_"

API_KEY_SCOPE_CATALOG: dict[str, dict[str, str]] = {
    "chat": {
        "title": "对话与运行控制",
        "description": "聊天、流式运行、回退、分支、审批、问答、子代理、工作区、浏览器与沙箱终端同步",
    },
    "bots:read": {
        "title": "读取智能体",
        "description": "读取智能体、历史、记忆、规则与文件列表",
    },
    "bots:write": {
        "title": "管理智能体",
        "description": "创建/修改/删除智能体、记忆、规则、脚本技能、文件与自动化任务",
    },
    "knowledge:read": {
        "title": "读取知识库",
        "description": "检索与读取知识库及文档",
    },
    "knowledge:write": {
        "title": "管理知识库",
        "description": "上传、更新与删除知识库及文档",
    },
    "extensions:read": {
        "title": "查看扩展",
        "description": "查看 MCP 连接、技能包与市场目录",
    },
    "extensions:write": {
        "title": "管理扩展",
        "description": "安装、配置、授权与删除 MCP 及技能包",
    },
    "workbench:read": {
        "title": "读取工作台",
        "description": "读取服务目录、OpenAPI/协议定义、任务历史与配置",
    },
    "workbench:execute": {
        "title": "执行工作台任务",
        "description": "执行云 API / 多协议调用、批量任务与目录同步",
    },
    "mcp:use": {
        "title": "调用内置 MCP",
        "description": "调用内置 /mcp Streamable HTTP MCP 服务端工具",
    },
    "admin:api_keys": {
        "title": "管理 API Key",
        "description": "管理 API Key（创建、查看与吊销）",
    },
    "admin:system": {
        "title": "系统治理",
        "description": "管理员系统策略、审计日志、限流配置与 MCP 服务端策略",
    },
    "*": {
        "title": "全部权限",
        "description": "全部权限（仅管理员可签发）",
    },
}

VALID_API_KEY_SCOPES = frozenset(API_KEY_SCOPE_CATALOG.keys())
ADMIN_ONLY_SCOPES = frozenset({"*", "admin:system", "admin:api_keys"})
OPERATOR_REQUIRED_SCOPES = frozenset(
    {
        "chat",
        "bots:write",
        "knowledge:write",
        "extensions:write",
        "workbench:execute",
        "mcp:use",
    }
)
READ_ONLY_SCOPES = frozenset(
    {"bots:read", "knowledge:read", "extensions:read", "workbench:read"}
)

_WORKBENCH_PREFIXES = (
    "/api/services",
    "/api/openapi",
    "/api/protocols",
    "/api/workbench",
    "/api/config",
    "/api/tasks",
    "/api/history",
    "/api/execute",
    "/api/batch",
    "/api/sync",
)


class ApiKeyError(ValueError):
    """Validation error for API key creation or configuration."""


class ApiKeyPermissionError(PermissionError):
    """Raised when a caller attempts to mint or revoke beyond their privilege ceiling."""


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def extract_api_key_from_headers(headers: Mapping[str, str]) -> str | None:
    """Extract an API key from X-API-Key or Bearer nsk_... Authorization header."""
    for key, value in headers.items():
        if key.lower() == "x-api-key":
            cleaned = str(value or "").strip()
            return cleaned or None
    for key, value in headers.items():
        if key.lower() == "authorization":
            scheme, _, token = str(value or "").partition(" ")
            tok = token.strip()
            if scheme.lower() == "bearer" and tok.startswith(API_KEY_PREFIX):
                return tok
    return None


def required_scope_for_request(method: str, path: str) -> str | None:
    """Map an HTTP method and path to its required API key scope (fail-closed)."""
    m = (method or "GET").upper()
    is_read = m in {"GET", "HEAD"}
    p = (path or "").strip()

    if p == "/mcp" or p.startswith("/mcp/"):
        return "mcp:use"
    if p.startswith("/api/auth/api-keys"):
        return "admin:api_keys"
    if (
        p.startswith("/api/auth/rate-limit")
        or p.startswith("/api/auth/tenant-quota")
        or p.startswith("/api/auth/usage-analytics")
        or p.startswith("/api/auth/audit-events")
    ):
        return "admin:system"
    if p.startswith("/api/mcp-server"):
        return "admin:system"
    if p.startswith("/api/audit") or p.startswith("/api/network"):
        return "admin:system"
    if p == "/api/agent/capabilities":
        return "bots:read" if is_read else "admin:system"
    if p == "/api/agent/sandbox" or p.startswith("/api/agent/sandbox/"):
        return "admin:system"
    if p.startswith("/api/agent/knowledge") or re.match(
        r"^/api/agent/bots/[^/]+/knowledge(?:/|$)", p
    ):
        return "knowledge:read" if is_read else "knowledge:write"
    if p == "/api/agent/me/local-browser" or p.startswith("/api/agent/me/local-browser/"):
        return "chat"
    if re.match(
        r"^/api/agent/bots/[^/]+/(?:chat|runs|rewind|turns|branches|approvals|questions|secure-forms|subagents|checkpoints|snapshots|workspace|browser|local-browser|sandbox|read-only-lock)(?:/|$)",
        p,
    ) or p.startswith("/api/agent/runs"):
        return "chat"
    if p.startswith("/api/agent/"):
        return "bots:read" if is_read else "bots:write"
    if p == "/api/extensions/admin" or p.startswith("/api/extensions/admin/"):
        return "admin:system"
    if p.startswith("/api/extensions"):
        return "extensions:read" if is_read else "extensions:write"
    if p.startswith(_WORKBENCH_PREFIXES):
        return "workbench:read" if is_read else "workbench:execute"
    if p.startswith("/api/"):
        return "workbench:read" if is_read else "admin:system"
    return None


def _parse_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item).strip()]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if str(item).strip()]


def _row_to_public_dict(row: Any, *, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    enabled = bool(int(row["enabled"] or 0))
    revoked_at = float(row["revoked_at"]) if row["revoked_at"] is not None else None
    expires_at = float(row["expires_at"]) if row["expires_at"] is not None else None
    if revoked_at is not None or not enabled:
        status = "revoked"
    elif expires_at is not None and expires_at <= ts:
        status = "expired"
    else:
        status = "active"
    return {
        "key_id": str(row["key_id"]),
        "key_prefix": str(row["key_prefix"]),
        "name": str(row["name"]),
        "owner_subject": str(row["owner_subject"]),
        "roles": _parse_str_list(row["roles_json"]),
        "scopes": _parse_str_list(row["scopes_json"]),
        "rate_limit_rpm": int(row["rate_limit_rpm"] or 0),
        "enabled": enabled,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "expires_at": expires_at,
        "last_used_at": float(row["last_used_at"]) if row["last_used_at"] is not None else None,
        "revoked_at": revoked_at,
        "status": status,
    }


class ApiKeyStore:
    """Database-backed scoped API key store (SQLite & PostgreSQL compatible)."""

    def __init__(self, path: str | None = None) -> None:
        self.path = database_path(path)

    def create_key(
        self,
        *,
        name: str,
        scopes: Sequence[str],
        creator_subject: str,
        creator_roles: frozenset[str],
        creator_scopes: frozenset[str] | None = None,
        issuer: str = "",
        tenant_id: str = "",
        roles: Sequence[str] | None = None,
        expires_in_days: int | None = None,
        rate_limit_rpm: int = 0,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name or len(clean_name) > 120:
            raise ApiKeyError("API Key 名称长度需在 1 到 120 字符之间")
        if not isinstance(scopes, Sequence) or isinstance(scopes, (str, bytes)) or not scopes:
            raise ApiKeyError("至少需要指定一个权限作用域")

        clean_scopes: list[str] = []
        seen_scopes: set[str] = set()
        for raw in scopes:
            if not isinstance(raw, str):
                raise ApiKeyError("权限作用域必须是字符串")
            s = raw.strip()
            if s not in VALID_API_KEY_SCOPES:
                raise ApiKeyError(f"不支持的权限作用域：{s}")
            if s not in seen_scopes:
                seen_scopes.add(s)
                clean_scopes.append(s)

        if type(rate_limit_rpm) is not int or not (0 <= rate_limit_rpm <= 60_000):
            raise ApiKeyError("rate_limit_rpm 必须是 0 到 60000 之间的整数")
        if expires_in_days is not None:
            if type(expires_in_days) is not int or not (1 <= expires_in_days <= 3650):
                raise ApiKeyError("expires_in_days 必须是 1 到 3650 之间的整数")

        norm_creator_roles = frozenset(str(r).strip().lower() for r in creator_roles if str(r).strip())
        is_admin = bool({"admin", "administrator"} & norm_creator_roles)
        is_operator = is_admin or bool({"operator", "editor"} & norm_creator_roles)

        # Strict privilege ceiling: never let a caller mint wider privileges than their own.
        if creator_scopes is not None and "*" not in creator_scopes:
            if "*" in seen_scopes or any(s not in creator_scopes for s in seen_scopes):
                raise ApiKeyPermissionError("API Key 不可签发超出自身作用域的权限")
        if (seen_scopes & ADMIN_ONLY_SCOPES) and not is_admin:
            raise ApiKeyPermissionError("仅管理员可签发管理员或通配符作用域 API Key")
        if (seen_scopes & OPERATOR_REQUIRED_SCOPES) and not is_operator:
            raise ApiKeyPermissionError("仅具备运维操作权限的用户可签发写入/执行类 API Key")

        if roles is None:
            if seen_scopes & ADMIN_ONLY_SCOPES:
                effective_roles = ["admin", "operator"]
            elif seen_scopes & OPERATOR_REQUIRED_SCOPES:
                effective_roles = ["operator"]
            else:
                effective_roles = []
        else:
            effective_roles = []
            seen_roles: set[str] = set()
            is_local_admin = is_admin and not issuer and not tenant_id and creator_scopes is None
            for raw_role in roles:
                role = str(raw_role or "").strip().lower()
                if not role or role in seen_roles:
                    continue
                if role in {"admin", "administrator"}:
                    if not is_admin:
                        raise ApiKeyPermissionError(f"无权签发角色：{role}")
                elif role in {"operator", "editor"}:
                    if not is_operator:
                        raise ApiKeyPermissionError(f"无权签发角色：{role}")
                elif role == "network_admin":
                    if not (is_admin and ("network_admin" in norm_creator_roles or is_local_admin)):
                        raise ApiKeyPermissionError("无权签发角色：network_admin")
                elif role not in norm_creator_roles:
                    raise ApiKeyPermissionError(f"无权签发自身不具备的角色：{role}")
                seen_roles.add(role)
                effective_roles.append(role)

        now = time.time()
        expires_at = (now + expires_in_days * 86400.0) if expires_in_days is not None else None
        key_id = f"ak_{uuid.uuid4().hex[:16]}"
        raw_key = API_KEY_PREFIX + secrets.token_urlsafe(32)
        key_prefix = raw_key[:12]
        key_hash = hash_api_key(raw_key)

        conn = open_database(self.path)
        try:
            conn.execute(
                """
                INSERT INTO api_keys (
                    key_id, key_prefix, key_hash, name, issuer, tenant_id,
                    owner_subject, roles_json, scopes_json, rate_limit_rpm,
                    enabled, created_at, updated_at, expires_at, last_used_at, revoked_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, NULL, NULL)
                """,
                (
                    key_id,
                    key_prefix,
                    key_hash,
                    clean_name,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(creator_subject or "local"),
                    json.dumps(effective_roles, ensure_ascii=False),
                    json.dumps(clean_scopes, ensure_ascii=False),
                    int(rate_limit_rpm),
                    now,
                    now,
                    expires_at,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
            return {"api_key": raw_key, "key": _row_to_public_dict(row, now=now)}
        except Exception:
            with suppress(Exception):
                conn.rollback()
            raise
        finally:
            conn.close()

    def authenticate(self, raw_key: str) -> dict[str, Any] | None:
        cleaned = str(raw_key or "").strip()
        if not cleaned.startswith(API_KEY_PREFIX) or len(cleaned) < 16:
            return None
        digest = hash_api_key(cleaned)
        now = time.time()
        conn = open_database(self.path)
        try:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE key_hash = ?",
                (digest,),
            ).fetchone()
            if row is None:
                return None
            if not int(row["enabled"] or 0) or row["revoked_at"] is not None:
                return None
            if row["expires_at"] is not None and float(row["expires_at"]) <= now:
                return None
            last_used = float(row["last_used_at"]) if row["last_used_at"] is not None else None
            if last_used is None or (now - last_used) >= 60.0:
                with suppress(Exception):
                    conn.execute(
                        "UPDATE api_keys SET last_used_at = ? WHERE key_id = ?",
                        (now, str(row["key_id"])),
                    )
                    conn.commit()
            return {
                "key_id": str(row["key_id"]),
                "key_prefix": str(row["key_prefix"]),
                "name": str(row["name"]),
                "issuer": str(row["issuer"] or ""),
                "tenant_id": str(row["tenant_id"] or ""),
                "owner_subject": str(row["owner_subject"]),
                "roles": frozenset(r.lower() for r in _parse_str_list(row["roles_json"])),
                "scopes": frozenset(_parse_str_list(row["scopes_json"])),
                "rate_limit_rpm": int(row["rate_limit_rpm"] or 0),
            }
        finally:
            conn.close()

    def list_keys(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        include_revoked: bool = False,
    ) -> list[dict[str, Any]]:
        now = time.time()
        clauses = ["issuer = ?", "tenant_id = ?"]
        params: list[Any] = [str(issuer or ""), str(tenant_id or "")]
        if owner_subject is not None:
            clauses.append("owner_subject = ?")
            params.append(str(owner_subject))
        if not include_revoked:
            clauses.append("revoked_at IS NULL AND enabled = 1")
        sql = f"SELECT * FROM api_keys WHERE {' AND '.join(clauses)} ORDER BY created_at DESC"
        conn = open_database(self.path)
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_row_to_public_dict(row, now=now) for row in rows]
        finally:
            conn.close()

    def revoke_key(
        self,
        key_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        actor_subject: str,
        is_admin: bool = False,
    ) -> dict[str, Any] | None:
        clean_id = str(key_id or "").strip()
        if not clean_id:
            return None
        now = time.time()
        conn = open_database(self.path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM api_keys WHERE key_id = ? AND issuer = ? AND tenant_id = ?",
                (clean_id, str(issuer or ""), str(tenant_id or "")),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            if not is_admin and str(row["owner_subject"]) != str(actor_subject):
                conn.rollback()
                raise ApiKeyPermissionError("无权吊销他人的 API Key")
            conn.execute(
                """
                UPDATE api_keys
                SET enabled = 0, revoked_at = ?, updated_at = ?
                WHERE key_id = ?
                """,
                (now, now, clean_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM api_keys WHERE key_id = ?", (clean_id,)).fetchone()
            return _row_to_public_dict(updated, now=now)
        except Exception:
            with suppress(Exception):
                conn.rollback()
            raise
        finally:
            conn.close()


__all__ = [
    "ADMIN_ONLY_SCOPES",
    "API_KEY_PREFIX",
    "API_KEY_SCOPE_CATALOG",
    "ApiKeyError",
    "ApiKeyPermissionError",
    "ApiKeyStore",
    "OPERATOR_REQUIRED_SCOPES",
    "READ_ONLY_SCOPES",
    "VALID_API_KEY_SCOPES",
    "extract_api_key_from_headers",
    "hash_api_key",
    "required_scope_for_request",
]
