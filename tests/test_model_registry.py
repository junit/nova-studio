"""Tests for unified v3 model registry: migration, CRUD, usage checks, and session overrides."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies
from apis.agent_chat_routes import router as chat_router
from apis.agent_runtime_routes import router as runtime_router
from core.agent.bot_manager import BotManager
from core.agent.engine import AgentEngine
from core.agent.model_registry import (
    build_available_chat_models_snapshot,
    build_masked_registry_snapshot,
    check_model_usage,
    ensure_model_registry,
    infer_model_metadata,
    resolve_registered_model,
    sync_legacy_fields_from_registry,
)
from core.agent.models import (
    EmbeddingConfig,
    LLMConfig,
    RerankConfig,
    VisionConfig,
)
from core.auth import CurrentUser, current_user, require_admin


def _make_admin() -> CurrentUser:
    return CurrentUser("admin", frozenset({"admin"}))


def _make_viewer() -> CurrentUser:
    return CurrentUser("viewer", frozenset({"viewer"}))


def test_legacy_migration_is_idempotent_and_preserves_submodels() -> None:
    legacy = LLMConfig(
        provider="custom",
        model_name="zhipu/glm-5.3-flash",
        base_url="http://127.0.0.1:3425",
        api_key="sk-top-secret-1234",
        summary_model_name="zhipu/glm-4-flash",
        fallback_models=["deepseek/deepseek-chat"],
        embedding=EmbeddingConfig(
            enabled=True,
            provider="custom",
            model_name="BAAI/bge-m3",
            base_url="https://api.siliconflow.cn/v1",
            api_key="sk-emb-9999",
        ),
        rerank=RerankConfig(
            enabled=True,
            provider="custom",
            model_name="BAAI/bge-reranker-v2-m3",
            base_url="https://api.siliconflow.cn/v1",
            api_key="sk-rerank-8888",
            top_n=6,
        ),
        vision=VisionConfig(
            enabled=True,
            provider="custom",
            model_name="glm-4v-flash",
            base_url="http://127.0.0.1:3425",
        ),
    )

    m1 = ensure_model_registry(legacy)
    m2 = ensure_model_registry(legacy)
    assert [c.id for c in m1.model_channels] == [c.id for c in m2.model_channels]
    assert [m.id for m in m1.registered_models] == [m.id for m in m2.registered_models]
    assert m1.role_defaults.chat_model_id == m2.role_defaults.chat_model_id

    # Verify all models migrated across chat, embedding, rerank, vision
    kinds = {m.model_name: m.kind for m in m1.registered_models}
    assert kinds["zhipu/glm-5.3-flash"] == "chat"
    assert kinds["zhipu/glm-4-flash"] == "chat"
    assert kinds["deepseek/deepseek-chat"] == "chat"
    assert kinds["BAAI/bge-m3"] == "embedding"
    assert kinds["BAAI/bge-reranker-v2-m3"] == "rerank"
    assert kinds["glm-4v-flash"] == "vision"

    # Masked snapshot must never expose raw secrets
    masked = build_masked_registry_snapshot(m1)
    assert all(ch["api_key"] == "" for ch in masked["channels"])
    assert any(ch["has_api_key"] for ch in masked["channels"])
    assert masked["role_defaults"]["rerank_top_n"] == 6
    assert masked["role_defaults"]["embedding_enabled"] is True

    # Calling sync_legacy_fields_from_registry preserves runtime flags
    synced = sync_legacy_fields_from_registry(m1)
    assert synced.model_name == "zhipu/glm-5.3-flash"
    assert synced.embedding.enabled is True
    assert synced.embedding.model_name == "BAAI/bge-m3"
    assert synced.rerank.enabled is True
    assert synced.rerank.top_n == 6
    assert synced.vision.enabled is True
    assert synced.vision.model_name == "glm-4v-flash"


def test_infer_model_metadata_detects_kinds_and_capabilities() -> None:
    assert infer_model_metadata("BAAI/bge-m3")["kind"] == "embedding"
    assert infer_model_metadata("BAAI/bge-reranker-v2-m3")["kind"] == "rerank"
    meta_vl = infer_model_metadata("gpt-4o-mini")
    assert meta_vl["kind"] == "chat"
    assert meta_vl["supports_vision"] is True
    meta_reason = infer_model_metadata("deepseek-r1")
    assert meta_reason["kind"] == "chat"
    assert meta_reason["supports_reasoning"] is True


def test_registry_crud_batch_dedup_usage_guard_and_available_endpoint(tmp_path: Path) -> None:
    mgr = BotManager(data_dir=str(tmp_path))
    # Seed legacy config
    mgr.save_llm_config(
        LLMConfig(
            provider="custom",
            model_name="zhipu/glm-5.3-flash",
            base_url="http://127.0.0.1:3425",
            api_key="",
        )
    )
    engine = AgentEngine(mgr)

    app = FastAPI()
    app.include_router(runtime_router, prefix="/api/agent")
    app.include_router(chat_router, prefix="/api/agent")
    app.dependency_overrides[current_user] = _make_admin
    app.dependency_overrides[require_admin] = _make_admin
    client = TestClient(app)

    with (
        patch.object(agent_dependencies, "bot_manager", mgr),
        patch.object(agent_dependencies, "agent_engine", engine),
    ):
        # 1. Registry auto-migrates
        res = client.get("/api/agent/models/registry")
        assert res.status_code == 200
        snap = res.json()
        assert len(snap["channels"]) == 1
        ch_id = snap["channels"][0]["id"]
        assert snap["models"][0]["model_name"] == "zhipu/glm-5.3-flash"

        # 2. Add a second custom gateway channel with a secret key
        ch_res = client.post(
            "/api/agent/models/channels",
            json={
                "name": "备用聚合网关",
                "provider_type": "custom",
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-secret-gateway-abcd",
                "api_protocol": "openai-completions",
            },
        )
        assert ch_res.status_code == 200
        ch2_id = ch_res.json()["channel_id"]
        ch2_entry = next(c for c in ch_res.json()["registry"]["channels"] if c["id"] == ch2_id)
        assert ch2_entry["api_key"] == ""
        assert ch2_entry["has_api_key"] is True

        # 3. Batch register models with dedup
        batch_res = client.post(
            "/api/agent/models/items/batch",
            json={
                "channel_id": ch_id,
                "items": [
                    {"model_name": "zhipu/glm-5.3-flash", "kind": "chat"},  # duplicate
                    {"model_name": "openai/gpt-4.1", "kind": "chat", "supports_vision": True},
                    {"model_name": "anthropic/claude-sonnet-4", "kind": "chat", "supports_reasoning": True},
                    {"model_name": "BAAI/bge-m3", "kind": "embedding"},
                    {"model_name": "BAAI/bge-reranker-v2-m3", "kind": "rerank"},
                ],
            },
        )
        assert batch_res.status_code == 200
        assert batch_res.json()["created"] == 4
        assert batch_res.json()["skipped"] == 1
        models_now = batch_res.json()["registry"]["models"]
        gpt_item = next(m for m in models_now if m["model_name"] == "openai/gpt-4.1")
        emb_item = next(m for m in models_now if m["model_name"] == "BAAI/bge-m3")
        rerank_item = next(m for m in models_now if m["model_name"] == "BAAI/bge-reranker-v2-m3")

        # 4. Non-admin sees all enabled chat models (not embedding/rerank) and zero secrets
        app.dependency_overrides[current_user] = _make_viewer
        avail_res = client.get("/api/agent/models/available")
        assert avail_res.status_code == 200
        avail = avail_res.json()
        chat_names = {m["model_name"] for m in avail["models"]}
        assert chat_names == {"zhipu/glm-5.3-flash", "openai/gpt-4.1", "anthropic/claude-sonnet-4"}
        assert "sk-secret-gateway-abcd" not in str(avail)
        assert all("api_key" not in m for m in avail["models"])
        assert all("base_url" not in m for m in avail["models"])
        app.dependency_overrides[current_user] = _make_admin

        # 5. Update role defaults and verify legacy sync
        def_res = client.put(
            "/api/agent/models/defaults",
            json={
                "chat_model_id": gpt_item["id"],
                "embedding_model_id": emb_item["id"],
                "embedding_enabled": True,
                "rerank_model_id": rerank_item["id"],
                "rerank_enabled": True,
                "rerank_top_n": 5,
            },
        )
        assert def_res.status_code == 200
        persisted = mgr.get_llm_config()
        assert persisted.model_name == "openai/gpt-4.1"
        assert persisted.embedding.enabled is True
        assert persisted.embedding.model_name == "BAAI/bge-m3"
        assert persisted.rerank.enabled is True
        assert persisted.rerank.top_n == 5

        # 5b. Toggling embedding_enabled=False keeps embedding_model_id intact and toggles back on cleanly
        pause_emb = client.put(
            "/api/agent/models/defaults",
            json={"embedding_enabled": False},
        )
        assert pause_emb.status_code == 200
        paused = mgr.get_llm_config()
        assert paused.role_defaults.embedding_model_id == emb_item["id"]
        assert paused.embedding.enabled is False
        assert paused.embedding.model_name == "BAAI/bge-m3"

        resume_emb = client.put(
            "/api/agent/models/defaults",
            json={"embedding_enabled": True},
        )
        assert resume_emb.status_code == 200
        resumed = mgr.get_llm_config()
        assert resumed.role_defaults.embedding_model_id == emb_item["id"]
        assert resumed.embedding.enabled is True

        # 5c. Clearing an optional role model ID forces enabled=False even if caller sends enabled=True
        clear_res = client.put(
            "/api/agent/models/defaults",
            json={
                "vision_model_id": "",
                "vision_enabled": True,
                "rerank_model_id": "",
                "rerank_enabled": True,
            },
        )
        assert clear_res.status_code == 200
        after_clear = mgr.get_llm_config()
        assert after_clear.vision.enabled is False
        assert after_clear.rerank.enabled is False

        # 6. Deleting default chat model is blocked with 409 + usage info
        del_blocked = client.delete(f"/api/agent/models/items/{gpt_item['id']}")
        assert del_blocked.status_code == 409
        usage = del_blocked.json()["usage"]
        assert usage["in_use"] is True
        assert "默认对话" in usage["roles"]

        # 7. Engine resolves bot model_override by model_id cleanly
        first_bot_id = mgr.list_bots()[0]["id"]
        bot = mgr.get_bot(first_bot_id)
        assert bot is not None
        claude_item = next(m for m in models_now if m["model_name"] == "anthropic/claude-sonnet-4")
        bot.model_override = {"model_id": claude_item["id"], "reasoning_effort": "high"}
        eff = engine.get_effective_llm_config(bot)
        assert eff.model_name == "anthropic/claude-sonnet-4"
        assert eff.reasoning_effort == "high"
        assert eff.base_url == "http://127.0.0.1:3425"

        # 8. Usage guard also detects bot bindings
        u_check = check_model_usage(persisted, claude_item["id"], [bot])
        assert u_check["in_use"] is True
        assert u_check["bots"][0]["id"] == bot.id

        # 9. Deleting channel with bound models returns 409
        del_ch_blocked = client.delete(f"/api/agent/models/channels/{ch_id}")
        assert del_ch_blocked.status_code == 409

        # 10. Deleting unused channel succeeds
        del_ch_ok = client.delete(f"/api/agent/models/channels/{ch2_id}")
        assert del_ch_ok.status_code == 200

        # 11. Disable embedding model and verify /chat rejects non-chat/disabled session_model_id
        upd_emb = client.put(
            f"/api/agent/models/items/{emb_item['id']}",
            json={
                "channel_id": ch_id,
                "model_name": "BAAI/bge-m3",
                "kind": "embedding",
                "enabled": True,
            },
        )
        assert upd_emb.status_code == 200
        chat_bad = client.post(
            f"/api/agent/bots/{bot.id}/chat",
            json={"message": "hello", "session_model_id": emb_item["id"]},
        )
        assert chat_bad.status_code == 400

        # 12. Valid session_model_id passes llm_override without mutating bot.model_override
        orig_override = dict(bot.model_override or {})
        captured: dict = {}

        def _fake_start_run(**kwargs):
            captured.update(kwargs)
            raise RuntimeError("stop-here")

        with patch.object(agent_dependencies.agent_run_manager, "start_run", side_effect=_fake_start_run):
            try:
                client.post(
                    f"/api/agent/bots/{bot.id}/chat",
                    json={
                        "message": "hello",
                        "session_model_id": gpt_item["id"],
                        "session_reasoning_effort": "low",
                    },
                )
            except RuntimeError:
                pass
        assert captured["llm_override"] == {"model_id": gpt_item["id"], "reasoning_effort": "low"}
        assert bot.model_override == orig_override
        assert resolve_registered_model(persisted, gpt_item["id"]) is not None
