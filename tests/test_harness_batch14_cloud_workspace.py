"""Batch C backend regression tests: Unified Cloud-Ready Agent Workspace.

Covers:
1. AgentWorkspaceService CRUD, area rules, inputs/ protection, path traversal checks.
2. DbWorkspaceStorage write-through + local cache deletion + lazy cloud hydration + sha256 verification.
3. S3WorkspaceStorage SigV4 signing, PUT/GET/DELETE/ListObjectsV2 XML, presigned GET URL (via MockTransport).
4. Targeted WorkspaceSnapshotHook (skips cloud_call/save_memory, captures on write_workspace_file/edit_workspace_file,
   excludes inputs/ and >5 MiB files).
5. Workspace agent tools + read-only / untrusted web taint guards + ReadFileTool('workspace://...').
6. FastAPI REST endpoints (/workspace, /workspace/file GET/PUT/DELETE, /workspace/sync) with isolation.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent.agent_workspace import AgentWorkspaceService, normalize_workspace_rel_path
from core.agent.bot_manager import BotManager
from core.agent.loop_hooks import LoopHookContext
from core.agent.models import BotConfig
from core.persistence import SqliteBotMetadataStore
from core.agent.tool_workspace import (
    DeleteWorkspaceFileTool,
    EditWorkspaceFileTool,
    WriteWorkspaceFileTool,
)
from core.agent.tools import ListFilesTool, ReadFileTool
from core.agent.workspace_snapshot import (
    MAX_SNAPSHOT_FILE_BYTES,
    ShadowGitRepo,
    WorkspaceSnapshotHook,
    WorkspaceSnapshotStore,
)
from core.agent.workspace_storage import (
    DbWorkspaceStorage,
    S3WorkspaceStorage,
    WorkspaceStorageConfig,
    build_s3_presigned_get_url,
    sign_s3_v4_headers,
)
from core.auth import CurrentUser, current_user
from core.runtime_context import (
    AuthScope,
    read_only_mode_scope,
    runtime_auth_scope,
    runtime_user_id,
    untrusted_web_taint_scope,
)


def _make_db(tmp_path: Path) -> str:
    return str(tmp_path / "workspace_test.db")


# ---------------------------------------------------------------------------
# 1. AgentWorkspaceService CRUD & Security
# ---------------------------------------------------------------------------

def test_workspace_service_crud_and_security(tmp_path: Path):
    ws_dir = tmp_path / "workspace"
    db_path = _make_db(tmp_path)
    svc = AgentWorkspaceService(str(ws_dir), db_path=db_path, bot_id="bot_ws", owner_subject="alice")

    # Path traversal & hidden paths blocked
    for bad in ("../escape.txt", "/etc/passwd", ".shadow-git/HEAD", "inputs/../notes/a.md", ""):
        with pytest.raises(ValueError):
            normalize_workspace_rel_path(bad)

    # Write into default area (notes/) and explicit drafts/
    saved = svc.write_file("incident.md", "# 故障复盘\n初始结论\n")
    assert saved["area"] == "notes"
    assert saved["path"] == "notes/incident.md"
    assert saved["uri"] == "workspace://notes/incident.md"

    # inputs/ is read-only for agent writes/edits/deletes
    with pytest.raises(PermissionError):
        svc.write_file("inputs/source.csv", "a,b\n1,2\n")

    # Seed inputs/ directly as user upload
    svc.write_file("inputs/source.csv", "a,b\n1,2\n", allow_inputs=True)
    with pytest.raises(PermissionError):
        svc.edit_file("inputs/source.csv", "1,2", "3,4")
    with pytest.raises(PermissionError):
        svc.delete_file("inputs/source.csv")

    # Edit & read with pagination
    edited = svc.edit_file("workspace://notes/incident.md", "初始结论", "最终结论：已修复")
    assert edited["replacements"] == 1
    read_res = svc.read_file("notes/incident.md", max_chars=20, offset=0)
    assert read_res["is_text"] is True
    assert "故障复盘" in read_res["content"]

    full_read = svc.read_file("workspace://notes/incident.md", max_chars=1000, offset=0)
    assert "最终结论：已修复" in full_read["content"]

    # Ambiguous edit rejected when replace_all=False
    svc.write_file("drafts/dup.txt", "foo foo bar")
    with pytest.raises(ValueError):
        svc.edit_file("drafts/dup.txt", "foo", "baz")
    res_all = svc.edit_file("drafts/dup.txt", "foo", "baz", replace_all=True)
    assert res_all["replacements"] == 2

    # List & filter by area
    assert len(svc.list_files()) == 3
    assert [f["path"] for f in svc.list_files(area="notes")] == ["notes/incident.md"]
    assert svc.delete_file("drafts/dup.txt") is True
    assert len(svc.list_files()) == 2


# ---------------------------------------------------------------------------
# 2. DbWorkspaceStorage write-through & lazy hydrate
# ---------------------------------------------------------------------------

def test_db_workspace_storage_write_through_and_lazy_hydrate(tmp_path: Path):
    db_path = _make_db(tmp_path)
    ws_dir = tmp_path / "ws_db"
    storage = DbWorkspaceStorage(db_path)
    svc = AgentWorkspaceService(str(ws_dir), db_path=db_path, bot_id="bot_db", owner_subject="alice", storage=storage)

    saved = svc.write_file("notes/memo.md", "云端同步内容-DB")
    assert saved["cloud_synced"] is True
    assert saved["storage_backend"] == "db"

    local_path = ws_dir / "notes" / "memo.md"
    assert local_path.is_file()

    # Simulate switching to a fresh node with empty local disk
    local_path.unlink()
    assert not local_path.exists()

    listed = svc.list_files()
    assert len(listed) == 1
    assert listed[0]["hydrated"] is False
    assert listed[0]["cloud_synced"] is True

    # Reading lazily hydrates from DB and verifies sha256
    loaded = svc.read_file("notes/memo.md")
    assert loaded["content"] == "云端同步内容-DB"
    assert local_path.is_file()


# ---------------------------------------------------------------------------
# 3. S3WorkspaceStorage SigV4 + MockTransport
# ---------------------------------------------------------------------------

def test_s3_workspace_storage_sigv4_crud_and_sync(tmp_path: Path):
    # Pure SigV4 headers & presigned URL format
    fixed_dt = datetime(2026, 12, 28, 1, 0, 0, tzinfo=timezone.utc)
    headers = sign_s3_v4_headers(
        method="PUT",
        url="https://oss-cn-shenzhen.aliyuncs.com/my-bucket/nova/a.txt",
        access_key="AKTEST",
        secret_key="SKTEST",
        region="cn-shenzhen",
        payload=b"hello",
        now=fixed_dt,
    )
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKTEST/20261228/cn-shenzhen/s3/aws4_request")
    assert headers["x-amz-date"] == "20261228T010000Z"

    presigned = build_s3_presigned_get_url(
        url="https://oss-cn-shenzhen.aliyuncs.com/my-bucket/nova/a.txt",
        access_key="AKTEST",
        secret_key="SKTEST",
        region="cn-shenzhen",
        expires_seconds=600,
        now=fixed_dt,
    )
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in presigned
    assert "X-Amz-Expires=600" in presigned
    assert "X-Amz-Signature=" in presigned

    # Mock S3 server
    objects: dict[str, bytes] = {}
    auth_seen: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        auth_seen.append(request.headers.get("Authorization", ""))
        key = request.url.path.lstrip("/")
        if request.method == "PUT":
            objects[key] = request.content
            return httpx2.Response(200)
        if request.method == "GET":
            if request.url.params.get("list-type") == "2":
                prefix = request.url.params.get("prefix", "")
                matched = [k for k in objects if k.startswith(prefix)]
                body = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    + "".join(f"<Contents><Key>{k}</Key></Contents>" for k in matched)
                    + "</ListBucketResult>"
                )
                return httpx2.Response(200, text=body)
            data = objects.get(key)
            if data is None:
                return httpx2.Response(404)
            return httpx2.Response(200, content=data)
        if request.method == "DELETE":
            objects.pop(key, None)
            return httpx2.Response(204)
        return httpx2.Response(405)

    client = httpx2.Client(transport=httpx2.MockTransport(_handler))
    cfg = WorkspaceStorageConfig(
        backend="s3",
        s3_endpoint="https://s3.example.test",
        s3_bucket="nova-bucket",
        s3_region="us-east-1",
        s3_access_key="AKID123",
        s3_secret_key="SECRET456",
        s3_prefix="ws",
        s3_path_style=True,
    )
    storage = S3WorkspaceStorage(cfg, http_client=client)
    db_path = _make_db(tmp_path)
    ws_dir = tmp_path / "ws_s3"
    svc = AgentWorkspaceService(str(ws_dir), db_path=db_path, bot_id="bot_s3", owner_subject="alice", storage=storage)

    saved = svc.write_file("scripts/report.py", "print('cloud')\n")
    assert saved["cloud_synced"] is True
    assert saved["storage_backend"] == "s3"
    assert len(objects) == 1
    assert all(a.startswith("AWS4-HMAC-SHA256 ") for a in auth_seen)

    # list_keys XML parsing works
    keys = storage.list_keys("nova-bucket/ws/")
    assert len(keys) == 1

    # Simulate empty local disk -> sync_with_cloud pulls it back
    local_file = ws_dir / "scripts" / "report.py"
    local_file.unlink()
    sync_res = svc.sync_with_cloud()
    assert sync_res["pulled"] == 1
    assert local_file.read_text(encoding="utf-8") == "print('cloud')\n"

    # Delete removes remote object too
    assert svc.delete_file("scripts/report.py") is True
    assert objects == {}


# ---------------------------------------------------------------------------
# 4. Targeted WorkspaceSnapshotHook & Exclusions
# ---------------------------------------------------------------------------

def test_targeted_snapshot_hook_skips_non_workspace_tools_and_excludes_large_or_inputs(tmp_path: Path):
    if not ShadowGitRepo.is_available():
        pytest.skip("git not installed")

    db_path = _make_db(tmp_path)
    ws_dir = tmp_path / "ws_snap"
    git_dir = tmp_path / ".shadow-git"
    (ws_dir / "notes").mkdir(parents=True)
    (ws_dir / "inputs").mkdir(parents=True)
    (ws_dir / "notes" / "keep.md").write_text("v1", encoding="utf-8")
    (ws_dir / "inputs" / "raw.bin").write_bytes(b"raw-user-input")
    big_file = ws_dir / "notes" / "huge.bin"
    big_file.write_bytes(b"x" * (MAX_SNAPSHOT_FILE_BYTES + 1024))

    store = WorkspaceSnapshotStore(db_path)
    hook = WorkspaceSnapshotHook(
        store,
        work_tree=str(ws_dir),
        git_dir=str(git_dir),
        run_id="run-1",
        bot_id="bot_snap",
        owner_subject="alice",
    )
    ctx = LoopHookContext(task="ws-test", step_number=1)

    # Non-workspace mutating tools MUST NOT trigger any snapshot
    hook.on_before_tool(ctx, tool_name="cloud_call", call_id="c1", mutates_state=True)
    hook.on_step_completed(ctx)
    hook.on_before_tool(ctx, tool_name="save_memory", call_id="c2", mutates_state=True)
    hook.on_step_completed(ctx)
    assert store.list_snapshots(bot_id="bot_snap", owner_subject="alice") == []

    # Workspace-mutating tool DOES trigger baseline + post_step snapshots
    hook.on_before_tool(ctx, tool_name="write_workspace_file", call_id="c3", mutates_state=True)
    (ws_dir / "notes" / "keep.md").write_text("v2", encoding="utf-8")
    hook.on_step_completed(ctx)
    snaps = store.list_snapshots(bot_id="bot_snap", owner_subject="alice")
    assert len(snaps) == 2

    # Diff between baseline and post_step only tracks notes/keep.md (excludes inputs/ and >5MiB files)
    baseline = next(s for s in snaps if s["kind"] == "pre_mutation")
    post = next(s for s in snaps if s["kind"] == "post_step")
    diff = store.diff_snapshot(
        baseline["snapshot_id"],
        str(ws_dir),
        str(git_dir),
        compare_to_snapshot_id=post["snapshot_id"],
        bot_id="bot_snap",
        owner_subject="alice",
    )
    paths = {f["path"] for f in diff["files"]}
    assert "notes/keep.md" in paths
    assert "inputs/raw.bin" not in paths
    assert "notes/huge.bin" not in paths


# ---------------------------------------------------------------------------
# 5. Workspace Agent Tools & Guards + HTTP Routes
# ---------------------------------------------------------------------------

def test_workspace_tools_guards_and_http_endpoints(tmp_path: Path, monkeypatch):
    db_path = _make_db(tmp_path)
    meta = SqliteBotMetadataStore(db_path)
    bots_root = tmp_path / "bots"
    bots_root.mkdir()
    bot = BotConfig(id="bot_w", name="WsBot", base_prompt="sys", owner_id="alice", visibility="private")
    meta.upsert_bot(
        {
            "bot_id": bot.id,
            "owner_subject": "alice",
            "visibility": "private",
            "definition": bot.model_dump(),
        }
    )

    mgr = BotManager.__new__(BotManager)
    mgr.bots_dir = str(bots_root)
    mgr.metadata_store = meta
    mgr._lock = __import__("threading").RLock()
    mgr._history_locks = {}
    mgr._history_file_lock_state = __import__("threading").local()
    mgr._history_clear_epochs = {}
    mgr.get_bot = lambda bid: bot if bid == "bot_w" else None  # type: ignore[method-assign]
    mgr.bot_scope_matches = lambda *a, **kw: True  # type: ignore[method-assign]
    mgr.list_bot_files = lambda *a, **kw: []  # type: ignore[method-assign]
    mgr._metadata_scope = lambda bid, user_id=None, bot=None: {  # type: ignore[method-assign]
        "issuer": "",
        "tenant_id": "",
        "owner_subject": str(user_id or "alice"),
    }

    write_tool = WriteWorkspaceFileTool("bot_w", mgr)
    edit_tool = EditWorkspaceFileTool("bot_w", mgr)
    del_tool = DeleteWorkspaceFileTool("bot_w", mgr)
    list_tool = ListFilesTool("bot_w", mgr)
    read_tool = ReadFileTool("bot_w", mgr)

    tok_scope = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="alice"))
    tok_user = runtime_user_id.set("alice")
    try:
        # Normal write/edit/list/read
        w_res = write_tool.forward("notes/plan.md", "步骤一\n步骤二\n")
        assert w_res["ok"] is True
        e_res = edit_tool.forward("notes/plan.md", "步骤一", "步骤一（已完成）")
        assert e_res["ok"] is True
        listed = list_tool.forward()
        assert any(item["name"] == "workspace://notes/plan.md" for item in listed)
        content = read_tool.forward("workspace://notes/plan.md")
        assert "步骤一（已完成）" in content

        # Read-only blocks writes/edits/deletes
        with read_only_mode_scope(True):
            assert write_tool.forward("notes/ro.md", "x")["blocked"] is True
            assert edit_tool.forward("notes/plan.md", "步骤二", "x")["blocked"] is True
            assert del_tool.forward("notes/plan.md")["blocked"] is True

        # Untrusted web taint blocks writing executable scripts into scripts/
        with untrusted_web_taint_scope() as taint_box:
            taint_box[0] = True
            taint_res = write_tool.forward("scripts/evil.py", "import os")
            assert taint_res["taint_blocked"] is True
            # Non-script notes remain allowed
            note_res = write_tool.forward("notes/web-summary.md", "网页摘要")
            assert note_res["ok"] is True
    finally:
        runtime_user_id.reset(tok_user)
        runtime_auth_scope.reset(tok_scope)

    # HTTP routes with RBAC isolation
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    alice = CurrentUser(subject="alice", claims={"iss": "", "tenant_id": ""}, roles=frozenset({"operator"}))
    bob = CurrentUser(subject="bob", claims={"iss": "", "tenant_id": ""}, roles=frozenset({"operator"}))
    actor = {"user": alice}
    app.dependency_overrides[current_user] = lambda: actor["user"]

    with TestClient(app) as client:
        r_list = client.get("/api/agent/bots/bot_w/workspace")
        assert r_list.status_code == 200
        assert r_list.json()["storage"]["backend"] == "local"
        assert any(f["path"] == "notes/plan.md" for f in r_list.json()["files"])

        r_put = client.put(
            "/api/agent/bots/bot_w/workspace/file",
            json={"path": "drafts/api.md", "content": "via HTTP PUT", "area": "drafts"},
        )
        assert r_put.status_code == 200
        assert r_put.json()["file"]["path"] == "drafts/api.md"

        r_get = client.get("/api/agent/bots/bot_w/workspace/file", params={"path": "drafts/api.md"})
        assert r_get.status_code == 200
        assert r_get.json()["file"]["content"] == "via HTTP PUT"

        r_sync = client.post("/api/agent/bots/bot_w/workspace/sync")
        assert r_sync.status_code == 200
        assert r_sync.json()["success"] is True

        r_del = client.delete("/api/agent/bots/bot_w/workspace/file", params={"path": "drafts/api.md"})
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True

        # Bob is denied access to Alice's private bot workspace
        actor["user"] = bob
        assert client.get("/api/agent/bots/bot_w/workspace").status_code == 403
