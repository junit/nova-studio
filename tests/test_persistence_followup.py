from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path


import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_app_settings_are_shared_and_audited(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.agent.models import LLMConfig
    from core.persistence import SqliteAppSettingsStore

    data_dir = tmp_path / "data"
    first = BotManager(data_dir=str(data_dir))
    second = BotManager(data_dir=str(data_dir))

    assert first.set_high_risk_keywords(
        ["DeleteGroup", "  deletegroup  ", "ShutdownLive"],
        actor_subject="admin-1",
        issuer="local",
        tenant_id="tenant-a",
    ) == ["deletegroup", "shutdownlive"]
    assert second.get_high_risk_keywords() == ["deletegroup", "shutdownlive"]

    setting = SqliteAppSettingsStore(str(data_dir / "nova_studio.sqlite3")).get(
        "security.high_risk_keywords"
    )
    assert setting is not None
    assert setting["version"] == 1

    connection = sqlite3.connect(data_dir / "nova_studio.sqlite3")
    try:
        audit = connection.execute(
            """
            SELECT action, actor_subject, issuer, tenant_id
            FROM audit_events
            WHERE resource_id = 'security.high_risk_keywords'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        connection.close()
    assert audit == (
        "security.high_risk_keywords.update",
        "admin-1",
        "local",
        "tenant-a",
    )

    first.save_llm_config(
        LLMConfig(provider="openai", model_name="model", api_key="unit-" + "test-key")
    )
    assert not (data_dir / "llm_config.json").exists()
    connection = sqlite3.connect(data_dir / "nova_studio.sqlite3")
    try:
        llm_row = connection.execute(
            "SELECT value_json FROM app_settings WHERE setting_key = 'agent.llm_config.v1'"
        ).fetchone()
    finally:
        connection.close()
    assert llm_row is not None
    assert "unit-test-key" not in llm_row[0]
    assert first.get_llm_config().api_key == "unit-test-key"
    assert BotManager(data_dir=str(data_dir)).get_llm_config().api_key == "unit-test-key"


def test_legacy_tc_studio_aad_decrypt_compatibility_keeps_scope_binding(tmp_path):
    """兼容旧命名空间 tc-studio-*-v1 加密的存量密文，同时不放宽租户/记录校验。"""
    import json
    import secrets
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from core.env_vault import EnvVaultConfigurationError, VaultKeyring
    from core.extensions.secrets import SecretConfigurationError, SecretVault
    from core.extensions.store import ExtensionStore
    from core.runtime_context import AuthScope

    key = secrets.token_bytes(32)
    scope = AuthScope(issuer="iss-a", tenant_id="ten-a", subject="alice")
    other_scope = AuthScope(issuer="iss-a", tenant_id="ten-b", subject="alice")

    # 1. VaultKeyring legacy AAD compatibility + strict scope check + new seal prefix.
    keyring = VaultKeyring(db_path=str(tmp_path / "vault.sqlite3"), key=key)
    legacy_aad = VaultKeyring.associated_data(
        scope,
        visibility="tenant",
        record_kind="cloud_env",
        record_id="env_1",
        aad_prefix="tc-studio-env-vault-v1",
    )
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps({"secret_key": "legacy-secret-123"}).encode("utf-8")
    legacy_cipher = nonce + AESGCM(key).encrypt(nonce, plaintext, legacy_aad)

    assert keyring.unseal_json(
        scope,
        visibility="tenant",
        record_kind="cloud_env",
        record_id="env_1",
        key_id=keyring.key_id,
        ciphertext=legacy_cipher,
    ) == {"secret_key": "legacy-secret-123"}

    with pytest.raises(EnvVaultConfigurationError):
        keyring.unseal_json(
            other_scope,
            visibility="tenant",
            record_kind="cloud_env",
            record_id="env_1",
            key_id=keyring.key_id,
            ciphertext=legacy_cipher,
        )

    with pytest.raises(EnvVaultConfigurationError):
        keyring.unseal_json(
            scope,
            visibility="tenant",
            record_kind="cloud_env",
            record_id="env_2",
            key_id=keyring.key_id,
            ciphertext=legacy_cipher,
        )

    # Newly sealed values must use the current nova-studio AAD prefix.
    new_key_id, new_cipher = keyring.seal_json(
        scope,
        visibility="tenant",
        record_kind="cloud_env",
        record_id="env_1",
        secret_dict={"secret_key": "new-secret-456"},
    )
    current_aad = VaultKeyring.associated_data(
        scope,
        visibility="tenant",
        record_kind="cloud_env",
        record_id="env_1",
    )
    assert json.loads(AESGCM(key).decrypt(new_cipher[:12], new_cipher[12:], current_aad)) == {
        "secret_key": "new-secret-456"
    }
    assert new_key_id == keyring.key_id

    # 2. Extension SecretVault legacy AAD compatibility + strict scope check.
    ext_store = ExtensionStore(str(tmp_path / "ext.sqlite3"))
    vault = SecretVault(ext_store, key=key)
    ext_legacy_aad = SecretVault.associated(
        scope,
        "asset-1",
        "api_key",
        aad_prefix="tc-studio-extension-v1",
    )
    ext_nonce = secrets.token_bytes(12)
    ext_cipher = ext_nonce + AESGCM(key).encrypt(ext_nonce, b"legacy-ext-token", ext_legacy_aad)
    assert vault.unseal(scope, "asset-1", "api_key", vault.key_id, ext_cipher) == "legacy-ext-token"

    with pytest.raises(SecretConfigurationError):
        vault.unseal(other_scope, "asset-1", "api_key", vault.key_id, ext_cipher)


def test_history_sqlite_is_authoritative_and_deleted_rows_stay_deleted(
    tmp_path,
    monkeypatch,
):
    import core.task_runner as task_runner

    database = tmp_path / "tim.sqlite3"
    storage = tmp_path / "storage"
    results = storage / "batch_results"
    results.mkdir(parents=True)
    monkeypatch.setattr(task_runner, "IDEMPOTENCY_DB_PATH", str(database))
    monkeypatch.setattr(task_runner, "STORAGE_DIR", str(storage))
    monkeypatch.setattr(task_runner, "RESULTS_DIR", str(results))

    store = task_runner.SqliteTaskStore(str(database))
    assert store.create_batch_task(
        {
            "task_id": "sqlite-task",
            "api_id": "test_api",
            "status": "COMPLETED",
            "total": 1,
            "success_count": 1,
        }
    )
    assert task_runner.load_history()[0]["status"] == "COMPLETED"

    assert store.update_batch_task(
        "sqlite-task",
        status="FAILED",
        success_count=0,
        failed_count=1,
    )
    assert task_runner.load_history()[0]["status"] == "FAILED"

    assert task_runner.delete_history_item("sqlite-task") is True
    assert store.get_batch_task("sqlite-task") is None
    assert task_runner.load_history() == []


def test_save_history_item_does_not_create_legacy_json(tmp_path, monkeypatch):
    import core.task_runner as task_runner

    database = tmp_path / "tim.sqlite3"
    storage = tmp_path / "storage"
    monkeypatch.setattr(task_runner, "IDEMPOTENCY_DB_PATH", str(database))
    monkeypatch.setattr(task_runner, "STORAGE_DIR", str(storage))
    monkeypatch.setattr(task_runner, "RESULTS_DIR", str(storage / "batch_results"))

    task_runner.save_history_item(
        {
            "task_id": "sqlite-only",
            "api_id": "test_api",
            "status": "COMPLETED",
            "total": 0,
        }
    )
    assert task_runner.SqliteTaskStore(str(database)).get_batch_task("sqlite-only")


def test_document_sync_progress_and_cancel_are_shared_between_managers(
    tmp_path,
    monkeypatch,
):
    import core.doc_syncer as doc_syncer
    from core.doc_syncer import DocSyncManager
    from core.sync_task_manager import SyncTaskManager

    database = tmp_path / "tim.sqlite3"
    first_manager = DocSyncManager(
        SyncTaskManager(database_path=str(database), persistent=True)
    )
    second_manager = DocSyncManager(
        SyncTaskManager(database_path=str(database), persistent=True)
    )
    started = threading.Event()
    release = threading.Event()

    def parse(doc_id, api_id="", doc_url="", mode="auto"):
        started.set()
        assert release.wait(2.0)
        return {"doc_id": doc_id, "api_id": api_id, "status": "synced"}

    monkeypatch.setattr(doc_syncer, "parse_official_doc", parse)
    monkeypatch.setattr(doc_syncer, "save_doc", lambda value: str(value["doc_id"]))

    started_result = first_manager.start_batch_sync(
        [
            {"doc_id": 101, "api_id": "api-101", "name": "A"},
            {"doc_id": 102, "api_id": "api-102", "name": "B"},
        ],
        force=True,
    )
    task_id = started_result["task_id"]
    assert started.wait(1.0)

    shared = second_manager.get_status()
    assert shared["task_id"] == task_id
    assert shared["total"] == 2
    assert shared["status"] in {"PENDING", "RUNNING"}

    cancel = second_manager.cancel_batch_sync()
    assert cancel["status"] == "cancelling"
    release.set()

    deadline = time.time() + 3
    final = second_manager.get_status()
    while final["status"] not in {"CANCELLED", "UNKNOWN"} and time.time() < deadline:
        time.sleep(0.02)
        final = second_manager.get_status()
    assert final["status"] == "CANCELLED"
    assert final["is_running"] is False


def test_cancelled_sync_can_be_replaced_and_pending_cancel_does_not_claim(
    tmp_path,
):
    from core.persistence import SqliteSyncJobStore

    database = tmp_path / "tim.sqlite3"
    store = SqliteSyncJobStore(str(database))
    first = store.reserve(
        task_id="sync-cancelled",
        kind="docs_batch",
        owner_subject="alice",
        idempotency_key="cancelled-key",
        is_admin=False,
    )
    assert first["status"] == "started"
    cancelled = store.request_cancel("sync-cancelled")
    assert cancelled is not None
    assert cancelled["status"] == "CANCELLED"
    assert store.claim("sync-cancelled", "late-worker") is False

    replacement = store.reserve(
        task_id="sync-replacement",
        kind="docs_batch",
        owner_subject="alice",
        idempotency_key="replacement-key",
        is_admin=False,
    )
    assert replacement["status"] == "started"
    assert replacement["task_id"] == "sync-replacement"


def test_nonpersistent_sync_operation_factory_is_used(tmp_path):
    from core.sync_task_manager import SyncTaskManager

    manager = SyncTaskManager()
    called = threading.Event()

    def operation_factory(_task_id):
        def operation():
            called.set()
            return {"ok": True}

        return operation

    started = manager.start(
        "docs_batch",
        lambda: {"wrong": True},
        operation_factory=operation_factory,
        initial_progress={"total": 1, "completed": 0},
        owner_id="alice",
    )
    assert called.wait(1.0)
    final = manager.get_status(
        "docs_batch",
        started["task_id"],
        owner_id="alice",
    )
    assert final["status"] == "COMPLETED"
    assert final["result"] == {"ok": True}


def test_orchestration_events_are_sqlite_only_and_legacy_files_are_ignored(
    tmp_path,
):
    from core.agent.bot_manager import BotManager

    data_dir = tmp_path / "data"
    first = BotManager(data_dir=str(data_dir))
    second = BotManager(data_dir=str(data_dir))
    first.record_orchestration(
        {
            "caller_bot_id": "default_assistant",
            "target_bot_id": "risk_inspector",
            "task": "跨实例事件",
            "status": "success",
            "owner_id": "alice",
        }
    )
    assert not (data_dir / "orchestrations.json").exists()
    visible = second.get_orchestrations(
        limit=10,
        user_id="alice",
        is_admin=False,
    )
    assert visible and visible[0]["task"] == "跨实例事件"

    legacy = data_dir / "orchestrations.json"
    legacy.write_text(
        json.dumps(
            [
                {
                    "caller_bot_id": "default_assistant",
                    "target_bot_id": "css_live_operator",
                    "task": "旧事件导入",
                    "status": "success",
                    "owner_id": "bob",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    visible_with_legacy_file = second.get_orchestrations(limit=10, is_admin=True)
    assert visible_with_legacy_file[0]["task"] == "跨实例事件"
    assert all(item["task"] != "旧事件导入" for item in visible_with_legacy_file)

    connection = sqlite3.connect(first.database_path)
    try:
        connection.execute("DELETE FROM orchestration_events")
        connection.commit()
    finally:
        connection.close()
    assert second.get_orchestrations(limit=10, is_admin=True) == []


def test_atomic_json_publish_keeps_previous_document_on_serialization_failure(tmp_path):
    from core.file_storage import atomic_write_json

    target = tmp_path / "catalog.json"
    atomic_write_json(target, {"version": 1}, mode=0o600)
    try:
        atomic_write_json(target, {"bad": object()}, mode=0o600)
    except TypeError:
        pass
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1}
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


def test_load_config_for_write_fails_closed_on_corrupt_json(monkeypatch, tmp_path):
    from core import config as config_mod
    from core.file_storage import atomic_write_json

    config_file = tmp_path / "config.json"
    atomic_write_json(
        config_file,
        {"active_env_id": "default", "environments": [{"id": "default", "name": "默认", "sdkappid": 1400001234, "secret_key": "file_key"}]},
        mode=0o600,
    )
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(config_file))
    write_cfg = config_mod.load_config_for_write()
    assert write_cfg["secret_key"] == "file_key"

    config_file.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(RuntimeError):
        config_mod.load_config_for_write()


def test_tc3_clean_endpoint_rejects_non_tencentcloudapi_hosts():
    from core.tc3_client import TencentCloudApi3Client

    client = TencentCloudApi3Client({})
    assert client.clean_endpoint("https://live.tencentcloudapi.com/", service="live") == "live.tencentcloudapi.com"
    with pytest.raises(ValueError):
        client.clean_endpoint("evil.example.com", service="live")
    with pytest.raises(ValueError):
        client.clean_endpoint("127.0.0.1:8080", service="live")


def test_rag_manager_chunk_text_splits_oversized_unbroken_lines(tmp_path):
    from core.agent.rag_manager import MAX_RAG_CHUNK_CHARS, RagManager

    rag = RagManager(data_root=str(tmp_path))
    long_token = "A" * 1500
    chunks = rag.chunk_text(long_token, doc_title="long.txt")
    assert len(chunks) >= 2
    assert all(len(c["content"]) <= MAX_RAG_CHUNK_CHARS for c in chunks)


def test_script_skill_version_allows_mac_var_prefix(tmp_path):
    from core.agent.bot_manager import BotManager
    from core.extensions.skill_review import script_skill_version

    manager = BotManager(data_dir=str(tmp_path / "data"))
    manager.save_script_skill(
        "default_assistant",
        "probe_skill",
        "probe",
        "def run(query: str) -> str:\n    return query\n",
    )
    versions = manager.list_script_skill_versions("default_assistant", "probe_skill")
    version_meta, source = script_skill_version(manager, "default_assistant", "probe_skill", versions[-1]["revision"])
    assert version_meta["revision"] == versions[-1]["revision"]
    assert "def run" in source


def test_archive_version_allows_expired_validation_job_and_blocks_live_job(tmp_path):
    import time
    from core.extensions.store import ExtensionConflict, ExtensionStore
    from core.runtime_context import AuthScope

    store = ExtensionStore(str(tmp_path / "ext.db"))
    scope = AuthScope(issuer="", tenant_id="", subject="alice")
    asset = store.save_asset(scope, kind="skill_package", name="pkg-one", config={})
    d1 = "a" * 64
    d2 = "b" * 64
    v1 = store.publish_version(
        scope,
        asset["id"],
        digest=d1,
        manifest={"name": "pkg-one", "version": "1.0.0"},
        blob_uri=f"sha256:{d1}",
        expected_version=asset["version"],
    )
    asset = store.get_asset(scope, asset["id"])
    store.publish_version(
        scope,
        asset["id"],
        digest=d2,
        manifest={"name": "pkg-one", "version": "2.0.0"},
        blob_uri=f"sha256:{d2}",
        expected_version=asset["version"],
    )

    now = time.time()
    with store.connection(write=True) as conn:
        conn.execute(
            "INSERT INTO extension_jobs (id, issuer, tenant_id, owner_subject, asset_id, operation, state, payload_json, lease_until, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'validation', 'running', ?, ?, ?, ?)",
            ("job-live", "", "", "alice", asset["id"], json.dumps({"version_id": v1["id"]}), now + 120, now, now),
        )
    with pytest.raises(ExtensionConflict):
        store.archive_version(scope, asset["id"], v1["id"])

    with store.connection(write=True) as conn:
        conn.execute("UPDATE extension_jobs SET lease_until = ? WHERE id = ?", (now - 10, "job-live"))
    archived = store.archive_version(scope, asset["id"], v1["id"])
    assert archived["version_id"] == v1["id"]
