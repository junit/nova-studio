"""Focused offline regression tests for strict-review remediations (Batches 1-4)."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core.agent.automations import AutomationStore, trigger_automation
from core.agent.bot_manager import BotManager
from core.agent.sandbox_policy import (
    BLOCKED_INTROSPECTION_ATTRIBUTES,
    SAFE_EXTRA_BUILTINS,
    scrub_worker_environment,
)
from core.agent.secret_redaction import redact_secrets
from core.agent.tools import _SKILL_SAFE_BUILTIN_NAMES
from core.blob_store import SharedBlobStore
from core.extensions.bundles import BundleStore
from core.extensions.retention import RetentionPolicy, collect_records
from core.extensions.store import ExtensionStore
from core.mcp_server.policy import load_policy_from_store
from core.protocols.models import ResolvedCredentialProfile
from core.protocols.tokens import token_cache_profile_key
from core.protocols.vault import UnifiedCredentialVault, is_masked_secret_placeholder
from core.runtime_context import AuthScope
from core.task_runner import (
    _delete_task_results_blob,
    _hydrate_task_results_blob,
    _upload_task_results_blob,
)


def test_p0_1_sandbox_blocks_format_attrs_keeps_builtin_and_scrubs_env():
    assert "format" in BLOCKED_INTROSPECTION_ATTRIBUTES
    assert "format_map" in BLOCKED_INTROSPECTION_ATTRIBUTES
    assert "format" in SAFE_EXTRA_BUILTINS

    with patch.dict(
        os.environ,
        {
            "OPENAI_API_KEY": "sk-secret-env",
            "NOVA_STUDIO_CREDENTIAL_MASTER_KEY": "0" * 64,
            "NOVA_STUDIO_DATABASE_URL": "postgresql://u:p@db/app",
        },
        clear=False,
    ):
        with patch("core.agent.sandbox_policy.multiprocessing.current_process") as mock_proc:
            mock_proc.return_value.name = "SpawnProcess-1"
            scrub_worker_environment()
        assert "OPENAI_API_KEY" not in os.environ
        assert "NOVA_STUDIO_CREDENTIAL_MASTER_KEY" not in os.environ
        assert "NOVA_STUDIO_DATABASE_URL" not in os.environ


def test_p0_4_script_skill_allowlist_and_data_url_redaction():
    assert "eval" not in _SKILL_SAFE_BUILTIN_NAMES
    assert "exec" not in _SKILL_SAFE_BUILTIN_NAMES
    assert "__import__" not in _SKILL_SAFE_BUILTIN_NAMES
    assert "open" not in _SKILL_SAFE_BUILTIN_NAMES
    assert "len" in _SKILL_SAFE_BUILTIN_NAMES
    assert "dict" in _SKILL_SAFE_BUILTIN_NAMES

    # Non-image data URL containing a secret must still be redacted.
    text_data_url = "data:text/plain;base64,sk-abcdefghijklmnop12345678"
    assert "sk-abcdefghijklmnop12345678" not in redact_secrets(text_data_url)

    # Raster image data URLs (including url-safe base64 chars) remain preserved.
    img_data_url = "data:image/png;base64,sk-abcd_1234+5678/="
    assert redact_secrets(img_data_url) == img_data_url


def test_p0_6_mcp_policy_fails_closed_on_store_exception():
    with patch("core.persistence.SqliteAppSettingsStore.get", side_effect=RuntimeError("db down")):
        policy = load_policy_from_store(issuer="iss", tenant_id="ten")
    assert policy.enabled is False


def test_p0_3_automation_disables_when_bot_missing(tmp_path):
    db_path = str(tmp_path / "app.sqlite3")
    store = AutomationStore(db_path)
    scope = AuthScope(issuer="iss", tenant_id="ten", subject="alice")
    rule, _webhook_secret = store.create(
        name="missing bot rule",
        bot_id="nonexistent_bot",
        prompt="hello",
        kind="webhook",
        issuer=scope.issuer,
        tenant_id=scope.tenant_id,
        owner_subject=scope.subject,
    )
    assert rule["enabled"] is True

    manager = BotManager(data_dir=str(tmp_path / "data"), database_url=db_path)
    outcome = trigger_automation(
        rule["automation_id"],
        store=store,
        bot_manager=manager,
        engine=object(),
        run_manager=object(),
        trigger_source="webhook",
    )
    assert outcome["accepted"] is False
    refreshed = store.get(rule["automation_id"])
    assert refreshed is not None and refreshed["enabled"] is False


def test_p0_9_p0_12_vault_secret_placeholder_and_token_cache_key():
    assert is_masked_secret_placeholder("******") is True
    assert is_masked_secret_placeholder("sk-***1234") is True
    assert is_masked_secret_placeholder("...1234") is True
    assert is_masked_secret_placeholder("real_secret_value_without_mask") is False
    assert is_masked_secret_placeholder("my*password") is False

    p1 = ResolvedCredentialProfile(
        env_id="prod",
        env_name="Prod",
        service_id="svc_a",
        endpoint="https://example.com",
    )
    p2 = ResolvedCredentialProfile(
        env_id="prod",
        env_name="Prod",
        service_id="svc_b",
        endpoint="https://example.com",
    )
    assert token_cache_profile_key(p1) != token_cache_profile_key(p2)


def test_p0_10_extension_retention_portable_sql(tmp_path):
    db_path = str(tmp_path / "ext.sqlite3")
    store = ExtensionStore(db_path)
    summary = collect_records(
        store,
        dry_run=True,
        limit=10,
        blob_cutoff=0.0,
        policy=RetentionPolicy(),
    )
    assert "jobs" in summary
    assert "deleted_assets" in summary


def test_p0_11_shared_bundle_store_and_batch_results_hydration(tmp_path, monkeypatch):
    db_path = str(tmp_path / "shared.sqlite3")
    monkeypatch.setenv("NOVA_STUDIO_BLOB_STORE", "db")

    # 1. BundleStore publishes to SharedBlobStore, hydrates after local deletion, and deletes on GC.
    root = tmp_path / "bundles"
    bundles = BundleStore(root, db_path=db_path)
    files = {
        "SKILL.md": b"---\nname: demo-skill\ndescription: Demo\n---\nBody\n",
        "scripts/run.py": b"print('ok')\n",
    }
    digest = bundles.publish(files)
    manifest = {
        "files": {
            k: {"size": len(v), "sha256": __import__("hashlib").sha256(v).hexdigest()}
            for k, v in files.items()
        }
    }
    local_script = root / digest / "scripts/run.py"
    assert local_script.is_file()
    local_script.unlink()
    assert not local_script.exists()
    assert bundles.read(digest, manifest, "scripts/run.py") == b"print('ok')\n"
    assert local_script.is_file()

    # Delete prefix works cleanly.
    deleted = SharedBlobStore(db_path).delete_prefix(f"extension-bundle/{digest}/")
    assert deleted == 2

    # 2. Batch results upload/hydrate/delete helpers.
    import core.task_runner as tr

    monkeypatch.setattr(tr, "IDEMPOTENCY_DB_PATH", db_path)
    res_file = tmp_path / "task_demo.jsonl"
    res_file.write_text('{"ok":true}\n', encoding="utf-8")
    _upload_task_results_blob("demo", str(res_file))
    res_file.unlink()
    assert not res_file.exists()
    assert _hydrate_task_results_blob("demo", str(res_file)) is True
    assert res_file.read_text(encoding="utf-8") == '{"ok":true}\n'
    _delete_task_results_blob("demo")
    res_file.unlink()
    assert _hydrate_task_results_blob("demo", str(res_file)) is False


def test_bot_model_key_sealed_in_app_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", base64.b64encode(b"k" * 32).decode("ascii"))
    manager = BotManager(data_dir=str(tmp_path / "data"))
    manager.create_bot(
        bot_id="sealed_key_bot",
        name="Sealed Bot",
        model_override={
            "provider": "custom",
            "base_url": "https://relay.example.com/v1",
            "model_name": "m1",
            "api_key": "sk-sealed-in-sqlite-9876",
        },
        owner_id="user-1",
    )
    row = manager.settings_store.get("agent.bot_model_key.sealed_key_bot")
    assert row is not None
    assert "ciphertext_b64" in (row.get("value") or {})
    assert "sk-sealed-in-sqlite-9876" not in str(row)
    assert not (Path(tmp_path) / "data" / "bot_model_keys.json").exists()
    assert manager.get_bot_model_api_key("sealed_key_bot") == "sk-sealed-in-sqlite-9876"


def test_p0_2_test_token_requires_admin_and_blocks_origin_override():
    import app as app_module
    from apis.protocol_routes import _assert_no_origin_override_with_stored_secrets
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    # Direct origin-override guard blocks swapping endpoint/token_url/tenant_id with stored secrets.
    with pytest.raises(HTTPException) as exc:
        _assert_no_origin_override_with_stored_secrets(
            persisted_config={"token_url": "https://auth.example.com/token"},
            persisted_endpoint="https://api.example.com",
            caller_config={"token_url": "https://evil.example.com/token"},
            caller_endpoint="https://api.example.com",
            caller_secrets={},
        )
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        _assert_no_origin_override_with_stored_secrets(
            persisted_config={"tenant_id": "tenant-a"},
            persisted_endpoint="https://api.example.com",
            caller_config={"tenant_id": "tenant-b"},
            caller_endpoint="https://api.example.com",
            caller_secrets={},
        )
    assert exc.value.status_code == 400

    # Non-admin operator must be rejected with 403 by the route's require_admin dependency.
    from apis.protocol_routes import router as protocol_router
    from core.auth import CurrentUser, require_admin

    route = next(r for r in protocol_router.routes if getattr(r, "path", "") == "/api/protocols/auth/test-token")
    dep_calls = [d.call for d in route.dependant.dependencies]
    assert require_admin in dep_calls
    with pytest.raises(HTTPException) as exc_auth:
        require_admin(
            CurrentUser("op-1", frozenset({"operator"}), {"iss": "", "tenant_id": ""})
        )
    assert exc_auth.value.status_code == 403


def test_p0_6_mounted_mcp_asgi_rejects_non_operator():
    import asyncio
    import app as app_module
    from core.runtime_context import runtime_is_operator

    sent_messages = []

    async def fake_receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def fake_send(message):
        sent_messages.append(message)

    token = runtime_is_operator.set(False)
    try:
        asyncio.run(
            app_module._mounted_mcp_asgi(
                {"type": "http", "method": "POST", "path": "/", "headers": []},
                fake_receive,
                fake_send,
            )
        )
    finally:
        runtime_is_operator.reset(token)

    assert sent_messages[0]["type"] == "http.response.start"
    assert sent_messages[0]["status"] == 403


def test_p0_8_ssrf_guards_block_metadata_and_loopback():
    from core.agent.im_notifier import _resolve_notify_webhook_target
    from core.agent.model_url_guard import resolve_safe_model_target

    with pytest.raises(ValueError):
        resolve_safe_model_target("https://169.254.169.254/v1")

    with pytest.raises(ValueError):
        _resolve_notify_webhook_target("https://127.0.0.1/hook")


def test_mounted_mcp_entry_defers_close_until_inflight_zero():
    import asyncio
    from unittest.mock import AsyncMock
    import app as app_module

    entry = app_module._MountedMcpEntry(("", ""))
    entry.aclose = AsyncMock()

    async def _run():
        entry.begin_request()
        await entry.request_close()
        entry.aclose.assert_not_awaited()
        await entry.end_request()
        entry.aclose.assert_awaited_once()

    asyncio.run(_run())


def test_legacy_bot_model_keys_auto_migrated_on_startup(tmp_path, monkeypatch):
    import json

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = data_dir / "bot_model_keys.json"
    legacy_path.write_text(
        json.dumps({"legacy_bot": "sk-legacy-plaintext-4321"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", base64.b64encode(b"m" * 32).decode("ascii"))

    manager = BotManager(data_dir=str(data_dir))
    assert not legacy_path.exists()
    row = manager.settings_store.get("agent.bot_model_key.legacy_bot")
    assert row is not None and "ciphertext_b64" in (row.get("value") or {})
    assert "sk-legacy-plaintext-4321" not in str(row)
    assert manager.get_bot_model_api_key("legacy_bot") == "sk-legacy-plaintext-4321"
