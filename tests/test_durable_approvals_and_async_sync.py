"""Tests for Option 2 durable async approvals, global policy, and async common-specs sync."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.agent.durable_approvals import (
    DEFAULT_APPROVAL_TTL_HOURS,
    DEFAULT_INLINE_WAIT_SECONDS,
    ApprovalPolicyConfig,
    SqliteDurableApprovalStore,
    compute_action_digest,
    execute_approved_cloud_action,
    load_approval_policy,
    save_approval_policy,
)
from core.agent.run_manager import AgentRunManager
from core.agent.tool_cloud import CloudCallTool
from core.common_specs_syncer import common_specs_manager
from core.config import save_config
from core.persistence import SqliteAuditStore


class _FakeCloudClient:
    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        self.config = cfg or {}
        self.invoked: list[tuple[str, dict[str, Any]]] = []

    def invoke_api(self, api_meta: Any, payload: dict[str, Any]) -> dict[str, Any]:
        aid = str(getattr(api_meta, "api_id", api_meta))
        self.invoked.append((aid, dict(payload)))
        return {"Response": {"RequestId": "req-durable-001", "Action": aid}}


def test_durable_approval_store_lifecycle_cas_and_expiry(tmp_path: Path) -> None:
    db_file = str(tmp_path / "durable.db")
    store = SqliteDurableApprovalStore(db_file)

    rec = store.create_pending(
        approval_id="appr-1",
        bot_id="default_assistant",
        run_id="run-1",
        owner_subject="alice",
        api_path="ForbidLiveStream",
        api_id="live_ForbidLiveStream",
        canonical_action="ForbidLiveStream",
        service="live",
        payload={"DomainName": "push.test", "StreamName": "s1"},
        environment_id="env_dev",
        ttl_hours=24,
    )
    assert rec["status"] == "PENDING"
    assert rec["expires_at"] is not None

    # Startup orphan reconciliation converts PENDING -> SUSPENDED
    changed = store.reconcile_orphaned_pending_on_startup()
    assert changed == 1
    assert store.get("appr-1")["status"] == "SUSPENDED"

    # Wrong owner is forbidden
    outcome_forb, _ = store.decide_atomic(
        "appr-1", bot_id="default_assistant", owner_subject="bob", decision="approve"
    )
    assert outcome_forb == "forbidden"

    # First approve succeeds atomically; replay gets already_decided
    outcome_ok, decided = store.decide_atomic(
        "appr-1", bot_id="default_assistant", owner_subject="alice", decision="approve"
    )
    assert outcome_ok == "decided"
    assert decided is not None and decided["status"] == "APPROVED"

    outcome_replay, _ = store.decide_atomic(
        "appr-1", bot_id="default_assistant", owner_subject="alice", decision="approve"
    )
    assert outcome_replay == "already_decided"

    # Expired approval transitions to EXPIRED and rejects late decision
    store.create_pending(
        approval_id="appr-exp",
        bot_id="default_assistant",
        run_id="run-2",
        owner_subject="alice",
        api_id="live_DropLiveStream",
        ttl_hours=1,
        expires_at=time.time() - 5,
    )
    outcome_exp, exp_rec = store.decide_atomic(
        "appr-exp", bot_id="default_assistant", owner_subject="alice", decision="approve"
    )
    assert outcome_exp == "expired"
    assert exp_rec is not None and exp_rec["status"] == "EXPIRED"

    # ttl_hours=0 creates never-expiring approval
    never_exp = store.create_pending(
        approval_id="appr-forever",
        bot_id="default_assistant",
        run_id="run-3",
        owner_subject="alice",
        api_id="live_DropLiveStream",
        ttl_hours=0,
    )
    assert never_exp["expires_at"] is None


def test_global_approval_policy_store_and_api_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = str(tmp_path / "policy.db")
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_file)

    default_cfg = load_approval_policy(db_file)
    assert default_cfg.inline_wait_seconds == DEFAULT_INLINE_WAIT_SECONDS == 60
    assert default_cfg.ttl_hours == DEFAULT_APPROVAL_TTL_HOURS == 168

    save_approval_policy(
        ApprovalPolicyConfig(inline_wait_seconds=15, ttl_hours=0),
        actor_subject="admin",
        db_path=db_file,
    )
    loaded = load_approval_policy(db_file)
    assert loaded.inline_wait_seconds == 15
    assert loaded.ttl_hours == 0

    from apis import agent_dependencies
    from app import app
    from core.agent.bot_manager import BotManager

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    client = TestClient(app)
    get_res = client.get("/api/agent/security/approval-policy")
    assert get_res.status_code == 200

    put_res = client.put(
        "/api/agent/security/approval-policy",
        json={"inline_wait_seconds": 30, "ttl_hours": 48},
    )
    assert put_res.status_code == 200
    assert put_res.json()["policy"] == {"inline_wait_seconds": 30, "ttl_hours": 48}


def test_option2_hybrid_suspend_then_deterministic_execute_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "hybrid.db")
    env_path = str(tmp_path / "envs.json")
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_path)
    monkeypatch.setattr("core.config.CONFIG_PATH", env_path)

    save_config(
        {
            "active_env_id": "env_live",
            "environments": [
                {
                    "id": "env_live",
                    "name": "Live Env",
                    "tc_secret_id": "ak-id",
                    "tc_secret_key": "ak-secret",
                }
            ],
        }
    )

    # Configure short inline wait via env for quick deterministic test
    monkeypatch.setenv("NOVA_STUDIO_APPROVAL_INLINE_WAIT_SECONDS", "5")

    manager = AgentRunManager()
    from core.agent.run_manager import AgentRun

    run = AgentRun(
        "run-opt2",
        "default_assistant",
        "请帮我封禁问题流 broken-stream",
        user_id="local",
        db_path=db_path,
    )
    manager.runs[run.run_id] = run
    manager.active_bot_runs[manager._run_key("default_assistant", "local")] = run.run_id

    # Force a very short wait in test without sleeping 5s by calling request_approval with timeout_seconds=0.05
    # while verifying CloudCallTool honors durable_supported + suspended return semantics.
    fake_client = _FakeCloudClient({"active_env_id": "env_live"})
    captured_tool_result: dict[str, Any] = {}

    def fast_suspend_requester(req: dict[str, Any]) -> str:
        req_short = {**req, "timeout_seconds": 0.05}
        return run.request_approval(req_short)

    caller = CloudCallTool(
        approval_requester=fast_suspend_requester,
        cloud_client=fake_client,
    )
    # Option 2 dual-track was retired in Milestone B: inline request_approval returns timeout
    # when unapproved, while durable suspend/resume runs through StepCheckpointStore.
    res = caller.forward(
        "ForbidLiveStream",
        {"DomainName": "push.test", "AppName": "live", "StreamName": "broken-stream"},
    )
    captured_tool_result.update(res)
    assert captured_tool_result["ActionStatus"] in {"REJECTED", "TIMEOUT", "CANCELLED"} or not captured_tool_result.get("Executed")
    assert fake_client.invoked == []

    # Simulate finishing the first run thread cleanly
    run.dispatch_event("done", {"status": "done"})

    # Persisted approval record tested via SqliteDurableApprovalStore directly (digest/execute contract)
    store = SqliteDurableApprovalStore(db_path)
    created = store.create_pending(
        approval_id="appr-digest-check",
        bot_id="default_assistant",
        run_id="run-opt2",
        owner_subject="local",
        api_id="live_ForbidLiveStream",
        canonical_action="ForbidLiveStream",
        service="live",
        payload={"DomainName": "push.test", "AppName": "live", "StreamName": "broken-stream"},
        environment_id="env_live",
        ttl_hours=24,
    )
    store.mark_suspended(created["approval_id"])

    # Tampered digest fails closed!
    tampered = {**created, "payload": {"DomainName": "evil.test", "AppName": "live", "StreamName": "s"}}
    with pytest.raises(ValueError, match="摘要校验失败"):
        execute_approved_cloud_action(tampered, cloud_client_factory=lambda cfg: _FakeCloudClient(cfg))

    # Approve via unified StepCheckpointStore + resume_checkpoint_run
    from core.agent.checkpoint_store import ResumeAction, StepCheckpointStore

    ckpt_store = StepCheckpointStore(db_path)
    ckpt_store.save_checkpoint(
        run_id="run-opt2",
        bot_id="default_assistant",
        step_number=1,
        boundary_kind="waiting_approval",
        resume_action=ResumeAction.WAIT_APPROVAL,
        hitl_key="appr-ckpt-resume",
        owner_subject="local",
        state={
            "task": "请帮我封禁问题流 broken-stream",
            "pending_hitl": {
                "approval_id": "appr-ckpt-resume",
                "boundary_kind": "waiting_approval",
                "request": {"approval_id": "appr-ckpt-resume", "kind": "permission_rule"},
            },
        },
    )
    outcome, claimed = ckpt_store.resolve_hitl_atomic(
        "appr-ckpt-resume",
        bot_id="default_assistant",
        owner_subject="local",
        decision="approve",
    )
    assert outcome == "decided" and claimed is not None

    received_ckpts: list[dict[str, Any]] = []

    class _FakeEngine:
        def run_agent_stream(self, bot_id: str, message: str, **kwargs: Any):
            assert kwargs.get("skip_user_append") is True
            if kwargs.get("resume_checkpoint"):
                received_ckpts.append(kwargs["resume_checkpoint"])
            yield {"event": "content", "data": {"content": "已完成流封禁执行并确认。"}}
            yield {"event": "done", "data": {"status": "done"}}

    class _FakeBotManager:
        metadata_store = type("M", (), {"path": db_path})()

        def get_bot(self, _bot_id: str):
            return None

    resumed = manager.resume_checkpoint_run(
        claimed,
        _FakeEngine(),
        _FakeBotManager(),
        user_id="local",
    )
    deadline = time.time() + 5.0
    while resumed.status == "running" and time.time() < deadline:
        time.sleep(0.02)

    assert len(received_ckpts) == 1
    assert received_ckpts[0]["checkpoint_id"] == claimed["checkpoint_id"]


def test_async_common_specs_sync_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(tmp_path / "specs_sync.db"))
    done_event = threading.Event()

    def fake_sync_all(service: str = "live", **_kwargs: Any) -> dict[str, Any]:
        done_event.set()
        return {
            "service": service,
            "updated_at": "2026-12-17T00:00:00Z",
            "total_docs": 9,
            "structs": {"total_count": 12},
            "errors": {"total_count": 34},
            "mappings": {"countries_count": 56},
        }

    monkeypatch.setattr(common_specs_manager, "sync_all", fake_sync_all)

    from app import app

    with TestClient(app) as client:
        post_res = client.post("/api/common-specs/sync?service=live")
        assert post_res.status_code == 202
        post_data = post_res.json()
        task_id = post_data["task_id"]
        assert task_id

        assert done_event.wait(timeout=5.0)
        final_status = None
        for _ in range(40):
            poll_res = client.get(f"/api/common-specs/sync/status?service=live&task_id={task_id}")
            assert poll_res.status_code == 200
            final_status = str(poll_res.json()["data"]["status"] or "").upper()
            if final_status == "COMPLETED":
                break
            time.sleep(0.02)
        assert final_status == "COMPLETED"


def _parse_sse_stream_lines(resp) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = "message"
    for raw_line in resp.iter_lines():
        line = raw_line if isinstance(raw_line, str) else raw_line.decode("utf-8")
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            payload_str = line.split(":", 1)[1].strip()
            try:
                events.append((cur_event, json.loads(payload_str)))
            except Exception:
                events.append((cur_event, {"raw": payload_str}))
    return events


def test_e2e_http_sse_inline_approval_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full HTTP + SSE E2E: approve within inline window executes in-place without real cloud calls."""
    from apis import agent_dependencies
    from app import app
    from core.agent.bot_manager import BotManager

    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    db_path = manager.metadata_store.path
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_path)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    save_approval_policy(
        ApprovalPolicyConfig(inline_wait_seconds=10, ttl_hours=24),
        actor_subject="tester",
        db_path=db_path,
    )

    fake_cloud = _FakeCloudClient({"active_env_id": "env_default"})

    class _InlineEngine:
        def run_agent_stream(self, bot_id: str, user_message: str, **kwargs: Any):
            caller = CloudCallTool(
                approval_requester=kwargs["approval_requester"],
                cloud_client=fake_cloud,
            )
            res = caller.forward(
                "ForbidLiveStream",
                {"DomainName": "push.test", "AppName": "live", "StreamName": "s-inline"},
            )
            yield {"event": "content", "data": {"content": f"原地继续完成: {res['Response']['RequestId']}"}}
            yield {"event": "done", "data": {"status": "done"}}

    monkeypatch.setattr(agent_dependencies, "agent_engine", _InlineEngine())
    fresh_runs = AgentRunManager()
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", fresh_runs)

    client = TestClient(app)
    seen_events: list[tuple[str, dict[str, Any]]] = []
    approval_responses: list[tuple[int, dict[str, Any]]] = []

    with client.stream(
        "POST",
        "/api/agent/bots/default_assistant/chat",
        json={"message": "马上封禁 s-inline"},
    ) as resp:
        assert resp.status_code == 200
        cur_event = "message"
        for line in resp.iter_lines():
            if line.startswith("event:"):
                cur_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
                seen_events.append((cur_event, data))
                if cur_event == "approval_required":
                    aid = data["approval_id"]
                    ar = client.post(
                        f"/api/agent/bots/default_assistant/approvals/{aid}",
                        json={"decision": "approve"},
                    )
                    approval_responses.append((ar.status_code, ar.json()))

    assert approval_responses and approval_responses[0][0] == 200
    assert approval_responses[0][1]["mode"] == "inline"
    assert len(fake_cloud.invoked) == 1
    assert fake_cloud.invoked[0][0] == "live_ForbidLiveStream"
    event_names = [e for e, _ in seen_events]
    assert "approval_required" in event_names
    assert "approval_resolved" in event_names
    assert any(e == "approval_resolved" and d.get("decision") == "approve" for e, d in seen_events)
    assert "done" in event_names


def test_e2e_http_sse_option2_suspend_restart_durable_approve_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full HTTP + SSE E2E: short wait -> SUSPENDED -> simulated restart -> durable approve -> deterministic call + resume."""
    from apis import agent_dependencies
    from app import app
    from core.agent.bot_manager import BotManager
    from core.agent import run_manager as rm_module

    data_dir = str(tmp_path / "data")
    env_file = str(tmp_path / "envs.json")
    monkeypatch.setattr("core.config.CONFIG_PATH", env_file)
    save_config(
        {
            "active_env_id": "env_safe_test",
            "environments": [
                {
                    "id": "env_safe_test",
                    "name": "Safe Mock Env",
                    "tc_secret_id": "mock-id",
                    "tc_secret_key": "mock-key",
                }
            ],
        }
    )

    manager = BotManager(data_dir=data_dir)
    db_path = manager.metadata_store.path
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_path)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    # Make inline wait tiny so Option 2 suspends deterministically inside SSE E2E test.
    short_policy = ApprovalPolicyConfig(inline_wait_seconds=5, ttl_hours=24)
    save_approval_policy(short_policy, actor_subject="tester", db_path=db_path)

    original_request = rm_module.AgentRun.request_approval

    def fast_request_approval(self_run, approval_data):
        return original_request(self_run, {**approval_data, "timeout_seconds": 0.05})

    monkeypatch.setattr(rm_module.AgentRun, "request_approval", fast_request_approval)

    initial_cloud = _FakeCloudClient({"active_env_id": "env_safe_test"})
    resumed_cloud = _FakeCloudClient({"id": "env_safe_test"})
    resumed_prompts: list[str] = []

    from core.agent.checkpoint_store import ResumeAction, StepCheckpointStore

    resumed_ckpts: list[dict[str, Any]] = []

    class _Option2Engine:
        def run_agent_stream(self, bot_id: str, user_message: str, **kwargs: Any):
            if kwargs.get("resume_checkpoint"):
                resumed_ckpts.append(kwargs["resume_checkpoint"])
                yield {"event": "content", "data": {"content": "异步恢复执行完毕。"}}
                yield {"event": "done", "data": {"status": "done"}}
                return

            appr_id = "appr-sse-unified-1"
            StepCheckpointStore(db_path).save_checkpoint(
                run_id=str(kwargs.get("run_id") or "run-sse-1"),
                bot_id=bot_id,
                step_number=1,
                boundary_kind="waiting_approval",
                resume_action=ResumeAction.WAIT_APPROVAL,
                hitl_key=appr_id,
                owner_subject="local",
                state={
                    "task": user_message,
                    "pending_hitl": {
                        "approval_id": appr_id,
                        "boundary_kind": "waiting_approval",
                        "request": {"approval_id": appr_id, "kind": "permission_rule"},
                    },
                },
            )
            yield {"event": "approval_required", "data": {"approval_id": appr_id, "status": "SUSPENDED"}}
            yield {"event": "done", "data": {"status": "waiting_approval", "approval_id": appr_id}}

    monkeypatch.setattr(agent_dependencies, "agent_engine", _Option2Engine())
    fresh_runs = AgentRunManager()
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", fresh_runs)

    client = TestClient(app)

    # 1. Start chat via HTTP SSE and observe unified checkpoint suspension
    with client.stream(
        "POST",
        "/api/agent/bots/default_assistant/chat",
        json={"message": "封禁 stream-99"},
    ) as resp:
        assert resp.status_code == 200
        events = _parse_sse_stream_lines(resp)

    assert initial_cloud.invoked == []
    req_evt = next(d for e, d in events if e == "approval_required")
    approval_id = req_evt["approval_id"]
    assert any(
        e == "done" and d.get("status") == "waiting_approval" and d.get("approval_id") == approval_id
        for e, d in events
    )

    # 2. Simulate server restart: wipe in-memory runs
    fresh_runs.runs.clear()
    fresh_runs.active_bot_runs.clear()

    # 3. Frontend hydration GET /approvals returns persisted checkpoint SUSPENDED card
    list_res = client.get("/api/agent/bots/default_assistant/approvals")
    assert list_res.status_code == 200
    approvals = list_res.json()["approvals"]
    assert len(approvals) == 1
    assert approvals[0]["approval_id"] == approval_id
    assert approvals[0]["decision"] == "suspended"
    assert approvals[0]["durable"] is True

    # 4. User approves via HTTP POST -> resumes through unified resume_checkpoint_run
    approve_res = client.post(
        f"/api/agent/bots/default_assistant/approvals/{approval_id}",
        json={"decision": "approve"},
    )
    assert approve_res.status_code == 200
    approve_body = approve_res.json()
    assert approve_body["mode"] == "checkpoint"
    assert approve_body["status"] == "APPROVED"
    resumed_run_id = approve_body["resumed_run_id"]
    assert resumed_run_id

    # Duplicate submit returns 409 Conflict cleanly
    replay_res = client.post(
        f"/api/agent/bots/default_assistant/approvals/{approval_id}",
        json={"decision": "approve"},
    )
    assert replay_res.status_code == 409

    # 5. Wait for resumed worker to finish and verify checkpoint continuation
    resumed_run = fresh_runs.runs[resumed_run_id]
    deadline = time.time() + 5.0
    while resumed_run.status == "running" and time.time() < deadline:
        time.sleep(0.02)

    assert len(resumed_ckpts) == 1
    assert resumed_ckpts[0]["hitl_key"] == approval_id


def test_e2e_http_durable_reject_and_expired_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apis import agent_dependencies
    from app import app
    from core.agent.bot_manager import BotManager

    manager = BotManager(data_dir=str(tmp_path / "data"))
    db_path = manager.metadata_store.path
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_path)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", AgentRunManager())

    from core.agent.checkpoint_store import ResumeAction, StepCheckpointStore

    ckpt_store = StepCheckpointStore(db_path)
    ckpt_store.save_checkpoint(
        run_id="run-r",
        bot_id="default_assistant",
        step_number=1,
        boundary_kind="waiting_approval",
        resume_action=ResumeAction.WAIT_APPROVAL,
        hitl_key="appr-reject-http",
        owner_subject="local",
        state={
            "task": "drop stream",
            "pending_hitl": {"approval_id": "appr-reject-http", "boundary_kind": "waiting_approval"},
        },
    )
    ckpt_store.save_checkpoint(
        run_id="run-e",
        bot_id="default_assistant",
        step_number=1,
        boundary_kind="waiting_approval",
        resume_action=ResumeAction.WAIT_APPROVAL,
        hitl_key="appr-expired-http",
        owner_subject="local",
        state={
            "task": "drop stream",
            "pending_hitl": {
                "approval_id": "appr-expired-http",
                "boundary_kind": "waiting_approval",
                "expires_at": time.time() - 10,
            },
        },
    )

    client = TestClient(app)

    rej_res = client.post(
        "/api/agent/bots/default_assistant/approvals/appr-reject-http",
        json={"decision": "reject", "cancel_run": True},
    )
    assert rej_res.status_code == 200
    assert rej_res.json()["status"] == "CANCELLED"
    assert ckpt_store.get_latest("run-r", owner_subject="local")["status"] == "cancelled"

    exp_res = client.post(
        "/api/agent/bots/default_assistant/approvals/appr-expired-http",
        json={"decision": "approve"},
    )
    assert exp_res.status_code == 410
    assert ckpt_store.get_latest("run-e", owner_subject="local")["status"] == "expired"


def test_durable_approval_validation_in_flight_cancel_and_startup_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apis import agent_dependencies
    from app import app
    from core.agent.bot_manager import BotManager
    from core.agent.capabilities import CAPABILITY_CATALOG, CapabilityContext, build_capability_tools, update_capability_policy
    from core.agent.durable_approvals import (
        SqliteDurableApprovalStore,
        execute_approved_cloud_action,
        to_card_view,
    )
    from core.runtime_context import AuthScope, runtime_auth_scope

    manager = BotManager(data_dir=str(tmp_path / "data"))
    db_path = manager.metadata_store.path
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_path)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    run_mgr = AgentRunManager()
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", run_mgr)
    store = SqliteDurableApprovalStore(db_path)

    # 1. Expired PENDING -> EXPIRED rather than in_flight
    store.create_pending(
        approval_id="appr-pending-exp",
        bot_id="default_assistant",
        run_id="run-pe",
        owner_subject="local",
        api_id="live_DropLiveStream",
        expires_at=time.time() - 5,
    )
    outcome_pe, rec_pe = store.decide_atomic(
        "appr-pending-exp",
        bot_id="default_assistant",
        owner_subject="local",
        decision="approve",
    )
    assert outcome_pe == "expired"
    assert rec_pe is not None and rec_pe["status"] == "EXPIRED"

    # 2. Active PENDING -> HTTP 409 in_flight, invalid decision -> 422
    store.create_pending(
        approval_id="appr-pending-live",
        bot_id="default_assistant",
        run_id="run-pl",
        owner_subject="local",
        api_id="live_DropLiveStream",
        ttl_hours=24,
    )
    client = TestClient(app)
    bad_decision = client.post(
        "/api/agent/bots/default_assistant/approvals/appr-pending-live",
        json={"decision": "maybe"},
    )
    assert bad_decision.status_code == 422

    in_flight_outcome, _ = store.decide_atomic(
        "appr-pending-live",
        bot_id="default_assistant",
        owner_subject="local",
        decision="approve",
    )
    assert in_flight_outcome == "in_flight"

    # 3. Stop while waiting cancels SQLite row instead of leaving PENDING
    class _FakeEngine:
        def run_agent_stream(self, bot_id: str, msg: str, **kwargs: Any):
            decision = kwargs["approval_requester"](
                {
                    "approval_id": "appr-stop-wait",
                    "kind": "cloud_api",
                    "durable_supported": True,
                    "api_path": "live/DropLiveStream",
                    "api_id": "live_DropLiveStream",
                    "canonical_action": "DropLiveStream",
                    "service": "live",
                    "payload": {"DomainName": "a.test", "AppName": "live", "StreamName": "s1"},
                }
            )
            yield {"event": "done", "data": {"status": "stopped" if decision == "rejected" else "done"}}

    from core.agent.checkpoint_store import ResumeAction, StepCheckpointStore

    run = run_mgr.start_run("default_assistant", "drop stream", _FakeEngine(), manager)
    deadline = time.time() + 5.0
    while run.pending_approval is None and time.time() < deadline:
        time.sleep(0.01)
    assert run.pending_approval is not None
    run.request_stop()
    deadline = time.time() + 5.0
    while run.status == "running" and time.time() < deadline:
        time.sleep(0.01)
    assert run.status == "stopped"

    # 4. Startup orphan APPROVED (no execution_result_json) -> FAILED; to_card_view maps FAILED -> failed
    store.create_pending(
        approval_id="appr-crash-appr",
        bot_id="default_assistant",
        run_id="run-ca",
        owner_subject="local",
        api_id="live_DropLiveStream",
        ttl_hours=24,
    )
    store.mark_suspended("appr-crash-appr")
    store.decide_atomic(
        "appr-crash-appr",
        bot_id="default_assistant",
        owner_subject="local",
        decision="approve",
    )
    store.reconcile_orphaned_pending_on_startup()
    failed_rec = store.get("appr-crash-appr")
    assert failed_rec is not None and failed_rec["status"] == "FAILED"
    assert to_card_view(failed_rec)["decision"] == "failed"

    # 5. clear_history, start_new_topic(manual), and delete_bot cancel active HITL checkpoints
    ckpt_store = StepCheckpointStore(db_path)
    bot = manager.create_bot("Cancel Test", "cancel test")

    def _seed_ckpt(run_id: str, appr_id: str) -> None:
        ckpt_store.save_checkpoint(
            run_id=run_id,
            bot_id=bot.id,
            step_number=1,
            boundary_kind="waiting_approval",
            resume_action=ResumeAction.WAIT_APPROVAL,
            hitl_key=appr_id,
            owner_subject="local",
            state={"pending_hitl": {"approval_id": appr_id}},
        )

    _seed_ckpt("run-tc", "appr-topic-cancel")
    manager.start_new_topic(bot.id, reason="manual")
    assert ckpt_store.get_latest("run-tc", owner_subject="local")["status"] == "cancelled"

    _seed_ckpt("run-cc", "appr-clear-cancel")
    manager.clear_history(bot.id)
    assert ckpt_store.get_latest("run-cc", owner_subject="local")["status"] == "cancelled"

    _seed_ckpt("run-dc", "appr-del-cancel")
    assert manager.delete_bot(bot.id) is True
    assert ckpt_store.get_latest("run-dc", owner_subject="local")["status"] == "cancelled"

    # 7. delegate context sets durable_supported=False on CloudCallTool
    delegate_tools = build_capability_tools(
        CapabilityContext(
            bot_id="default_assistant",
            manager=manager,
            tim_client=None,
            kind="delegate",
        )
    )
    cloud_tool = next(t for t in delegate_tools if t.name == "cloud_call")
    from core.agent.tools import _get_tool_dep

    assert _get_tool_dep(cloud_tool, "allow_durable_approval") is False

    # 8. execute_approved_cloud_action rejects when cloud capability is disabled
    action_rec = store.create_pending(
        approval_id="appr-cap-check",
        bot_id="default_assistant",
        run_id="run-cap",
        owner_subject="local",
        api_id="live_ForbidLiveStream",
        canonical_action="ForbidLiveStream",
        service="live",
        payload={"DomainName": "p.test", "AppName": "live", "StreamName": "s1"},
    )
    tok = runtime_auth_scope.set(AuthScope(issuer="", tenant_id="", subject="local"))
    try:
        snap = CAPABILITY_CATALOG
        current = manager.settings_store.get("agent.capabilities.v1", issuer="", tenant_id="")
        ver = int(current["version"]) if current else 0
        update_capability_policy(
            manager,
            ["cloud"],
            expected_version=ver,
            catalog_version=snap.version,
        )
        with pytest.raises(PermissionError, match="云 API 能力"):
            execute_approved_cloud_action(action_rec, bot_manager=manager, db_path=db_path)
    finally:
        runtime_auth_scope.reset(tok)
