"""Comprehensive tests for Phase 5C:
1. Embedding & Rerank config models, secret masking, and API persistence.
2. Hybrid RAG (BM25 + Embedding Vector + RRF + Reranker + `[doc#chunk]` citations + fail-open + reindex).
3. Structured Table SQL analysis (`query_table` with DuckDB-first / SQLite fallback, read-only SQL guard, path safety).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_knowledge, agent_runtime_routes
from core.agent.bot_manager import BotManager
from core.agent.capabilities import (
    CapabilityContext,
    CapabilitySession,
    load_capability_snapshot,
    update_capability_policy,
)
from core.agent.engine import AgentEngine
from core.agent.models import BotConfig, EmbeddingConfig, LLMConfig, ProviderProfile, RerankConfig
from core.agent.rag_embeddings import (
    cosine_similarity_batch,
    decode_vector_b64,
    embed_texts,
    encode_vector_b64,
    rerank_documents,
    rrf_fuse,
)
from core.agent.rag_manager import RagManager
from core.agent.tool_table import QueryTableTool, sanitize_identifier, validate_readonly_table_sql
from core.agent.tools import SearchKnowledgeTool
from core.auth import CurrentUser, current_user
from core.tim_client import TimClient


class _FakeResponse:
    def __init__(self, status_code: int, body: dict[str, Any], text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        return self._body


class _FakeEmbeddingAndRerankClient:
    """Deterministic offline embedding + rerank HTTP stub."""

    def __init__(self, *, fail_embedding: bool = False, fail_rerank: bool = False):
        self.fail_embedding = fail_embedding
        self.fail_rerank = fail_rerank
        self.calls: list[dict[str, Any]] = []

    @staticmethod
    def _vec(text: str) -> list[float]:
        low = text.lower()
        # Two orthogonal semantic axes:
        #   axis 0 = video/stream jitter ("推流卡顿", "帧率抖动", "编码丢帧")
        #   axis 1 = billing/quota ("账单", "配额", "费用")
        #   axis 2 = group/im ("群组", "禁言", "成员")
        v = [0.0, 0.0, 0.0, 0.05]
        if any(tok in low for tok in ("推流", "卡顿", "帧率", "抖动", "丢帧", "video", "stream")):
            v[0] = 1.0
        if any(tok in low for tok in ("账单", "配额", "费用", "billing", "quota")):
            v[1] = 1.0
        if any(tok in low for tok in ("群组", "禁言", "成员", "im")):
            v[2] = 1.0
        return v

    def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
        self.calls.append({"url": url, "headers": headers, "json": json})
        if url.endswith("/api/embed"):
            if self.fail_embedding:
                return _FakeResponse(503, {}, "embedding down")
            return _FakeResponse(200, {"embeddings": [self._vec(t) for t in json["input"]]})
        if url.endswith("/embeddings"):
            if self.fail_embedding:
                return _FakeResponse(503, {}, "embedding down")
            return _FakeResponse(
                200,
                {
                    "data": [
                        {"index": idx, "embedding": self._vec(t)}
                        for idx, t in enumerate(json["input"])
                    ]
                },
            )
        if url.endswith("/rerank"):
            if self.fail_rerank:
                return _FakeResponse(503, {}, "rerank down")
            docs = json["documents"]
            # Reverse-prioritize docs mentioning "首选排查步骤" to prove rerank reorders results.
            scored = []
            for idx, doc in enumerate(docs):
                score = 0.99 if "首选排查步骤" in doc else (0.5 - idx * 0.05)
                scored.append({"index": idx, "relevance_score": score})
            scored.sort(key=lambda item: item["relevance_score"], reverse=True)
            return _FakeResponse(200, {"results": scored[: json.get("top_n", len(docs))]})
        raise AssertionError(f"Unexpected URL: {url}")

    def close(self):
        pass


# ---------------------------------------------------------------------------
# 1. Config models, masking & HTTP routes
# ---------------------------------------------------------------------------

def test_embedding_and_rerank_config_masking_and_route_persistence(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    cfg = LLMConfig(
        provider="deepseek",
        model_name="deepseek-chat",
        base_url="https://api.deepseek.com",
        api_key="sk-main-secret-1234",
        embedding=EmbeddingConfig(
            enabled=True,
            model_name="BAAI/bge-m3",
            base_url="https://api.siliconflow.cn/v1",
            api_key="sk-emb-secret-5678",
        ),
        rerank=RerankConfig(
            enabled=True,
            model_name="BAAI/bge-reranker-v2-m3",
            base_url="https://api.siliconflow.cn/v1",
            api_key="sk-rerank-secret-9999",
            top_n=6,
        ),
    )
    manager.save_llm_config(cfg)
    masked = manager.get_masked_llm_config()
    assert masked["embedding"]["api_key"] == ""
    assert masked["embedding"]["has_api_key"] is True
    assert "sk-emb-secret-5678" not in json.dumps(masked)
    assert masked["rerank"]["api_key"] == ""
    assert masked["rerank"]["has_api_key"] is True
    assert masked["rerank"]["top_n"] == 6
    assert "sk-rerank-secret-9999" not in json.dumps(masked)

    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="admin", roles=frozenset({"admin", "operator"})
    )
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    client = TestClient(app)

    # Saving without re-entering embedding/rerank api_key preserves saved secrets.
    resp = client.post(
        "/api/agent/config",
        json={
            "provider": "deepseek",
            "model_name": "deepseek-chat",
            "base_url": "https://api.deepseek.com",
            "temperature": 0.2,
            "embedding": {
                "enabled": True,
                "model_name": "BAAI/bge-m3",
                "base_url": "https://api.siliconflow.cn/v1",
            },
            "rerank": {
                "enabled": True,
                "model_name": "BAAI/bge-reranker-v2-m3",
                "base_url": "https://api.siliconflow.cn/v1",
                "top_n": 8,
            },
        },
    )
    assert resp.status_code == 200, resp.text
    reloaded = manager.get_llm_config()
    assert reloaded.embedding.api_key == "sk-emb-secret-5678"
    assert reloaded.rerank.api_key == "sk-rerank-secret-9999"
    assert reloaded.rerank.top_n == 8


# ---------------------------------------------------------------------------
# 2. rag_embeddings primitives & RagManager hybrid search
# ---------------------------------------------------------------------------

def test_rag_embedding_primitives_and_clients():
    b64, dim = encode_vector_b64([3.0, 4.0])
    assert dim == 2
    decoded = decode_vector_b64(b64, expected_dim=2)
    assert decoded is not None
    assert np.allclose(decoded, [0.6, 0.8], atol=1e-5)
    assert decode_vector_b64(b64, expected_dim=3) is None

    sims = cosine_similarity_batch(
        np.array([1.0, 0.0], dtype=np.float32),
        np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
    )
    assert sims[0] == pytest.approx(1.0)
    assert sims[1] == pytest.approx(0.0)

    fused = rrf_fuse([("c1", 10.0), ("c2", 5.0)], [("c2", 0.9), ("c3", 0.8)])
    assert fused[0][0] == "c2"

    fake = _FakeEmbeddingAndRerankClient()
    vecs_openai = embed_texts(
        ["推流卡顿", "账单配额"],
        model_name="bge-m3",
        base_url="https://api.example.com/v1",
        http_client=fake,
    )
    assert len(vecs_openai) == 2 and vecs_openai[0][0] > 0.9

    vecs_ollama = embed_texts(
        ["群组禁言"],
        model_name="bge-m3",
        base_url="http://127.0.0.1:11434/api/embed",
        http_client=fake,
    )
    assert len(vecs_ollama) == 1 and vecs_ollama[0][2] > 0.9

    reranked = rerank_documents(
        "帧率抖动",
        ["普通说明", "这是首选排查步骤"],
        model_name="bge-reranker",
        base_url="https://api.example.com/v1",
        http_client=fake,
    )
    assert reranked[0][0] == 1


def test_rag_manager_hybrid_rerank_citations_reindex_and_fail_open(tmp_path):
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    fake_client = _FakeEmbeddingAndRerankClient()
    rag._http_client = fake_client

    # Start in BM25-only mode to test reindex backfill later.
    state = {"emb_enabled": False, "rerank_enabled": False}
    rag._rag_config_resolver = lambda: (
        {
            "enabled": state["emb_enabled"],
            "model_name": "test-bge-m3",
            "base_url": "https://api.example.com/v1",
            "api_key": "k",
        },
        {
            "enabled": state["rerank_enabled"],
            "model_name": "test-reranker",
            "base_url": "https://api.example.com/v1",
            "api_key": "k",
            "top_n": 4,
        },
    )

    rag.add_document(
        "default_assistant",
        "live_ops.md",
        "# 帧率抖动手册\n出现编码丢帧时，请检查上行码率与关键帧间隔。".encode("utf-8"),
    )
    rag.add_document(
        "default_assistant",
        "billing.md",
        "# 费用说明\n账单结算与配额告警说明。".encode("utf-8"),
    )

    # Zero keyword overlap query: BM25 alone misses "推流卡顿" vs "帧率抖动 / 编码丢帧".
    bm25_hits = rag.search("default_assistant", "推流卡顿", top_k=2)
    assert bm25_hits == []

    # Enable embedding & backfill existing BM25-only docs.
    state["emb_enabled"] = True
    summary = rag.reindex_embeddings("default_assistant")
    assert summary["updated_docs"] == 2
    assert summary["embedded_chunks"] == 2

    # Second reindex skips already-indexed docs.
    summary2 = rag.reindex_embeddings("default_assistant")
    assert summary2["updated_docs"] == 0
    assert summary2["skipped_docs"] == 2

    # Hybrid search recalls live_ops.md semantically even with zero keyword overlap!
    hybrid_hits = rag.search("default_assistant", "推流卡顿", top_k=2)
    assert len(hybrid_hits) == 1
    assert hybrid_hits[0]["doc_name"] == "live_ops.md"
    assert hybrid_hits[0]["citation"] == "[live_ops.md#0]"
    assert hybrid_hits[0]["retrieval_mode"] == "hybrid"
    assert hybrid_hits[0]["vector_score"] is not None

    # Add a second video doc marked "首选排查步骤" to verify reranker reordering.
    rag.add_document(
        "default_assistant",
        "live_checklist.md",
        "# 推流排查\n首选排查步骤：先检查本地网络抖动。".encode("utf-8"),
    )
    state["rerank_enabled"] = True
    reranked_hits = rag.search("default_assistant", "推流卡顿", top_k=2)
    assert reranked_hits[0]["doc_name"] == "live_checklist.md"
    assert reranked_hits[0]["retrieval_mode"] == "hybrid+rerank"
    assert reranked_hits[0]["rerank_score"] is not None

    # SearchKnowledgeTool includes structured citation handle & mode.
    tool_out = SearchKnowledgeTool("default_assistant", rag_mgr=rag).forward("推流卡顿")
    assert "[live_checklist.md#0]" in tool_out
    assert "hybrid+rerank" in tool_out

    # Fail-open to BM25 when embedding endpoint fails.
    rag._http_client = _FakeEmbeddingAndRerankClient(fail_embedding=True, fail_rerank=True)
    fallback_hits = rag.search("default_assistant", "账单结算", top_k=2)
    assert len(fallback_hits) >= 1
    assert fallback_hits[0]["doc_name"] == "billing.md"
    assert fallback_hits[0]["retrieval_mode"] == "bm25"


# ---------------------------------------------------------------------------
# 3. QueryTableTool & read-only SQL guard
# ---------------------------------------------------------------------------

def test_readonly_sql_validator_blocks_mutations_and_external_reads():
    assert validate_readonly_table_sql("SELECT region, COUNT(*) FROM data GROUP BY region;") == (
        "SELECT region, COUNT(*) FROM data GROUP BY region"
    )
    assert validate_readonly_table_sql("/* hdr */ WITH t AS (SELECT 1 AS a) SELECT * FROM t").startswith("/* hdr */")
    assert validate_readonly_table_sql("PRAGMA table_info('data')")

    for bad_sql in [
        "",
        "DROP TABLE data",
        "DELETE FROM data WHERE 1=1",
        "INSERT INTO data VALUES (1)",
        "UPDATE data SET x = 1",
        "SELECT 1; DROP TABLE data",
        "ATTACH '/tmp/x.db' AS x",
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM parquet_scan('/etc/passwd')",
        "PRAGMA writable_schema = ON",
    ]:
        with pytest.raises(ValueError):
            validate_readonly_table_sql(bad_sql)

    assert sanitize_identifier("2026-Q1 销售明细", "sheet_1") == "t_2026_q1"


def test_query_table_tool_csv_excel_join_jsonl_and_security(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    uploads_dir = Path(manager._uploads_dir("default_assistant"))
    uploads_dir.mkdir(parents=True, exist_ok=True)

    def _register(name: str, path: Path) -> None:
        manager.register_bot_file(
            "default_assistant",
            file_id=f"f_{name}",
            original_name=name,
            stored_name=name,
            content_type="application/octet-stream",
            size_bytes=path.stat().st_size,
            sha256=None,
        )

    # CSV
    csv_path = uploads_dir / "orders.csv"
    pd.DataFrame(
        [
            {"region": "cn-east", "amount": 100},
            {"region": "cn-east", "amount": 250},
            {"region": "cn-north", "amount": 80},
        ]
    ).to_csv(csv_path, index=False)
    _register("orders.csv", csv_path)

    # Multi-sheet Excel
    xlsx_path = uploads_dir / "metrics.xlsx"
    with pd.ExcelWriter(xlsx_path) as writer:
        pd.DataFrame([{"id": 1, "name": "room-a"}, {"id": 2, "name": "room-b"}]).to_excel(
            writer, sheet_name="rooms", index=False
        )
        pd.DataFrame([{"room_id": 1, "viewers": 500}, {"room_id": 2, "viewers": 900}]).to_excel(
            writer, sheet_name="stats", index=False
        )
    _register("metrics.xlsx", xlsx_path)

    # JSONL
    jsonl_path = uploads_dir / "events.jsonl"
    jsonl_path.write_text(
        '\n'.join([json.dumps({"kind": "join", "n": 1}), json.dumps({"kind": "leave", "n": 2})]),
        encoding="utf-8",
    )
    _register("events.jsonl", jsonl_path)

    tool = QueryTableTool("default_assistant", manager)

    # Schema inspection
    schema_out = tool.forward("orders.csv", action="schema")
    assert "region" in schema_out and "amount" in schema_out

    # CSV SQL aggregation
    agg_out = tool.forward(
        "orders.csv",
        action="query",
        sql="SELECT region, SUM(amount) AS total FROM data GROUP BY region ORDER BY total DESC",
    )
    assert "cn-east" in agg_out and "350" in agg_out

    # Multi-sheet Excel JOIN
    join_out = tool.forward(
        "metrics.xlsx",
        action="query",
        sql="SELECT r.name, s.viewers FROM rooms r JOIN stats s ON r.id = s.room_id ORDER BY s.viewers DESC",
    )
    assert "room-b" in join_out and "900" in join_out

    # JSONL query
    jsonl_out = tool.forward("events.jsonl", action="query", sql="SELECT SUM(n) AS total_n FROM data")
    assert "3" in jsonl_out

    # Blocked mutation & traversal & symlink escape
    bad_sql_out = tool.forward("orders.csv", action="query", sql="DROP TABLE data")
    assert "禁止" in bad_sql_out or "仅支持只读" in bad_sql_out

    trav_out = tool.forward("../../etc/passwd", action="schema")
    assert "不存在或无权访问" in trav_out

    secret_file = tmp_path / "secret.csv"
    secret_file.write_text("secret\n123\n", encoding="utf-8")
    link_path = uploads_dir / "escape.csv"
    os.symlink(secret_file, link_path)
    _register("escape.csv", link_path)
    sym_out = tool.forward("escape.csv", action="schema")
    assert "不存在或无权访问" in sym_out

    # Disabling "files" capability removes query_table
    snap = load_capability_snapshot(manager)
    update_capability_policy(
        manager,
        ["files"],
        expected_version=snap.version,
        catalog_version=snap.catalog_version,
    )
    with CapabilitySession(CapabilityContext("default_assistant", manager, TimClient())) as session:
        assert "query_table" not in [t.name for t in session.tools]


# ---------------------------------------------------------------------------
# 4. UI/UX Alignment backend support: profile inheritance, sanitized catalog, test-rag
# ---------------------------------------------------------------------------

def test_effective_llm_config_inherits_profile_and_blocks_untrusted_base_url(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    manager.save_llm_config(
        LLMConfig(
            provider="deepseek",
            model_name="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="sk-global-deepseek",
            provider_profiles={
                "openai": ProviderProfile(
                    model_name="gpt-4.1",
                    base_url="https://api.openai.com/v1",
                    api_key="sk-profile-openai",
                    api_protocol="openai-responses",
                    summary_model_name="gpt-4.1-mini",
                    fallback_models=["gpt-4o-mini"],
                )
            },
        )
    )
    engine = AgentEngine(manager=manager)

    # Switching provider without custom base_url inherits the saved profile cleanly.
    bot_profile = BotConfig(
        id="bot_prof",
        name="Profile Bot",
        model_override={"provider": "openai", "model_name": "gpt-4.1"},
    )
    eff = engine.get_effective_llm_config(bot_profile)
    assert eff.provider == "openai"
    assert eff.base_url == "https://api.openai.com/v1"
    assert eff.api_key == "sk-profile-openai"
    assert eff.api_protocol == "openai-responses"
    assert eff.summary_model_name == "gpt-4.1-mini"
    assert eff.fallback_models == ["gpt-4o-mini"]

    # Supplying an untrusted custom base_url must NOT leak global or saved profile credentials.
    bot_evil = BotConfig(
        id="bot_evil",
        name="Evil Base URL Bot",
        model_override={
            "provider": "openai",
            "model_name": "gpt-4.1",
            "base_url": "https://attacker.example.com/v1",
        },
    )
    eff_evil = engine.get_effective_llm_config(bot_evil)
    assert eff_evil.base_url == "https://attacker.example.com/v1"
    assert eff_evil.api_key == ""
    assert eff_evil.fallback_models == []


def test_models_available_is_sanitized_for_non_admin_and_test_rag_uses_saved_key(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    manager.save_llm_config(
        LLMConfig(
            provider="deepseek",
            model_name="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="sk-super-secret-global",
            provider_profiles={
                "deepseek": ProviderProfile(
                    model_name="deepseek-chat",
                    base_url="https://api.deepseek.com",
                    api_key="sk-super-secret-global",
                ),
                "custom": ProviderProfile(
                    model_name="local-qwen",
                    base_url="http://127.0.0.1:8317/v1",
                    api_key="sk-private-local",
                ),
                "zhipu": ProviderProfile(
                    model_name="glm-5",
                    base_url="https://open.bigmodel.cn/api/paas/v4",
                    api_key="",  # unconfigured profile should be excluded
                ),
            },
            embedding=EmbeddingConfig(
                enabled=True,
                model_name="BAAI/bge-m3",
                base_url="https://api.siliconflow.cn/v1",
                api_key="sk-saved-emb",
            ),
            rerank=RerankConfig(
                enabled=True,
                model_name="BAAI/bge-reranker-v2-m3",
                base_url="https://api.siliconflow.cn/v1",
                api_key="sk-saved-rerank",
                top_n=4,
            ),
        )
    )

    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    # 1. Non-admin can fetch sanitized model catalog with zero secrets or private base URLs.
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="viewer", roles=frozenset({"viewer"})
    )
    client = TestClient(app)
    resp = client.get("/api/agent/models/available")
    assert resp.status_code == 200, resp.text
    raw_text = resp.text
    assert "sk-super-secret-global" not in raw_text
    assert "sk-private-local" not in raw_text
    assert "127.0.0.1:8317" not in raw_text
    data = resp.json()
    assert data["active_provider"] == "deepseek"
    assert data["active_model"] == "deepseek-chat"
    provider_ids = {p["provider"] for p in data["profiles"]}
    assert "deepseek" in provider_ids
    assert "custom" in provider_ids
    assert "zhipu" not in provider_ids
    for prof in data["profiles"]:
        assert "api_key" not in prof
        assert "base_url" not in prof

    # Non-admin cannot call /config/test-rag
    denied = client.post(
        "/api/agent/config/test-rag",
        json={"kind": "embedding", "model_name": "BAAI/bge-m3", "base_url": "https://api.siliconflow.cn/v1"},
    )
    assert denied.status_code == 403

    # 2. Admin can test embedding and rerank with saved-key fallback.
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="admin", roles=frozenset({"admin", "operator"})
    )
    captured: list[dict[str, Any]] = []

    def _fake_embed(texts, *, model_name, base_url, api_key="", **kwargs):
        captured.append({"kind": "embedding", "model_name": model_name, "base_url": base_url, "api_key": api_key})
        return [[0.1, 0.2, 0.3]]

    def _fake_rerank(query, docs, *, model_name, base_url, api_key="", **kwargs):
        captured.append({"kind": "rerank", "model_name": model_name, "base_url": base_url, "api_key": api_key})
        return [(0, 0.95)]

    monkeypatch.setattr("core.agent.rag_embeddings.embed_texts", _fake_embed)
    monkeypatch.setattr("core.agent.rag_embeddings.rerank_documents", _fake_rerank)

    r_emb = client.post(
        "/api/agent/config/test-rag",
        json={"kind": "embedding", "model_name": "BAAI/bge-m3", "base_url": "https://api.siliconflow.cn/v1"},
    )
    assert r_emb.status_code == 200 and r_emb.json()["success"] is True
    assert "向量维度 3" in r_emb.json()["message"]

    r_rerank = client.post(
        "/api/agent/config/test-rag",
        json={"kind": "rerank", "model_name": "BAAI/bge-reranker-v2-m3", "base_url": "https://api.siliconflow.cn/v1"},
    )
    assert r_rerank.status_code == 200 and r_rerank.json()["success"] is True
    assert captured == [
        {"kind": "embedding", "model_name": "BAAI/bge-m3", "base_url": "https://api.siliconflow.cn/v1", "api_key": "sk-saved-emb"},
        {"kind": "rerank", "model_name": "BAAI/bge-reranker-v2-m3", "base_url": "https://api.siliconflow.cn/v1", "api_key": "sk-saved-rerank"},
    ]


def test_rag_provider_reuse_and_model_discovery_sorting(tmp_path, monkeypatch):
    from core.agent.rag_embeddings import resolve_rag_runtime_configs

    manager = BotManager(data_dir=str(tmp_path / "data"))
    manager.save_llm_config(
        LLMConfig(
            provider="deepseek",
            model_name="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="sk-deepseek-global",
            provider_profiles={
                "siliconflow": ProviderProfile(
                    model_name="Qwen/Qwen3-32B",
                    base_url="https://api.siliconflow.cn/v1",
                    api_key="sk-sf-profile",
                )
            },
            embedding=EmbeddingConfig(
                enabled=True,
                provider="siliconflow",
                model_name="BAAI/bge-m3",
            ),
            rerank=RerankConfig(
                enabled=True,
                provider="custom",
                model_name="custom-rerank",
                base_url="https://rerank.example.com/v1",
                api_key="sk-custom-rerank",
                top_n=4,
            ),
        )
    )

    emb_cfg, rerank_cfg = resolve_rag_runtime_configs(manager)
    assert emb_cfg["base_url"] == "https://api.siliconflow.cn/v1"
    assert emb_cfg["api_key"] == "sk-sf-profile"
    assert rerank_cfg["base_url"] == "https://rerank.example.com/v1"
    assert rerank_cfg["api_key"] == "sk-custom-rerank"

    # Reusing global default when provider="" and base_url=""
    default_cfg = manager.get_llm_config()
    default_cfg.embedding = EmbeddingConfig(enabled=True, provider="", model_name="emb-default")
    manager.save_llm_config(default_cfg)
    emb_default, _ = resolve_rag_runtime_configs(manager)
    assert emb_default["base_url"] == "https://api.deepseek.com"
    assert emb_default["api_key"] == "sk-deepseek-global"

    # Restore siliconflow reuse for HTTP route tests
    default_cfg.embedding = EmbeddingConfig(enabled=True, provider="siliconflow", model_name="BAAI/bge-m3")
    manager.save_llm_config(default_cfg)

    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="admin", roles=frozenset({"admin", "operator"})
    )
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    client = TestClient(app)

    # 1. test-rag with provider="siliconflow" reuses profile URL and API key
    seen_test: list[dict[str, Any]] = []

    def _fake_embed(texts, *, model_name, base_url, api_key="", **kwargs):
        seen_test.append({"model_name": model_name, "base_url": base_url, "api_key": api_key})
        return [[0.5, 0.5]]

    monkeypatch.setattr("core.agent.rag_embeddings.embed_texts", _fake_embed)
    res_test = client.post(
        "/api/agent/config/test-rag",
        json={"kind": "embedding", "provider": "siliconflow", "model_name": "BAAI/bge-m3"},
    )
    assert res_test.status_code == 200 and res_test.json()["success"] is True
    assert seen_test == [
        {"model_name": "BAAI/bge-m3", "base_url": "https://api.siliconflow.cn/v1", "api_key": "sk-sf-profile"}
    ]

    # 2. POST /api/agent/models with rag_kind sorts embedding/rerank models first
    class _FakeModelsResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "data": [
                    {"id": "gpt-4o"},
                    {"id": "Qwen/Qwen3-32B"},
                    {"id": "BAAI/bge-m3"},
                    {"id": "BAAI/bge-reranker-v2-m3"},
                ]
            }

    class _FakeModelsClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            assert headers.get("Authorization") == "Bearer sk-sf-profile"
            return _FakeModelsResponse()

    monkeypatch.setattr(
        agent_runtime_routes.model_url_guard,
        "validate_model_base_url",
        lambda url, db_path=None: url.rstrip("/"),
    )
    monkeypatch.setattr(
        agent_runtime_routes.model_url_guard,
        "create_guarded_httpx_client",
        _FakeModelsClient,
    )

    res_emb_models = client.post(
        "/api/agent/models",
        json={"provider": "siliconflow", "rag_kind": "embedding"},
    )
    assert res_emb_models.status_code == 200
    assert res_emb_models.json()["models"][0] == "BAAI/bge-m3"

    res_rerank_models = client.post(
        "/api/agent/models",
        json={"provider": "siliconflow", "rag_kind": "rerank"},
    )
    assert res_rerank_models.status_code == 200
    assert res_rerank_models.json()["models"][0] == "BAAI/bge-reranker-v2-m3"


def test_query_table_uses_duckdb_for_csv_window_functions_and_parquet(tmp_path):
    import duckdb

    from core.agent.bot_manager import BotManager
    from core.agent.tool_table import QueryTableTool

    mgr = BotManager(data_dir=str(tmp_path / "bots"))
    bot = mgr.create_bot("b_duck", name="DuckBot", service_scope="none")
    uploads_dir = Path(mgr._uploads_dir(bot.id))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    def _register(name: str, path: Path) -> None:
        mgr.register_bot_file(
            bot.id,
            file_id=f"f_{name}",
            original_name=name,
            stored_name=name,
            content_type="application/octet-stream",
            size_bytes=path.stat().st_size,
            sha256=None,
        )

    csv_path = uploads_dir / "metrics.csv"
    csv_path.write_text(
        "team,day,cost\nalpha,1,10\nalpha,2,25\nbeta,1,5\nbeta,2,15\n",
        encoding="utf-8",
    )
    _register("metrics.csv", csv_path)

    parquet_path = uploads_dir / "events.parquet"
    con = duckdb.connect(":memory:")
    try:
        con.sql(
            """
            SELECT * FROM (VALUES
                ('alpha', 'ok', 100),
                ('alpha', 'err', 12),
                ('beta', 'ok', 80)
            ) AS t(team, status, latency_ms)
            """
        ).write_parquet(str(parquet_path))
    finally:
        con.close()
    _register("events.parquet", parquet_path)

    tool = QueryTableTool(bot_id=bot.id, bot_manager=mgr)
    csv_res = tool.forward(
        file_path="metrics.csv",
        sql=(
            "SELECT team, day, cost, "
            "SUM(cost) OVER (PARTITION BY team ORDER BY day) AS running_cost "
            "FROM data ORDER BY team, day"
        ),
    )
    assert "引擎: `duckdb`" in csv_res
    for expected in ("| alpha | 1 | 10 | 10 |", "| alpha | 2 | 25 | 35 |", "| beta | 1 | 5 | 5 |", "| beta | 2 | 15 | 20 |"):
        assert expected in csv_res, f"missing {expected!r} in:\n{csv_res}"

    schema_res = tool.forward(file_path="events.parquet", action="schema")
    assert "events.parquet" in schema_res
    assert "latency_ms" in schema_res

    pq_res = tool.forward(
        file_path="events.parquet",
        sql="SELECT team, COUNT(*) AS cnt, MAX(latency_ms) AS pmax FROM data GROUP BY team ORDER BY team",
    )
    assert "引擎: `duckdb`" in pq_res
    assert "| alpha | 2 | 100 |" in pq_res
    assert "| beta | 1 | 80 |" in pq_res
