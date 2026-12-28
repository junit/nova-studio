"""Tests for Tier-2 RAG upgrades: PG index, citation audit, chunker preview, FAQ direct hit, section expansion."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
from fastapi.testclient import TestClient

from apis import agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.citation_guard import audit_answer_citations, extract_inline_citations
from core.agent.rag_manager import RagManager, tokenize
from core.agent.rag_pg_index import RagPgIndex, build_pg_tsquery, clean_pg_lexemes, format_pgvector_literal
from core.agent.shared_kb import SharedKnowledgeService
from core.agent.tools import SearchKnowledgeTool
from core.auth import AuthScope, runtime_auth_scope, runtime_user_id


def _setup_app(monkeypatch, tmp_path: Path):
    import app as app_module
    import core.agent.bot_manager as bot_module
    import core.auth as auth

    db_file = tmp_path / "tier2.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    manager = BotManager(data_dir=str(tmp_path / "data"))
    rag = RagManager(data_root=manager.bots_dir, database_url=str(db_file))
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "rag_manager", rag)
    return app_module, manager, rag


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakePgConn:
    """Minimal fake PostgreSQL connection exercising RagPgIndex SQL paths."""

    def __init__(self, *, has_pgvector: bool):
        self.has_pgvector = has_pgvector
        self.scope_state: dict[str, str] = {}
        self.doc_state: dict[tuple[str, str], str] = {}
        self.executed: list[tuple[str, tuple]] = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql: str, params=()):
        norm = " ".join(sql.split())
        self.executed.append((norm, tuple(params)))
        if "FROM pg_extension" in norm:
            return _FakeResult([(1,)] if self.has_pgvector else [])
        if norm.startswith("SELECT fingerprint FROM rag_pg_scope_state"):
            fp = self.scope_state.get(params[0])
            return _FakeResult([(fp,)] if fp is not None else [])
        if norm.startswith("SELECT doc_key, doc_fp FROM rag_pg_doc_state"):
            sk = params[0]
            return _FakeResult([(dk, fp) for (s, dk), fp in self.doc_state.items() if s == sk])
        if norm.startswith("DELETE FROM rag_pg_doc_state"):
            sk = params[0]
            for dk in params[1:]:
                self.doc_state.pop((sk, dk), None)
            return _FakeResult([])
        if norm.startswith("INSERT INTO rag_pg_doc_state"):
            sk, dk, fp = params
            self.doc_state[(sk, dk)] = fp
            return _FakeResult([])
        if norm.startswith("INSERT INTO rag_pg_scope_state"):
            sk, fp, _ts = params
            self.scope_state[sk] = fp
            return _FakeResult([])
        if "FROM rag_pg_chunks_idx" in norm and norm.startswith("SELECT chunk_key"):
            return _FakeResult([("p|dk1|0", 0.42)])
        if "FROM rag_pg_vectors" in norm and norm.startswith("SELECT chunk_key"):
            return _FakeResult([("p|dk1|0", 0.91), ("p|dk2|1", 0.05)])
        return _FakeResult([])

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_pg_index_tsquery_incremental_sync_and_pgvector_fallback():
    tsq = build_pg_tsquery(["HTTP-502", "it's", "a&b|c!", "http-502", "  "])
    assert "'http-502'" in tsq
    assert "'its'" in tsq
    assert "'abc'" in tsq
    assert tsq.count("'http-502'") == 1
    assert build_pg_tsquery([]) == ""
    assert clean_pg_lexemes("HTTP-502 云直播 ''  http-502") == ["http-502", "云直播"]

    vec = np.array([0.1, 0.25, -0.5], dtype=np.float32)
    assert format_pgvector_literal(vec) == "[0.1,0.25,-0.5]"

    idx = RagPgIndex()
    dsn = "postgresql://user:pass@localhost:5432/testdb"
    assert idx.is_enabled_for(dsn) is True
    assert idx.is_enabled_for("/tmp/local.sqlite3") is False

    # Case 1: pgvector enabled
    conn = _FakePgConn(has_pgvector=True)
    assert idx.ensure_tables(conn, dsn) is True
    assert idx.has_pgvector(dsn) is True

    loaded: list[list[str]] = []

    def _loader(changed: list[str]):
        loaded.append(list(changed))
        return [(f"p|{dk}|0", dk, "title", "body", "bge-m3", vec) for dk in changed]

    r0 = idx.sync_scope_incremental(conn, dsn, "sk1", "fp0", lambda: {"d1": "v1", "d2": "v1"}, _loader)
    assert r0 == {"rebuilt_docs": 2, "removed_docs": 0}
    assert len(loaded[-1]) == 2
    assert any("array_to_tsvector(?::text[])" in s for s, _ in conn.executed)
    assert any("INSERT INTO rag_pg_vectors" in s for s, _ in conn.executed)

    # Cache hit skips loader & doc fps callable
    r_hit = idx.sync_scope_incremental(
        conn,
        dsn,
        "sk1",
        "fp0",
        lambda: (_ for _ in ()).throw(AssertionError("should not be queried")),
        _loader,
    )
    assert r_hit == {"rebuilt_docs": 0, "removed_docs": 0}

    # Change 1 doc + delete 1 doc
    r1 = idx.sync_scope_incremental(conn, dsn, "sk1", "fp1", lambda: {"d2": "v2"}, _loader)
    assert r1 == {"rebuilt_docs": 1, "removed_docs": 1}
    assert loaded[-1] == ["d2"]

    lex_hits = idx.search_scopes(conn, dsn, ["sk1"], ["推流", "卡顿"], limit=10)
    assert lex_hits == [("p|dk1|0", 0.42)]
    assert any("ts_rank(" in s and "ts_rank_cd(" not in s for s, _ in conn.executed)

    vec_hits = idx.search_vectors_pgvector(conn, dsn, ["sk1"], "bge-m3", vec, limit=10, min_sim=0.15)
    assert vec_hits == [("p|dk1|0", 0.91)]

    # Case 2: pgvector absent -> search_vectors_pgvector returns None (caller uses cache)
    idx_no_vec = RagPgIndex()
    dsn_no_vec = "postgresql://user:pass@localhost:5432/novec"
    conn_no_vec = _FakePgConn(has_pgvector=False)
    assert idx_no_vec.ensure_tables(conn_no_vec, dsn_no_vec) is False
    assert idx_no_vec.search_vectors_pgvector(conn_no_vec, dsn_no_vec, ["sk1"], "bge-m3", vec) is None


def test_citation_audit_verifies_valid_and_flags_hallucinated_refs():
    collected = [
        {
            "citation": "[ops.md#2]",
            "doc_name": "ops.md",
            "chunk_index": 2,
            "kb_scope": "private",
            "kb_name": "私有知识库",
            "expanded_range": [1, 3],
        },
        {
            "citation": "[共享库:安全规范/sec.md#0]",
            "doc_name": "sec.md",
            "chunk_index": 0,
            "kb_scope": "shared",
            "kb_name": "安全规范",
        },
    ]
    answer = (
        "请参考 [ops.md#2] 与相邻段 [ops.md#3]，以及 [共享库:安全规范/sec.md#0]。"
        "另见编造引用 [fake.md#99] 和越界段 [ops.md#8]。"
    )
    refs = extract_inline_citations(answer)
    assert refs == ["[ops.md#2]", "[ops.md#3]", "[共享库:安全规范/sec.md#0]", "[fake.md#99]", "[ops.md#8]"]

    enriched, audit = audit_answer_citations(answer, collected)
    assert audit == {
        "referenced_count": 5,
        "verified_count": 3,
        "unverified_count": 2,
        "unverified_refs": ["[fake.md#99]", "[ops.md#8]"],
    }
    assert enriched[0]["verified_in_answer"] is True
    assert enriched[1]["verified_in_answer"] is True

    # Fail-closed when zero citations were retrieved
    e_empty, a_empty = audit_answer_citations("据 [ghost.md#0] 所述", [])
    assert e_empty == []
    assert a_empty == {
        "referenced_count": 1,
        "verified_count": 0,
        "unverified_count": 1,
        "unverified_refs": ["[ghost.md#0]"],
    }


def test_chunker_preview_endpoint(monkeypatch, tmp_path: Path):
    app_module, _manager, _rag = _setup_app(monkeypatch, tmp_path)
    client = TestClient(app_module.app)

    md = (
        "# 架构说明\n\n"
        + ("服务采用异步事件驱动模型。\n" * 12)
        + "\n## 代码示例\n\n"
        + "```python\ndef hello():\n    return 'ok'\n```\n\n"
        + "## 指标表格\n\n"
        + "| 指标 | 阈值 |\n| --- | --- |\n| 延迟 | <100ms |\n"
    )
    res = client.post(
        "/api/agent/knowledge/chunker/preview",
        json={"content": md, "filename": "arch.md", "chunk_size": 250, "chunk_overlap_lines": 1, "kb_type": "document"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["total_chunks"] >= 2
    assert data["avg_chars"] > 0
    assert data["max_chars"] >= data["avg_chars"]
    assert data["truncated"] is False
    assert any(c["has_code_block"] for c in data["chunks"])
    assert any(c["has_table"] for c in data["chunks"])

    # FAQ mode keeps larger single block (chunk_size=2000)
    faq_res = client.post(
        "/api/agent/knowledge/chunker/preview",
        json={"content": md, "filename": "faq.md", "chunk_size": 200, "kb_type": "faq"},
    )
    assert faq_res.status_code == 200
    assert faq_res.json()["total_chunks"] <= data["total_chunks"]


def test_faq_direct_hit_and_same_section_parent_completion(tmp_path: Path):
    rag = RagManager(data_root=str(tmp_path / "bots"), database_url=str(tmp_path / "t2.sqlite3"))

    # 1. FAQ exact question & similar-question direct hit
    faq_content = (
        "问题：如何申请只读数据库账号？\n"
        "相似问：\n"
        "- 怎么开通只读 DB 权限\n"
        "答案：请在 OA 工单系统提交「数据库只读权限申请」，经直属主管审批后自动下发。\n"
    )
    faq_chunk = {
        "chunk_id": "faq_c0",
        "doc_id": "faq_1",
        "doc_name": "权限FAQ.md",
        "index": 0,
        "title": "权限FAQ",
        "content": faq_content,
        "source_type": "faq",
        "tokens": tokenize(faq_content),
        "enabled": True,
    }
    hits_exact = rag._score_chunks([faq_chunk], "如何申请只读数据库账号", top_k=1)
    assert len(hits_exact) == 1 and hits_exact[0].get("faq_direct_hit") is True

    hits_sim = rag._score_chunks([faq_chunk], "怎么开通只读 DB 权限", top_k=1)
    assert len(hits_sim) == 1 and hits_sim[0].get("faq_direct_hit") is True

    fake_rag = MagicMock()
    fake_rag.search.return_value = hits_exact
    tool_out = SearchKnowledgeTool("b1", rag_mgr=fake_rag).forward("如何申请只读数据库账号")
    assert "FAQ 高置信标准答案" in tool_out

    # 2. Same-section parent completion (> 350 chars chunk still merges same-title neighbor, NOT diff-title neighbor)
    p0_text = "回滚前置检查：确认发布单号与当前 Pod 镜像标签。" + ("详" * 340)
    p1_text = "核心回滚指令：SECTION_KEY_99 执行 kubectl rollout undo。" + ("细" * 360)
    p2_text = "不同章节：监控告警阈值调整流程。" + ("注" * 340)
    sec_chunks = [
        {
            "chunk_id": "s_c0",
            "doc_id": "doc_s",
            "doc_name": "deploy.md",
            "index": 0,
            "title": "部署指南 > 回滚步骤",
            "content": p0_text,
            "tokens": tokenize(p0_text),
            "enabled": True,
        },
        {
            "chunk_id": "s_c1",
            "doc_id": "doc_s",
            "doc_name": "deploy.md",
            "index": 1,
            "title": "部署指南 > 回滚步骤",
            "content": p1_text,
            "tokens": tokenize(p1_text),
            "enabled": True,
        },
        {
            "chunk_id": "s_c2",
            "doc_id": "doc_s",
            "doc_name": "deploy.md",
            "index": 2,
            "title": "部署指南 > 监控配置",
            "content": p2_text,
            "tokens": tokenize(p2_text),
            "enabled": True,
        },
    ]
    sec_hits = rag._score_chunks(sec_chunks, "SECTION_KEY_99", top_k=1)
    assert len(sec_hits) == 1
    assert "回滚前置检查" in sec_hits[0]["content"]
    assert "不同章节：监控告警阈值调整流程" not in sec_hits[0]["content"]
    assert sec_hits[0].get("expanded_range") == [0, 1]


def test_shared_kb_limits_enforced_in_agent_federated_search(monkeypatch, tmp_path: Path):
    _app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    shared = SharedKnowledgeService(rag)

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot = manager.create_bot("fed_bot", "Fed Bot", avatar="🤖", description="d", base_prompt="p")
        p_doc = rag.add_document(
            bot.id,
            "priv_guide.md",
            "# 私有排障\n遇到 FEDKEY_999 先查网关日志。\n".encode("utf-8"),
        )
        # Add unrelated docs so FEDKEY_999 has realistic BM25 IDF > 0.05
        for i in range(4):
            rag.add_document(bot.id, f"other_{i}.md", f"# 无关文档{i}\n常规监控指标与巡检记录 {i}。\n".encode("utf-8"))
        # KB A: caps contribution at 1 hit even though 2 docs match
        kb_a = shared.create_kb("共享库A", retrieval_top_k=1, retrieval_min_score=0.05, owner_subject="local")
        shared.add_document(kb_a["kb_id"], "a1.md", "# A1\nFEDKEY_999 第一条规则。\n".encode("utf-8"), owner_subject="local")
        shared.add_document(kb_a["kb_id"], "a2.md", "# A2\nFEDKEY_999 第二条规则。\n".encode("utf-8"), owner_subject="local")
        shared.link_kb_to_bot(bot.id, kb_a["kb_id"], issuer="", tenant_id="", owner_subject="")

        # KB B: high min_score (0.95) filters out moderate match
        kb_b = shared.create_kb("共享库B", retrieval_top_k=4, retrieval_min_score=0.95, owner_subject="local")
        shared.add_document(kb_b["kb_id"], "b1.md", "# B1\nFEDKEY_999 低权重备选。\n".encode("utf-8"), owner_subject="local")
        shared.link_kb_to_bot(bot.id, kb_b["kb_id"], issuer="", tenant_id="", owner_subject="")

        results = rag.search(bot.id, "FEDKEY_999", top_k=4)
        kb_a_hits = [r for r in results if r.get("kb_id") == kb_a["kb_id"]]
        kb_b_hits = [r for r in results if r.get("kb_id") == kb_b["kb_id"]]
        priv_hits = [r for r in results if r.get("doc_id") == p_doc["id"]]

        assert len(kb_a_hits) == 1
        assert len(kb_b_hits) == 0
        assert len(priv_hits) == 1
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)
