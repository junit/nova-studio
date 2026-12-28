"""Regression tests for Phase ③ HITL secure_form (encrypted credential collection)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core import auth
from core.api_keys import ApiKeyStore
from core.agent.bot_manager import BotManager
from core.agent.capabilities import CAPABILITY_CATALOG, CapabilityContext, build_capability_tools
from core.agent.checkpoint_store import StepCheckpointStore
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.secure_forms import (
    BotSecretVault,
    SecureFormValidationError,
    normalize_secure_form,
    validate_secure_form_submission,
)
from core.auth import AuthenticationMiddleware, CurrentUser, current_user
from core.extensions.package_runner import resolve_skill_env
from core.extensions.service import ExtensionService
from core.persistence import SqliteAuditStore, open_database
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator, runtime_user_id
from core.tim_client import TimClient


def test_secure_form_validation_and_field_constraints() -> None:
    spec = normalize_secure_form(
        title="配置 API 密钥",
        target_kind="bot_secret",
        fields=[
            {"name": "SERVICE_TOKEN", "label": "服务令牌", "required": True, "secret": True},
            {"name": "ENDPOINT_NOTE", "label": "备注", "required": False, "secret": False},
        ],
    )
    assert spec["target_kind"] == "bot_secret"
    assert len(spec["fields"]) == 2

    # Valid submission
    cleaned = validate_secure_form_submission(spec["fields"], {"SERVICE_TOKEN": "sk-secret-99"})
    assert cleaned == {"SERVICE_TOKEN": "sk-secret-99"}

    # Missing required, unknown field, NUL byte
    with pytest.raises(SecureFormValidationError):
        validate_secure_form_submission(spec["fields"], {"ENDPOINT_NOTE": "note"})
    with pytest.raises(SecureFormValidationError):
        validate_secure_form_submission(spec["fields"], {"SERVICE_TOKEN": "ok", "EXTRA": "bad"})
    with pytest.raises(SecureFormValidationError):
        validate_secure_form_submission(spec["fields"], {"SERVICE_TOKEN": "bad\x00val"})

    # Bad target_kind, missing target_id for skill_env, invalid mcp_secret field
    with pytest.raises(SecureFormValidationError):
        normalize_secure_form(title="t", target_kind="unknown", fields=[{"name": "A", "label": "A"}])
    with pytest.raises(SecureFormValidationError):
        normalize_secure_form(title="t", target_kind="skill_env", fields=[{"name": "A", "label": "A"}])
    with pytest.raises(SecureFormValidationError):
        normalize_secure_form(
            title="t",
            target_kind="mcp_secret",
            target_id="conn-1",
            fields=[{"name": "arbitrary", "label": "bad"}],
        )
    ok_mcp = normalize_secure_form(
        title="MCP Auth",
        target_kind="mcp_secret",
        target_id="conn-1",
        fields=[{"name": "header.X-API-Key", "label": "API Key"}],
    )
    assert ok_mcp["fields"][0]["name"] == "header.X-API-Key"


def test_bot_secret_vault_encryption_and_aad_isolation(tmp_path: Path) -> None:
    db_file = str(tmp_path / "vault.db")
    vault = BotSecretVault(db_file)
    scope_a = AuthScope("https://idp", "t1", "alice")
    scope_b = AuthScope("https://idp", "t1", "bob")
    scope_other_tenant = AuthScope("https://idp", "t2", "alice")

    refs = vault.put_secrets(scope_a, "bot-1", {"API_TOKEN": "super-secret-xyz-123"})
    assert len(refs) == 1 and refs[0].startswith("sec_")
    assert vault.get_secret(scope_a, "bot-1", "API_TOKEN") == "super-secret-xyz-123"
    assert vault.get_secret(scope_b, "bot-1", "API_TOKEN") is None
    assert vault.get_secret(scope_other_tenant, "bot-1", "API_TOKEN") is None
    assert vault.get_secret(scope_a, "bot-2", "API_TOKEN") is None

    # Raw DB row must not contain plaintext
    conn = open_database(db_file)
    try:
        row = conn.execute("SELECT ciphertext FROM bot_secure_secrets").fetchone()
        assert row is not None
        assert b"super-secret-xyz-123" not in bytes(row["ciphertext"])
    finally:
        conn.close()

    # Listing returns names only
    names = vault.list_secret_names(scope_a, "bot-1")
    assert len(names) == 1 and names[0]["field_name"] == "API_TOKEN"
    assert "super-secret-xyz-123" not in json.dumps(names)

    assert vault.delete_secret(scope_a, "bot-1", "API_TOKEN") is True
    assert vault.get_secret(scope_a, "bot-1", "API_TOKEN") is None


def test_secure_form_capability_only_in_agent_context(tmp_path: Path) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    definition = next(item for item in CAPABILITY_CATALOG.definitions() if item.id == "secure_form")
    assert definition.contexts == ("agent",)
    for kind, expected in (("agent", True), ("delegate", False), ("script_skill", False)):
        ctx = CapabilityContext("default_assistant", mgr, TimClient(), kind=kind)
        names = {tool.name for tool in build_capability_tools(ctx)}
        assert ("request_secure_form" in names) is expected, kind


@pytest.mark.parametrize("target_kind", ["bot_secret", "skill_env", "mcp_secret"])
def test_e2e_secure_form_suspend_submit_resume_never_exposes_plaintext(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_kind: str,
) -> None:
    import core.agent.engine as engine_mod

    secret_val = f"TOP_SECRET_{target_kind}_VALUE_987654"
    data_dir = str(tmp_path / "data")
    mgr = BotManager(data_dir=data_dir)
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", mgr.metadata_store.path)
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    bot = mgr.create_bot(f"sf_{target_kind}", f"SF {target_kind}", owner_id="alice")
    scope = AuthScope("", "", "alice")
    tokens = [
        (runtime_auth_scope, runtime_auth_scope.set(scope)),
        (runtime_user_id, runtime_user_id.set("alice")),
        (runtime_is_operator, runtime_is_operator.set(True)),
    ]
    try:
        ext_svc = ExtensionService.for_manager(mgr)
        if target_kind == "skill_env":
            skill = ext_svc.create_skill_package(
                scope,
                "---\nname: sf-skill\ndescription: needs token\nenvs:\n  - name: MY_API_TOKEN\n    required: true\n---\nUse MY_API_TOKEN\n",
            )
            target_id = skill["asset"]["id"]
            install = ext_svc.install(scope, target_id, skill["version"]["id"], expected_generation=0)
            field_name = "MY_API_TOKEN"
        elif target_kind == "mcp_secret":
            conn_rec = ext_svc.save_mcp(scope, name="my-mcp", config={"url": "https://example.invalid/mcp"})
            target_id = conn_rec["id"]
            install = None
            field_name = "token"
        else:
            target_id = bot.id
            install = None
            field_name = "DEPLOY_TOKEN"

        seen_llm_messages: list[str] = []

        class _SecureFormModel:
            model_id = "mock"
            _provider = "openai"

            def __init__(self) -> None:
                self.calls = 0

            def generate_native_stream(self, messages, **_kw):
                seen_llm_messages.append(json.dumps(messages, ensure_ascii=False, default=str))
                self.calls += 1
                if self.calls == 1 and not any("request_secure_form" in str(m) and "saved_fields" in str(m) for m in messages):
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=0,
                                id="call_sf_1",
                                name="request_secure_form",
                                arguments=json.dumps(
                                    {
                                        "title": "填写凭据",
                                        "target_kind": target_kind,
                                        "target_id": target_id,
                                        "fields": [{"name": field_name, "label": "密钥", "required": True, "secret": True}],
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                        ],
                        finish_reason="tool_calls",
                    )
                else:
                    yield NativeStreamDelta(content="凭据已加密保存，后续流程已继续。", finish_reason="stop")

        engine = engine_mod.AgentEngine(mgr)
        monkeypatch.setattr(engine, "create_model", lambda *_a, **_kw: _SecureFormModel())
        monkeypatch.setattr(
            engine,
            "get_effective_llm_config",
            lambda _: SimpleNamespace(
                model_name="mock",
                provider="openai",
                max_steps=4,
                api_key="k",
                base_url="",
                topic_idle_timeout_minutes=0,
                reasoning_effort="",
            ),
        )

        # Turn 1: agent suspends with waiting_secure_form
        events = list(engine.run_agent_stream(bot.id, "请帮我配置凭据", run_id=f"run_sf_{target_kind}"))
        req_ev = next(e["data"] for e in events if e["event"] == "secure_form_required")
        done_ev = next(e["data"] for e in events if e["event"] == "done")
        assert done_ev["status"] == "waiting_secure_form"
        form_id = req_ev["form_id"]

        # Verify HTTP GET lists pending secure form
        monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
        monkeypatch.setattr(agent_dependencies, "agent_engine", engine)
        app = FastAPI()
        app.include_router(agent_chat_routes.router, prefix="/api/agent")
        actor = CurrentUser(subject="alice", roles=frozenset({"operator"}), claims={})
        app.dependency_overrides[current_user] = lambda: actor
        client = TestClient(app)

        listed = client.get(f"/api/agent/bots/{bot.id}/secure-forms")
        assert listed.status_code == 200
        assert listed.json()["secure_forms"][0]["form_id"] == form_id

        # Non-owner gets 403
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            subject="bob", roles=frozenset({"operator"}), claims={}
        )
        # Ensure bob can access route or hit forbidden on form ownership
        if bot.visibility == "public":
            assert client.post(
                f"/api/agent/bots/{bot.id}/secure-forms/{form_id}",
                json={"action": "submit", "values": {field_name: secret_val}},
            ).status_code == 403
        app.dependency_overrides[current_user] = lambda: actor

        # Resume synchronously via captured claimed checkpoint inside TestClient
        resumed_holder: list[dict[str, Any]] = []

        class _FakeRunMgr:
            def resume_checkpoint_run(self, claimed, eng, _mgr, **_kw):
                resumed_holder.append(claimed)
                list(eng.run_agent_stream(bot.id, "resume", run_id=f"run_sf_res_{target_kind}", resume_checkpoint=claimed))
                return SimpleNamespace(run_id=f"run_sf_res_{target_kind}")

        monkeypatch.setattr(agent_dependencies, "agent_run_manager", _FakeRunMgr())

        submit_resp = client.post(
            f"/api/agent/bots/{bot.id}/secure-forms/{form_id}",
            json={"action": "submit", "values": {field_name: secret_val}},
        )
        assert submit_resp.status_code == 200, submit_resp.text
        body = submit_resp.json()
        assert body["success"] is True
        assert body["saved_fields"] == [field_name]
        assert secret_val not in submit_resp.text

        # Replay submit returns 409
        replay_resp = client.post(
            f"/api/agent/bots/{bot.id}/secure-forms/{form_id}",
            json={"action": "submit", "values": {field_name: "second"}},
        )
        assert replay_resp.status_code == 409

        # Verify encrypted secret landed in the REAL target vault
        if target_kind == "bot_secret":
            assert BotSecretVault(mgr.metadata_store.path).get_secret(scope, bot.id, field_name) == secret_val
        elif target_kind == "skill_env":
            resolved = resolve_skill_env(ext_svc, scope, target_id, install)
            assert resolved[field_name] == secret_val
        else:
            assert ext_svc.vault.get(scope, target_id, field_name) == secret_val

        # Verify plaintext secret NEVER leaked into checkpoints, messages, audit logs, or LLM context
        conn = open_database(mgr.metadata_store.path)
        try:
            ckpts = conn.execute("SELECT state_json FROM agent_step_checkpoints").fetchall()
            msgs = conn.execute("SELECT content, metadata_json FROM conversation_messages").fetchall()
            audits = conn.execute("SELECT metadata_json FROM audit_events").fetchall()
        finally:
            conn.close()
        for row in ckpts:
            assert secret_val not in str(row["state_json"])
        for row in msgs:
            assert secret_val not in str(row["content"])
            assert secret_val not in str(row["metadata_json"])
        for row in audits:
            assert secret_val not in str(row["metadata_json"])
        for payload_str in seen_llm_messages:
            assert secret_val not in payload_str
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


def test_secure_form_cancel_vault_failure_rollback_and_api_key_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", mgr.metadata_store.path)
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    monkeypatch.setenv("NOVA_STUDIO_API_RATE_LIMIT_ENABLED", "false")
    auth.reload_auth_settings()

    bot = mgr.create_bot("sf_scope_bot", "SF Scope Bot", owner_id="alice")
    store = StepCheckpointStore(mgr.metadata_store.path)
    ckpt = store.save_checkpoint(
        run_id="run_sf_fail",
        bot_id=bot.id,
        step_number=1,
        boundary_kind="waiting_secure_form",
        hitl_key="sform_fail_1",
        owner_subject="alice",
        state={
            "task": "cfg",
            "pending_hitl": {
                "form_id": "sform_fail_1",
                "target_kind": "bot_secret",
                "target_id": bot.id,
                "fields": [{"name": "API_KEY", "label": "API Key", "required": True, "secret": True}],
            },
        },
    )

    # Vault write failure leaves checkpoint ACTIVE (no half-state)
    def _fail_save(*_a, **_kw):
        raise RuntimeError("vault down")

    with pytest.raises(RuntimeError, match="vault down"):
        store.resolve_secure_form_atomic(
            "sform_fail_1",
            bot_id=bot.id,
            action="submit",
            values={"API_KEY": "sk-123"},
            save_callback=_fail_save,
            owner_subject="alice",
        )
    still_active = store.get_by_id(ckpt["checkpoint_id"])
    assert still_active is not None and still_active["status"] == "active"

    # Cancel transitions cleanly
    outcome, claimed = store.resolve_secure_form_atomic(
        "sform_fail_1",
        bot_id=bot.id,
        action="cancel",
        owner_subject="alice",
    )
    assert outcome == "resolved" and claimed is not None
    assert claimed["state"]["pending_hitl"]["secure_form_response"]["status"] == "cancelled"

    # API Key scopes: bots:read denied (403), chat allowed
    key_store = ApiKeyStore(mgr.metadata_store.path)
    ro_key = key_store.create_key(
        name="ro",
        scopes=["bots:read"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]
    chat_key = key_store.create_key(
        name="chat",
        scopes=["chat"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware)
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    client = TestClient(app)

    assert client.get(f"/api/agent/bots/{bot.id}/secure-forms", headers={"X-API-Key": ro_key}).status_code == 403
    assert client.get(f"/api/agent/bots/{bot.id}/secure-forms", headers={"X-API-Key": chat_key}).status_code == 200


def test_bot_secret_management_apis_isolation_and_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", mgr.metadata_store.path)
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    monkeypatch.setenv("NOVA_STUDIO_API_RATE_LIMIT_ENABLED", "false")
    auth.reload_auth_settings()

    bot = mgr.create_bot("sec_mgmt_bot", "Secret Mgmt Bot", owner_id="alice")
    alice_scope = AuthScope("", "", "alice")
    BotSecretVault(mgr.metadata_store.path).put_secrets(
        alice_scope,
        bot.id,
        {"OPENAPI_KEY": "sk-live-secret-never-return"},
    )
    assert mgr.get_bot_secret(bot.id, "OPENAPI_KEY", user_id="alice") == "sk-live-secret-never-return"
    assert mgr.get_bot_secret(bot.id, "OPENAPI_KEY", user_id="bob") is None

    key_store = ApiKeyStore(mgr.metadata_store.path)
    read_key = key_store.create_key(
        name="read-bots",
        scopes=["bots:read"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]
    write_key = key_store.create_key(
        name="write-bots",
        scopes=["bots:write"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]
    chat_key = key_store.create_key(
        name="chat-only",
        scopes=["chat"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware)
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    client = TestClient(app)

    # chat-only key denied on /secrets (requires bots:read / bots:write)
    assert client.get(f"/api/agent/bots/{bot.id}/secrets", headers={"X-API-Key": chat_key}).status_code == 403
    assert client.delete(f"/api/agent/bots/{bot.id}/secrets/OPENAPI_KEY", headers={"X-API-Key": chat_key}).status_code == 403

    # bots:read key can list metadata only (never plaintext) and cannot delete
    listed = client.get(f"/api/agent/bots/{bot.id}/secrets", headers={"X-API-Key": read_key})
    assert listed.status_code == 200
    assert listed.json()["secrets"][0]["field_name"] == "OPENAPI_KEY"
    assert "sk-live-secret-never-return" not in listed.text
    assert client.delete(f"/api/agent/bots/{bot.id}/secrets/OPENAPI_KEY", headers={"X-API-Key": read_key}).status_code == 403

    # bots:write key can delete; repeat returns 404
    deleted = client.delete(f"/api/agent/bots/{bot.id}/secrets/OPENAPI_KEY", headers={"X-API-Key": write_key})
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert client.delete(f"/api/agent/bots/{bot.id}/secrets/OPENAPI_KEY", headers={"X-API-Key": write_key}).status_code == 404
    assert mgr.get_bot_secret(bot.id, "OPENAPI_KEY", user_id="alice") is None
