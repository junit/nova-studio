"""Tests for Tier-1 RAG & FastAPI compatibility enhancements."""

from __future__ import annotations

import inspect
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

import core.agent.rag_manager as rag_mod
from apis import agent_chat_routes, agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.experience_hub import recall_unified_experience, should_auto_recall_knowledge
from core.agent.rag_index import (
    RagFtsIndex,
    iter_doc_index_batches,
    list_private_doc_fingerprints,
    private_scope_key,
)
from core.agent.rag_manager import RagManager
from core.agent.shared_kb import SharedKnowledgeService
from core.agent.tools import SearchKnowledgeTool
from core.auth import AuthScope, runtime_auth_scope, runtime_user_id
from core.persistence import open_database


def _setup_app(monkeypatch, tmp_path: Path):
    import app as app_module
    import core.agent.bot_manager as bot_module
    import core.auth as auth

    db_file = tmp_path / "tier1.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    manager = BotManager(data_dir=str(tmp_path / "data"))
    rag = RagManager(data_root=manager.bots_dir, database_url=str(db_file))
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "rag_manager", rag)
    return app_module, manager, rag, str(db_file)


def test_chat_routes_use_fastapi_0110_compatible_request_depends():
    sig = inspect.signature(agent_chat_routes.chat_with_bot_stream)
    req_param = sig.parameters["request"]
    assert req_param.annotation != "Request"
    assert req_param.annotation.__name__ != "Request" if hasattr(req_param.annotation, "__name__") else True


def test_optional_jieba_tokenizer_and_ngram_fallback(monkeypatch):
    fake_jieba = types.ModuleType("jieba")
    fake_jieba.setLogLevel = lambda _lvl: None
    fake_jieba.cut_for_search = lambda seg: ["云直播", "直播", "卡顿", "的", "排查"]

    monkeypatch.setitem(sys.modules, "jieba", fake_jieba)
    monkeypatch.setenv("NOVA_RAG_TOKENIZER", "auto")
    monkeypatch.setattr(rag_mod, "_JIEBA_PROBED", False)
    monkeypatch.setattr(rag_mod, "_JIEBA_MODULE", None)

    assert rag_mod.get_active_tokenizer_name() == "jieba"
    toks = rag_mod.tokenize("云直播卡顿的排查 HTTP-502")
    assert "http-502" in toks
    assert "云直播" in toks
    assert "排查" in toks
    assert "的" not in toks

    # Force ngram fallback
    monkeypatch.setenv("NOVA_RAG_TOKENIZER", "ngram")
    assert rag_mod.get_active_tokenizer_name() == "ngram"
    ng_toks = rag_mod.tokenize("云直播卡顿")
    assert "云直" in ng_toks
    assert "直播" in ng_toks


def test_fts5_per_doc_incremental_sync_and_batched_lookup(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "fts_inc.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    rag = RagManager(data_root=str(tmp_path / "bots"), database_url=str(db_file))
    fts = RagFtsIndex()

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot_id = "inc_bot"
        docs = []
        for i in range(5):
            d = rag.add_document(
                bot_id,
                f"doc_{i}.md",
                f"# 章节{i}\n第{i}篇文档包含唯一标记 INC_TOKEN_{i}。\n".encode("utf-8"),
            )
            docs.append(d)

        s_key = private_scope_key("", "", "", bot_id)
        conn = open_database(str(db_file))
        try:
            loaded_calls: list[list[str]] = []

            def _loader(changed_keys: list[str]):
                loaded_calls.append(list(changed_keys))
                out = []
                for dk in changed_keys:
                    rows = conn.execute(
                        "SELECT chunk_index, content, metadata_json FROM rag_chunks WHERE document_key=?",
                        (dk,),
                    ).fetchall()
                    for r in rows:
                        out.append((f"p|{dk}|{int(r[0])}", dk, "", " ".join(rag_mod.tokenize(str(r[1])))))
                return out

            fps0 = list_private_doc_fingerprints(conn, bot_id)
            fp_sum0 = f"{len(fps0)}|v0"
            r0 = fts.sync_scope_incremental(conn, str(db_file), s_key, fp_sum0, lambda: fps0, _loader)
            assert r0 == {"rebuilt_docs": 5, "removed_docs": 0}
            assert len(loaded_calls) == 1 and len(loaded_calls[0]) == 5

            # Steady-state hit skips loader AND doc fps query
            r_hit = fts.sync_scope_incremental(
                conn,
                str(db_file),
                s_key,
                fp_sum0,
                lambda: (_ for _ in ()).throw(AssertionError("should not be called on cache hit")),
                _loader,
            )
            assert r_hit == {"rebuilt_docs": 0, "removed_docs": 0}

            # Modify 1 doc -> ONLY that 1 doc is reloaded
            rag.update_manual_document(bot_id, docs[2]["id"], content="# 章节2\n更新后标记 INC_UPDATED_22。\n")
            fps1 = list_private_doc_fingerprints(conn, bot_id)
            r1 = fts.sync_scope_incremental(conn, str(db_file), s_key, f"{len(fps1)}|v1", lambda: fps1, _loader)
            assert r1 == {"rebuilt_docs": 1, "removed_docs": 0}
            assert len(loaded_calls[-1]) == 1

            # Delete 1 doc -> removed cleanly with zero reload calls
            rag.delete_document(bot_id, docs[0]["id"])
            fps2 = list_private_doc_fingerprints(conn, bot_id)
            r2 = fts.sync_scope_incremental(conn, str(db_file), s_key, f"{len(fps2)}|v2", lambda: fps2, _loader)
            assert r2 == {"rebuilt_docs": 0, "removed_docs": 1}
        finally:
            conn.close()

        # Verify batched helper caps bind params properly
        many = {f"doc_{i}": {0, 1, 2, 3, 4} for i in range(60)}
        batches = iter_doc_index_batches(many, max_params=40)
        assert len(batches) > 1
        for batch in batches:
            assert sum(1 + len(idxs) for _, idxs in batch) <= 40

        # End-to-end search finds updated doc and not deleted doc
        hits = rag.search(bot_id, "INC_UPDATED_22", top_k=3)
        assert len(hits) >= 1 and hits[0]["doc_id"] == docs[2]["id"]
        assert rag.search(bot_id, "INC_TOKEN_0", top_k=3) == []
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


def test_auto_recall_intent_gate_and_configurable_retrieval_settings(monkeypatch, tmp_path: Path):
    # Intent gate unit checks
    for msg in ["你好", "你好！", "谢谢", "ok", "继续", "嗯嗯", "hi"]:
        assert should_auto_recall_knowledge(msg) is False
    for msg in ["错误码 10007 怎么排查", "推流卡顿", "CDN 回源配置"]:
        assert should_auto_recall_knowledge(msg) is True

    fake_rag = MagicMock()
    fake_rag.search.return_value = []
    # Greeting skips rag.search
    recall_unified_experience(
        query="你好！",
        bot_id="b1",
        memories=[],
        guidelines=[],
        skills=[],
        rag_manager_obj=fake_rag,
        knowledge_enabled=True,
    )
    fake_rag.search.assert_not_called()

    # Real query passes configured top_k and min_score
    recall_unified_experience(
        query="排查推流卡顿错误",
        bot_id="b1",
        memories=[],
        guidelines=[],
        skills=[],
        rag_manager_obj=fake_rag,
        knowledge_enabled=True,
        knowledge_top_k=5,
        knowledge_min_score=0.25,
    )
    fake_rag.search.assert_called_once_with("b1", "排查推流卡顿错误", top_k=5, min_score=0.25)

    # SearchKnowledgeTool honors injected top_k / min_score
    fake_rag.search.reset_mock()
    SearchKnowledgeTool("b1", rag_mgr=fake_rag, top_k=7, min_score=0.3).forward("错误码")
    fake_rag.search.assert_called_once_with(
        "b1",
        "错误码",
        top_k=7,
        min_score=0.3,
        shared_kb_ids=None,
        include_private=True,
    )

    # HTTP settings persistence (private bot + shared KB)
    app_module, manager, _rag, _db = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("cfg_bot", "Cfg Bot", avatar="🤖", description="d", base_prompt="p")
    client = TestClient(app_module.app)

    g0 = client.get(f"/api/agent/bots/{bot.id}/knowledge/settings")
    assert g0.status_code == 200
    assert g0.json()["retrieval_settings"]["top_k"] == 4

    p1 = client.put(
        f"/api/agent/bots/{bot.id}/knowledge/settings",
        json={
            "auto_recall_enabled": False,
            "top_k": 8,
            "min_score": 0.22,
            "auto_recall_top_k": 2,
            "auto_recall_min_score": 0.35,
        },
    )
    assert p1.status_code == 200
    assert p1.json()["retrieval_settings"] == {
        "auto_recall_enabled": False,
        "top_k": 8,
        "min_score": 0.22,
        "auto_recall_top_k": 2,
        "auto_recall_min_score": 0.35,
    }
    docs_res = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs")
    assert docs_res.json()["retrieval_settings"]["top_k"] == 8

    # Non-owner on a public bot cannot modify bot-level knowledge retrieval settings (403)
    from core.auth import CurrentUser, current_user as current_user_dep

    pub_bot = manager.create_bot("pub_cfg_bot", "Pub Cfg", avatar="🤖", description="d", base_prompt="p")
    pub_bot.visibility = "public"
    pub_bot.owner_id = "owner_1"
    manager.save_bot(pub_bot)
    app_module.app.dependency_overrides[current_user_dep] = lambda: CurrentUser(
        subject="viewer_2", roles=frozenset(), claims={"iss": "", "tid": ""}
    )
    try:
        r_denied = client.put(
            f"/api/agent/bots/{pub_bot.id}/knowledge/settings",
            json={"top_k": 10},
        )
        assert r_denied.status_code == 403
        # Admin succeeds (public bot definitions are editable only by admins)
        app_module.app.dependency_overrides[current_user_dep] = lambda: CurrentUser(
            subject="owner_1", roles=frozenset({"admin"}), claims={"iss": "", "tid": ""}
        )
        r_ok = client.put(
            f"/api/agent/bots/{pub_bot.id}/knowledge/settings",
            json={"top_k": 10},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["retrieval_settings"]["top_k"] == 10
    finally:
        app_module.app.dependency_overrides.pop(current_user_dep, None)

    kb = client.post(
        "/api/agent/knowledge-bases",
        json={"name": "参数库", "retrieval_top_k": 2, "retrieval_min_score": 0.2},
    ).json()["knowledge_base"]
    assert kb["retrieval_top_k"] == 2
    assert kb["retrieval_min_score"] == 0.2

    kb_upd = client.put(
        f"/api/agent/knowledge-bases/{kb['kb_id']}",
        json={"retrieval_top_k": 6, "retrieval_min_score": 0.12},
    ).json()["knowledge_base"]
    assert kb_upd["retrieval_top_k"] == 6
    assert kb_upd["retrieval_min_score"] == 0.12


def test_async_batch_reparse_preserves_disabled_state_and_isolates_failures(monkeypatch, tmp_path: Path):
    app_module, manager, rag, _db = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("async_rp", "Async Reparse", avatar="🤖", description="d", base_prompt="p")
    client = TestClient(app_module.app)

    # Private KB
    d_en = rag.add_document(bot.id, "en.md", "# 启用文档\nASYNC_EN_1。\n".encode("utf-8"))
    d_dis = rag.add_document(bot.id, "dis.md", "# 停用文档\nASYNC_DIS_2。\n".encode("utf-8"))
    d_miss = rag.add_document(bot.id, "miss.md", "# 缺文件\nASYNC_MISS_3。\n".encode("utf-8"))

    rag.toggle_document(bot.id, d_dis["id"], False)
    miss_path = rag._safe_document_file_path(bot.id, d_miss["stored_name"])
    assert miss_path and os.path.isfile(miss_path)
    os.remove(miss_path)

    resp = client.post(f"/api/agent/bots/{bot.id}/knowledge/reparse-all?async_reparse=true")
    assert resp.status_code == 200
    body = resp.json()
    assert body["async_reparsing"] is True
    assert body["queued_docs"] == 2
    assert len(body["failed_docs"]) == 1
    assert body["failed_docs"][0]["doc_id"] == d_miss["id"]

    rag.wait_for_indexing(timeout=10.0)
    assert rag.get_document(bot.id, d_en["id"])["enabled"] is True
    assert rag.get_document(bot.id, d_en["id"])["index_status"] == "ready"
    assert rag.get_document(bot.id, d_dis["id"])["enabled"] is False
    assert rag.get_document(bot.id, d_dis["id"])["index_status"] == "ready"

    # Shared KB
    kb = client.post("/api/agent/knowledge-bases", json={"name": "异步重解析共享库"}).json()["knowledge_base"]
    kb_id = kb["kb_id"]
    s_en = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("s_en.md", "# 共享启用\nSH_EN_1。\n".encode("utf-8"), "text/markdown")},
    ).json()["doc"]
    s_dis = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("s_dis.md", "# 共享停用\nSH_DIS_2。\n".encode("utf-8"), "text/markdown")},
    ).json()["doc"]
    s_miss = client.post(
        f"/api/agent/knowledge-bases/{kb_id}/upload",
        files={"file": ("s_miss.md", "# 共享缺失\nSH_MISS_3。\n".encode("utf-8"), "text/markdown")},
    ).json()["doc"]

    svc = SharedKnowledgeService(rag)
    assert svc.toggle_document(kb_id, s_dis["id"], False) is not None
    s_miss_fp = svc.get_document_file_path(kb_id, s_miss["id"])
    assert s_miss_fp is not None
    os.remove(s_miss_fp[0])

    s_resp = client.post(f"/api/agent/knowledge-bases/{kb_id}/reparse-all?async_reparse=true")
    assert s_resp.status_code == 200
    s_body = s_resp.json()
    assert s_body["async_reparsing"] is True
    assert s_body["queued_docs"] == 2
    assert len(s_body["failed_docs"]) == 1
    assert s_body["failed_docs"][0]["doc_id"] == s_miss["id"]

    svc.wait_for_indexing(timeout=10.0)
    docs_after = {d["id"]: d for d in svc.list_documents(kb_id)}
    assert docs_after[s_en["id"]]["enabled"] is True
    assert docs_after[s_en["id"]]["index_status"] == "ready"
    assert docs_after[s_dis["id"]]["enabled"] is False
    assert docs_after[s_dis["id"]]["index_status"] == "ready"
