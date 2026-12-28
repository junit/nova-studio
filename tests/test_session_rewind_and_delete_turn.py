from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.checkpoint_store import StepCheckpointStore
from core.agent.workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore
from core.auth import CurrentUser, current_user


def _append_msg(
    mgr: BotManager,
    bot_id: str,
    role: str,
    content: str,
    *,
    timestamp: str | None = None,
    attachments: list[dict] | None = None,
    command: dict | None = None,
) -> str:
    payload: dict = {"role": role, "content": content}
    if timestamp is not None:
        payload["timestamp"] = timestamp
    if attachments is not None:
        payload["attachments"] = attachments
    if command is not None:
        payload["command"] = command
    mgr.metadata_store.append_message(
        bot_id=bot_id,
        message=payload,
        **mgr._metadata_scope(bot_id),
    )
    return mgr.get_history(bot_id)[-1]["id"]


def test_rewind_by_message_id_and_by_turns_clears_summary_sandbox_and_hitl(tmp_path: Path) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("Rewind Bot", "test")

    q1 = _append_msg(mgr, bot.id, "user", "Q1")
    _append_msg(mgr, bot.id, "assistant", "A1")
    q2 = _append_msg(
        mgr,
        bot.id,
        "user",
        "Q2",
        attachments=[{"id": "att-1", "name": "spec.md"}],
        command={"id": "skill:1", "version": "v1", "arguments": {"mode": "fast"}},
    )
    _append_msg(mgr, bot.id, "assistant", "A2")
    _append_msg(mgr, bot.id, "user", "Q3")
    _append_msg(mgr, bot.id, "assistant", "A3")

    mgr.metadata_store.upsert_summary(bot_id=bot.id, summary={"summary": "stale summary"})
    db_path = mgr.metadata_store.path
    ckpt_store = StepCheckpointStore(db_path)
    ckpt = ckpt_store.save_checkpoint(
        run_id="run_active_hitl",
        bot_id=bot.id,
        step_number=2,
        boundary_kind="waiting_approval",
        state={"pending_hitl": {"approval_id": "appr_1"}},
        owner_subject="local",
    )

    epoch_before = mgr.history_clear_epoch(bot.id)
    with patch("core.agent.engine.agent_engine.clear_sandbox") as mock_clear_sandbox:
        res = mgr.rewind_history(bot.id, message_id=q2)

    assert res is not None
    assert res["target_message_id"] == q2
    assert res["removed_count"] == 4
    assert res["remaining_count"] == 2
    assert res["restored_prompt"] == "Q2"
    assert res["restored_attachments"] == [{"id": "att-1", "name": "spec.md"}]
    assert res["restored_command"] == {"id": "skill:1", "version": "v1", "arguments": {"mode": "fast"}}
    assert res["workspace_restored"] is False
    assert mgr.history_clear_epoch(bot.id) > epoch_before
    mock_clear_sandbox.assert_called_once()

    remaining = mgr.get_history(bot.id)
    assert [m["id"] for m in remaining] == [q1, remaining[1]["id"]]
    assert [m["content"] for m in remaining] == ["Q1", "A1"]

    cleared_summary = mgr.metadata_store.get_summary(bot.id)
    assert cleared_summary is not None and cleared_summary.get("_cleared") is True

    updated_ckpt = ckpt_store.get_by_id(ckpt["checkpoint_id"])
    assert updated_ckpt is not None and updated_ckpt["status"] == "cancelled"

    # Rewind by turns=1 removes the sole remaining turn and returns Q1
    res_all = mgr.rewind_history(bot.id, turns=1)
    assert res_all is not None
    assert res_all["target_message_id"] == q1
    assert res_all["restored_prompt"] == "Q1"
    assert res_all["removed_count"] == 2
    assert res_all["remaining_count"] == 0
    assert mgr.get_history(bot.id) == []

    # Empty conversation returns None
    assert mgr.rewind_history(bot.id, turns=1) is None


def test_delete_middle_turn_preserves_surrounding_turns_and_clears_summary(tmp_path: Path) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("Delete Turn Bot", "test")

    _append_msg(mgr, bot.id, "user", "Q1")
    _append_msg(mgr, bot.id, "assistant", "A1")
    q2 = _append_msg(mgr, bot.id, "user", "Q2")
    _append_msg(mgr, bot.id, "assistant", "A2")
    _append_msg(mgr, bot.id, "user", "Q3")
    a3 = _append_msg(mgr, bot.id, "assistant", "A3")

    mgr.metadata_store.upsert_summary(bot_id=bot.id, summary={"summary": "stale before delete"})
    with patch("core.agent.engine.agent_engine.clear_sandbox") as mock_clear_sandbox:
        mid_res = mgr.delete_history_turn(bot.id, q2)

    assert mid_res is not None
    assert mid_res["removed_count"] == 2
    assert mid_res["remaining_count"] == 4
    assert mid_res["removed_tail"] is False
    assert mid_res["removed_prompt"] == "Q2"
    mock_clear_sandbox.assert_not_called()
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q3", "A3"]
    cleared_summary = mgr.metadata_store.get_summary(bot.id)
    assert cleared_summary is not None and cleared_summary.get("_cleared") is True

    # Deleting by assistant message ID removes the paired user+assistant turn and clears tail sandbox/HITL
    db_path = mgr.metadata_store.path
    ckpt_store = StepCheckpointStore(db_path)
    ckpt = ckpt_store.save_checkpoint(
        run_id="run_tail_hitl",
        bot_id=bot.id,
        step_number=1,
        boundary_kind="waiting_human_help",
        state={"pending_question": {"question_id": "q_1"}},
        owner_subject="local",
    )
    with patch("core.agent.engine.agent_engine.clear_sandbox") as mock_clear_sandbox:
        tail_res = mgr.delete_history_turn(bot.id, a3)

    assert tail_res is not None
    assert tail_res["removed_count"] == 2
    assert tail_res["remaining_count"] == 2
    assert tail_res["removed_tail"] is True
    assert tail_res["removed_prompt"] == "Q3"
    mock_clear_sandbox.assert_called_once()
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1"]

    updated_ckpt = ckpt_store.get_by_id(ckpt["checkpoint_id"])
    assert updated_ckpt is not None and updated_ckpt["status"] == "cancelled"


def test_rewind_and_delete_turn_http_routes_and_404(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("route_bot", "Route Bot", owner_id="local")
    _append_msg(mgr, bot.id, "user", "Q1")
    _append_msg(mgr, bot.id, "assistant", "A1")
    q2 = _append_msg(mgr, bot.id, "user", "Q2")
    _append_msg(mgr, bot.id, "assistant", "A2")
    _append_msg(mgr, bot.id, "user", "Q3")
    _append_msg(mgr, bot.id, "assistant", "A3")

    stopped: list[str] = []
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(
        agent_dependencies,
        "agent_run_manager",
        SimpleNamespace(stop_run=lambda bid, *_a, **_kw: stopped.append(bid)),
    )

    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="local",
        roles=frozenset({"operator"}),
        claims={},
    )
    client = TestClient(app)

    del_resp = client.post(
        f"/api/agent/bots/{bot.id}/turns/delete",
        json={"message_id": q2},
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["success"] is True
    assert del_resp.json()["removed_count"] == 2
    assert del_resp.json()["removed_prompt"] == "Q2"

    missing_del = client.post(
        f"/api/agent/bots/{bot.id}/turns/delete",
        json={"message_id": "nonexistent-msg"},
    )
    assert missing_del.status_code == 404

    rew_resp = client.post(
        f"/api/agent/bots/{bot.id}/rewind",
        json={"turns": 1, "restore_workspace": False},
    )
    assert rew_resp.status_code == 200
    assert rew_resp.json()["success"] is True
    assert rew_resp.json()["restored_prompt"] == "Q3"
    assert rew_resp.json()["remaining_count"] == 2

    missing_rew = client.post(
        f"/api/agent/bots/{bot.id}/rewind",
        json={"message_id": "nonexistent-msg"},
    )
    assert missing_rew.status_code == 404
    assert stopped == [bot.id, bot.id, bot.id, bot.id]


def test_rewind_restores_matching_workspace_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not ShadowGitRepo.is_available():
        pytest.skip("git executable unavailable for ShadowGitRepo")

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("Snapshot Rewind Bot", "test")
    work_tree = Path(mgr.get_workspace_dir(bot.id))
    git_dir = mgr.get_shadow_git_dir(bot.id)
    work_tree.mkdir(parents=True, exist_ok=True)
    snap_store = WorkspaceSnapshotStore(mgr.metadata_store.path)

    base_dt = datetime.now(UTC) - timedelta(seconds=20)
    _append_msg(mgr, bot.id, "user", "Q1", timestamp=base_dt.isoformat())
    _append_msg(mgr, bot.id, "assistant", "A1", timestamp=(base_dt + timedelta(seconds=1)).isoformat())

    target_file = work_tree / "note.txt"
    target_file.write_text("v1-before-turn2", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr("core.agent.workspace_snapshot.time.time", lambda: (base_dt + timedelta(seconds=2)).timestamp())
        snap_before = snap_store.capture_snapshot(str(work_tree), git_dir, bot_id=bot.id, label="before-q2")
    assert snap_before is not None

    q2 = _append_msg(mgr, bot.id, "user", "Q2", timestamp=(base_dt + timedelta(seconds=5)).isoformat())
    _append_msg(mgr, bot.id, "assistant", "A2", timestamp=(base_dt + timedelta(seconds=6)).isoformat())

    target_file.write_text("v2-after-turn2", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr("core.agent.workspace_snapshot.time.time", lambda: (base_dt + timedelta(seconds=10)).timestamp())
        snap_after = snap_store.capture_snapshot(str(work_tree), git_dir, bot_id=bot.id, label="after-q2")
    assert snap_after is not None

    res = mgr.rewind_history(bot.id, message_id=q2, restore_workspace=True)
    assert res is not None
    assert res["workspace_restored"] is True
    assert res["restored_snapshot_id"] == snap_before["snapshot_id"]
    assert target_file.read_text(encoding="utf-8") == "v1-before-turn2"


def test_fork_branch_include_target_false_excludes_user_message_and_handles_first_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("fork_bot", "Fork Bot", owner_id="local")
    q1 = _append_msg(mgr, bot.id, "user", "Q1")
    _append_msg(mgr, bot.id, "assistant", "A1")
    q2 = _append_msg(mgr, bot.id, "user", "Q2")
    _append_msg(mgr, bot.id, "assistant", "A2")

    stopped: list[str] = []
    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(
        agent_dependencies,
        "agent_run_manager",
        SimpleNamespace(stop_run=lambda bid, *_a, **_kw: stopped.append(bid)),
    )

    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="local",
        roles=frozenset({"operator"}),
        claims={},
    )
    client = TestClient(app)

    # Fork BEFORE middle turn Q2 via HTTP endpoint -> only Q1/A1 kept in new branch
    resp_mid = client.post(
        f"/api/agent/bots/{bot.id}/branches/fork",
        json={"from_message_id": q2, "capture_workspace": False, "include_target": False},
    )
    assert resp_mid.status_code == 200
    assert resp_mid.json()["success"] is True
    mid_branch_id = resp_mid.json()["branch"]["branch_id"]
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1"]

    # Switch back to main branch and verify original 4 messages are preserved intact
    from core.agent.session_branches import SessionBranchStore

    branch_store = SessionBranchStore(mgr.metadata_store.path)
    branches = branch_store.list_branches(bot.id, owner_subject="local")
    main_branch = next(b for b in branches if b["name"] == "main")
    assert main_branch["message_count"] == 4
    mgr.switch_session_branch(bot.id, main_branch["branch_id"])
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q2", "A2"]

    # Fork BEFORE first turn Q1 -> new branch starts empty, main branch remains intact
    resp_first = client.post(
        f"/api/agent/bots/{bot.id}/branches/fork",
        json={"from_message_id": q1, "capture_workspace": False, "include_target": False},
    )
    assert resp_first.status_code == 200
    first_branch_id = resp_first.json()["branch"]["branch_id"]
    assert first_branch_id != mid_branch_id
    assert mgr.get_history(bot.id) == []

    # Switching back to main still recovers all 4 messages
    mgr.switch_session_branch(bot.id, main_branch["branch_id"])
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q2", "A2"]
    assert stopped == [bot.id, bot.id]


def test_rewind_strict_workspace_rejects_without_deleting_history_when_snapshot_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.agent.bot_manager import RewindWorkspaceError

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("strict_rewind_bot", "Strict Rewind Bot", owner_id="local")
    _append_msg(mgr, bot.id, "user", "Q1")
    _append_msg(mgr, bot.id, "assistant", "A1")
    q2 = _append_msg(mgr, bot.id, "user", "Q2")
    _append_msg(mgr, bot.id, "assistant", "A2")

    mgr.metadata_store.upsert_summary(bot_id=bot.id, summary={"summary": "keep me"})
    ckpt_store = StepCheckpointStore(mgr.metadata_store.path)
    ckpt = ckpt_store.save_checkpoint(
        run_id="run_keep_hitl",
        bot_id=bot.id,
        step_number=1,
        boundary_kind="waiting_approval",
        state={"pending_hitl": {"approval_id": "appr_keep"}},
        owner_subject="local",
    )

    with pytest.raises(RewindWorkspaceError, match="未找到"):
        mgr.rewind_history(bot.id, message_id=q2, restore_workspace=True)

    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q2", "A2"]
    summary = mgr.metadata_store.get_summary(bot.id)
    assert summary is not None and summary.get("summary") == "keep me"
    saved_ckpt = ckpt_store.get_by_id(ckpt["checkpoint_id"])
    assert saved_ckpt is not None and saved_ckpt["status"] != "cancelled"

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(
        agent_dependencies,
        "agent_run_manager",
        SimpleNamespace(stop_run=lambda *_a, **_kw: None),
    )
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="local",
        roles=frozenset({"operator"}),
        claims={},
    )
    client = TestClient(app)

    resp = client.post(
        f"/api/agent/bots/{bot.id}/rewind",
        json={"message_id": q2, "restore_workspace": True},
    )
    assert resp.status_code == 409
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q2", "A2"]

    relaxed = mgr.rewind_history(
        bot.id,
        message_id=q2,
        restore_workspace=True,
        strict_workspace=False,
    )
    assert relaxed is not None
    assert relaxed["workspace_restored"] is False
    assert relaxed["strict_workspace"] is False
    assert relaxed.get("workspace_restore_error")
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1"]


def test_rewind_strict_workspace_rejects_on_revert_exception_and_compensates_on_db_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not ShadowGitRepo.is_available():
        pytest.skip("git executable unavailable for ShadowGitRepo")

    from core.agent.bot_manager import RewindWorkspaceError

    mgr = BotManager(data_dir=str(tmp_path / "data"))
    bot = mgr.create_bot("Compensate Rewind Bot", "test")
    work_tree = Path(mgr.get_workspace_dir(bot.id))
    git_dir = mgr.get_shadow_git_dir(bot.id)
    work_tree.mkdir(parents=True, exist_ok=True)
    snap_store = WorkspaceSnapshotStore(mgr.metadata_store.path)

    base_dt = datetime.now(UTC) - timedelta(seconds=20)
    _append_msg(mgr, bot.id, "user", "Q1", timestamp=base_dt.isoformat())
    _append_msg(mgr, bot.id, "assistant", "A1", timestamp=(base_dt + timedelta(seconds=1)).isoformat())

    target_file = work_tree / "note.txt"
    target_file.write_text("v1-before-turn2", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr("core.agent.workspace_snapshot.time.time", lambda: (base_dt + timedelta(seconds=2)).timestamp())
        snap_before = snap_store.capture_snapshot(str(work_tree), git_dir, bot_id=bot.id, label="before-q2")
    assert snap_before is not None

    q2 = _append_msg(mgr, bot.id, "user", "Q2", timestamp=(base_dt + timedelta(seconds=5)).isoformat())
    _append_msg(mgr, bot.id, "assistant", "A2", timestamp=(base_dt + timedelta(seconds=6)).isoformat())
    target_file.write_text("v2-after-turn2", encoding="utf-8")

    # Part 1: revert failure rejects before touching history
    with monkeypatch.context() as mp:
        def _boom(*_a, **_kw):
            raise RuntimeError("corrupt bundle")

        mp.setattr(WorkspaceSnapshotStore, "revert_to_snapshot", _boom)
        with pytest.raises(RewindWorkspaceError, match="corrupt bundle"):
            mgr.rewind_history(bot.id, message_id=q2, restore_workspace=True)
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q2", "A2"]
    assert target_file.read_text(encoding="utf-8") == "v2-after-turn2"

    # Part 2: DB rewind failure after workspace revert compensates workspace back to pre-rewind backup
    with monkeypatch.context() as mp:
        def _db_fail(**_kw):
            raise RuntimeError("db write failed")

        mp.setattr(mgr.metadata_store, "rewind_conversation", _db_fail)
        with pytest.raises(RuntimeError, match="db write failed"):
            mgr.rewind_history(bot.id, message_id=q2, restore_workspace=True)
    assert [m["content"] for m in mgr.get_history(bot.id)] == ["Q1", "A1", "Q2", "A2"]
    assert target_file.read_text(encoding="utf-8") == "v2-after-turn2"
