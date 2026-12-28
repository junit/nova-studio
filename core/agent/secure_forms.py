"""Validation and encrypted vault persistence for HITL secure_form credential collection.

Plaintext secret values collected from the browser are written directly into
encrypted storage (``BotSecretVault`` or ``ExtensionService.vault``) and NEVER
flow through checkpoint state, conversation history, audit events, or LLM context.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.persistence import database_path, open_database
from core.runtime_context import AuthScope

MAX_SECURE_FORM_FIELDS = 8
MAX_SECURE_FORMS_PER_RUN = 3
DEFAULT_SECURE_FORM_TIMEOUT_SECONDS = 600.0
VALID_TARGET_KINDS = frozenset({"skill_env", "mcp_secret", "bot_secret"})
SECURE_FORM_ACTIONS = frozenset({"submit", "cancel"})
MAX_SECRET_VALUE_BYTES = 16 * 1024

_SAFE_FIELD_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_MCP_ALLOWED_STATIC_FIELDS = frozenset({"token", "api_key", "client_secret"})
_MCP_HEADER_FIELD_RE = re.compile(r"^header\.[A-Za-z0-9-]{1,64}$")

_STATUS_MESSAGES = {
    "submitted": "用户已通过加密表单安全提交凭据，明文已直接写入加密凭据库，未经过模型上下文。请基于 saved_fields / secret_refs 继续执行后续步骤。",
    "cancelled": "用户取消了加密凭据表单提交。不要重复索要，也不要要求用户在普通聊天中粘贴明文密钥。",
    "expired": "加密凭据表单已超时失效。如需继续，请提示用户重新发起。",
    "unavailable": "当前会话不支持加密凭据表单输入。请引导用户前往对应设置页面手动配置凭据，切勿要求用户在聊天中粘贴明文密钥。",
}


class SecureFormValidationError(ValueError):
    """Raised when a model-authored form spec or user submission is invalid."""


def new_secure_form_id() -> str:
    return f"sform_{secrets.token_urlsafe(18)}"


def _clean_text(value: Any, limit: int, field: str, *, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise SecureFormValidationError(f"{field} 必须是字符串")
    text = value.strip()
    if "\0" in text:
        raise SecureFormValidationError(f"{field} 包含非法字符")
    if required and not text:
        raise SecureFormValidationError(f"{field} 不能为空")
    if len(text) > limit:
        raise SecureFormValidationError(f"{field} 不能超过 {limit} 个字符")
    return text


def _clean_bool(value: Any, field: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise SecureFormValidationError(f"{field} 必须是布尔值")


def normalize_secure_form(
    *,
    title: str,
    target_kind: str,
    target_id: str = "",
    description: str = "",
    fields: Any,
) -> dict[str, Any]:
    """Validate and normalize a model-authored secure_form specification."""
    clean_title = _clean_text(title, 120, "title")
    clean_desc = _clean_text(description, 400, "description", required=False)
    clean_kind = _clean_text(target_kind, 32, "target_kind").lower()
    if clean_kind not in VALID_TARGET_KINDS:
        raise SecureFormValidationError(
            f"target_kind 必须是 {', '.join(sorted(VALID_TARGET_KINDS))} 之一"
        )
    clean_target_id = _clean_text(
        target_id,
        128,
        "target_id",
        required=(clean_kind in {"skill_env", "mcp_secret"}),
    )
    if clean_kind in {"skill_env", "mcp_secret"} and any(ch.isspace() for ch in clean_target_id):
        raise SecureFormValidationError("target_id 不能包含空白字符")

    if not isinstance(fields, list) or not (1 <= len(fields) <= MAX_SECURE_FORM_FIELDS):
        raise SecureFormValidationError(
            f"fields 必须是包含 1-{MAX_SECURE_FORM_FIELDS} 个字段定义的列表"
        )

    normalized_fields: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(fields, start=1):
        if not isinstance(item, Mapping):
            raise SecureFormValidationError(f"第 {idx} 个字段定义必须是对象")
        name = _clean_text(item.get("name"), 64, f"第 {idx} 个字段的 name")
        if not _SAFE_FIELD_NAME_RE.fullmatch(name):
            raise SecureFormValidationError(f"字段名 '{name}' 格式无效")
        if name in seen_names:
            raise SecureFormValidationError(f"字段名 '{name}' 不能重复")
        if clean_kind == "skill_env":
            from core.extensions.bundles import validate_skill_env_name

            try:
                name = validate_skill_env_name(name)
            except ValueError as exc:
                raise SecureFormValidationError(str(exc)) from exc
        elif clean_kind == "mcp_secret":
            if name not in _MCP_ALLOWED_STATIC_FIELDS and not _MCP_HEADER_FIELD_RE.fullmatch(name):
                raise SecureFormValidationError(
                    f"mcp_secret 不支持字段名 '{name}'；仅支持 token/api_key/client_secret 或 header.<Name>"
                )
        seen_names.add(name)
        label = _clean_text(item.get("label"), 80, f"第 {idx} 个字段的 label")
        f_desc = _clean_text(item.get("description"), 200, f"第 {idx} 个字段的 description", required=False)
        placeholder = _clean_text(item.get("placeholder"), 120, f"第 {idx} 个字段的 placeholder", required=False)
        required = _clean_bool(item.get("required"), f"第 {idx} 个字段的 required", True)
        secret = _clean_bool(item.get("secret"), f"第 {idx} 个字段的 secret", True)
        normalized_fields.append(
            {
                "name": name,
                "label": label,
                "description": f_desc,
                "placeholder": placeholder,
                "required": required,
                "secret": secret,
            }
        )

    return {
        "title": clean_title,
        "description": clean_desc,
        "target_kind": clean_kind,
        "target_id": clean_target_id,
        "fields": normalized_fields,
    }


def validate_secure_form_submission(
    fields: Sequence[Mapping[str, Any]],
    values: Any,
) -> dict[str, str]:
    """Validate browser-submitted credential values against declared form fields."""
    if not isinstance(values, Mapping):
        raise SecureFormValidationError("values 必须是字段名到字符串值的映射对象")

    declared = {str(f["name"]): f for f in fields if isinstance(f, Mapping) and f.get("name")}
    unknown = sorted(k for k in values.keys() if str(k) not in declared)
    if unknown:
        raise SecureFormValidationError(f"包含未在表单中声明的字段: {', '.join(unknown)}")

    cleaned: dict[str, str] = {}
    for name, spec in declared.items():
        raw = values.get(name)
        if raw is None:
            val = ""
        elif isinstance(raw, str):
            val = raw
        else:
            raise SecureFormValidationError(f"字段 {spec.get('label') or name} 必须是字符串")
        if "\0" in val:
            raise SecureFormValidationError(f"字段 {spec.get('label') or name} 包含非法字符")
        if len(val.encode("utf-8")) > MAX_SECRET_VALUE_BYTES:
            raise SecureFormValidationError(
                f"字段 {spec.get('label') or name} 超过 {MAX_SECRET_VALUE_BYTES} 字节限制"
            )
        if bool(spec.get("required", True)) and (not val or not val.strip()):
            raise SecureFormValidationError(f"必填字段 {spec.get('label') or name} 不能为空")
        if val:
            cleaned[name] = val

    if not cleaned:
        raise SecureFormValidationError("至少需要填写一项凭据字段")
    return cleaned


def build_secure_form_tool_result(
    status: str,
    *,
    target_kind: str = "",
    target_id: str = "",
    saved_fields: Sequence[str] | None = None,
    secret_refs: Sequence[str] | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Build an LLM-safe result containing ONLY non-secret references and status."""
    norm_status = status if status in _STATUS_MESSAGES else "unavailable"
    return {
        "status": norm_status,
        "target_kind": str(target_kind or ""),
        "target_id": str(target_id or ""),
        "saved_fields": [str(f) for f in (saved_fields or ()) if str(f)],
        "secret_refs": [str(r) for r in (secret_refs or ()) if str(r)],
        "message": str(message or _STATUS_MESSAGES[norm_status]),
    }


def _decode_master_key(raw: str) -> bytes:
    try:
        decoded = base64.b64decode(raw.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("主密钥必须是 Base64 编码的 32 字节密钥") from exc
    if len(decoded) != 32:
        raise ValueError("主密钥必须是 Base64 编码的 32 字节密钥")
    return decoded


class BotSecretVault:
    """AES-256-GCM encrypted vault for per-bot, per-user secure_form secrets."""

    _AAD_VERSION = "nova-studio-secure-form-v1"

    def __init__(self, path: str | None = None, *, key: bytes | None = None) -> None:
        self.path = database_path(path)
        if key is None:
            raw_key = (
                os.environ.get("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", "").strip()
                or os.environ.get("NOVA_STUDIO_EXTENSION_MASTER_KEY", "").strip()
            )
            if raw_key:
                key = _decode_master_key(raw_key)
            else:
                from core.env_vault import (
                    _is_local_dev_without_auth,
                    _read_or_create_local_key,
                )
                from core.extensions.secrets import SecretConfigurationError

                if _is_local_dev_without_auth():
                    key = _read_or_create_local_key(self.path)
                else:
                    raise SecretConfigurationError(
                        "尚未配置 NOVA_STUDIO_CREDENTIAL_MASTER_KEY（或 NOVA_STUDIO_EXTENSION_MASTER_KEY）"
                    )
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("主密钥必须为 32 字节")
        self.key_id = hashlib.sha256(key).hexdigest()[:16]
        self._keys: dict[str, bytes] = {self.key_id: key}
        raw_prev = (
            os.environ.get("NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS", "").strip()
            or os.environ.get("NOVA_STUDIO_EXTENSION_PREVIOUS_KEYS", "").strip()
            or "[]"
        )
        with suppress(ValueError, TypeError):
            prev_list = json.loads(raw_prev)
            if isinstance(prev_list, list):
                for item in prev_list[:8]:
                    if isinstance(item, str):
                        pk = _decode_master_key(item)
                        self._keys[hashlib.sha256(pk).hexdigest()[:16]] = pk

    @classmethod
    def _associated_data(cls, scope: AuthScope, bot_id: str, field_name: str) -> bytes:
        return json.dumps(
            [cls._AAD_VERSION, scope.issuer, scope.tenant_id, scope.subject, bot_id, field_name],
            separators=(",", ":"),
        ).encode("utf-8")

    def put_secrets(
        self,
        scope: AuthScope,
        bot_id: str,
        values: Mapping[str, str],
    ) -> list[str]:
        now = time.time()
        clean_bot = str(bot_id or "").strip()
        if not clean_bot:
            raise SecureFormValidationError("bot_id 不能为空")
        refs: list[str] = []
        conn = open_database(self.path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for field_name in sorted(values.keys()):
                plaintext = str(values[field_name])
                if "\0" in plaintext:
                    raise SecureFormValidationError(f"字段 {field_name} 包含非法字符")
                data = plaintext.encode("utf-8")
                if len(data) > MAX_SECRET_VALUE_BYTES:
                    raise SecureFormValidationError(f"字段 {field_name} 超过大小限制")
                nonce = secrets.token_bytes(12)
                aad = self._associated_data(scope, clean_bot, field_name)
                ciphertext = nonce + AESGCM(self._keys[self.key_id]).encrypt(nonce, data, aad)
                secret_id = f"sec_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO bot_secure_secrets (
                        secret_id, issuer, tenant_id, owner_subject, bot_id,
                        field_name, key_id, ciphertext, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(issuer, tenant_id, owner_subject, bot_id, field_name)
                    DO UPDATE SET
                        key_id = excluded.key_id,
                        ciphertext = excluded.ciphertext,
                        updated_at = excluded.updated_at
                    """,
                    (
                        secret_id,
                        scope.issuer,
                        scope.tenant_id,
                        scope.subject,
                        clean_bot,
                        field_name,
                        self.key_id,
                        ciphertext,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT secret_id FROM bot_secure_secrets
                    WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                      AND bot_id = ? AND field_name = ?
                    """,
                    (scope.issuer, scope.tenant_id, scope.subject, clean_bot, field_name),
                ).fetchone()
                refs.append(str(row["secret_id"]) if row is not None else secret_id)
            conn.commit()
            return refs
        except BaseException:
            with suppress(Exception):
                conn.rollback()
            raise
        finally:
            conn.close()

    def get_secret(self, scope: AuthScope, bot_id: str, field_name: str) -> str | None:
        conn = open_database(self.path)
        try:
            row = conn.execute(
                """
                SELECT key_id, ciphertext FROM bot_secure_secrets
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND bot_id = ? AND field_name = ?
                """,
                (scope.issuer, scope.tenant_id, scope.subject, str(bot_id), str(field_name)),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        key = self._keys.get(str(row["key_id"]))
        if key is None:
            return None
        blob = bytes(row["ciphertext"])
        if len(blob) < 13:
            return None
        nonce, ct = blob[:12], blob[12:]
        aad = self._associated_data(scope, str(bot_id), str(field_name))
        try:
            return AESGCM(key).decrypt(nonce, ct, aad).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError):
            return None

    def list_secret_names(self, scope: AuthScope, bot_id: str) -> list[dict[str, Any]]:
        conn = open_database(self.path)
        try:
            rows = conn.execute(
                """
                SELECT secret_id, field_name, updated_at
                FROM bot_secure_secrets
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                ORDER BY field_name ASC
                """,
                (scope.issuer, scope.tenant_id, scope.subject, str(bot_id)),
            ).fetchall()
            return [
                {
                    "secret_id": str(r["secret_id"]),
                    "field_name": str(r["field_name"]),
                    "updated_at": float(r["updated_at"]),
                }
                for r in rows
            ]
        finally:
            conn.close()

    def delete_secret(self, scope: AuthScope, bot_id: str, field_name: str) -> bool:
        conn = open_database(self.path)
        try:
            cur = conn.execute(
                """
                DELETE FROM bot_secure_secrets
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND bot_id = ? AND field_name = ?
                """,
                (scope.issuer, scope.tenant_id, scope.subject, str(bot_id), str(field_name)),
            )
            conn.commit()
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        finally:
            conn.close()


def persist_secure_form_values(
    *,
    bot_manager: Any,
    scope: AuthScope,
    bot_id: str,
    target_kind: str,
    target_id: str,
    values: Mapping[str, str],
) -> list[str]:
    """Write validated credential values directly into their target encrypted vault."""
    clean_kind = str(target_kind or "").strip().lower()
    clean_target = str(target_id or "").strip()
    if clean_kind == "bot_secret":
        db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
        return BotSecretVault(db_path).put_secrets(scope, clean_target or bot_id, values)

    from core.extensions.secrets import validate_credential_entry
    from core.extensions.service import ExtensionService
    from core.extensions.store import ExtensionPermissionError

    service = ExtensionService.for_manager(bot_manager)
    if clean_kind == "skill_env":
        service.store.get_asset(scope, clean_target)
        env_values = {f"env.{k}": v for k, v in values.items()}
        for k, v in env_values.items():
            validate_credential_entry(k, v)
        service.vault.put(scope, clean_target, env_values, invalidate_config=False)
        return [f"skill_env:{clean_target}:{k}" for k in sorted(values.keys())]

    if clean_kind == "mcp_secret":
        asset = service.store.get_asset(scope, clean_target)
        if asset.get("visibility") != "personal" or asset.get("owner_subject") != scope.subject:
            raise ExtensionPermissionError("只能向当前用户自己的 MCP 连接写入凭据")
        for k, v in values.items():
            validate_credential_entry(k, v)
        service.vault.put(scope, clean_target, dict(values), invalidate_config=False)
        return [f"mcp_secret:{clean_target}:{k}" for k in sorted(values.keys())]

    raise SecureFormValidationError(f"不支持的 target_kind: {clean_kind}")


__all__ = [
    "BotSecretVault",
    "DEFAULT_SECURE_FORM_TIMEOUT_SECONDS",
    "MAX_SECRET_VALUE_BYTES",
    "MAX_SECURE_FORMS_PER_RUN",
    "MAX_SECURE_FORM_FIELDS",
    "SECURE_FORM_ACTIONS",
    "SecureFormValidationError",
    "VALID_TARGET_KINDS",
    "build_secure_form_tool_result",
    "new_secure_form_id",
    "normalize_secure_form",
    "persist_secure_form_values",
    "validate_secure_form_submission",
]
