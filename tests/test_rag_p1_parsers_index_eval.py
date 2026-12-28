"""P1 RAG upgrade tests: multi-format parsers, SQLite FTS5 + vector matrix cache, and offline RAG evals."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from apis import agent_dependencies
from core import auth
from core.agent import bot_manager as bot_module
from core.agent.bot_manager import BotManager
from core.agent.rag_index import rag_fts_index, rag_vector_cache
from core.agent.rag_manager import RagManager
from core.agent.rag_parsers import (
    extract_html_text,
    extract_image_text,
    extract_pdf_text,
    extract_pptx_text,
    extract_xlsx_text,
)
from core.agent.shared_kb import SharedKnowledgeService
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id
from evals.rag_eval import run_rag_evals


def _build_xlsx_bytes(sheets: dict[str, list[list[Any]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        ws.title = name
        first = False
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _build_pptx_bytes() -> bytes:
    buf = io.BytesIO()
    slide1_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
           xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
      <p:cSld>
        <p:spTree>
          <p:sp>
            <p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>
            <p:txBody><a:p><a:r><a:t>故障复盘总结</a:t></a:r></a:p></p:txBody>
          </p:sp>
          <p:sp>
            <p:nvSpPr><p:nvPr/></p:nvSpPr>
            <p:txBody><a:p><a:r><a:t>根因：网关连接池耗尽导致 502 激增。</a:t></a:r></a:p></p:txBody>
          </p:sp>
          <p:graphicFrame>
            <a:graphic><a:graphicData>
              <a:tbl>
                <a:tr>
                  <a:tc><a:txBody><a:p><a:r><a:t>指标</a:t></a:r></a:p></a:txBody></a:tc>
                  <a:tc><a:txBody><a:p><a:r><a:t>峰值</a:t></a:r></a:p></a:txBody></a:tc>
                </a:tr>
                <a:tr>
                  <a:tc><a:txBody><a:p><a:r><a:t>错误率</a:t></a:r></a:p></a:txBody></a:tc>
                  <a:tc><a:txBody><a:p><a:r><a:t>12.5%</a:t></a:r></a:p></a:txBody></a:tc>
                </a:tr>
              </a:tbl>
            </a:graphicData></a:graphic>
          </p:graphicFrame>
        </p:spTree>
      </p:cSld>
    </p:sld>"""
    slide1_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>
    </Relationships>"""
    notes1_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
             xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
      <p:cSld><p:spTree>
        <p:sp>
          <p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>
          <p:txBody><a:p><a:r><a:t>后续计划在本周五完成扩容。</a:t></a:r></a:p></p:txBody>
        </p:sp>
      </p:spTree></p:cSld>
    </p:notes>"""
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ppt/slides/slide1.xml", slide1_xml)
        zf.writestr("ppt/slides/_rels/slide1.xml.rels", slide1_rels)
        zf.writestr("ppt/notesSlides/notesSlide1.xml", notes1_xml)
    return buf.getvalue()


def _build_scanned_pdf_bytes() -> bytes:
    """Create a minimal single-page PDF containing an embedded PNG image and no text layer."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    img = Image.new("RGB", (200, 100), color=(255, 255, 255))
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_buf.seek(0)

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=(300, 200))
    c.drawImage(ImageReader(img_buf), 10, 10, width=200, height=100)
    c.showPage()
    c.save()
    return pdf_buf.getvalue()


def _setup_app(monkeypatch, tmp_path: Path):
    db_file = tmp_path / "rag_p1.sqlite3"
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


# ---------------------------------------------------------------------------
# P1-A: Multi-format parsers & HTTP upload integration
# ---------------------------------------------------------------------------


def test_xlsx_pptx_html_image_and_scanned_pdf_parsers():
    # XLSX multi-sheet + truncation hint
    rows_big = [["id", "note|pipe"]] + [[i, f"row_{i}"] for i in range(15)]
    xlsx_bytes = _build_xlsx_bytes({"错误码": [["code", "desc"], [10007, "签名失败"]], "超长表": rows_big})
    xlsx_text = extract_xlsx_text(xlsx_bytes, max_rows_per_sheet=5)
    assert "## Sheet: 错误码" in xlsx_text
    assert "| 10007 | 签名失败 |" in xlsx_text
    assert "note\\|pipe" in xlsx_text
    assert "query_table" in xlsx_text

    # Corrupt zip rejected
    with pytest.raises(ValueError):
        extract_xlsx_text(b"not-a-valid-zip")

    # PPTX title, body, table, speaker notes
    pptx_text = extract_pptx_text(_build_pptx_bytes())
    assert "## Slide 1: 故障复盘总结" in pptx_text
    assert "网关连接池耗尽" in pptx_text
    assert "| 错误率 | 12.5% |" in pptx_text
    assert "本周五完成扩容" in pptx_text

    # HTML strips nav/script chrome
    html = (
        b"<html><head><title>API Guide</title><script>alert(1)</script></head>"
        b"<body><nav>Home | Login</nav><main><h1>Core Spec</h1><p>Use Bearer token.</p></main></body></html>"
    )
    html_text = extract_html_text(html)
    assert "Core Spec" in html_text
    assert "Use Bearer token." in html_text
    assert "alert(1)" not in html_text

    # Image extraction with OCR + VLM and failure when empty
    img_buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(10, 20, 30)).save(img_buf, format="PNG")
    img_bytes = img_buf.getvalue()
    img_text = extract_image_text(
        "arch.png",
        img_bytes,
        ocr_fn=lambda _p: "OCR_TEXT_ALPHA",
        vlm_describer=lambda _b, _m, _n: "架构图显示双网关拓扑",
    )
    assert "OCR_TEXT_ALPHA" in img_text
    assert "双网关拓扑" in img_text

    with pytest.raises(ValueError, match="未能从图片中提取到有效文字"):
        extract_image_text(
            "blank.png",
            img_bytes,
            ocr_fn=lambda _p: None,
            vlm_describer=lambda _b, _m, _n: None,
        )

    # Scanned PDF per-page OCR fallback
    scanned_pdf = _build_scanned_pdf_bytes()
    pdf_text = extract_pdf_text(
        scanned_pdf,
        ocr_fn=lambda _p: "SCANNED_TOKEN_9527",
        vlm_describer=lambda _b, _m, _n: None,
    )
    assert "扫描识别" in pdf_text
    assert "SCANNED_TOKEN_9527" in pdf_text


def test_http_upload_accepts_xlsx_and_rejects_legacy_office(tmp_path: Path, monkeypatch):
    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("p1_upload_bot", "P1上传测试")
    client = TestClient(app_module.app)

    xlsx_bytes = _build_xlsx_bytes({"配置项": [["key", "value"], ["max_conn_pool", "512"]]})

    # Private KB upload accepts .xlsx (async by default for heavy extensions)
    r_priv = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/upload",
        files={"file": ("params.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_priv.status_code == 200, r_priv.text
    assert r_priv.json()["async_indexing"] is True
    rag.wait_for_indexing(r_priv.json()["doc"]["id"], timeout=5.0)
    assert client.post(f"/api/agent/bots/{bot.id}/knowledge/search", json={"query": "max_conn_pool"}).json()["count"] >= 1

    # Shared KB upload accepts .xlsx
    kb_id = client.post("/api/agent/knowledge-bases", json={"name": "P1共享库"}).json()["knowledge_base"]["kb_id"]
    r_sh = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("shared.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_sh.status_code == 200, r_sh.text
    rag.wait_for_indexing(r_sh.json()["doc"]["id"], timeout=5.0)
    assert client.post(f"/api/agent/knowledge-bases/{kb_id}/search", json={"query": "max_conn_pool"}).json()["count"] >= 1

    # Legacy binary formats rejected with clear 422
    for name, expected in (("old.xls", ".xlsx"), ("old.doc", ".docx"), ("old.ppt", ".pptx")):
        res = client.post(
            f"/api/agent/bots/{bot.id}/knowledge/upload",
            files={"file": (name, b"legacy", "application/octet-stream")},
        )
        assert res.status_code == 422
        assert expected in res.json()["detail"]


# ---------------------------------------------------------------------------
# P1-B: SQLite FTS5 & Vector Matrix Cache
# ---------------------------------------------------------------------------


def test_fts5_lifecycle_isolation_and_scale(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "fts5_iso.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    rag = RagManager(data_root=manager.bots_dir, database_url=str(db_file))
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    rag._rag_config_resolver = lambda: (
        {"enabled": False, "model_name": "", "base_url": "", "api_key": ""},
        {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
    )

    scope_a = AuthScope("iss_a", "ten_a", "alice")
    t1 = runtime_auth_scope.set(scope_a)
    t2 = runtime_user_id.set("alice")
    try:
        bot_a = manager.create_bot("fts_bot_a", "FTS A", avatar="🤖", description="d", base_prompt="p", service_scope="all")
        doc = rag.add_document(bot_a.id, "alpha.md", "# 核心\ninitial_fts_keyword_11。".encode("utf-8"))
        assert rag.search(bot_a.id, "initial_fts_keyword_11")[0]["doc_name"] == "alpha.md"

        # update_chunk bumps fingerprint and updates FTS5 immediately
        rag.update_chunk(bot_a.id, doc["id"], 0, content="updated_fts_keyword_22。")
        assert rag.search(bot_a.id, "initial_fts_keyword_11") == []
        assert rag.search(bot_a.id, "updated_fts_keyword_22")[0]["doc_name"] == "alpha.md"

        # Toggle off removes from FTS5 search
        rag.toggle_document(bot_a.id, doc["id"], False)
        assert rag.search(bot_a.id, "updated_fts_keyword_22") == []
        rag.toggle_document(bot_a.id, doc["id"], True)
        assert len(rag.search(bot_a.id, "updated_fts_keyword_22")) == 1

        # Cross-tenant isolation: tenant B cannot see tenant A's FTS5 entries
        scope_b = AuthScope("iss_a", "ten_b", "bob")
        t1b = runtime_auth_scope.set(scope_b)
        t2b = runtime_user_id.set("bob")
        try:
            bot_b = manager.create_bot("fts_bot_b", "FTS B", avatar="🤖", description="d", base_prompt="p", service_scope="all")
            assert rag.search(bot_b.id, "updated_fts_keyword_22") == []
        finally:
            runtime_user_id.reset(t2b)
            runtime_auth_scope.reset(t1b)

        # Synthetic scale test: 20 docs x ~10 chunks + neighbor expansion
        for i in range(20):
            body = "\n".join(
                f"## 第 {j} 节\n文档 {i} 段落 {j} 通用填充内容说明。\n" + ("日志明细记录。" * 18)
                for j in range(10)
            )
            if i == 13:
                body += "\n## 关键锚点\n前置背景：确认集群节点。\n\nneedle_scale_anchor_99 触发回滚脚本。\n"
            rag.add_document(bot_a.id, f"scale_{i}.md", body.encode("utf-8"), chunk_size_override=260)

        hits = rag.search(bot_a.id, "needle_scale_anchor_99", top_k=2)
        assert len(hits) >= 1
        assert hits[0]["doc_name"] == "scale_13.md"

        # Delete removes doc cleanly
        assert rag.delete_document(bot_a.id, doc["id"]) is True
        assert rag.search(bot_a.id, "updated_fts_keyword_22") == []
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


def test_vector_matrix_cache_hit_miss_and_invalidation(tmp_path: Path, monkeypatch):
    rag_vector_cache.clear()
    db_file = tmp_path / "vec_cache.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    rag = RagManager(data_root=manager.bots_dir, database_url=str(db_file))
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    class _EmbStub:
        def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
            class _R:
                status_code = 200
                text = ""

                def json(self_inner):
                    return {
                        "data": [
                            {"index": i, "embedding": [1.0, 0.0, 0.0, 0.0]}
                            for i in range(len(json["input"]))
                        ]
                    }

            return _R()

        def close(self):
            pass

    rag._http_client = _EmbStub()
    rag._rag_config_resolver = lambda: (
        {
            "enabled": True,
            "model_name": "cache-test-v1",
            "base_url": "https://api.example.com/v1",
            "api_key": "k",
        },
        {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
    )

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot = manager.create_bot("vec_cache_bot", "Cache Bot", avatar="🤖", description="d", base_prompt="p", service_scope="all")
        rag.add_document(bot.id, "doc1.md", "# 缓存测试\n语义查询测试内容。".encode("utf-8"))

        # First search: cache miss
        hits1 = rag.search(bot.id, "完全不同的语义问法", top_k=2)
        assert len(hits1) == 1
        assert hits1[0]["retrieval_mode"] == "hybrid"
        s1 = rag_vector_cache.stats
        assert s1["misses"] == 1
        assert s1["hits"] == 0

        # Second search on unchanged scope: cache hit (zero extra matrix loads)
        hits2 = rag.search(bot.id, "另一句语义问法", top_k=2)
        assert len(hits2) == 1
        s2 = rag_vector_cache.stats
        assert s2["hits"] == 1
        assert s2["misses"] == 1

        # Adding a document invalidates fingerprint -> miss increments
        rag.add_document(bot.id, "doc2.md", "# 新文档\n第二篇语义测试文档。".encode("utf-8"))
        hits3 = rag.search(bot.id, "语义测试", top_k=2)
        assert len(hits3) >= 1
        s3 = rag_vector_cache.stats
        assert s3["misses"] == 2
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


# ---------------------------------------------------------------------------
# P1-C: Offline RAG eval benchmark
# ---------------------------------------------------------------------------


def test_offline_rag_eval_benchmark_passes_quality_gates():
    bm25_report = run_rag_evals(mode="bm25")
    assert bm25_report["total"] >= 30
    assert bm25_report["recall_at_k"] >= 0.90, bm25_report
    assert bm25_report["mrr"] >= 0.85, bm25_report
    assert bm25_report["negative_exclusion_pass_rate"] == 1.0, bm25_report
    assert bm25_report["out_of_domain_pass_rate"] == 1.0, bm25_report

    hybrid_report = run_rag_evals(mode="hybrid")
    assert hybrid_report["recall_at_k"] >= 0.90, hybrid_report
    assert hybrid_report["negative_exclusion_pass_rate"] == 1.0, hybrid_report
