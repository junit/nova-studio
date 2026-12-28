"""Batch 23 (Wave 1) tests: automatic default chat model handover & draft channel discovery."""

from __future__ import annotations

import apis.agent_runtime_routes as runtime_routes
from core.agent.bot_manager import BotManager
from core.agent.models import ModelChannel, ModelRoleDefaults, RegisteredModel
from core.auth import CurrentUser
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_admin() -> CurrentUser:
    return CurrentUser(
        subject="admin",
        roles=frozenset({"admin", "operator"}),
        claims={"iss": "local", "tenant_id": "default"},
    )


def _setup_app(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(runtime_routes.agent_dependencies, "bot_manager", manager)
    app = FastAPI()
    app.include_router(runtime_routes.router, prefix="/api/agent")
    admin = _make_admin()
    app.dependency_overrides[runtime_routes.current_user] = lambda: admin
    app.dependency_overrides[runtime_routes.require_admin] = lambda: admin
    return manager, TestClient(app)


def test_auto_assign_chat_default_replaces_unkeyed_placeholder(tmp_path, monkeypatch):
    manager, client = _setup_app(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_routes, "_validate_model_base_url", lambda url: url)

    # Seed unkeyed placeholder deepseek channel & default chat model
    cfg = manager.get_llm_config()
    placeholder_ch = ModelChannel(
        id="deepseek",
        name="DeepSeek",
        provider_type="deepseek",
        base_url="https://api.deepseek.com",
        api_key="",
        is_builtin=True,
    )
    placeholder_model = RegisteredModel(
        id="deepseek__chat__deepseek-chat",
        channel_id="deepseek",
        model_name="deepseek-chat",
        kind="chat",
        enabled=True,
    )
    manager.save_llm_config(
        cfg.model_copy(
            update={
                "model_channels": [placeholder_ch],
                "registered_models": [placeholder_model],
                "role_defaults": ModelRoleDefaults(chat_model_id=placeholder_model.id),
            }
        )
    )

    # Create a real OpenAI channel with API key
    ch_res = client.post(
        "/api/agent/models/channels",
        json={
            "name": "My OpenAI",
            "provider_type": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-test-real-key",
            "api_protocol": "auto",
        },
    )
    assert ch_res.status_code == 200
    openai_ch_id = ch_res.json()["channel_id"]

    # Batch import models: should AUTOMATICALLY take over chat_model_id from unkeyed placeholder!
    imp_res = client.post(
        "/api/agent/models/items/batch",
        json={
            "channel_id": openai_ch_id,
            "items": [{"model_name": "gpt-4o", "kind": "chat"}],
        },
    )
    assert imp_res.status_code == 200
    reg = imp_res.json()["registry"]
    gpt4o_id = next(m["id"] for m in reg["models"] if m["model_name"] == "gpt-4o")
    assert reg["role_defaults"]["chat_model_id"] == gpt4o_id

    # Importing a SECOND model now MUST NOT overwrite the real configured default (unless explicit)!
    second_res = client.post(
        "/api/agent/models/items",
        json={
            "channel_id": openai_ch_id,
            "model_name": "gpt-4o-mini",
            "kind": "chat",
        },
    )
    assert second_res.status_code == 200
    reg2 = second_res.json()["registry"]
    assert reg2["role_defaults"]["chat_model_id"] == gpt4o_id

    # Explicit set_as_default_chat=True SHOULD switch default
    explicit_res = client.post(
        "/api/agent/models/items",
        json={
            "channel_id": openai_ch_id,
            "model_name": "o3-mini",
            "kind": "chat",
            "set_as_default_chat": True,
        },
    )
    assert explicit_res.status_code == 200
    reg3 = explicit_res.json()["registry"]
    o3_id = next(m["id"] for m in reg3["models"] if m["model_name"] == "o3-mini")
    assert reg3["role_defaults"]["chat_model_id"] == o3_id


def test_auto_assign_chat_default_accepts_local_ollama_channel(tmp_path, monkeypatch):
    manager, client = _setup_app(tmp_path, monkeypatch)

    cfg = manager.get_llm_config()
    manager.save_llm_config(
        cfg.model_copy(
            update={
                "model_channels": [
                    ModelChannel(
                        id="deepseek",
                        name="DeepSeek",
                        provider_type="deepseek",
                        base_url="https://api.deepseek.com",
                        api_key="",
                    )
                ],
                "registered_models": [
                    RegisteredModel(
                        id="ds-placeholder",
                        channel_id="deepseek",
                        model_name="deepseek-chat",
                        kind="chat",
                    )
                ],
                "role_defaults": ModelRoleDefaults(chat_model_id="ds-placeholder"),
            }
        )
    )

    ch_res = client.post(
        "/api/agent/models/channels",
        json={
            "name": "Local Ollama",
            "provider_type": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "api_protocol": "auto",
        },
    )
    assert ch_res.status_code == 200
    ollama_ch_id = ch_res.json()["channel_id"]

    add_res = client.post(
        "/api/agent/models/items",
        json={
            "channel_id": ollama_ch_id,
            "model_name": "qwen2.5:14b",
            "kind": "chat",
        },
    )
    assert add_res.status_code == 200
    reg = add_res.json()["registry"]
    qwen_id = next(m["id"] for m in reg["models"] if m["model_name"] == "qwen2.5:14b")
    assert reg["role_defaults"]["chat_model_id"] == qwen_id


def test_draft_channel_discover_endpoint_returns_candidates(tmp_path, monkeypatch):
    _manager, client = _setup_app(tmp_path, monkeypatch)

    def fake_discover(*, provider_type, base_url, api_key, api_protocol):
        assert provider_type == "openai"
        assert api_key == "sk-draft"
        return True, ["gpt-4o", "text-embedding-3-small"], "发现 2 个模型"

    monkeypatch.setattr(runtime_routes, "_discover_models_for_endpoint", fake_discover)
    res = client.post(
        "/api/agent/models/channels/discover",
        json={
            "provider_type": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-draft",
            "api_protocol": "auto",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert len(body["models"]) == 2
    assert body["models"][0]["kind"] == "chat"
    assert body["models"][1]["kind"] == "embedding"


def test_explicit_false_set_as_default_chat_does_not_overwrite_placeholder(tmp_path, monkeypatch):
    manager, client = _setup_app(tmp_path, monkeypatch)
    saved = manager.get_llm_config()
    manager.save_llm_config(
        saved.model_copy(
            update={
                "model_channels": [
                    ModelChannel(
                        id="deepseek",
                        name="DeepSeek",
                        provider_type="deepseek",
                        base_url="https://api.deepseek.com/v1",
                        api_key="",
                    )
                ],
                "registered_models": [
                    RegisteredModel(
                        id="ds-placeholder",
                        channel_id="deepseek",
                        model_name="deepseek-chat",
                        kind="chat",
                    )
                ],
                "role_defaults": ModelRoleDefaults(chat_model_id="ds-placeholder"),
            }
        )
    )

    ch_res = client.post(
        "/api/agent/models/channels",
        json={
            "name": "Local Ollama",
            "provider_type": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "api_protocol": "auto",
        },
    )
    assert ch_res.status_code == 200
    ollama_ch_id = ch_res.json()["channel_id"]

    add_res = client.post(
        "/api/agent/models/items",
        json={
            "channel_id": ollama_ch_id,
            "model_name": "qwen2.5:7b",
            "kind": "chat",
            "set_as_default_chat": False,
        },
    )
    assert add_res.status_code == 200
    assert add_res.json()["registry"]["role_defaults"]["chat_model_id"] == "ds-placeholder"


def test_is_channel_usable_without_key_rejects_spoofed_localhost_domain():
    spoofed = ModelChannel(
        id="spoof",
        name="Spoof",
        provider_type="custom",
        base_url="https://localhost.example.com/v1",
        api_key="",
    )
    assert runtime_routes._is_channel_usable_without_key(spoofed) is False
    local = ModelChannel(
        id="local",
        name="Local",
        provider_type="custom",
        base_url="http://127.0.0.1:8000/v1",
        api_key="",
    )
    assert runtime_routes._is_channel_usable_without_key(local) is True
