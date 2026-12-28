"""Batch H regression tests: Intranet trusted networks/suffixes & unified master key fallback.

Covers:
1. SecretVault unified master key fallback:
   - Reuses NOVA_STUDIO_CREDENTIAL_MASTER_KEY & NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS when
     NOVA_STUDIO_EXTENSION_MASTER_KEY is unset;
   - Auto-creates/reuses local 0600 key file in unauthenticated dev mode;
   - Remains strictly fail-closed in production or authenticated mode.
2. extension_trusted_networks validation, persistence, and env override/lock.
3. NetworkPolicy (MCP + OpenAPI via build_guarded_network_policy) & IM notifier
   (`validate_notify_webhook_url`) batch-allowing intranet HTTP/HTTPS via private CIDRs
   and ``*.domain.suffix``, while STILL blocking public CIDRs, cloud metadata, loopback,
   high-risk infra ports (22/3306/6379), and explicitly denied domains.
"""

from __future__ import annotations

import base64
import json
import secrets
from pathlib import Path

import pytest

from core.agent.im_notifier import validate_notify_webhook_url
from core.extensions.network import NetworkPolicy, NetworkPolicyError, WebsitePolicyError
from core.extensions.secrets import SecretConfigurationError, SecretVault
from core.extensions.store import ExtensionStore
from core.network_rules import WebsiteRules
from core.network_settings import (
    NetworkSettingsConflict,
    PrivateOrigins,
    deployment_view,
    normalize_trusted_network_entry,
    save_deployment_network,
)
from core.persistence import SqliteAppSettingsStore
from core.protocols.transport import build_guarded_network_policy
from core.runtime_context import AuthScope


def _clear_master_key_envs(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "NOVA_STUDIO_EXTENSION_MASTER_KEY",
        "NOVA_STUDIO_EXTENSION_PREVIOUS_KEYS",
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        "NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS",
        "NOVA_STUDIO_APP_ENV",
        "NOVA_STUDIO_AUTH_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)


def _clear_net_envs(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS",
        "NOVA_STUDIO_EXTENSION_TRUSTED_NETWORKS",
        "NOVA_STUDIO_OPENAPI_PRIVATE_ORIGINS",
        "NOVA_STUDIO_NETWORK_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# 1. Unified master key fallback
# ---------------------------------------------------------------------------

def test_secret_vault_reuses_credential_master_key_and_previous_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_master_key_envs(monkeypatch)
    store = ExtensionStore(str(tmp_path / "ext.sqlite3"))
    scope = AuthScope(issuer="", tenant_id="", subject="alice")

    key1 = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    key2 = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")

    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "production")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "true")
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", key1)

    v1 = SecretVault(store)
    kid, ct = v1.seal(scope, "asset_1", "token", "mcp-secret-123")

    # Rotate via NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", key2)
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS", json.dumps([key1]))
    v2 = SecretVault(store)
    assert v2.unseal(scope, "asset_1", "token", kid, ct) == "mcp-secret-123"


def test_secret_vault_local_dev_auto_key_and_prod_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_master_key_envs(monkeypatch)
    store = ExtensionStore(str(tmp_path / "ext_dev.sqlite3"))
    scope = AuthScope(issuer="", tenant_id="", subject="alice")

    # Unauthenticated local dev auto-generates persistent 0600 local key file
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    v_dev1 = SecretVault(store)
    kid, ct = v_dev1.seal(scope, "asset_dev", "api_key", "dev-mcp-key")
    v_dev2 = SecretVault(store)
    assert v_dev2.unseal(scope, "asset_dev", "api_key", kid, ct) == "dev-mcp-key"

    # Production or authenticated mode stays strictly fail-closed
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "true")
    with pytest.raises(SecretConfigurationError):
        SecretVault(store)

    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "production")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    with pytest.raises(SecretConfigurationError):
        SecretVault(store)


# ---------------------------------------------------------------------------
# 2. extension_trusted_networks validation, persistence, and env lock
# ---------------------------------------------------------------------------

def test_trusted_networks_validation_and_env_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_net_envs(monkeypatch)
    db_path = str(tmp_path / "net_trusted.db")
    store = SqliteAppSettingsStore(db_path)

    for bad in (
        "0.0.0.0/0",
        "8.8.8.0/24",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "100.100.100.200",
        "*",
        "*.local",
        "localhost",
        "http://10.0.0.0/8",
        "10.0.0.5:8080",
    ):
        with pytest.raises(ValueError):
            normalize_trusted_network_entry(bad)

    policy = PrivateOrigins(
        extension_trusted_networks=(
            "10.0.0.0/8",
            "172.16.0.0/12",
            ".corp.internal",
            "*.svc.cluster.local.",
        )
    )
    saved = save_deployment_network(store, policy, expected_version=0, updated_by="admin")
    assert saved["values"]["extension_trusted_networks"] == [
        "10.0.0.0/8",
        "172.16.0.0/12",
        "*.corp.internal",
        "*.svc.cluster.local",
    ]
    assert saved["sources"]["extension_trusted_networks"] == "database"

    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_TRUSTED_NETWORKS", "192.168.0.0/16,*.intranet.test")
    view = deployment_view(store)
    assert view["values"]["extension_trusted_networks"] == ["192.168.0.0/16", "*.intranet.test"]
    assert view["sources"]["extension_trusted_networks"] == "environment"

    with pytest.raises(NetworkSettingsConflict):
        save_deployment_network(
            store,
            PrivateOrigins(extension_trusted_networks=("10.0.0.0/8",)),
            expected_version=saved["version"],
            updated_by="admin",
        )


# ---------------------------------------------------------------------------
# 3. MCP / OpenAPI / IM batch intranet allow & safety invariants
# ---------------------------------------------------------------------------

def test_trusted_networks_allow_intranet_mcp_openapi_im_and_keep_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_net_envs(monkeypatch)
    db_path = str(tmp_path / "intranet.db")
    store = SqliteAppSettingsStore(db_path)
    save_deployment_network(
        store,
        PrivateOrigins(extension_trusted_networks=("10.0.0.0/8", "*.corp.internal")),
        expected_version=0,
        updated_by="admin",
    )

    # MCP / Extensions NetworkPolicy
    policy = NetworkPolicy(
        approved_origins=[],
        trusted_networks=["10.0.0.0/8", "*.corp.internal"],
        database_path=db_path,
    )
    assert policy.validate_url("http://10.0.1.5:8080/mcp") == ("http", "10.0.1.5", 8080)
    assert policy.check_resolved("http://10.0.1.5:8080/mcp", address="10.0.1.5") == ("http", "10.0.1.5", 8080)
    assert policy.check_resolved("http://order.corp.internal:9000/api", address="10.2.3.4") == (
        "http",
        "order.corp.internal",
        9000,
    )

    # OpenAPI / REST transport helper picks up extension_trusted_networks automatically
    openapi_policy = build_guarded_network_policy(db_path=db_path)
    assert openapi_policy.check_resolved("http://billing.corp.internal:8001/v1", address="10.5.6.7") == (
        "http",
        "billing.corp.internal",
        8001,
    )

    # High-risk infra ports remain blocked even inside trusted CIDR/suffix
    for port in (22, 3306, 5432, 6379):
        with pytest.raises(NetworkPolicyError):
            policy.check_resolved(f"http://10.0.1.5:{port}/", address="10.0.1.5")

    # Cloud metadata & loopback remain strictly blocked
    with pytest.raises(NetworkPolicyError):
        policy.check_resolved("http://169.254.169.254/latest/meta-data", address="169.254.169.254")
    with pytest.raises(NetworkPolicyError):
        policy.check_resolved("http://127.0.0.1:8080/mcp", address="127.0.0.1")

    # Explicit domain deny list ALWAYS beats trusted intranet networks
    from core.extensions import network as ext_net

    monkeypatch.setattr(
        ext_net,
        "extension_rules",
        lambda *_a, **_kw: WebsiteRules(mode="all_public", denied_domains=("secret.corp.internal",)),
    )
    scoped_policy = NetworkPolicy(database_path=db_path)
    with pytest.raises(WebsitePolicyError):
        scoped_policy.check_resolved("http://secret.corp.internal:8080/mcp", address="10.0.1.9")

    # IM notifier reuses extension_trusted_networks for intranet HTTP/HTTPS
    assert (
        validate_notify_webhook_url("http://10.0.8.8:8080/hook", db_path=db_path)
        == "http://10.0.8.8:8080/hook"
    )
    # High-risk infra port, metadata & loopback stay blocked in IM notifier too
    with pytest.raises(ValueError):
        validate_notify_webhook_url("http://10.0.8.8:6379/hook", db_path=db_path)
    with pytest.raises(ValueError):
        validate_notify_webhook_url("http://169.254.169.254/latest", db_path=db_path)
    with pytest.raises(ValueError):
        validate_notify_webhook_url("http://127.0.0.1:8080/hook", db_path=db_path)
