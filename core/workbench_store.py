"""Tenant-scoped persistence for API workbench saved presets and business variables."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from .persistence import _connection, database_path, initialize_database
from .runtime_context import AuthScope

_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_MAX_PRESETS_PER_API = 50
_MAX_VARIABLES_PER_TENANT = 500
_ALLOWED_ASSERTION_TARGETS = frozenset({"status", "cost_ms", "json_path", "header", "body_text"})
_ALLOWED_ASSERTION_OPERATORS = frozenset(
    {"equals", "not_equals", "contains", "exists", "lt", "lte", "gt", "gte", "matches"}
)


def _sanitize_assertions_for_storage(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    safe_rules: list[dict[str, Any]] = []
    for idx, item in enumerate(raw[:50]):
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "status").strip().lower()
        if target not in _ALLOWED_ASSERTION_TARGETS:
            target = "status"
        operator = str(item.get("operator") or "equals").strip().lower()
        if operator not in _ALLOWED_ASSERTION_OPERATORS:
            operator = "equals"
        rule_id = str(item.get("id") or f"asr_{idx}").strip()[:64]
        safe_rules.append(
            {
                "id": rule_id or f"asr_{idx}",
                "enabled": bool(item.get("enabled", True)),
                "target": target,
                "property": str(item.get("property") or "").strip()[:500],
                "operator": operator,
                "expected": str(item.get("expected") if item.get("expected") is not None else "")[:500],
            }
        )
    return safe_rules


def _sanitize_request_options_for_storage(raw: Any) -> dict[str, Any]:
    """Strip ephemeral auth secrets and binary upload blobs before persisting a preset."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        if k == "body_binary":
            continue
        if k == "assertions":
            cleaned["assertions"] = _sanitize_assertions_for_storage(v)
            continue
        if k == "auth_override" and isinstance(v, dict):
            mode = str(v.get("mode") or "inherit").strip().lower()
            if mode in {"inherit", "none"}:
                cleaned["auth_override"] = {"mode": mode}
            else:
                cleaned["auth_override"] = {"mode": "inherit"}
            continue
        if k in {"body_form_data", "body_form_fields", "form_fields"} and isinstance(v, list):
            safe_rows: list[Any] = []
            for row in v:
                if isinstance(row, dict) and str(row.get("type") or row.get("kind") or "").lower() == "file":
                    safe_row = {rk: rv for rk, rv in row.items() if rk not in {"data_base64", "base64", "filename"}}
                    safe_rows.append(safe_row)
                else:
                    safe_rows.append(row)
            cleaned[k] = safe_rows
            continue
        cleaned[k] = v
    return cleaned


def _safe_json_loads(raw: Any, fallback: Any) -> Any:
    if raw is None:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, type(fallback)) else fallback
    except Exception:
        return fallback


class WorkbenchStore:
    """SQLite / PostgreSQL backed store for workbench request presets and non-secret variables."""

    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path

    def _path(self) -> str:
        return initialize_database(database_path(self._db_path))

    # ---------------- Presets ----------------

    def list_presets(
        self,
        scope: AuthScope,
        *,
        service_id: str,
        api_id: str,
    ) -> list[dict[str, Any]]:
        clean_sid = str(service_id or "").strip().lower()
        clean_aid = str(api_id or "").strip()
        if not clean_sid or not clean_aid:
            return []
        conn = _connection(self._path())
        try:
            rows = conn.execute(
                """
                SELECT preset_id, service_id, api_id, name, description,
                       payload_json, request_options_json, owner_subject,
                       created_at, updated_at
                FROM workbench_presets
                WHERE issuer = ? AND tenant_id = ? AND service_id = ? AND api_id = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (scope.issuer, scope.tenant_id, clean_sid, clean_aid, _MAX_PRESETS_PER_API),
            ).fetchall()
            return [
                {
                    "preset_id": str(r["preset_id"]),
                    "service_id": str(r["service_id"]),
                    "api_id": str(r["api_id"]),
                    "name": str(r["name"]),
                    "description": str(r["description"] or ""),
                    "payload": _safe_json_loads(r["payload_json"], {}),
                    "request_options": _safe_json_loads(r["request_options_json"], {}),
                    "owner_subject": str(r["owner_subject"] or "local"),
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                }
                for r in rows
            ]
        finally:
            conn.close()

    def save_preset(
        self,
        scope: AuthScope,
        *,
        preset_id: str | None = None,
        service_id: str,
        api_id: str,
        name: str,
        description: str = "",
        payload: dict[str, Any] | None = None,
        request_options: dict[str, Any] | None = None,
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        clean_sid = str(service_id or "").strip().lower()
        clean_aid = str(api_id or "").strip()
        clean_name = str(name or "").strip()
        if not clean_sid or not clean_aid:
            raise ValueError("service_id 和 api_id 不能为空")
        if not clean_name:
            raise ValueError("用例名称不能为空")
        if len(clean_name) > 80:
            raise ValueError("用例名称不能超过 80 个字符")

        clean_desc = str(description or "").strip()[:300]
        safe_payload = payload if isinstance(payload, dict) else {}
        safe_opts = _sanitize_request_options_for_storage(request_options)
        now = time.time()
        payload_json = json.dumps(safe_payload, ensure_ascii=False)
        opts_json = json.dumps(safe_opts, ensure_ascii=False)

        conn = _connection(self._path())
        try:
            if preset_id:
                existing = conn.execute(
                    """
                    SELECT preset_id, created_at FROM workbench_presets
                    WHERE preset_id = ? AND issuer = ? AND tenant_id = ?
                    """,
                    (str(preset_id), scope.issuer, scope.tenant_id),
                ).fetchone()
                if existing is None:
                    raise KeyError(f"未找到用例 '{preset_id}'")
                conn.execute(
                    """
                    UPDATE workbench_presets
                    SET name = ?, description = ?, payload_json = ?,
                        request_options_json = ?, updated_at = ?
                    WHERE preset_id = ? AND issuer = ? AND tenant_id = ?
                    """,
                    (
                        clean_name,
                        clean_desc,
                        payload_json,
                        opts_json,
                        now,
                        str(preset_id),
                        scope.issuer,
                        scope.tenant_id,
                    ),
                )
                return {
                    "preset_id": str(preset_id),
                    "service_id": clean_sid,
                    "api_id": clean_aid,
                    "name": clean_name,
                    "description": clean_desc,
                    "payload": safe_payload,
                    "request_options": safe_opts,
                    "owner_subject": owner_subject,
                    "created_at": float(existing["created_at"]),
                    "updated_at": now,
                }

            count_row = conn.execute(
                """
                SELECT COUNT(1) AS cnt FROM workbench_presets
                WHERE issuer = ? AND tenant_id = ? AND service_id = ? AND api_id = ?
                """,
                (scope.issuer, scope.tenant_id, clean_sid, clean_aid),
            ).fetchone()
            if count_row and int(count_row["cnt"]) >= _MAX_PRESETS_PER_API:
                raise ValueError(f"单个接口最多保存 {_MAX_PRESETS_PER_API} 个调试用例")

            new_id = f"prs_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO workbench_presets (
                    preset_id, issuer, tenant_id, owner_subject, service_id, api_id,
                    name, description, payload_json, request_options_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    scope.issuer,
                    scope.tenant_id,
                    owner_subject,
                    clean_sid,
                    clean_aid,
                    clean_name,
                    clean_desc,
                    payload_json,
                    opts_json,
                    now,
                    now,
                ),
            )
            return {
                "preset_id": new_id,
                "service_id": clean_sid,
                "api_id": clean_aid,
                "name": clean_name,
                "description": clean_desc,
                "payload": safe_payload,
                "request_options": safe_opts,
                "owner_subject": owner_subject,
                "created_at": now,
                "updated_at": now,
            }
        finally:
            conn.close()

    def delete_preset(self, scope: AuthScope, preset_id: str) -> bool:
        conn = _connection(self._path())
        try:
            cur = conn.execute(
                """
                DELETE FROM workbench_presets
                WHERE preset_id = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(preset_id), scope.issuer, scope.tenant_id),
            )
            return bool(getattr(cur, "rowcount", 0) > 0)
        finally:
            conn.close()

    # ---------------- Business Variables ----------------

    def list_variables(
        self,
        scope: AuthScope,
        *,
        service_id: str = "",
        env_id: str = "",
    ) -> list[dict[str, Any]]:
        clean_sid = str(service_id or "").strip().lower()
        clean_eid = str(env_id or "").strip()
        conn = _connection(self._path())
        try:
            if clean_sid:
                rows = conn.execute(
                    """
                    SELECT var_id, scope_type, service_id, env_id, var_key, var_value,
                           description, enabled, created_at, updated_at
                    FROM workbench_variables
                    WHERE issuer = ? AND tenant_id = ?
                      AND (
                        scope_type = 'global'
                        OR (scope_type = 'env' AND service_id = ? AND env_id = ?)
                      )
                    ORDER BY scope_type DESC, var_key ASC
                    LIMIT ?
                    """,
                    (scope.issuer, scope.tenant_id, clean_sid, clean_eid, _MAX_VARIABLES_PER_TENANT),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT var_id, scope_type, service_id, env_id, var_key, var_value,
                           description, enabled, created_at, updated_at
                    FROM workbench_variables
                    WHERE issuer = ? AND tenant_id = ?
                    ORDER BY scope_type DESC, service_id ASC, env_id ASC, var_key ASC
                    LIMIT ?
                    """,
                    (scope.issuer, scope.tenant_id, _MAX_VARIABLES_PER_TENANT),
                ).fetchall()
            return [
                {
                    "var_id": str(r["var_id"]),
                    "scope_type": str(r["scope_type"]),
                    "service_id": str(r["service_id"] or ""),
                    "env_id": str(r["env_id"] or ""),
                    "key": str(r["var_key"]),
                    "value": str(r["var_value"] or ""),
                    "description": str(r["description"] or ""),
                    "enabled": bool(r["enabled"]),
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                }
                for r in rows
            ]
        finally:
            conn.close()

    def upsert_variable(
        self,
        scope: AuthScope,
        *,
        var_id: str | None = None,
        scope_type: str = "env",
        service_id: str = "",
        env_id: str = "",
        key: str,
        value: str = "",
        description: str = "",
        enabled: bool = True,
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        clean_scope = "global" if str(scope_type or "").strip().lower() == "global" else "env"
        clean_sid = "" if clean_scope == "global" else str(service_id or "").strip().lower()
        clean_eid = "" if clean_scope == "global" else str(env_id or "").strip()
        clean_key = str(key or "").strip()
        if not _VAR_KEY_RE.match(clean_key):
            raise ValueError("变量名只能包含字母、数字、下划线、点或连字符，且须以字母或下划线开头（最长 64 位）")
        if clean_scope == "env" and not clean_sid:
            raise ValueError("环境级变量必须指定 service_id")
        clean_val = str(value if value is not None else "")
        if len(clean_val) > 8192:
            raise ValueError("变量值长度不能超过 8192 个字符")
        clean_desc = str(description or "").strip()[:200]
        enabled_int = 1 if enabled else 0
        now = time.time()

        conn = _connection(self._path())
        try:
            existing = None
            if var_id:
                existing = conn.execute(
                    """
                    SELECT var_id, created_at FROM workbench_variables
                    WHERE var_id = ? AND issuer = ? AND tenant_id = ?
                    """,
                    (str(var_id), scope.issuer, scope.tenant_id),
                ).fetchone()
            if existing is None:
                existing = conn.execute(
                    """
                    SELECT var_id, created_at FROM workbench_variables
                    WHERE issuer = ? AND tenant_id = ? AND scope_type = ?
                      AND service_id = ? AND env_id = ? AND var_key = ?
                    """,
                    (scope.issuer, scope.tenant_id, clean_scope, clean_sid, clean_eid, clean_key),
                ).fetchone()

            if existing is not None:
                target_id = str(existing["var_id"])
                conn.execute(
                    """
                    UPDATE workbench_variables
                    SET scope_type = ?, service_id = ?, env_id = ?, var_key = ?,
                        var_value = ?, description = ?, enabled = ?, updated_at = ?
                    WHERE var_id = ? AND issuer = ? AND tenant_id = ?
                    """,
                    (
                        clean_scope,
                        clean_sid,
                        clean_eid,
                        clean_key,
                        clean_val,
                        clean_desc,
                        enabled_int,
                        now,
                        target_id,
                        scope.issuer,
                        scope.tenant_id,
                    ),
                )
                return {
                    "var_id": target_id,
                    "scope_type": clean_scope,
                    "service_id": clean_sid,
                    "env_id": clean_eid,
                    "key": clean_key,
                    "value": clean_val,
                    "description": clean_desc,
                    "enabled": bool(enabled_int),
                    "created_at": float(existing["created_at"]),
                    "updated_at": now,
                }

            count_row = conn.execute(
                """
                SELECT COUNT(1) AS cnt FROM workbench_variables
                WHERE issuer = ? AND tenant_id = ?
                """,
                (scope.issuer, scope.tenant_id),
            ).fetchone()
            if int((count_row["cnt"] if count_row else 0) or 0) >= _MAX_VARIABLES_PER_TENANT:
                raise ValueError(f"当前租户变量数量已达上限（{_MAX_VARIABLES_PER_TENANT}）")
            new_id = f"var_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO workbench_variables (
                    var_id, issuer, tenant_id, owner_subject, scope_type,
                    service_id, env_id, var_key, var_value, description,
                    enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    scope.issuer,
                    scope.tenant_id,
                    owner_subject,
                    clean_scope,
                    clean_sid,
                    clean_eid,
                    clean_key,
                    clean_val,
                    clean_desc,
                    enabled_int,
                    now,
                    now,
                ),
            )
            return {
                "var_id": new_id,
                "scope_type": clean_scope,
                "service_id": clean_sid,
                "env_id": clean_eid,
                "key": clean_key,
                "value": clean_val,
                "description": clean_desc,
                "enabled": bool(enabled_int),
                "created_at": now,
                "updated_at": now,
            }
        finally:
            conn.close()

    def delete_variable(self, scope: AuthScope, var_id: str) -> bool:
        conn = _connection(self._path())
        try:
            cur = conn.execute(
                """
                DELETE FROM workbench_variables
                WHERE var_id = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(var_id), scope.issuer, scope.tenant_id),
            )
            return bool(getattr(cur, "rowcount", 0) > 0)
        finally:
            conn.close()
