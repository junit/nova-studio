"""Tests for async RAG indexing, failure retry, startup reconciliation, and batch delete."""

from __future__ import annotations

from pathlib import Path
import threading

from fastapi.testclient import TestClient

from apis import agent_dependencies
from core import auth
from core.agent import bot_manager as bot_module
from core.agent.bot_manager import BotManager
from core.agent.rag_manager import RagManager
from core.auth import CurrentUser


def _setup_app(monkeypatch, tmp_path: Path):
    db_file = tmp_path / "rag_async.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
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


def test_knowledge_async_upload_completes_and_is_searchable(tmp_path, monkeypatch):
    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("async_kb_bot", "异步知识库测试")
    client = TestClient(app_module.app)

    resp = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/upload",
        params={"async_index": "true"},
        files={"file": ("runbook.md", b"# Incident SOP\n\nrestart gateway_alpha immediately when 502 spikes.", "text/markdown")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["async_indexing"] is True
    doc = body["doc"]
    doc_id = doc["id"]
    assert doc["index_status"] == "indexing"
    assert doc["enabled"] is False

    # Wait for background worker to finish
    rag.wait_for_indexing(doc_id, timeout=5.0)

    docs = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()["docs"]
    matched = next(d for d in docs if d["id"] == doc_id)
    assert matched["index_status"] == "ready"
    assert matched["enabled"] is True
    assert matched["chunks_count"] >= 1

    search = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/search",
        json={"query": "gateway_alpha"},
    ).json()
    assert search["count"] >= 1


def test_knowledge_auto_async_for_pdf_failure_and_retry_flow(tmp_path, monkeypatch):
    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("pdf_retry_bot", "PDF重试测试")
    client = TestClient(app_module.app)

    # Corrupt PDF triggers automatic async indexing -> fails cleanly while keeping raw file
    resp = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/upload",
        files={"file": ("broken_manual.pdf", b"%PDF-not-really-valid-binary", "application/pdf")},
    )
    assert resp.status_code == 200
    assert resp.json()["async_indexing"] is True
    doc_id = resp.json()["doc"]["id"]

    rag.wait_for_indexing(doc_id, timeout=5.0)

    docs = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()["docs"]
    failed_doc = next(d for d in docs if d["id"] == doc_id)
    assert failed_doc["index_status"] == "failed"
    assert failed_doc["enabled"] is False
    assert failed_doc["error_message"]

    # Toggling a failed doc must return 409 Conflict
    toggle_resp = client.put(
        f"/api/agent/bots/{bot.id}/knowledge/docs/{doc_id}",
        json={"enabled": True},
    )
    assert toggle_resp.status_code == 409

    # Fix parser / underlying file, then hit /retry
    monkeypatch.setattr(
        rag,
        "extract_text_from_bytes",
        lambda _name, _content: "# Recovered Manual\n\nrecovered_keyword_xyz works now.",
    )
    retry_resp = client.post(f"/api/agent/bots/{bot.id}/knowledge/docs/{doc_id}/retry")
    assert retry_resp.status_code == 200
    assert retry_resp.json()["doc"]["index_status"] == "indexing"

    rag.wait_for_indexing(doc_id, timeout=5.0)

    docs_after = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()["docs"]
    ready_doc = next(d for d in docs_after if d["id"] == doc_id)
    assert ready_doc["index_status"] == "ready"
    assert ready_doc["enabled"] is True

    hits = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/search",
        json={"query": "recovered_keyword_xyz"},
    ).json()["results"]
    assert len(hits) >= 1


def test_knowledge_delete_during_indexing_does_not_resurrect_and_startup_reconciles(tmp_path, monkeypatch):
    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("race_kb_bot", "并发删除与重启修复")
    client = TestClient(app_module.app)

    entered = threading.Event()
    release = threading.Event()

    def slow_extract(_name, _content):
        entered.set()
        release.wait(timeout=3.0)
        return "delayed content should never resurrect"

    monkeypatch.setattr(rag, "extract_text_from_bytes", slow_extract)
    upload = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/upload",
        params={"async_index": "true"},
        files={"file": ("race.txt", b"hello", "text/plain")},
    )
    doc_id = upload.json()["doc"]["id"]
    assert entered.wait(timeout=3.0)

    # Toggling while indexing is blocked
    assert (
        client.put(f"/api/agent/bots/{bot.id}/knowledge/docs/{doc_id}", json={"enabled": True}).status_code
        == 409
    )
    # Deleting mid-flight removes row & file
    assert client.delete(f"/api/agent/bots/{bot.id}/knowledge/docs/{doc_id}").status_code == 200
    release.set()
    rag.wait_for_indexing(doc_id, timeout=5.0)
    assert client.get(f"/api/agent/bots/{bot.id}/knowledge/docs").json()["docs"] == []

    # Startup reconciliation marks orphaned INDEXING rows as FAILED
    monkeypatch.setattr(rag, "extract_text_from_bytes", lambda _n, b: b.decode("utf-8"))
    stuck = rag.metadata_store.replace_rag_document(
        bot_id=bot.id,
        document={
            "id": "doc_stuck_1",
            "name": "stuck.txt",
            "stored_name": "doc_stuck_1_stuck.txt",
            "status": "INDEXING",
            "index_status": "indexing",
            "enabled": False,
        },
        chunks=[],
    )
    assert stuck == 0
    reconciled = rag.metadata_store.reconcile_orphaned_rag_indexing()
    assert reconciled == 1
    row = rag.get_document(bot.id, "doc_stuck_1")
    assert row is not None
    assert row["index_status"] == "failed"
    assert row["enabled"] is False
    assert "重启" in row["error_message"]


def test_public_bot_async_isolation_and_batch_delete_across_panels(tmp_path, monkeypatch):
    from core.runtime_context import AuthScope, runtime_auth_scope

    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    pub = manager.create_bot("pub_batch_bot", "公共助手", visibility="public")
    t_scope = runtime_auth_scope.set(AuthScope(issuer="https://idp.test", tenant_id="t1", subject="alice"))
    try:
        priv = manager.create_bot("priv_batch_bot", "私有助手", owner_id="alice")
    finally:
        runtime_auth_scope.reset(t_scope)

    alice = CurrentUser("alice", frozenset({"admin"}), claims={"iss": "https://idp.test", "tenant_id": "t1"})
    bob = CurrentUser("bob", frozenset({"operator"}), claims={"iss": "https://idp.test", "tenant_id": "t1"})
    current = {"user": alice}
    monkeypatch.setattr(auth, "authenticate_request", lambda _req: current["user"])
    client = TestClient(app_module.app)

    # 1. Knowledge batch upload + cross-user retry/batch-delete isolation + Alice batch delete
    d1 = client.post(
        f"/api/agent/bots/{pub.id}/knowledge/upload",
        params={"async_index": "true"},
        files={"file": ("a1.txt", b"alice doc one", "text/plain")},
    ).json()["doc"]["id"]
    d2 = client.post(
        f"/api/agent/bots/{pub.id}/knowledge/upload",
        params={"async_index": "true"},
        files={"file": ("a2.txt", b"alice doc two", "text/plain")},
    ).json()["doc"]["id"]
    rag.wait_for_indexing(timeout=5.0)

    current["user"] = bob
    assert client.post(f"/api/agent/bots/{pub.id}/knowledge/docs/{d1}/retry").status_code == 404
    bob_del = client.post(
        f"/api/agent/bots/{pub.id}/knowledge/docs/batch-delete",
        json={"doc_ids": [d1, d2]},
    )
    assert bob_del.status_code == 200
    assert bob_del.json()["deleted_count"] == 0

    current["user"] = alice
    alice_del = client.post(
        f"/api/agent/bots/{pub.id}/knowledge/docs/batch-delete",
        json={"doc_ids": [d1, d2, "doc_missing"]},
    )
    assert alice_del.status_code == 200
    assert alice_del.json()["deleted_count"] == 2
    assert set(alice_del.json()["deleted_ids"]) == {d1, d2}
    assert alice_del.json()["not_found_ids"] == ["doc_missing"]

    # 2. Bot files batch-delete
    f1 = client.post(
        f"/api/agent/bots/{priv.id}/upload",
        files={"file": ("f1.txt", b"file1", "text/plain")},
    ).json()["file"]["saved_name"]
    f2 = client.post(
        f"/api/agent/bots/{priv.id}/upload",
        files={"file": ("f2.txt", b"file2", "text/plain")},
    ).json()["file"]["saved_name"]
    files_del = client.post(
        f"/api/agent/bots/{priv.id}/files/batch-delete",
        json={"filenames": [f1, f2, "missing.txt"]},
    )
    assert files_del.status_code == 200
    assert files_del.json()["deleted_count"] == 2
    assert files_del.json()["not_found_names"] == ["missing.txt"]

    # 3. Guidelines batch-delete
    g1 = client.post(
        f"/api/agent/bots/{priv.id}/guidelines",
        json={"instruction": "规则1", "reason": "test"},
    ).json()["guideline"]["id"]
    g2 = client.post(
        f"/api/agent/bots/{priv.id}/guidelines",
        json={"instruction": "规则2", "reason": "test"},
    ).json()["guideline"]["id"]
    g_del = client.post(
        f"/api/agent/bots/{priv.id}/guidelines/batch-delete",
        json={"guideline_ids": [g1, g2]},
    )
    assert g_del.status_code == 200
    assert g_del.json()["deleted_count"] == 2

    # 4. Memories batch-delete
    client.post(f"/api/agent/bots/{priv.id}/memory", json={"key": "m1", "content": "v1"})
    client.post(f"/api/agent/bots/{priv.id}/memory", json={"key": "m2", "content": "v2"})
    m_del = client.post(
        f"/api/agent/bots/{priv.id}/memories/batch-delete",
        json={"keys": ["m1", "m2"]},
    )
    assert m_del.status_code == 200
    assert m_del.json()["deleted_count"] == 2

    # 5. Batch history batch-delete skips active RUNNING tasks and deletes COMPLETED tasks
    from core.task_runner import save_history_item

    t_done_id = "task_done_batch_1"
    t_running_id = "task_running_batch_2"
    save_history_item(
        {
            "task_id": t_done_id,
            "api_id": "c2c_send_msg",
            "status": "COMPLETED",
            "total": 1,
            "success": 1,
            "failed": 0,
            "owner_id": "alice",
            "issuer": "https://idp.test",
            "tenant_id": "t1",
        }
    )
    save_history_item(
        {
            "task_id": t_running_id,
            "api_id": "c2c_send_msg",
            "status": "RUNNING",
            "total": 1,
            "success": 0,
            "failed": 0,
            "owner_id": "alice",
            "issuer": "https://idp.test",
            "tenant_id": "t1",
        }
    )

    h_del = client.post(
        "/api/history/batch-delete",
        json={"task_ids": [t_done_id, t_running_id, "task_nonexistent"]},
    )
    assert h_del.status_code == 200
    h_body = h_del.json()
    assert h_body["deleted_ids"] == [t_done_id]
    assert h_body["skipped_active_ids"] == [t_running_id]
    assert h_body["not_found_ids"] == ["task_nonexistent"]


def test_bot_private_kb_full_parity_routes(tmp_path: Path, monkeypatch):
    app_module, manager, _rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("kb-parity-bot", "KB Parity Bot")
    client = TestClient(app_module.app)

    # 1. Upload with relative_path -> folder tree -> rename -> move
    up = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/upload",
        data={"relative_path": "ops/runbooks/latency.md"},
        files={"file": ("latency.md", "# 延迟排查\n\n检查网关 P99 与连接池水位。\n".encode("utf-8"), "text/markdown")},
    )
    assert up.status_code == 200, up.text
    doc1 = up.json()["doc"]
    assert doc1["folder_path"] == "ops/runbooks"
    assert doc1["name"] == "latency.md"

    tree = client.get(f"/api/agent/bots/{bot.id}/knowledge/folders")
    assert tree.status_code == 200
    assert tree.json()["folders"][0]["path"] == "ops"
    assert tree.json()["folders"][0]["children"][0]["path"] == "ops/runbooks"

    ren = client.put(
        f"/api/agent/bots/{bot.id}/knowledge/folders/rename",
        json={"old_path": "ops/runbooks", "new_path": "sre/playbooks"},
    )
    assert ren.status_code == 200
    assert ren.json()["updated_count"] == 1
    assert ren.json()["tree"]["folders"][0]["path"] == "sre"

    mov = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/docs/move-folder",
        json={"doc_ids": [doc1["id"]], "folder_path": ""},
    )
    assert mov.status_code == 200
    assert mov.json()["updated_count"] == 1
    assert mov.json()["tree"]["root_count"] == 1

    # 2. Manual doc -> detail -> content edit -> chunk disable -> search excludes -> reparse -> batch-toggle
    man = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/docs/manual",
        json={"title": "幂等键规范", "content": "# 幂等键规范\n\nUNIQUEXYZTOKEN 必须携带 Idempotency-Key。", "tags": ["规范"]},
    )
    assert man.status_code == 200, man.text
    doc2_id = man.json()["doc"]["id"]

    detail = client.get(f"/api/agent/bots/{bot.id}/knowledge/docs/{doc2_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["editable"] is True
    assert "UNIQUEXYZTOKEN" in body["content"]
    assert len(body["chunks"]) >= 1

    upd = client.put(
        f"/api/agent/bots/{bot.id}/knowledge/docs/{doc2_id}/content",
        json={"title": "幂等键规范v2", "content": "# 幂等键规范v2\n\nUPDATEDMAGICKEY 防止并发重放。"},
    )
    assert upd.status_code == 200
    assert upd.json()["doc"]["name"] == "幂等键规范v2.md"

    # Search finds UPDATEDMAGICKEY before disabling chunk 0
    s1 = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/search",
        json={"query": "UPDATEDMAGICKEY", "top_k": 3},
    )
    assert s1.status_code == 200 and s1.json()["count"] >= 1

    # Disable chunk 0 -> search excludes it
    c_off = client.put(
        f"/api/agent/bots/{bot.id}/knowledge/docs/{doc2_id}/chunks/0",
        json={"enabled": False},
    )
    assert c_off.status_code == 200
    assert c_off.json()["chunk"]["enabled"] is False

    s2 = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/search",
        json={"query": "UPDATEDMAGICKEY", "top_k": 3},
    )
    assert s2.status_code == 200 and s2.json()["count"] == 0

    # Reparse restores enabled chunks from disk
    rep = client.post(f"/api/agent/bots/{bot.id}/knowledge/docs/{doc2_id}/reparse")
    assert rep.status_code == 200
    assert rep.json()["doc"]["chunks_count"] >= 1

    s3 = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/search",
        json={"query": "UPDATEDMAGICKEY", "top_k": 3},
    )
    assert s3.status_code == 200 and s3.json()["count"] >= 1

    # FAQ import + batch toggle
    faq = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/docs/faq",
        json={"question": "如何构建浏览器镜像", "answer": "docker build -f Dockerfile.browser -t nova-studio-browser:latest ."},
    )
    assert faq.status_code == 200 and faq.json()["count"] == 1

    bt = client.post(
        f"/api/agent/bots/{bot.id}/knowledge/docs/batch-toggle",
        json={"doc_ids": [doc1["id"], doc2_id], "enabled": False},
    )
    assert bt.status_code == 200
    assert bt.json()["updated_count"] == 2
