"""Batch E regression tests: Unified Agent Workspace Last-Mile.

Covers:
1. AgentWorkspaceService.resolve_local_path, mirror_input_file (idempotent + collision disambiguation),
   mirror_output_file, and remove_mirrored_input_by_sha256.
2. POST /api/agent/bots/{bot_id}/upload auto-mirrors into workspace/inputs/ with workspace_uri,
   and BotManager.delete_bot_file cleans up the mirrored inputs/ entry.
3. GeneratedFileSession.save_file(publish=True) / publish_file() auto-mirror into workspace/outputs/
   with DB cloud sync backend, and GeneratedFileSession.open() reads workspace:// & <area>/ paths
   (including lazy cloud hydration) while confining writes strictly to scratch work_dir.
4. GrepFilesTool, ReadFileLinesTool, SandboxShellTool (sync_files + publish_files), ReadFileTool
   (text + CSV structured summary), and QueryTableTool all work natively on workspace paths without
   double-counting mirrored upload/workspace files.
"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_files
from core.agent.agent_workspace import AgentWorkspaceService
from core.agent.bot_manager import BotManager
from core.agent.file_workspace import _confined_open, _save_generated_file
from core.agent.generated_files import GeneratedFileSession
from core.agent.models import BotConfig
from core.agent.tool_table import QueryTableTool
from core.agent.tool_workspace import (
    GrepFilesTool,
    ReadFileLinesTool,
    SandboxShellTool,
    WriteWorkspaceFileTool,
)
from core.agent.tools import ReadFileTool
from core.auth import CurrentUser, current_user
from core.persistence import SqliteBotMetadataStore
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id


def _make_bot_manager(tmp_path: Path, bot_id: str = "bot_u", owner: str = "alice") -> tuple[BotManager, BotConfig, str]:
    db_path = str(tmp_path / "studio.db")
    bots_root = tmp_path / "bots"
    bots_root.mkdir(parents=True, exist_ok=True)
    mgr = BotManager.__new__(BotManager)
    mgr.data_dir = str(tmp_path)
    mgr.bots_dir = str(bots_root)
    mgr.metadata_store = SqliteBotMetadataStore(db_path)
    mgr._lock = threading.RLock()
    mgr._history_locks = {}
    mgr._history_file_lock_state = threading.local()
    mgr._history_clear_epochs = {}
    mgr._blob_store = None

    bot = BotConfig(id=bot_id, name="UnifiedBot", base_prompt="sys", owner_id=owner, visibility="private")
    mgr.metadata_store.upsert_bot(
        {
            "bot_id": bot.id,
            "owner_subject": owner,
            "visibility": "private",
            "definition": bot.model_dump(),
        }
    )
    mgr.get_bot = lambda bid: bot if bid == bot_id else None  # type: ignore[method-assign]
    mgr.bot_scope_matches = lambda *a, **kw: True  # type: ignore[method-assign]
    mgr._metadata_scope = lambda bid, user_id=None, bot=None: {  # type: ignore[method-assign]
        "issuer": "",
        "tenant_id": "",
        "owner_subject": str(user_id or owner),
    }

    class _DummyBlobStore:
        enabled = False

    mgr._shared_blob_store = lambda: _DummyBlobStore()  # type: ignore[method-assign]
    return mgr, bot, db_path


def _enter_scope(subject: str = "alice"):
    return (
        runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject=subject)),
        runtime_user_id.set(subject),
    )


def _exit_scope(tokens):
    ts, tu = tokens
    runtime_user_id.reset(tu)
    runtime_auth_scope.reset(ts)


# ---------------------------------------------------------------------------
# 1. AgentWorkspaceService helper methods
# ---------------------------------------------------------------------------

def test_workspace_service_resolve_and_mirror_helpers(tmp_path: Path):
    db_path = str(tmp_path / "ws.db")
    ws_dir = tmp_path / "workspace"
    svc = AgentWorkspaceService(
        str(ws_dir),
        db_path=db_path,
        bot_id="bot_h",
        owner_subject="alice",
    )

    data_v1 = b"col1,col2\n1,2\n"
    m1 = svc.mirror_input_file("sales.csv", data_v1, file_id="f_111111abcdef")
    assert m1 is not None
    assert m1["path"] == "inputs/sales.csv"
    assert m1["uri"] == "workspace://inputs/sales.csv"

    # Idempotent re-mirror with identical bytes keeps original path
    m1_dup = svc.mirror_input_file("sales.csv", data_v1, file_id="f_222222ghijkl")
    assert m1_dup is not None
    assert m1_dup["path"] == "inputs/sales.csv"

    # Different bytes with same filename disambiguate cleanly
    data_v2 = b"col1,col2\n3,4\n"
    m2 = svc.mirror_input_file("sales.csv", data_v2, file_id="f_999999xyz123")
    assert m2 is not None
    assert m2["path"] == "inputs/sales_xyz123.csv"

    # resolve_local_path returns verified local file path
    rel, abs_path = svc.resolve_local_path("workspace://inputs/sales.csv")
    assert rel == "inputs/sales.csv"
    assert Path(abs_path).read_bytes() == data_v1

    with pytest.raises(ValueError):
        svc.resolve_local_path("../escape.txt")
    with pytest.raises(FileNotFoundError):
        svc.resolve_local_path("notes/missing.md")

    # mirror_output_file overwrites latest deliverable version at outputs/<name>
    out1 = svc.mirror_output_file("summary.md", b"v1")
    out2 = svc.mirror_output_file("summary.md", b"v2")
    assert out1 is not None and out2 is not None
    assert out2["path"] == "outputs/summary.md"
    assert Path(svc.resolve_local_path("outputs/summary.md")[1]).read_bytes() == b"v2"

    # remove_mirrored_input_by_sha256 removes exact matching input only
    sha_v1 = hashlib.sha256(data_v1).hexdigest()
    assert svc.remove_mirrored_input_by_sha256("sales.csv", sha_v1) is True
    assert not svc.remove_mirrored_input_by_sha256("sales.csv", sha_v1)
    remaining_inputs = [f["path"] for f in svc.list_files(area="inputs")]
    assert remaining_inputs == ["inputs/sales_xyz123.csv"]


# ---------------------------------------------------------------------------
# 2. HTTP upload auto-mirror & delete cleanup
# ---------------------------------------------------------------------------

def test_upload_auto_mirrors_to_inputs_and_delete_cleans_up(tmp_path: Path, monkeypatch):
    mgr, _bot, db_path = _make_bot_manager(tmp_path)
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(agent_files.router, prefix="/api/agent")
    alice = CurrentUser(subject="alice", claims={"iss": "", "tenant_id": ""}, roles=frozenset({"operator"}))
    app.dependency_overrides[current_user] = lambda: alice

    client = TestClient(app)
    payload_bytes = b"service,latency_ms\napi-gw,120\nauth,45\n"
    resp = client.post(
        "/api/agent/bots/bot_u/upload",
        files={"file": ("metrics.csv", payload_bytes, "text/csv")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["file"]["workspace_path"] == "inputs/metrics.csv"
    assert body["file"]["workspace_uri"] == "workspace://inputs/metrics.csv"

    svc = AgentWorkspaceService(
        mgr.get_workspace_dir("bot_u", user_id="alice"),
        db_path=db_path,
        bot_id="bot_u",
        owner_subject="alice",
    )
    _rel, abs_path = svc.resolve_local_path("workspace://inputs/metrics.csv")
    assert Path(abs_path).read_bytes() == payload_bytes

    # Deleting upload removes mirrored inputs/ file
    saved_name = body["file"]["saved_name"]
    assert mgr.delete_bot_file("bot_u", saved_name, user_id="alice") is True
    assert svc.list_files(area="inputs") == []


# ---------------------------------------------------------------------------
# 3. GeneratedFileSession publish mirroring (with DB cloud sync) & open()
# ---------------------------------------------------------------------------

def test_generated_files_publish_mirrors_to_outputs_and_open_hydrates_workspace(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_WORKSPACE_STORAGE", "db")
    mgr, _bot, db_path = _make_bot_manager(tmp_path)
    tokens = _enter_scope("alice")
    try:
        session = GeneratedFileSession(mgr, "bot_u", _save_generated_file, _confined_open)
        try:
            # Write scratch file and publish via publish_file()
            scratch = session.save_file("report.md", "# Daily Report\nOK\n", publish=False)
            assert scratch["published"] is False

            published = session.publish_file("report.md")
            assert published["published"] is True
            assert published["workspace_path"] == "outputs/report.md"
            assert published["workspace_uri"] == "workspace://outputs/report.md"

            # Verify DB cloud sync stored the mirrored output
            svc = AgentWorkspaceService(
                mgr.get_workspace_dir("bot_u", user_id="alice"),
                db_path=db_path,
                bot_id="bot_u",
                owner_subject="alice",
            )
            status = svc.storage_status()
            assert status["backend"] == "db"
            assert status["is_cloud"] is True

            # Write a note in workspace, delete local copy, verify GeneratedFileSession.open() hydrates it!
            svc.write_file("notes/memo.md", "cloud-hydrated memo", default_area="notes")
            note_abs = Path(svc.resolve_local_path("notes/memo.md", hydrate=False)[1])
            note_abs.unlink()
            assert not note_abs.exists()

            with session.open("workspace://notes/memo.md", "r", encoding="utf-8") as fh:
                assert fh.read() == "cloud-hydrated memo"
            assert note_abs.exists()

            # Direct <area>/<name> read also works
            with session.open("notes/memo.md", "r", encoding="utf-8") as fh:
                assert fh.read() == "cloud-hydrated memo"

            # Write mode MUST remain strictly confined to scratch work_dir (never mutates workspace/inputs)
            with session.open("scratch_out.txt", "w", encoding="utf-8") as fh:
                fh.write("temp")
            assert Path(session.work_dir, "scratch_out.txt").read_text(encoding="utf-8") == "temp"
            assert svc.list_files(area="inputs") == []
        finally:
            session.close()
    finally:
        _exit_scope(tokens)


# ---------------------------------------------------------------------------
# 4. Unified tools: grep_files, read_file_lines, sandbox_shell, read_file, query_table
# ---------------------------------------------------------------------------

def test_tools_work_natively_on_workspace_and_deduplicate_mirrors(tmp_path: Path):
    mgr, _bot, db_path = _make_bot_manager(tmp_path)
    tokens = _enter_scope("alice")
    try:
        # Create an uploaded file + mirror it identically into workspace/inputs/
        uploads_dir = Path(mgr.get_uploads_dir("bot_u", user_id="alice"))
        uploads_dir.mkdir(parents=True, exist_ok=True)
        dup_bytes = b"line1 UNIQUE_TOKEN_987\nline2 ok\n"
        (uploads_dir / "f_dup_app.log").write_bytes(dup_bytes)
        dup_sha = hashlib.sha256(dup_bytes).hexdigest()
        mgr.register_bot_file(
            "bot_u",
            file_id="f_dup",
            original_name="app.log",
            stored_name="f_dup_app.log",
            content_type="text/plain",
            size_bytes=len(dup_bytes),
            sha256=dup_sha,
            user_id="alice",
        )
        svc = AgentWorkspaceService(
            mgr.get_workspace_dir("bot_u", user_id="alice"),
            db_path=db_path,
            bot_id="bot_u",
            owner_subject="alice",
        )
        svc.mirror_input_file("app.log", dup_bytes, file_id="f_dup")

        # Agent writes a note and a CSV into workspace/
        write_tool = WriteWorkspaceFileTool("bot_u", mgr)
        write_tool.forward("notes/finding.md", "Root cause: UNIQUE_TOKEN_987\nSecond line\n")
        write_tool.forward("outputs/metrics.csv", "region,revenue\napac,120\nemea,80\n")

        # GrepFilesTool finds BOTH notes/finding.md and inputs/app.log, and does NOT double-count uploads/f_dup_app.log!
        grep = GrepFilesTool("bot_u", mgr)
        res_all = grep.forward("UNIQUE_TOKEN_987")
        assert res_all["total_matches"] == 2
        matched_files = {m["file"] for m in res_all["matches"]}
        assert matched_files == {"workspace://notes/finding.md", "workspace://inputs/app.log"}

        # GrepFilesTool single-file lookup via workspace:// and <area>/
        res_single = grep.forward("Root cause", filename="workspace://notes/finding.md")
        assert res_single["total_matches"] == 1
        res_area = grep.forward("Root cause", filename="notes/finding.md")
        assert res_area["total_matches"] == 1

        # ReadFileLinesTool reads workspace:// and basename fallback
        rl = ReadFileLinesTool("bot_u", mgr)
        lres = rl.forward("workspace://notes/finding.md", start_line=1, end_line=2)
        assert "L1: Root cause: UNIQUE_TOKEN_987" in lres["content"]
        lres_base = rl.forward("finding.md", start_line=1, end_line=1)
        assert "Root cause" in lres_base["content"]

        # ReadFileTool handles workspace:// text AND structured CSV summary
        rf = ReadFileTool("bot_u", mgr)
        assert "UNIQUE_TOKEN_987" in rf.forward("workspace://notes/finding.md")
        csv_summary = rf.forward("workspace://outputs/metrics.csv")
        assert "region" in csv_summary and "revenue" in csv_summary

        # QueryTableTool queries workspace:// CSV directly
        qt = QueryTableTool("bot_u", mgr)
        qt_out = qt.forward("workspace://outputs/metrics.csv", sql="SELECT SUM(revenue) AS total FROM data")
        assert "200" in qt_out

        # SandboxShellTool syncs workspace:// files with basename deduplication and publishes to workspace/outputs/
        fake_executor = MagicMock()
        fake_executor.execute_shell.return_value = {
            "ok": True,
            "exit_code": 0,
            "output": "ok\n",
            "duration_ms": 5,
            "cwd": "/work",
            "work_files": ["inputs/finding.md", "inputs/finding_2.md"],
            "exported_files": [
                {
                    "name": "exported.txt",
                    "content_b64": __import__("base64").b64encode(b"from-shell").decode("ascii"),
                }
            ],
        }
        svc.write_file("drafts/finding.md", "draft version", default_area="drafts")
        gen_sess = GeneratedFileSession(mgr, "bot_u", _save_generated_file, _confined_open)
        try:
            sh = SandboxShellTool("bot_u", mgr, executor_getter=lambda: fake_executor, generated_files=gen_sess)
            sh_res = sh.forward(
                "cat inputs/finding.md",
                sync_files=["workspace://notes/finding.md", "drafts/finding.md"],
                publish_files=["exported.txt"],
            )
            assert sh_res["ok"] is True
            sync_arg = fake_executor.execute_shell.call_args.kwargs["sync_files"]
            assert [item["name"] for item in sync_arg] == ["finding.md", "finding_2.md"]
            assert sh_res["published_files"][0]["workspace_uri"] == "workspace://outputs/exported.txt"
            _rel, exp_path = svc.resolve_local_path("outputs/exported.txt")
            assert Path(exp_path).read_bytes() == b"from-shell"
        finally:
            gen_sess.close()
    finally:
        _exit_scope(tokens)
