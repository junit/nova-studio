"""Batch G regression tests: Unified deployment network exceptions.

Covers:
1. PrivateOrigins / deployment_network / save_deployment_network support for `private_model_hosts`
   (SQLite UI save, NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS & legacy ALLOW_PRIVATE_MODEL_HOSTS env
   override & lock conflict, rejection of loopback/cloud-metadata/wildcards/schemes).
2. validate_model_base_url allows RFC1918 IP/CIDR/exact hostname configured in SQLite UI
   `private_model_hosts` (no env var needed), while still blocking unapproved private IPs &
   cloud metadata and returning actionable UI guidance.
3. IM notifier (`validate_notify_webhook_url`) reuses `extension_private_origins` for private
   HTTP/HTTPS webhook & OpenAPI `api_base_url`, while STILL rejecting unapproved HTTP/private IPs
   and hard-blocking cloud metadata (`169.254.169.254`) even if explicitly added!
4. `core/extensions/network.py` preserves existing error prefix while appending exact origin and
   actionable UI path guidance.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.agent.im_notifier import validate_notify_webhook_url
from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url
from core.extensions.network import NetworkPolicy, NetworkPolicyError
from core.network_settings import (
    NetworkSettingsConflict,
    PrivateOrigins,
    deployment_network,
    deployment_view,
    normalize_private_model_host,
    save_deployment_network,
)
from core.persistence import SqliteAppSettingsStore


def _clear_private_host_envs(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS",
        "TC_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS",
        "ALLOW_PRIVATE_MODEL_HOSTS",
        "NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS",
        "NOVA_STUDIO_NETWORK_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# 1. private_model_hosts validation, SQLite persistence & env lock
# ---------------------------------------------------------------------------

def test_private_model_hosts_validation_and_env_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_private_host_envs(monkeypatch)
    db_path = str(tmp_path / "net.db")
    store = SqliteAppSettingsStore(db_path)

    # Reject loopback, metadata, scheme, port, wildcard
    for bad in (
        "127.0.0.1",
        "localhost",
        "169.254.169.254",
        "169.254.0.0/16",
        "http://10.0.1.5",
        "10.0.1.5:8000",
        "*.corp.local",
    ):
        with pytest.raises(ValueError):
            normalize_private_model_host(bad)

    # Accept exact private IP, CIDR, IPv6, and DNS hostname
    policy = PrivateOrigins(
        private_model_hosts=("10.0.1.5", "192.168.10.0/24", "vllm.corp.local")
    )
    saved = save_deployment_network(store, policy, expected_version=0, updated_by="admin")
    assert saved["values"]["private_model_hosts"] == ["10.0.1.5", "192.168.10.0/24", "vllm.corp.local"]
    assert saved["sources"]["private_model_hosts"] == "database"

    # Legacy ALLOW_PRIVATE_MODEL_HOSTS env overrides DB and locks UI edits
    monkeypatch.setenv("ALLOW_PRIVATE_MODEL_HOSTS", "10.9.9.9")
    view = deployment_view(store)
    assert view["values"]["private_model_hosts"] == ["10.9.9.9"]
    assert view["sources"]["private_model_hosts"] == "environment"

    with pytest.raises(NetworkSettingsConflict):
        save_deployment_network(
            store,
            PrivateOrigins(private_model_hosts=("10.0.1.5",)),
            expected_version=saved["version"],
            updated_by="admin",
        )

    # NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS takes priority over legacy var
    monkeypatch.setenv("NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS", "10.8.8.8,gpu.internal")
    assert deployment_network(store)["values"]["private_model_hosts"] == ["10.8.8.8", "gpu.internal"]


# ---------------------------------------------------------------------------
# 2. model_url_guard reads UI-saved private_model_hosts
# ---------------------------------------------------------------------------

def test_model_url_guard_reads_sqlite_private_model_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_private_host_envs(monkeypatch)
    db_path = str(tmp_path / "model_net.db")
    store = SqliteAppSettingsStore(db_path)

    # Unapproved private IP is blocked with actionable UI hint
    with pytest.raises(UnsafeModelUrlError) as exc_info:
        validate_model_base_url("http://10.0.1.5:8000/v1", db_path=db_path)
    assert "禁止访问内网" in str(exc_info.value)
    assert "内网例外与代理兼容" in str(exc_info.value)

    # Approve via SQLite deployment settings (no env var!)
    save_deployment_network(
        store,
        PrivateOrigins(private_model_hosts=("10.0.1.5", "192.168.20.0/24")),
        expected_version=0,
        updated_by="admin",
    )
    assert validate_model_base_url("http://10.0.1.5:8000/v1", db_path=db_path) == "http://10.0.1.5:8000/v1"
    assert validate_model_base_url("http://192.168.20.42:11434/v1", db_path=db_path) == "http://192.168.20.42:11434/v1"

    # Unapproved private IP & metadata stay blocked
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://10.0.9.9:8000/v1", db_path=db_path)
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://169.254.169.254/latest/meta-data", db_path=db_path)


# ---------------------------------------------------------------------------
# 3. IM notifier reuses extension_private_origins & hard-blocks metadata
# ---------------------------------------------------------------------------

def test_im_notifier_reuses_extension_private_origins_and_blocks_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_private_host_envs(monkeypatch)
    db_path = str(tmp_path / "im_net.db")
    store = SqliteAppSettingsStore(db_path)

    # Unapproved private HTTP webhook is rejected with exact origin guidance
    with pytest.raises(ValueError) as exc_http:
        validate_notify_webhook_url("http://10.0.5.10:8080/hook", db_path=db_path)
    assert "企业 IM 通知地址必须使用 HTTPS 协议" in str(exc_http.value)
    assert "http://10.0.5.10:8080" in str(exc_http.value)
    assert "内网例外与代理兼容" in str(exc_http.value)

    # Approve exact private HTTP origin AND even maliciously try approving metadata IP
    save_deployment_network(
        store,
        PrivateOrigins(
            extension_private_origins=(
                "http://10.0.5.10:8080",
                "http://169.254.169.254",
            )
        ),
        expected_version=0,
        updated_by="admin",
    )

    assert validate_notify_webhook_url("http://10.0.5.10:8080/hook", db_path=db_path) == "http://10.0.5.10:8080/hook"

    # Different port on same IP stays blocked (exact origin semantics)
    with pytest.raises(ValueError):
        validate_notify_webhook_url("http://10.0.5.10:9090/hook", db_path=db_path)

    # Cloud metadata is ALWAYS hard-blocked even if explicitly added to extension_private_origins
    with pytest.raises(ValueError) as exc_meta:
        validate_notify_webhook_url("http://169.254.169.254/latest/meta-data", db_path=db_path)
    assert "云元数据" in str(exc_meta.value)


# ---------------------------------------------------------------------------
# 4. Extension NetworkPolicy error guidance includes exact origin + UI path
# ---------------------------------------------------------------------------

def test_extension_network_policy_error_includes_exact_origin_and_ui_path(tmp_path: Path):
    policy = NetworkPolicy(approved_origins=[], database_path=str(tmp_path / "ext.db"))
    with pytest.raises(NetworkPolicyError) as exc_info:
        policy.validate_url("http://127.0.0.1:8080/mcp")
    msg = str(exc_info.value)
    assert "扩展连接默认要求 HTTPS；内部 HTTP 必须由部署管理员批准准确来源" in msg
    assert "http://127.0.0.1:8080" in msg
    assert "系统配置 → 网络访问 → 内网例外与代理兼容" in msg

    with pytest.raises(NetworkPolicyError) as exc_priv:
        policy.check_resolved("https://internal.corp.test/mcp", address="10.0.2.3")
    msg_priv = str(exc_priv.value)
    assert "扩展网络禁止访问未经批准的内部地址" in msg_priv
    assert "https://internal.corp.test" in msg_priv
    assert "系统配置 → 网络访问 → 内网例外与代理兼容" in msg_priv
