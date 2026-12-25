"""Unified security guardrails for outbound HTTP, settings secret sealing, and URL secret-reuse checks (ARCH-2)."""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx2

from .model_url_guard import UnsafeModelUrlError, create_guarded_httpx_client, validate_model_base_url
from .secret_redaction import redact_secrets

logger = logging.getLogger("tim.agent.security_guardrails")


def create_safe_http_client(*, timeout: Any = 15.0) -> httpx2.Client:
    """Create the single sanctioned IP-pinned, no-redirect, no-proxy-env HTTP client."""
    return create_guarded_httpx_client(timeout=timeout)


def assert_safe_secret_reuse_url(
    candidate_url: str,
    persisted_url: str,
    *,
    using_stored_secret: bool,
    label: str = "目标地址",
    db_path: str | None = None,
) -> str:
    """Validate URL safety and reject sending persisted secrets to a different origin/endpoint."""
    clean_candidate = str(candidate_url or "").strip()
    if not clean_candidate:
        return ""
    try:
        normalized_candidate = validate_model_base_url(clean_candidate, db_path=db_path).rstrip("/")
    except UnsafeModelUrlError as exc:
        raise ValueError(f"{label} 未通过安全校验: {exc}") from exc

    if using_stored_secret:
        clean_persisted = str(persisted_url or "").strip()
        if not clean_persisted:
            raise ValueError(f"当前未保存过{label}，不能直接复用历史密钥，请重新填写密钥")
        try:
            normalized_persisted = validate_model_base_url(clean_persisted, db_path=db_path).rstrip("/")
        except UnsafeModelUrlError as exc:
            raise ValueError(f"已保存的{label}未通过安全校验: {exc}") from exc
        if normalized_candidate != normalized_persisted:
            raise ValueError(f"修改 {label} 时禁止复用已保存凭据，请重新输入新密钥")
    return normalized_candidate


def seal_settings_secrets(
    db_path: str | None,
    *,
    record_kind: str,
    record_id: str,
    secrets_payload: dict[str, Any],
    visibility: str = "tenant",
) -> dict[str, str] | None:
    """Encrypt non-empty secret fields into a VaultKeyring envelope dict."""
    if not db_path:
        return None
    non_empty = {k: v for k, v in secrets_payload.items() if v}
    if not non_empty:
        return None
    from ..env_vault import VaultKeyring
    from ..runtime_context import runtime_auth_scope

    scope = runtime_auth_scope.get()
    key_id, ciphertext = VaultKeyring(db_path=str(db_path)).seal_json(
        scope,
        visibility=visibility,
        record_kind=record_kind,
        record_id=record_id,
        secret_dict=non_empty,
    )
    return {
        "key_id": key_id,
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
    }


def unseal_settings_secrets(
    db_path: str | None,
    *,
    record_kind: str,
    record_id: str,
    envelope: dict[str, Any] | None,
    visibility: str = "tenant",
) -> dict[str, Any]:
    """Decrypt a VaultKeyring envelope dict; returns {} on missing/corrupt data with redacted warning."""
    if not isinstance(envelope, dict) or not envelope.get("key_id") or not envelope.get("ciphertext_b64"):
        return {}
    try:
        from ..env_vault import VaultKeyring
        from ..runtime_context import runtime_auth_scope

        scope = runtime_auth_scope.get()
        ciphertext = base64.b64decode(str(envelope["ciphertext_b64"]), validate=True)
        unsealed = VaultKeyring(db_path=str(db_path) if db_path else None).unseal_json(
            scope,
            visibility=visibility,
            record_kind=record_kind,
            record_id=record_id,
            key_id=str(envelope["key_id"]),
            ciphertext=ciphertext,
        )
        return unsealed if isinstance(unsealed, dict) else {}
    except Exception as exc:
        logger.warning("Failed to unseal %s/%s secrets: %s", record_kind, record_id, redact_secrets(str(exc)))
        return {}


__all__ = [
    "assert_safe_secret_reuse_url",
    "create_safe_http_client",
    "seal_settings_secrets",
    "unseal_settings_secrets",
]
