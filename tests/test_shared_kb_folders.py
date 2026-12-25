"""Tests for shared KB virtual folder hierarchy: upload, tree, rename cascade, and move."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies
from apis.agent_knowledge import router as kb_router
from core.agent.rag_manager import RagManager
from core.agent.shared_kb import (
    SharedKnowledgeService,
    build_folder_tree,
    extract_folder_and_filename,
    normalize_folder_path,
)
from core.auth import CurrentUser, current_user


def test_normalize_folder_path_and_traversal_guard() -> None:
    assert normalize_folder_path("") == ""
    assert normalize_folder_path("  /运维手册\\直播/./排障/ ") == "运维手册/直播/排障"
    with pytest.raises(ValueError):
        normalize_folder_path("运维手册/../secrets")
    with pytest.raises(ValueError):
        normalize_folder_path("..")


def test_extract_folder_and_filename() -> None:
    assert extract_folder_and_filename("a.md", relative_path="运维/直播/a.md") == ("运维/直播", "a.md")
    assert extract_folder_and_filename("a.md", folder_path="手册/推流") == ("手册/推流", "a.md")
    assert extract_folder_and_filename("a.md") == ("", "a.md")


def test_build_folder_tree_aggregation() -> None:
    docs = [
        {"id": "1", "folder_path": ""},
        {"id": "2", "folder_path": "ops"},
        {"id": "3", "folder_path": "ops/live"},
        {"id": "4", "folder_path": "ops/live"},
        {"id": "5", "folder_path": "faq"},
    ]
    tree = build_folder_tree(docs)
    assert tree["total_count"] == 5
    assert tree["root_count"] == 1
    by_name = {node["name"]: node for node in tree["folders"]}
    assert by_name["faq"]["doc_count"] == 1
    assert by_name["ops"]["doc_count"] == 1
    assert by_name["ops"]["total_count"] == 3
    assert by_name["ops"]["children"][0]["path"] == "ops/live"
    assert by_name["ops"]["children"][0]["doc_count"] == 2


def test_shared_kb_folder_upload_rename_and_move_routes(tmp_path: Path) -> None:
    rag = RagManager(data_root=str(tmp_path / "rag"))
    svc = SharedKnowledgeService(rag)
    kb = svc.create_kb("运维知识库", owner_subject="alice")

    app = FastAPI()
    app.include_router(kb_router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser("alice", frozenset({"admin"}))
    client = TestClient(app)

    with patch.object(agent_dependencies, "rag_manager", rag):
        r1 = client.post(
            f"/api/agent/knowledge-bases/{kb['kb_id']}/upload",
            files={"file": ("stream.md", b"# Stream guide\nCheck RTMP status.", "text/markdown")},
            data={"relative_path": "ops/live/stream.md"},
        )
        assert r1.status_code == 200
        doc1 = r1.json()["doc"]
        assert doc1["name"] == "stream.md"
        assert doc1["folder_path"] == "ops/live"

        r2 = client.post(
            f"/api/agent/knowledge-bases/{kb['kb_id']}/upload",
            files={"file": ("root.md", b"# Root doc\nGeneral intro.", "text/markdown")},
        )
        assert r2.status_code == 200
        doc2 = r2.json()["doc"]
        assert doc2["folder_path"] == ""

        # Folder tree reflects hierarchy
        tree_res = client.get(f"/api/agent/knowledge-bases/{kb['kb_id']}/folders")
        assert tree_res.status_code == 200
        tree = tree_res.json()
        assert tree["total_count"] == 2
        assert tree["root_count"] == 1
        assert tree["folders"][0]["path"] == "ops"

        # Rename parent folder cascades to nested docs
        ren_res = client.put(
            f"/api/agent/knowledge-bases/{kb['kb_id']}/folders/rename",
            json={"old_path": "ops", "new_path": "runbooks"},
        )
        assert ren_res.status_code == 200
        assert ren_res.json()["updated_count"] == 1
        docs_after = svc.list_documents(kb["kb_id"])
        d1_after = next(d for d in docs_after if d["id"] == doc1["id"])
        assert d1_after["folder_path"] == "runbooks/live"

        # Cannot rename folder into its own descendant
        bad_ren = client.put(
            f"/api/agent/knowledge-bases/{kb['kb_id']}/folders/rename",
            json={"old_path": "runbooks", "new_path": "runbooks/sub"},
        )
        assert bad_ren.status_code == 422

        # Move root doc into runbooks/common
        mv_res = client.post(
            f"/api/agent/knowledge-bases/{kb['kb_id']}/docs/move-folder",
            json={"doc_ids": [doc2["id"]], "folder_path": "runbooks/common"},
        )
        assert mv_res.status_code == 200
        assert mv_res.json()["updated_count"] == 1
        assert mv_res.json()["tree"]["root_count"] == 0
