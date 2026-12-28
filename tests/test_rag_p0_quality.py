"""P0 RAG quality & reliability tests covering W1–W5."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from apis import agent_dependencies
from core import auth
from core.agent import bot_manager as bot_module
from core.agent.bot_manager import BotManager
from core.agent.rag_embeddings import (
    clean_passage_for_rerank,
    encode_vector_b64,
    rrf_fuse,
    select_mmr,
)
from core.agent.rag_manager import RagManager
from core.agent.shared_kb import SharedKnowledgeService
from core.agent.tools import ReadKnowledgeDocTool, SearchKnowledgeTool
from core.runtime_context import AuthScope, citation_collector_scope, runtime_auth_scope, runtime_user_id


class _StubResp:
    def __init__(self, status_code: int, body: dict[str, Any], text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        return self._body


class _StubRerankClient:
    def __init__(self, score_fn):
        self._score_fn = score_fn
        self.last_docs: list[str] = []

    def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
        if url.endswith("/rerank"):
            docs = list(json["documents"])
            self.last_docs = docs
            scored = [
                {"index": idx, "relevance_score": float(self._score_fn(idx, doc))}
                for idx, doc in enumerate(docs)
            ]
            scored.sort(key=lambda item: item["relevance_score"], reverse=True)
            return _StubResp(200, {"results": scored[: json.get("top_n", len(docs))]})
        if url.endswith("/embeddings"):
            return _StubResp(
                200,
                {
                    "data": [
                        {"index": idx, "embedding": [1.0, 0.0, 0.0, 0.0]}
                        for idx in range(len(json["input"]))
                    ]
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    def close(self):
        pass


# ---------------------------------------------------------------------------
# W1: Structural chunker
# ---------------------------------------------------------------------------


def test_chunker_preserves_code_fence_and_ignores_hash_comments_inside():
    rag = RagManager(data_root="/tmp/tim_test_chunker_unused")
    md = (
        "# 排障手册\n"
        "## 网络排查\n"
        + ("这是一段背景说明，用于铺垫排查步骤。" * 12)
        + "\n\n"
        "```python\n"
        "# 这不是 Markdown 标题\n"
        "def check_health():\n"
        "    # 第二条注释也不是标题\n"
        + "".join(f"    val_{i} = {i} * 2\n" for i in range(15))
        + "    return True\n"
        "```\n"
        "### 后续说明\n"
        "排查完毕后请记录工单。\n"
    )
    chunks = rag.chunk_text(md, "net.md", chunk_size=300, overlap_lines=2)
    fence_chunks = [c for c in chunks if "def check_health():" in c["content"]]
    assert len(fence_chunks) == 1, "code fence should stay intact in one chunk"
    assert fence_chunks[0]["content"].count("```") == 2
    assert fence_chunks[0]["title"] == "排障手册 > 网络排查"
    assert not any("这不是 Markdown 标题" in c["title"] for c in chunks)
    follow = next(c for c in chunks if "排查完毕后请记录工单" in c["content"])
    assert follow["title"] == "排障手册 > 网络排查 > 后续说明"


def test_chunker_preserves_table_and_splits_oversized_fence_and_table():
    rag = RagManager(data_root="/tmp/tim_test_chunker_unused")

    # Small table stays intact
    small_table = (
        "# 错误码表\n"
        "| 错误码 | 含义 | 处理建议 |\n"
        "| --- | --- | --- |\n"
        "| 10007 | 鉴权失败 | 检查 UserSig |\n"
        "| 10010 | 群不存在 | 核对 GroupId |\n"
    )
    small_chunks = rag.chunk_text(small_table, "codes.md", chunk_size=200)
    table_chunks = [c for c in small_chunks if "10007" in c["content"]]
    assert len(table_chunks) == 1
    assert "10010" in table_chunks[0]["content"]

    # Oversized fenced code block splits cleanly with balanced fences
    big_code = "# 大脚本\n```bash\n" + "\n".join(f"echo line_{i:03d}_payload_data_value" for i in range(60)) + "\n```\n"
    big_code_chunks = rag.chunk_text(big_code, "big.md", chunk_size=250)
    assert len(big_code_chunks) >= 2
    for c in big_code_chunks:
        if "echo line_" in c["content"]:
            assert c["content"].startswith("```bash") or "\n```bash\n" in c["content"]
            assert c["content"].rstrip().endswith("```")

    # Oversized Markdown table splits repeating header & separator
    big_table = (
        "# 明细表\n"
        "| id | name | note |\n"
        "| --- | --- | --- |\n"
        + "\n".join(f"| {i} | item_{i:03d} | detail_description_value_{i:03d} |" for i in range(40))
        + "\n"
    )
    big_table_chunks = rag.chunk_text(big_table, "table.md", chunk_size=250)
    data_table_chunks = [c for c in big_table_chunks if "item_" in c["content"]]
    assert len(data_table_chunks) >= 2
    for c in data_table_chunks:
        assert "| id | name | note |" in c["content"]
        assert "| --- | --- | --- |" in c["content"]


# ---------------------------------------------------------------------------
# W2: Normalized RRF, passage cleaner, composite rerank, fallback, MMR & FAQ
# ---------------------------------------------------------------------------


def test_rrf_normalize_and_clean_passage_and_mmr():
    fused = rrf_fuse([("c1", 10.0), ("c2", 5.0)], [("c1", 0.9), ("c3", 0.8)], normalize=True)
    assert fused[0][0] == "c1"
    assert fused[0][1] == pytest.approx(1.0)
    assert all(0.0 < score <= 1.0 for _, score in fused)

    raw_md = (
        "## **标题** [文档](https://example.com) ![示意图](img.png)\n\n"
        "| A | B |\n"
        "| --- | --- |\n"
        "| 1 | 2 |\n\n"
        "```xml\n"
        "<Response><Error>10007</Error><Url>https://api.example.com/v1</Url></Response>\n"
        "```\n"
    )
    cleaned = clean_passage_for_rerank(raw_md)
    assert "```" not in cleaned
    assert "<Response><Error>10007</Error><Url>https://api.example.com/v1</Url></Response>" in cleaned
    assert "https://example.com" not in cleaned
    assert "文档" in cleaned
    assert "示意图" in cleaned
    assert "| --- | --- |" not in cleaned
    assert not cleaned.startswith("##")

    # MMR picks diverse candidate over near-duplicate even if duplicate slightly higher
    candidates = [("a1", 0.95), ("a2", 0.92), ("b1", 0.82)]
    token_sets = {
        "a1": {"alpha", "beta", "gamma", "delta"},
        "a2": {"alpha", "beta", "gamma", "delta"},
        "b1": {"omega", "sigma", "theta"},
    }
    selected = select_mmr(candidates, top_k=2, lambda_mult=0.7, token_sets=token_sets)
    assert [cid for cid, _ in selected] == ["a1", "b1"]


def test_rerank_composite_threshold_fallback_and_faq_rules(tmp_path: Path):
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    rag._rag_config_resolver = lambda: (
        {"enabled": False, "model_name": "", "base_url": "", "api_key": ""},
        {"enabled": True, "model_name": "rerank-test", "base_url": "https://api.example.com/v1", "api_key": "k", "top_n": 4},
    )

    # Exact error code doc vs semantic-only doc
    rag.add_document(
        "rerank_bot",
        "exact_10007.md",
        "# 错误码 10007\n错误码 10007 表示签名或鉴权失败，请检查密钥与过期时间。".encode("utf-8"),
    )
    rag.add_document(
        "rerank_bot",
        "generic.md",
        "# 通用鉴权说明\n错误码 10007 相关背景介绍。".encode("utf-8"),
    )

    # 1. Passage passed to reranker has fence markers stripped
    # 2. Primary threshold misses -> degraded threshold 0.15 catches it
    client = _StubRerankClient(lambda _i, doc: 0.18 if "exact_10007" in doc or "签名或鉴权失败" in doc else 0.05)
    rag._http_client = client
    hits = rag.search("rerank_bot", "错误码 10007", top_k=2)
    assert len(hits) == 1
    assert hits[0]["doc_name"] == "exact_10007.md"
    assert hits[0]["retrieval_mode"] == "bm25+rerank"

    # 3. Both thresholds miss -> top1 fallback when >= 0.10
    rag._http_client = _StubRerankClient(lambda _i, doc: 0.12 if "签名或鉴权失败" in doc else 0.04)
    hits_fb = rag.search("rerank_bot", "错误码 10007", top_k=2)
    assert len(hits_fb) == 1
    assert hits_fb[0]["doc_name"] == "exact_10007.md"

    # 4. FAQ boost + exact negative_questions exclusion
    rag._rag_config_resolver = lambda: (
        {"enabled": False, "model_name": "", "base_url": "", "api_key": ""},
        {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
    )
    rag.add_faq_entries(
        "rerank_bot",
        [
            {
                "question": "错误码 10007 怎么处理？",
                "answer": "直接重新生成 UserSig 并确认 AppID 一致。",
                "negative_questions": ["如何申请错误码 10007 豁免"],
            }
        ],
    )
    normal_hits = rag.search("rerank_bot", "错误码 10007 怎么处理", top_k=3)
    assert normal_hits[0].get("faq_boosted") is True
    assert normal_hits[0].get("source_type") == "faq"

    excluded_hits = rag.search("rerank_bot", "如何申请错误码 10007 豁免", top_k=5)
    assert all(h.get("source_type") != "faq" for h in excluded_hits)


# ---------------------------------------------------------------------------
# W3: Sequential merge, neighbor expansion & ReadKnowledgeDocTool security
# ---------------------------------------------------------------------------


def test_neighbor_expansion_and_sequential_merge(tmp_path: Path):
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    rag._rag_config_resolver = lambda: (
        {"enabled": False, "model_name": "", "base_url": "", "api_key": ""},
        {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
    )

    chunks = [
        {
            "chunk_id": "d1_c0",
            "doc_id": "d1",
            "doc_name": "sop.md",
            "index": 0,
            "title": "SOP",
            "content": "前置步骤：先确认监控告警来源与影响范围。",
            "tokens": rag_tokenize("前置步骤 监控告警"),
            "enabled": True,
        },
        {
            "chunk_id": "d1_c1",
            "doc_id": "d1",
            "doc_name": "sop.md",
            "index": 1,
            "title": "SOP",
            "content": "关键锚点：执行 reboot_gateway_x9 命令重启网关。",
            "tokens": rag_tokenize("关键锚点 reboot_gateway_x9 重启网关"),
            "enabled": True,
        },
        {
            "chunk_id": "d1_c2",
            "doc_id": "d1",
            "doc_name": "sop.md",
            "index": 2,
            "title": "SOP",
            "content": "后续验证：观察 5 分钟 P99 延迟回落至 50ms 以下。",
            "tokens": rag_tokenize("后续验证 延迟回落 50ms"),
            "enabled": True,
        },
    ]

    # Single short hit expands to neighbors c0 and c2
    res = rag._score_chunks(chunks, "reboot_gateway_x9", top_k=1)
    assert len(res) == 1
    assert "前置步骤" in res[0]["content"]
    assert "后续验证" in res[0]["content"]
    assert res[0]["expanded_range"] == [0, 2]

    # Consecutive hits merge cleanly into one entry
    res_multi = rag._score_chunks(chunks, "reboot_gateway_x9 后续验证", top_k=2)
    assert len(res_multi) == 1
    assert res_multi[0].get("merged_chunk_indices") == [1, 2]
    assert "reboot_gateway_x9" in res_multi[0]["content"]
    assert "后续验证" in res_multi[0]["content"]


def rag_tokenize(text: str) -> list[str]:
    from core.agent.rag_manager import tokenize

    return tokenize(text)


def test_read_knowledge_doc_tool_happy_paths_and_security(tmp_path: Path):
    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    shared = SharedKnowledgeService(rag)

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot = manager.create_bot("rk_bot", "RK Bot", avatar="🤖", description="d", base_prompt="p", service_scope="all")
        p_doc = rag.add_document(
            bot.id,
            "private_sop.md",
            ("# 第一节\n" + ("段落A内容。\n" * 60) + "## 第二节\n精确暗号 DELTA_99。\n").encode("utf-8"),
            chunk_size_override=250,
        )
        assert p_doc["chunks_count"] >= 2

        kb_linked = shared.create_kb("已挂载库", owner_subject="local")
        s_doc = shared.add_document(
            kb_linked["kb_id"],
            "shared_sop.md",
            "# 共享章节\n共享库精确暗号 OMEGA_77。\n".encode("utf-8"),
            owner_subject="local",
        )
        shared.link_kb_to_bot(bot.id, kb_linked["kb_id"], issuer="", tenant_id="", owner_subject="")

        kb_unlinked = shared.create_kb("未挂载库", owner_subject="local")
        u_doc = shared.add_document(
            kb_unlinked["kb_id"],
            "unlinked.md",
            "# 机密\n禁止越权读取。\n".encode("utf-8"),
            owner_subject="local",
        )

        kb_other_tenant = shared.create_kb(
            "外租户库",
            owner_subject="other",
            issuer="https://other.example",
            tenant_id="other_tenant",
        )
        o_doc = shared.add_document(
            kb_other_tenant["kb_id"],
            "other.md",
            "# 外租户\n绝不可见。\n".encode("utf-8"),
            owner_subject="other",
            issuer="https://other.example",
            tenant_id="other_tenant",
        )

        # Private read + citations recorded
        read_tool = ReadKnowledgeDocTool(bot.id, rag_mgr=rag)
        with citation_collector_scope() as collected:
            out_p = read_tool.forward(p_doc["id"], kb_scope="private", start_chunk=0, max_chunks=4)
            assert "private_sop.md" in out_p
            assert "DELTA_99" in out_p
            assert len(collected) >= 1

        # SearchKnowledgeTool includes doc_id / kb_id hints
        search_out = SearchKnowledgeTool(bot.id, rag_mgr=rag).forward("OMEGA_77")
        assert s_doc["id"] in search_out
        assert kb_linked["kb_id"] in search_out

        # Linked shared KB read works
        out_s = read_tool.forward(s_doc["id"], kb_scope="shared", kb_id=kb_linked["kb_id"])
        assert "OMEGA_77" in out_s

        # Security denials
        assert "无权读取" in read_tool.forward(u_doc["id"], kb_scope="shared", kb_id=kb_unlinked["kb_id"])
        assert "无权读取" in read_tool.forward(o_doc["id"], kb_scope="shared", kb_id=kb_other_tenant["kb_id"])

        tool_no_priv = ReadKnowledgeDocTool(bot.id, rag_mgr=rag, include_private_kb=False)
        assert "关闭私有知识库" in tool_no_priv.forward(p_doc["id"], kb_scope="private")

        tool_pub_blocked = ReadKnowledgeDocTool(bot.id, rag_mgr=rag, allow_private_knowledge=False)
        assert "不提供企业私有知识库读取" in tool_pub_blocked.forward(p_doc["id"], kb_scope="private")

        # Dynamic session override grants kb_unlinked and blocks kb_linked
        tool_dyn = ReadKnowledgeDocTool(bot.id, rag_mgr=rag, selected_shared_kb_ids=[kb_unlinked["kb_id"]])
        assert "禁止越权读取" in tool_dyn.forward(u_doc["id"], kb_scope="shared", kb_id=kb_unlinked["kb_id"])
        assert "无权读取" in tool_dyn.forward(s_doc["id"], kb_scope="shared", kb_id=kb_linked["kb_id"])
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


# ---------------------------------------------------------------------------
# W4 & W5: Shared KB async indexing, retry, reconcile & stale vector warnings
# ---------------------------------------------------------------------------


def _setup_app(monkeypatch, tmp_path: Path):
    db_file = tmp_path / "rag_p0.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    import app as app_module

    manager = BotManager(data_dir=str(tmp_path / "data"))
    rag = RagManager(data_root=manager.bots_dir)
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "rag_manager", rag)
    return app_module, manager, rag


def test_shared_kb_async_upload_retry_race_and_reconcile(tmp_path: Path, monkeypatch):
    app_module, _manager, rag = _setup_app(monkeypatch, tmp_path)
    client = TestClient(app_module.app)

    kb_resp = client.post("/api/agent/knowledge-bases", json={"name": "异步共享库"})
    assert kb_resp.status_code == 200
    kb_id = kb_resp.json()["knowledge_base"]["kb_id"]

    # Legacy binary Excel (.xls) rejected cleanly with 422
    xls_resp = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("sheet.xls", b"legacy-xls-dummy", "application/octet-stream")},
    )
    assert xls_resp.status_code == 422

    # Explicit async upload completes & becomes searchable
    up = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        params={"async_index": "true"},
        files={"file": ("ops.md", b"# Ops\nrestart_shared_node_77 now.", "text/markdown")},
    )
    assert up.status_code == 200
    assert up.json()["async_indexing"] is True
    doc_id = up.json()["doc"]["id"]
    assert up.json()["doc"]["index_status"] == "indexing"

    rag.wait_for_indexing(doc_id, timeout=5.0)
    docs = client.get(f"/api/agent/knowledge-bases/{kb_id}/docs").json()["docs"]
    matched = next(d for d in docs if d["id"] == doc_id)
    assert matched["index_status"] == "ready"
    assert matched["enabled"] is True
    assert client.post(f"/api/agent/knowledge-bases/{kb_id}/search", json={"query": "restart_shared_node_77"}).json()["count"] >= 1

    # Corrupt PDF auto-async fails cleanly -> toggle 409 -> retry recovers
    bad_pdf = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("broken.pdf", b"%PDF-broken-content", "application/pdf")},
    )
    assert bad_pdf.status_code == 200
    assert bad_pdf.json()["async_indexing"] is True
    pdf_id = bad_pdf.json()["doc"]["id"]
    rag.wait_for_indexing(pdf_id, timeout=5.0)

    docs_after_fail = client.get(f"/api/agent/knowledge-bases/{kb_id}/docs").json()["docs"]
    failed_doc = next(d for d in docs_after_fail if d["id"] == pdf_id)
    assert failed_doc["index_status"] == "failed"
    assert client.put(f"/api/agent/knowledge-bases/{kb_id}/docs/{pdf_id}", json={"enabled": True}).status_code == 409

    monkeypatch.setattr(rag, "extract_text_from_bytes", lambda _n, _c: "# Recovered\nshared_recovered_token_88")
    retry_resp = client.post(f"/api/agent/knowledge-bases/{kb_id}/docs/{pdf_id}/retry")
    assert retry_resp.status_code == 200
    assert retry_resp.json()["doc"]["index_status"] == "indexing"
    rag.wait_for_indexing(pdf_id, timeout=5.0)
    assert client.post(f"/api/agent/knowledge-bases/{kb_id}/search", json={"query": "shared_recovered_token_88"}).json()["count"] >= 1

    # Delete during indexing does NOT resurrect
    entered = threading.Event()
    release = threading.Event()

    def _slow(_n, _c):
        entered.set()
        release.wait(timeout=3.0)
        return "should never resurrect"

    monkeypatch.setattr(rag, "extract_text_from_bytes", _slow)
    race_up = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        params={"async_index": "true"},
        files={"file": ("race.txt", b"hello", "text/plain")},
    )
    race_id = race_up.json()["doc"]["id"]
    assert entered.wait(timeout=3.0)
    assert client.delete(f"/api/agent/knowledge-bases/{kb_id}/docs/{race_id}").status_code == 200
    release.set()
    rag.wait_for_indexing(race_id, timeout=5.0)
    assert all(d["id"] != race_id for d in client.get(f"/api/agent/knowledge-bases/{kb_id}/docs").json()["docs"])

    # Startup reconciliation marks stuck shared KB INDEXING row as FAILED
    monkeypatch.setattr(rag, "extract_text_from_bytes", lambda _n, b: b.decode("utf-8"))
    shared = SharedKnowledgeService(rag)
    stuck_doc = shared.enqueue_document(kb_id, "stuck.txt", b"stuck", owner_subject="local")
    rag.wait_for_indexing(stuck_doc["id"], timeout=5.0)
    from core.persistence import open_database

    conn = open_database(str(rag.database_path))
    try:
        conn.execute("UPDATE shared_kb_documents SET status='INDEXING' WHERE document_id=?", (stuck_doc["id"],))
        conn.commit()
    finally:
        conn.close()
    assert rag.metadata_store.reconcile_orphaned_rag_indexing(min_age_seconds=0.0) >= 1
    reconciled_docs = client.get(f"/api/agent/knowledge-bases/{kb_id}/docs").json()["docs"]
    stuck_after = next(d for d in reconciled_docs if d["id"] == stuck_doc["id"])
    assert stuck_after["index_status"] == "failed"


def test_embedding_model_mismatch_warnings_and_clear_on_reindex(tmp_path: Path, monkeypatch):
    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("stale_vec_bot", "向量失配测试")
    rag._http_client = _StubRerankClient(lambda _i, _d: 0.8)

    state = {"model": "emb-model-v1", "enabled": True}
    rag._rag_config_resolver = lambda: (
        {
            "enabled": state["enabled"],
            "model_name": state["model"],
            "base_url": "https://api.example.com/v1",
            "api_key": "k",
        },
        {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
    )
    monkeypatch.setattr(
        "core.agent.rag_embeddings.resolve_rag_runtime_configs",
        lambda *_a, **_kw: rag._rag_config_resolver(),
    )

    client = TestClient(app_module.app)
    rag.add_document(bot.id, "vec_doc.md", "# 向量测试\n内容包含 vec_alpha_key。".encode("utf-8"))

    # Matching model -> zero stale docs, zero warnings
    docs_ok = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()
    assert docs_ok["retrieval_status"]["stale_vector_docs_count"] == 0
    search_ok = client.post(f"/api/agent/bots/{bot.id}/knowledge/search", json={"query": "vec_alpha_key"}).json()
    assert search_ok["warnings"] == []

    # Shared KB with matching model -> zero stale docs
    kb = client.post("/api/agent/knowledge-bases", json={"name": "向量共享库"}).json()["knowledge_base"]
    client.post(
        f"/api/agent/knowledge-bases/{kb['kb_id']}/upload",
        files={"file": ("shared_vec.md", "# 共享向量\nshared_vec_beta。".encode("utf-8"), "text/markdown")},
    )
    assert client.get("/api/agent/knowledge-bases").json()["knowledge_bases"][0]["stale_vector_docs_count"] == 0

    # Switch active embedding model -> stale_vector_docs_count > 0 & warnings populated
    state["model"] = "emb-model-v2"
    docs_stale = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()
    assert docs_stale["retrieval_status"]["stale_vector_docs_count"] == 1
    search_stale = client.post(f"/api/agent/bots/{bot.id}/knowledge/search", json={"query": "vec_alpha_key"}).json()
    assert len(search_stale["warnings"]) >= 1
    assert "emb-model-v2" in search_stale["warnings"][0]

    assert client.get("/api/agent/knowledge-bases").json()["knowledge_bases"][0]["stale_vector_docs_count"] == 1
    shared_search_stale = client.post(
        f"/api/agent/knowledge-bases/{kb['kb_id']}/search",
        json={"query": "shared_vec_beta"},
    ).json()
    assert len(shared_search_stale["warnings"]) >= 1

    # Reindex clears stale count & warnings
    assert client.post(f"/api/agent/bots/{bot.id}/knowledge/reindex").status_code == 200
    assert client.post(f"/api/agent/knowledge-bases/{kb['kb_id']}/reindex").status_code == 200
    assert client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()["retrieval_status"]["stale_vector_docs_count"] == 0
    assert client.get("/api/agent/knowledge-bases").json()["knowledge_bases"][0]["stale_vector_docs_count"] == 0
    assert client.post(f"/api/agent/bots/{bot.id}/knowledge/search", json={"query": "vec_alpha_key"}).json()["warnings"] == []


def test_batch_reparse_private_and_shared_kbs(monkeypatch, tmp_path: Path):
    import os

    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("reparse_bot", "Reparse Bot", avatar="🤖", description="d", base_prompt="p", service_scope="all")
    client = TestClient(app_module.app)

    # --- Private KB ---
    d1 = rag.add_document(bot.id, "p1.md", "# 私有1\n内容 ALPHA_P1。\n".encode("utf-8"))
    d2 = rag.add_document(bot.id, "p2.md", "# 私有2\n内容 BETA_P2。\n".encode("utf-8"))
    d_idx = rag.add_document(bot.id, "p_idx.md", "# 索引中\n内容 GAMMA。\n".encode("utf-8"))

    # Mark d_idx as indexing so batch reparse skips it
    scope = rag._metadata_scope(bot.id)
    idx_meta = rag.metadata_store.get_rag_document(bot.id, d_idx["id"], **scope)
    idx_meta["index_status"] = "indexing"
    idx_meta["status"] = "INDEXING"
    idx_chunks = [
        c for c in rag.metadata_store.list_rag_chunks(bot.id, enabled_only=False, **scope)
        if c.get("doc_id") == d_idx["id"]
    ]
    rag.metadata_store.replace_rag_document(
        bot_id=bot.id,
        document=idx_meta,
        chunks=idx_chunks,
        blob_uri=idx_meta.get("blob_uri") or "",
        **scope,
    )

    # Remove d2's original file to trigger isolated per-doc failure
    d2_path = rag._safe_document_file_path(bot.id, d2["stored_name"])
    assert d2_path and os.path.isfile(d2_path)
    os.remove(d2_path)

    # Subset reparse (only p1 + p2)
    r_sub = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/reparse-all",
        json={"doc_ids": [d1["id"], d2["id"], d1["id"]]},
    )
    assert r_sub.status_code == 200
    body_sub = r_sub.json()
    assert body_sub["success"] is True
    assert body_sub["total_docs"] == 2
    assert body_sub["reparsed_docs"] == 1
    assert body_sub["skipped_docs"] == 0
    assert len(body_sub["failed_docs"]) == 1
    assert body_sub["failed_docs"][0]["doc_id"] == d2["id"]
    assert body_sub["reparsed_chunks"] >= 1

    # Full reparse (no body): p1 reparsed, p2 failed, p_idx skipped
    r_full = client.post(f"/api/agent/bots/{bot.id}/knowledge/reparse-all")
    assert r_full.status_code == 200
    body_full = r_full.json()
    assert body_full["total_docs"] == 3
    assert body_full["reparsed_docs"] == 1
    assert body_full["skipped_docs"] == 1
    assert len(body_full["failed_docs"]) == 1
    assert body_full["failed_docs"][0]["doc_id"] == d2["id"]

    # --- Shared KB ---
    assert client.post("/api/agent/knowledge-bases/nonexistent-kb/reparse-all").status_code == 404

    kb = client.post("/api/agent/knowledge-bases", json={"name": "批量重解析共享库"}).json()["knowledge_base"]
    kb_id = kb["kb_id"]
    s1 = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("s1.md", "# 共享1\nSHARED_ONE。\n".encode("utf-8"), "text/markdown")},
    ).json()["doc"]
    s2 = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("s2.md", "# 共享2\nSHARED_TWO。\n".encode("utf-8"), "text/markdown")},
    ).json()["doc"]
    s_svc = SharedKnowledgeService(rag)
    s2_fp = s_svc.get_document_file_path(kb_id, s2["id"])
    assert s2_fp is not None
    os.remove(s2_fp[0])

    # Shared subset reparse
    sr_sub = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/reparse-all",
        json={"doc_ids": [s1["id"]]},
    )
    assert sr_sub.status_code == 200
    assert sr_sub.json()["reparsed_docs"] == 1
    assert sr_sub.json()["failed_docs"] == []

    # Shared full reparse: s1 succeeds, s2 fails gracefully (missing file returns None -> skipped)
    sr_full = client.post(f"/api/agent/knowledge-bases/{kb_id}/reparse-all")
    assert sr_full.status_code == 200
    s_body = sr_full.json()
    assert s_body["success"] is True
    assert s_body["total_docs"] == 2
    assert s_body["reparsed_docs"] == 1
    assert s_body["skipped_docs"] + len(s_body["failed_docs"]) == 1


def test_record_citations_preserves_source_metadata_for_private_and_shared(tmp_path: Path):
    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    shared = SharedKnowledgeService(rag)

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot = manager.create_bot("cite_meta_bot", "Cite Bot", avatar="🤖", description="d", base_prompt="p", service_scope="all")
        p_doc = rag.add_document(
            bot.id,
            "priv_meta.md",
            "# 私有标题\n独特关键字 PRIV_KEY_71。\n".encode("utf-8"),
        )
        kb = shared.create_kb("共享元数据库", owner_subject="local")
        s_doc = shared.add_document(
            kb["kb_id"],
            "shared_meta.md",
            "# 共享标题\n独特关键字 SHARE_KEY_82。\n".encode("utf-8"),
            owner_subject="local",
        )
        shared.link_kb_to_bot(bot.id, kb["kb_id"], issuer="", tenant_id="", owner_subject="")

        search_tool = SearchKnowledgeTool(bot.id, rag_mgr=rag)
        with citation_collector_scope() as collected:
            search_tool.forward("PRIV_KEY_71")
            search_tool.forward("SHARE_KEY_82")
        by_doc = {c["doc_name"]: c for c in collected}
        assert by_doc["priv_meta.md"]["doc_id"] == p_doc["id"]
        assert by_doc["priv_meta.md"]["kb_scope"] == "private"
        assert by_doc["priv_meta.md"]["kb_name"] == "私有知识库"
        assert by_doc["shared_meta.md"]["doc_id"] == s_doc["id"]
        assert by_doc["shared_meta.md"]["kb_scope"] == "shared"
        assert by_doc["shared_meta.md"]["kb_id"] == kb["kb_id"]
        assert by_doc["shared_meta.md"]["kb_name"] == "共享元数据库"

        read_tool = ReadKnowledgeDocTool(bot.id, rag_mgr=rag)
        with citation_collector_scope() as read_collected:
            read_tool.forward(p_doc["id"], kb_scope="private")
            read_tool.forward(s_doc["id"], kb_scope="shared", kb_id=kb["kb_id"])
        r_by_doc = {c["doc_name"]: c for c in read_collected}
        assert r_by_doc["priv_meta.md"]["doc_id"] == p_doc["id"]
        assert r_by_doc["priv_meta.md"]["kb_scope"] == "private"
        assert r_by_doc["shared_meta.md"]["doc_id"] == s_doc["id"]
        assert r_by_doc["shared_meta.md"]["kb_scope"] == "shared"
        assert r_by_doc["shared_meta.md"]["kb_id"] == kb["kb_id"]
        assert r_by_doc["shared_meta.md"]["kb_name"] == "共享元数据库"
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)
