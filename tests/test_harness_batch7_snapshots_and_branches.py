"""Batch 7 tests: Shadow Git workspace snapshots/revert and non-destructive session branching."""

from __future__ import annotations

import os
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.loop_hooks import LoopHookContext
from core.agent.models import BotConfig
from core.agent.session_branches import (
    SessionBranchStore,
    reset_session_branch_schema_cache,
)
from core.agent.workspace_snapshot import (
    ShadowGitRepo,
    WorkspaceSnapshotHook,
    WorkspaceSnapshotStore,
    reset_workspace_snapshot_schema_cache,
)
from core.auth import CurrentUser, current_user
from core.persistence import SqliteBotMetadataStore


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "batch7.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_workspace_snapshot_schema_cache()
    reset_session_branch_schema_cache()
    return str(db_file)


def test_shadow_git_repo_capture_diff_revert_and_validation(tmp_path: Path) -> None:
    if not ShadowGitRepo.is_available():
        pytest.skip("git not installed")

    work_tree = tmp_path / "uploads"
    git_dir = tmp_path / ".shadow-git"
    work_tree.mkdir()
    (work_tree / "report.txt").write_text("v1\nline2\n", encoding="utf-8")
    (work_tree / "keep.txt").write_text("unchanged\n", encoding="utf-8")

    db_path = _make_db(tmp_path)
    store = WorkspaceSnapshotStore(db_path)

    snap1 = store.capture_snapshot(
        str(work_tree),
        str(git_dir),
        bot_id="bot_1",
        label="initial",
        owner_subject="alice",
    )
    assert snap1 is not None
    assert not (work_tree / ".git").exists()
    assert not (work_tree / ".shadow-git").exists()

    # Deduplicate same tree returns None
    assert (
        store.capture_snapshot(
            str(work_tree),
            str(git_dir),
            bot_id="bot_1",
            owner_subject="alice",
            deduplicate_same_tree=True,
        )
        is None
    )

    # Modify, delete, and add files
    (work_tree / "report.txt").write_text("v2\nline2\nline3\n", encoding="utf-8")
    (work_tree / "keep.txt").unlink()
    (work_tree / "extra.txt").write_text("new file\n", encoding="utf-8")

    diff = store.diff_snapshot(
        snap1["snapshot_id"],
        str(work_tree),
        str(git_dir),
        bot_id="bot_1",
        owner_subject="alice",
    )
    assert diff["changed"] is True
    by_path = {f["path"]: f for f in diff["files"]}
    assert by_path["report.txt"]["status"] == "M"
    assert by_path["keep.txt"]["status"] == "D"
    assert by_path["extra.txt"]["status"] == "A"
    assert "v2" in diff["patch"]

    # Revert restores modified + deleted and removes added file, creating backup snapshot
    reverted = store.revert_to_snapshot(
        snap1["snapshot_id"],
        str(work_tree),
        str(git_dir),
        bot_id="bot_1",
        owner_subject="alice",
    )
    assert (work_tree / "report.txt").read_text(encoding="utf-8") == "v1\nline2\n"
    assert (work_tree / "keep.txt").read_text(encoding="utf-8") == "unchanged\n"
    assert not (work_tree / "extra.txt").exists()
    backup = reverted["backup_snapshot"]
    assert backup is not None
    assert backup["kind"] == "pre_revert_backup"

    # Undo the revert using the backup snapshot
    store.revert_to_snapshot(
        backup["snapshot_id"],
        str(work_tree),
        str(git_dir),
        bot_id="bot_1",
        owner_subject="alice",
    )
    assert (work_tree / "report.txt").read_text(encoding="utf-8") == "v2\nline2\nline3\n"
    assert not (work_tree / "keep.txt").exists()
    assert (work_tree / "extra.txt").read_text(encoding="utf-8") == "new file\n"

    # Reject malformed tree ID
    with pytest.raises(ValueError):
        ShadowGitRepo(str(work_tree), str(git_dir)).restore_tree("not-a-sha; rm -rf /")


def test_workspace_snapshot_hook_captures_only_mutating_steps(tmp_path: Path) -> None:
    if not ShadowGitRepo.is_available():
        pytest.skip("git not installed")

    db_path = _make_db(tmp_path)
    work_tree = tmp_path / "uploads"
    git_dir = tmp_path / ".shadow-git"
    work_tree.mkdir()
    (work_tree / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    store = WorkspaceSnapshotStore(db_path)
    hook = WorkspaceSnapshotHook(
        store,
        work_tree=str(work_tree),
        git_dir=str(git_dir),
        run_id="run_1",
        bot_id="bot_1",
        owner_subject="alice",
    )

    # Read-only tool does not capture any snapshot
    hook.on_before_tool(LoopHookContext(step_number=1, task="t"), tool_name="read_file", call_id="c1", mutates_state=False)
    hook.on_step_completed(LoopHookContext(step_number=1, task="t"))
    assert store.list_snapshots("bot_1", owner_subject="alice") == []

    # First mutating tool captures baseline; file modification triggers post_step snapshot
    hook.on_before_tool(LoopHookContext(step_number=2, task="t"), tool_name="run_python", call_id="c2", mutates_state=True)
    (work_tree / "data.csv").write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    hook.on_step_completed(LoopHookContext(step_number=2, task="t"))
    snaps = store.list_snapshots("bot_1", owner_subject="alice")
    assert len(snaps) == 2
    assert {s["kind"] for s in snaps} == {"pre_mutation", "post_step"}

    # No-op mutating step is deduplicated
    hook.on_before_tool(LoopHookContext(step_number=3, task="t"), tool_name="run_python", call_id="c3", mutates_state=True)
    hook.on_step_completed(LoopHookContext(step_number=3, task="t"))
    assert len(store.list_snapshots("bot_1", owner_subject="alice")) == 2


def test_session_branch_store_fork_switch_delete(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = SessionBranchStore(db_path)
    messages = [
        {"id": "m1", "role": "user", "content": "问题1"},
        {"id": "m2", "role": "assistant", "content": "回答1"},
        {"id": "m3", "role": "user", "content": "问题2"},
        {"id": "m4", "role": "assistant", "content": "回答2"},
    ]

    # Fork from m2 preserves full main history
    fork_branch, prefix = store.fork_from_message(
        "bot_1",
        current_messages=messages,
        from_message_id="m2",
        name="尝试另一条思路",
        owner_subject="alice",
    )
    assert [m["id"] for m in prefix] == ["m1", "m2"]
    assert fork_branch["is_active"] is True
    assert fork_branch["message_count"] == 2

    all_branches = store.list_branches("bot_1", owner_subject="alice")
    assert len(all_branches) == 2
    main_branch = next(b for b in all_branches if b["name"] == "main")
    assert main_branch["is_active"] is False
    assert main_branch["message_count"] == 4

    # Cannot delete active branch
    with pytest.raises(ValueError):
        store.delete_branch("bot_1", branch_id=fork_branch["branch_id"], owner_subject="alice")

    # Add a new message on fork branch and switch back to main
    fork_extended = [*prefix, {"id": "m3_alt", "role": "user", "content": "另一条提问"}]
    switched_main, restored_main_msgs = store.switch_branch(
        "bot_1",
        target_branch_id=main_branch["branch_id"],
        current_messages=fork_extended,
        owner_subject="alice",
    )
    assert switched_main["is_active"] is True
    assert [m["id"] for m in restored_main_msgs] == ["m1", "m2", "m3", "m4"]

    # Switch back to fork branch restores fork_extended
    switched_fork, restored_fork_msgs = store.switch_branch(
        "bot_1",
        target_branch_id=fork_branch["branch_id"],
        current_messages=restored_main_msgs,
        owner_subject="alice",
    )
    assert switched_fork["is_active"] is True
    assert [m["id"] for m in restored_fork_msgs] == ["m1", "m2", "m3_alt"]

    # Delete inactive main branch succeeds
    assert store.delete_branch("bot_1", branch_id=main_branch["branch_id"], owner_subject="alice") is True
    assert len(store.list_branches("bot_1", owner_subject="alice")) == 1


def test_snapshot_and_branch_http_endpoints(tmp_path: Path, monkeypatch) -> None:
    if not ShadowGitRepo.is_available():
        pytest.skip("git not installed")

    db_path = _make_db(tmp_path)
    meta = SqliteBotMetadataStore(db_path)
    bots_root = tmp_path / "bots"
    bots_root.mkdir()
    bot = BotConfig(id="bot_1", name="BranchBot", base_prompt="sys", owner_id="alice", visibility="private")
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
    mgr.get_bot = lambda bid: bot if bid == "bot_1" else None  # type: ignore[method-assign]
    mgr.bot_scope_matches = lambda *a, **kw: True  # type: ignore[method-assign]
    mgr._metadata_scope = lambda bid, user_id=None, bot=None: {  # type: ignore[method-assign]
        "issuer": "",
        "tenant_id": "",
        "owner_subject": str(user_id or "alice"),
    }

    uploads_dir = Path(mgr.get_uploads_dir("bot_1", user_id="alice"))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    (uploads_dir / "note.txt").write_text("before fork", encoding="utf-8")

    # Seed conversation history
    for mid, role, content in (
        ("u1", "user", "第一步"),
        ("a1", "assistant", "第一步完成"),
        ("u2", "user", "第二步"),
        ("a2", "assistant", "第二步完成"),
    ):
        meta.append_message(
            bot_id="bot_1",
            message={"id": mid, "role": role, "content": content},
            issuer="",
            tenant_id="",
            owner_subject="alice",
        )

    fake_run_mgr = MagicMock()
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", fake_run_mgr)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(subject="alice", roles=("admin",), claims={})
    client = TestClient(app)

    # Snapshot endpoints: create -> modify -> diff -> revert
    r_snap = client.post("/api/agent/bots/bot_1/snapshots", json={"label": "起点"})
    assert r_snap.status_code == 200
    snap_id = r_snap.json()["snapshot"]["snapshot_id"]
    assert len(client.get("/api/agent/bots/bot_1/snapshots").json()["snapshots"]) == 1

    (uploads_dir / "note.txt").write_text("after change", encoding="utf-8")
    r_diff = client.get(f"/api/agent/bots/bot_1/snapshots/{snap_id}/diff")
    assert r_diff.status_code == 200
    assert r_diff.json()["diff"]["changed"] is True

    r_rev = client.post(f"/api/agent/bots/bot_1/snapshots/{snap_id}/revert")
    assert r_rev.status_code == 200
    assert (uploads_dir / "note.txt").read_text(encoding="utf-8") == "before fork"

    # Branch endpoints: lazy main -> fork -> switch back -> delete fork
    r_list0 = client.get("/api/agent/bots/bot_1/branches")
    assert r_list0.status_code == 200
    assert [b["name"] for b in r_list0.json()["branches"]] == ["main"]

    r_fork = client.post(
        "/api/agent/bots/bot_1/branches/fork",
        json={"from_message_id": "a1", "name": "实验分支", "capture_workspace": True},
    )
    assert r_fork.status_code == 200
    fork_id = r_fork.json()["branch"]["branch_id"]
    assert [m["id"] for m in mgr.get_history("bot_1", limit=20, user_id="alice")] == ["u1", "a1"]

    # Deleting active branch -> 409
    assert client.delete(f"/api/agent/bots/bot_1/branches/{fork_id}").status_code == 409

    # Modify workspace on fork, then switch back to main with restore_workspace=True
    (uploads_dir / "note.txt").write_text("fork experiment", encoding="utf-8")
    main_id = next(
        b["branch_id"] for b in client.get("/api/agent/bots/bot_1/branches").json()["branches"] if b["name"] == "main"
    )
    r_switch = client.post(
        f"/api/agent/bots/bot_1/branches/{main_id}/switch",
        json={"restore_workspace": True},
    )
    assert r_switch.status_code == 200
    assert [m["id"] for m in mgr.get_history("bot_1", limit=20, user_id="alice")] == ["u1", "a1", "u2", "a2"]
    assert (uploads_dir / "note.txt").read_text(encoding="utf-8") == "before fork"

    # Delete inactive fork -> 200; delete again -> 404
    assert client.delete(f"/api/agent/bots/bot_1/branches/{fork_id}").status_code == 200
    assert client.delete(f"/api/agent/bots/bot_1/branches/{fork_id}").status_code == 404
