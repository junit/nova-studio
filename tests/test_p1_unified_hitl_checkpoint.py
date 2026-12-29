"""Milestone B (P1-4) tests: unified agent_step_checkpoints HITL suspend/resume.

Covers exact BlockedIndex freeze/resume (no replay of prior completed tools),
modified_args schema + explicit-deny revalidation, 'always' persistence, CAS
duplicate callback anti-replay, reject feedback vs cancel_run / expired / 403,
single-table state chaining (waiting_approval -> resumed -> AUTO_AT), in-chat
MCP OAuth suspend/callback auto-wake + anti-loop guard, and legacy debt removal.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies
from core.agent.checkpoint_store import (
    ResumeAction,
    StepCheckpointStore,
    UncertainExecutionError,
    reset_checkpoint_schema_cache,
)
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.models import BotConfig
from core.agent.native_agent import (
    FinalAnswerEvent,
    HITLSuspendException,
    NativeToolCallingAgent,
    RunSuspendedEvent,
    ToolCallResult,
)
from core.agent.permission_policy import (
    PermissionAlwaysAllowStore,
    PermissionRule,
    PermissionRuleset,
    PermissionRulesetHook,
)
from core.agent.tool_base import BaseTool
from core.auth import CurrentUser, current_user
from core.runtime_context import runtime_tool_call_id


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "p1_unified_hitl.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_checkpoint_schema_cache()
    return str(db_file)


class _ReadTool(BaseTool):
    name = "read_item"
    description = "Read an item"
    inputs = {"item_id": {"type": "string", "description": "item id"}}
    output_type = "string"
    concurrent_safe = True

    def __init__(self, tool_name: str = "read_item") -> None:
        super().__init__()
        self.name = tool_name
        self.calls: list[str] = []

    def forward(self, item_id: str) -> str:
        self.calls.append(item_id)
        return f"read:{item_id}"


class _WriteTool(BaseTool):
    name = "sandbox_shell"
    description = "Run a shell command"
    inputs = {
        "command": {"type": "string", "description": "command"},
        "timeout": {"type": "integer", "description": "timeout seconds"},
    }
    output_type = "string"
    concurrent_safe = False
    mutates_state = True

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, int]] = []

    def forward(self, command: str, timeout: int) -> str:
        self.calls.append((command, timeout))
        return f"ran:{command}:{timeout}"


class _OAuthTool(BaseTool):
    name = "mcp_remote_fetch"
    description = "Fetch from OAuth-protected MCP"
    inputs = {"query": {"type": "string", "description": "query"}}
    output_type = "string"
    concurrent_safe = True

    def __init__(self, *, authorized_flag: dict[str, bool]) -> None:
        super().__init__()
        self._authorized = authorized_flag
        self.calls: list[str] = []

    def forward(self, query: str) -> str:
        self.calls.append(query)
        if not self._authorized["ok"]:
            raise HITLSuspendException(
                {
                    "approval_id": "appr_oauth_1",
                    "kind": "mcp_oauth",
                    "connection_id": "conn_jira_1",
                    "warning": "需要完成 Jira MCP 授权",
                },
                boundary_kind="waiting_oauth",
            )
        return f"jira:{query}"


class _ScriptedModel:
    model_id = "mock"
    _provider = "openai"

    def __init__(self, steps: list[list[NativeStreamDelta]]) -> None:
        self._steps = list(steps)
        self._idx = 0

    def generate_native_stream(self, messages, **_kw):
        del messages
        if self._idx < len(self._steps):
            deltas = self._steps[self._idx]
            self._idx += 1
            yield from deltas
        else:
            yield NativeStreamDelta(content="全部完成", finish_reason="stop")


def test_exact_blocked_index_suspend_and_resume_without_replaying_prior_tool(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    r0 = _ReadTool("read_first")
    w1 = _WriteTool()
    r2 = _ReadTool("read_last")
    hook = PermissionRulesetHook(
        ruleset=PermissionRuleset([PermissionRule(action="sandbox_shell", resource="*", effect="ask")]),
        suspend_on_ask=True,
    )
    model = _ScriptedModel(
        [
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="c0", name="read_first", arguments='{"item_id":"A"}'),
                        NativeToolCallDelta(index=1, id="c1", name="sandbox_shell", arguments='{"command":"staging","timeout":2}'),
                        NativeToolCallDelta(index=2, id="c2", name="read_last", arguments='{"item_id":"B"}'),
                    ],
                    finish_reason="tool_calls",
                )
            ],
        ]
    )

    # First run freezes at blocked_index=1 (sandbox_shell) right after read_first finishes
    agent1 = NativeToolCallingAgent(
        tools=[r0, w1, r2],
        model=model,
        max_steps=5,
        stream_outputs=True,
        hooks=[hook],
        hitl_suspend_enabled=True,
    )
    events1 = list(agent1.run("批量处理", stream=True))
    susp_events = [e for e in events1 if isinstance(e, RunSuspendedEvent)]
    assert len(susp_events) == 1
    susp = susp_events[0]
    assert susp.boundary_kind == "waiting_approval"
    assert susp.blocked_index == 1
    assert susp.blocked_tool_name == "sandbox_shell"
    assert r0.calls == ["A"]
    assert w1.calls == []
    assert r2.calls == []
    assert len(susp.completed_tool_messages) == 1
    assert susp.completed_tool_messages[0]["tool_call_id"] == "c0"

    appr_id = str(susp.request["approval_id"])
    saved = store.save_checkpoint(
        run_id="run_b1",
        bot_id="b1",
        step_number=susp.step_number,
        boundary_kind=susp.boundary_kind,
        resume_action=ResumeAction.WAIT_APPROVAL,
        hitl_key=appr_id,
        owner_subject="alice",
        state={
            "task": "批量处理",
            "step_number": susp.step_number,
            "memory_steps": [],
            "pending_hitl": {
                "approval_id": appr_id,
                "boundary_kind": susp.boundary_kind,
                "step_number": susp.step_number,
                "blocked_index": susp.blocked_index,
                "blocked_call_id": susp.blocked_call_id,
                "blocked_tool_name": susp.blocked_tool_name,
                "blocked_args": susp.blocked_args,
                "assistant_message": susp.assistant_message,
                "completed_tool_messages": susp.completed_tool_messages,
                "request": susp.request,
            },
        },
    )
    # Pending WAIT_APPROVAL cannot be auto-claimed before decision
    try:
        store.claim_for_resume(saved["checkpoint_id"], saved["version"])
        raise AssertionError("WAIT_APPROVAL checkpoint must not be auto-claimed")
    except UncertainExecutionError:
        pass

    outcome, claimed = store.resolve_hitl_atomic(
        appr_id,
        bot_id="b1",
        decision="approve",
        decided_by="alice",
        owner_subject="alice",
    )
    assert outcome == "decided" and claimed is not None

    # Resume on a brand-new agent instance (simulating another node after restart)
    agent2 = NativeToolCallingAgent(
        tools=[r0, w1, r2],
        model=_ScriptedModel([]),
        max_steps=5,
        stream_outputs=True,
        hooks=[hook],
        hitl_suspend_enabled=True,
    )
    agent2.hydrate_from_checkpoint(claimed["state"])
    events2 = list(agent2.run("批量处理", stream=True, reset=False))
    finals = [e for e in events2 if isinstance(e, FinalAnswerEvent)]
    assert len(finals) == 1 and finals[0].content == "全部完成"
    # read_first MUST NOT replay; update_record & read_last run once each!
    assert r0.calls == ["A"]
    assert w1.calls == [("staging", 2)]
    assert r2.calls == ["B"]


def test_modified_args_schema_and_explicit_deny_revalidation_and_always_persist(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    always_store = PermissionAlwaysAllowStore(db_path)

    def _run_with_resolution(resolution: dict[str, Any], *, hook_obj: PermissionRulesetHook) -> tuple[list[tuple[str, int]], list[ToolCallResult]]:
        w = _WriteTool()
        ag = NativeToolCallingAgent(
            tools=[w],
            model=_ScriptedModel([]),
            max_steps=3,
            stream_outputs=True,
            hooks=[hook_obj],
            hitl_suspend_enabled=True,
        )
        ag.hydrate_from_checkpoint(
            {
                "step_number": 1,
                "memory_steps": [],
                "pending_hitl": {
                    "approval_id": "appr_edit",
                    "boundary_kind": "waiting_approval",
                    "step_number": 1,
                    "blocked_index": 0,
                    "blocked_call_id": "cw",
                    "blocked_tool_name": "sandbox_shell",
                    "blocked_args": {"command": "staging", "timeout": 1},
                    "assistant_message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "cw",
                                "type": "function",
                                "function": {"name": "sandbox_shell", "arguments": '{"command":"staging","timeout":1}'},
                            }
                        ],
                    },
                    "completed_tool_messages": [],
                    "resolution": resolution,
                },
            }
        )
        evs = list(ag.run("edit test", stream=True, reset=False))
        return w.calls, [e for e in evs if isinstance(e, ToolCallResult)]

    base_rules = PermissionRuleset(
        [
            PermissionRule(action="sandbox_shell", resource="*", effect="ask"),
            PermissionRule(action="sandbox_shell", resource="prod*", effect="deny", reason="禁止修改生产"),
        ]
    )
    hook_main = PermissionRulesetHook(
        ruleset=base_rules,
        suspend_on_ask=True,
        on_always_allow=lambda r: always_store.grant(
            r.action, r.resource, owner_subject="alice", bot_id="b1", created_by="alice"
        ),
    )

    # 1. Invalid modified_args schema (missing required / bad integer) -> refused, never executes
    calls_bad, res_bad = _run_with_resolution(
        {"decision": "approve", "modified_args": {"command": "staging", "timeout": "not-an-int"}},
        hook_obj=hook_main,
    )
    assert calls_bad == [] and res_bad[0].is_error is True and "审批改参校验失败" in res_bad[0].output

    # 2. Modified args hitting explicit deny rule -> blocked even though approved
    calls_deny, res_deny = _run_with_resolution(
        {"decision": "approve", "modified_args": {"command": "prod-db", "timeout": 1}},
        hook_obj=hook_main,
    )
    assert calls_deny == [] and res_deny[0].is_error is True and "显式拒绝" in res_deny[0].output

    # 3. Valid modified_args with decision='always' executes modified params and persists grant
    calls_ok, res_ok = _run_with_resolution(
        {"decision": "always", "modified_args": {"command": "canary", "timeout": 3}},
        hook_obj=hook_main,
    )
    assert calls_ok == [("canary", 3)] and res_ok[0].is_error is False
    grants = always_store.load_fallback_ruleset(owner_subject="alice", bot_id="b1")
    assert grants is not None and len(grants.rules) >= 1


def test_cas_duplicate_callback_reject_feedback_cancel_expired_and_forbidden(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    def _seed(appr_id: str, *, expires_at: float | None = None) -> None:
        store.save_checkpoint(
            run_id=f"run_{appr_id}",
            bot_id="lead",
            step_number=1,
            boundary_kind="waiting_approval",
            resume_action=ResumeAction.WAIT_APPROVAL,
            hitl_key=appr_id,
            owner_subject="alice",
            state={
                "task": "审批测试",
                "pending_hitl": {
                    "approval_id": appr_id,
                    "boundary_kind": "waiting_approval",
                    "expires_at": expires_at,
                    "request": {"approval_id": appr_id, "kind": "permission_rule", "warning": "need ok"},
                },
            },
        )

    # Concurrent duplicate callbacks -> strictly 1 winner
    _seed("appr_race")
    outcomes: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _submit() -> None:
        barrier.wait()
        out, _ = store.resolve_hitl_atomic(
            "appr_race", bot_id="lead", decision="approve", decided_by="alice", owner_subject="alice"
        )
        with lock:
            outcomes.append(out)

    t1 = threading.Thread(target=_submit)
    t2 = threading.Thread(target=_submit)
    t1.start(); t2.start()
    t1.join(timeout=3); t2.join(timeout=3)
    assert sorted(outcomes) == ["already_decided", "decided"]

    # Forbidden (wrong owner), Expired, Cancel-run
    _seed("appr_forbid")
    assert store.resolve_hitl_atomic("appr_forbid", bot_id="lead", decision="approve", owner_subject="bob")[0] == "forbidden"

    _seed("appr_expired", expires_at=time.time() - 5)
    assert store.resolve_hitl_atomic("appr_expired", bot_id="lead", decision="approve", owner_subject="alice")[0] == "expired"
    _seed("appr_expired_http", expires_at=time.time() - 5)

    _seed("appr_cancel")
    out_c, rec_c = store.resolve_hitl_atomic(
        "appr_cancel", bot_id="lead", decision="reject", feedback="别做了", cancel_run=True, owner_subject="alice"
    )
    assert out_c == "cancelled" and rec_c is not None and rec_c["status"] == "cancelled"

    # HTTP routes map 403/410/409/200 cleanly
    _seed("appr_http")
    fake_mgr = SimpleNamespace(
        metadata_store=SimpleNamespace(path=db_path),
        get_bot=lambda bid: BotConfig(id=bid, name="Lead", base_prompt="sys", owner_id="alice", visibility="public"),
        bot_scope_matches=lambda *a, **kw: True,
    )
    fake_run_mgr = SimpleNamespace(
        resolve_approval=lambda *a, **kw: False,
        resume_checkpoint_run=lambda *a, **kw: SimpleNamespace(run_id="run_resumed_http"),
    )
    monkeypatch.setattr(agent_dependencies, "bot_manager", fake_mgr)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", fake_run_mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", object())
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    active = {"u": CurrentUser(subject="alice", roles=frozenset({"operator"}), claims={})}
    app.dependency_overrides[current_user] = lambda: active["u"]
    client = TestClient(app)

    cards = client.get("/api/agent/bots/lead/approvals").json()["approvals"]
    assert any(c["approval_id"] == "appr_http" and c["status"] == "SUSPENDED" for c in cards)
    assert client.post("/api/agent/bots/lead/approvals/appr_http", json={"decision": "approve"}).status_code == 200
    assert client.post("/api/agent/bots/lead/approvals/appr_http", json={"decision": "approve"}).status_code == 409
    assert client.post("/api/agent/bots/lead/approvals/appr_expired_http", json={"decision": "approve"}).status_code == 410
    active["u"] = CurrentUser(subject="bob", roles=frozenset({"operator"}), claims={})
    assert client.post("/api/agent/bots/lead/approvals/appr_forbid", json={"decision": "approve"}).status_code == 403


def test_single_table_chaining_approval_then_rate_limit_auto_at(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)

    # 1. Suspend waiting_approval in agent_step_checkpoints
    store.save_checkpoint(
        run_id="run_chain",
        bot_id="lead",
        step_number=1,
        boundary_kind="waiting_approval",
        resume_action=ResumeAction.WAIT_APPROVAL,
        hitl_key="appr_chain",
        owner_subject="alice",
        state={"task": "链路压测", "pending_hitl": {"approval_id": "appr_chain"}},
    )
    # 2. Approve resolves version 1 -> resumed
    out, _ = store.resolve_hitl_atomic("appr_chain", bot_id="lead", decision="approve", owner_subject="alice")
    assert out == "decided"
    # 3. Step 1 finishes -> version 2 active step_completed
    store.save_checkpoint(
        run_id="run_chain",
        bot_id="lead",
        step_number=1,
        boundary_kind="step_completed",
        owner_subject="alice",
        state={"task": "链路压测", "memory_steps": []},
    )
    # 4. Step 2 hits 429 -> annotates SAME table row as AUTO_AT, claimable via CAS
    ann = store.annotate_failure_route(
        "run_chain",
        resume_action=ResumeAction.AUTO_AT,
        retry_after=0.0,
        owner_subject="alice",
    )
    assert ann is not None and ann["resume_action"] == ResumeAction.AUTO_AT and ann["version"] == 3
    claimed = store.claim_for_resume(ann["checkpoint_id"], expected_version=3)
    assert claimed is not None and claimed["status"] == "resumed" and claimed["version"] == 4


def test_mcp_oauth_suspend_callback_wake_and_anti_loop_guard(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)
    auth_state = {"ok": False}
    oauth_tool = _OAuthTool(authorized_flag=auth_state)

    model = _ScriptedModel(
        [
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="coauth", name="mcp_remote_fetch", arguments='{"query":"INC-1"}')
                    ],
                    finish_reason="tool_calls",
                )
            ]
        ]
    )
    agent1 = NativeToolCallingAgent(
        tools=[oauth_tool],
        model=model,
        max_steps=4,
        stream_outputs=True,
        hitl_suspend_enabled=True,
    )
    evs1 = list(agent1.run("查 Jira", stream=True))
    susp = next(e for e in evs1 if isinstance(e, RunSuspendedEvent))
    assert susp.boundary_kind == "waiting_oauth"

    store.save_checkpoint(
        run_id="run_oauth",
        bot_id="lead",
        step_number=susp.step_number,
        boundary_kind="waiting_oauth",
        resume_action=ResumeAction.WAIT_OAUTH,
        hitl_key="appr_oauth_1",
        owner_subject="alice",
        state={
            "task": "查 Jira",
            "step_number": susp.step_number,
            "memory_steps": [],
            "pending_hitl": {
                "approval_id": "appr_oauth_1",
                "boundary_kind": "waiting_oauth",
                "step_number": susp.step_number,
                "blocked_index": susp.blocked_index,
                "blocked_call_id": susp.blocked_call_id,
                "blocked_tool_name": susp.blocked_tool_name,
                "blocked_args": susp.blocked_args,
                "assistant_message": susp.assistant_message,
                "completed_tool_messages": [],
                "connection_id": "conn_jira_1",
                "request": susp.request,
            },
        },
    )

    # OAuth callback transitions waiting_oauth -> AUTO_AT without blocking thread
    woken = store.claim_waiting_oauth_checkpoints("conn_jira_1", owner_subject="alice")
    assert len(woken) == 1 and woken[0]["resume_action"] == ResumeAction.AUTO_AT

    # Case A: token still missing after callback -> anti-loop converts to clear error (does not re-suspend!)
    agent_loop = NativeToolCallingAgent(
        tools=[oauth_tool],
        model=_ScriptedModel([]),
        max_steps=4,
        stream_outputs=True,
        hitl_suspend_enabled=True,
    )
    agent_loop.hydrate_from_checkpoint(woken[0]["state"])
    evs_loop = list(agent_loop.run("查 Jira", stream=True, reset=False))
    assert not any(isinstance(e, RunSuspendedEvent) for e in evs_loop)
    errs = [e for e in evs_loop if isinstance(e, ToolCallResult)]
    assert errs and errs[0].is_error is True and "仍未获取到有效授权令牌" in errs[0].output

    # Case B: token present after callback -> executes cleanly and finishes
    auth_state["ok"] = True
    agent_ok = NativeToolCallingAgent(
        tools=[oauth_tool],
        model=_ScriptedModel([]),
        max_steps=4,
        stream_outputs=True,
        hitl_suspend_enabled=True,
    )
    agent_ok.hydrate_from_checkpoint(woken[0]["state"])
    evs_ok = list(agent_ok.run("查 Jira", stream=True, reset=False))
    res_ok = [e for e in evs_ok if isinstance(e, ToolCallResult)]
    assert res_ok and res_ok[0].is_error is False and "jira:INC-1" in res_ok[0].output


def test_legacy_dual_track_debt_is_removed() -> None:
    root = Path(__file__).resolve().parent.parent
    perm_src = (root / "core" / "agent" / "permission_policy.py").read_text(encoding="utf-8")
    workers_src = (root / "core" / "agent" / "run_workers.py").read_text(encoding="utf-8")
    mgr_src = (root / "core" / "agent" / "run_manager.py").read_text(encoding="utf-8")

    assert '"timeout_seconds": 180' not in perm_src
    assert "def execute_resumed_approval_worker" not in workers_src
    assert "def resume_durable_approval" not in mgr_src
    assert "def resume_checkpoint_run" in mgr_src


def test_is_approval_granted_accepts_always_across_variants() -> None:
    from core.agent.permission_policy import is_approval_granted

    for truthy in (
        True,
        "approve",
        "approved",
        "always",
        "ALWAYS",
        " allow ",
        "yes",
        {"approved": True},
        {"decision": "always"},
        {"decision": "Approve"},
    ):
        assert is_approval_granted(truthy) is True, f"expected True for {truthy!r}"

    for falsy in (
        False,
        None,
        "",
        "reject",
        "timeout",
        "suspended",
        "cancelled",
        {"approved": False},
        {"decision": "reject"},
    ):
        assert is_approval_granted(falsy) is False, f"expected False for {falsy!r}"


def test_checkpoint_to_approval_card_preserves_ui_fields() -> None:
    from core.agent.checkpoint_store import checkpoint_to_approval_card

    row = {
        "checkpoint_id": "ckpt_ui_1",
        "run_id": "run_ui_1",
        "bot_id": "lead",
        "boundary_kind": "waiting_approval",
        "hitl_key": "appr_ui_1",
        "status": "active",
        "created_at": 100.0,
        "updated_at": 101.0,
        "state": {
            "pending_hitl": {
                "approval_id": "appr_ui_1",
                "blocked_tool_name": "browser_click",
                "blocked_args": {"ref": "btn-1"},
                "connection_id": "conn_x",
                "request": {
                    "kind": "browser_action",
                    "api_path": "browser:click",
                    "warning": "confirm click",
                    "target_summary": "Submit",
                    "allow_always": True,
                    "screenshot_file": "shot_1.png",
                    "risk_level": "high_risk",
                    "tasks": [{"agent_name": "ops", "task": "check"}],
                    "payload": {"url": "https://example.com", "target_ref": "btn-1"},
                },
            }
        },
    }
    card = checkpoint_to_approval_card(row)
    assert card["decision"] == "suspended"
    assert card["arguments"] == {"ref": "btn-1"}
    assert card["payload"] == {"url": "https://example.com", "target_ref": "btn-1"}
    assert card["editable_args"] is True
    assert card["screenshot_file"] == "shot_1.png"
    assert card["risk_level"] == "high_risk"
    assert card["tasks"] == [{"agent_name": "ops", "task": "check"}]
    assert card["connection_id"] == "conn_x"
    assert card["allow_always"] is True


def test_sandbox_rpc_propagates_hitl_suspend_and_terminates_backend() -> None:
    from core.agent.sandbox.protocol import BaseRpcSandboxExecutor

    class _FakeRpcExecutor(BaseRpcSandboxExecutor):
        def __init__(self) -> None:
            super().__init__(timeout_seconds=10.0)
            self._messages = [
                {"kind": "tool_call", "name": "cloud_call", "args": [], "kwargs": {"action": "Delete"}}
            ]
            self.terminated = 0
            self.sent: list[dict[str, Any]] = []
            self.wait_states: list[bool] = []
            self._approval_wait_callback = self.wait_states.append

        def _start_backend(self) -> None:
            pass

        def _is_backend_alive(self) -> bool:
            return True

        def _send_message(self, message: dict[str, Any]) -> None:
            self.sent.append(message)

        def _recv_message(self, timeout: float) -> dict[str, Any] | None:
            del timeout
            return self._messages.pop(0) if self._messages else None

        def _terminate_backend(self) -> None:
            self.terminated += 1

        def _dispatch_capability(self, message: dict[str, Any]) -> Any:
            del message
            raise HITLSuspendException({"kind": "cloud_api", "api_path": "Delete"})

    executor = _FakeRpcExecutor()
    try:
        executor._run_rpc_loop(timeout_seconds=5.0, expect_kind="result")
    except HITLSuspendException as exc:
        assert exc.request["api_path"] == "Delete"
    else:
        raise AssertionError("Expected HITLSuspendException to propagate out of _run_rpc_loop")

    assert executor.terminated == 1
    assert executor.sent == []
    assert executor.wait_states == [True, False]


def test_e2e_engine_suspend_modified_args_and_resume(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import MagicMock

    import core.agent.engine as engine_mod
    from core.agent.bot_manager import BotManager
    from core.agent.memory import memory_manager
    from core.agent.permission_policy import save_permission_policy

    manager = BotManager(data_dir=str(tmp_path / "data"))
    db_path = manager.metadata_store.path
    reset_checkpoint_schema_cache()
    save_permission_policy(
        {
            "default_effect": "allow",
            "rules": [
                {
                    "action": "sandbox_shell",
                    "resource": "*",
                    "effect": "ask",
                    "reason": "require approval for shell",
                }
            ],
        },
        actor_subject="admin",
        db_path=db_path,
    )

    monkeypatch.setattr(engine_mod, "UniversalCloudClient", MagicMock())
    r0 = _ReadTool("read_first")
    w1 = _WriteTool()
    monkeypatch.setattr(engine_mod, "build_bot_tools", lambda *a, **kw: [r0, w1])

    engine = engine_mod.AgentEngine(manager)
    model = _ScriptedModel(
        [
            [
                NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="e0", name="read_first", arguments='{"item_id":"A"}'),
                        NativeToolCallDelta(index=1, id="e1", name="sandbox_shell", arguments='{"command":"staging","timeout":2}'),
                    ],
                    finish_reason="tool_calls",
                )
            ],
        ]
    )
    monkeypatch.setattr(engine, "create_model", lambda *a, **kw: model)
    monkeypatch.setattr(
        engine,
        "get_effective_llm_config",
        lambda _: SimpleNamespace(
            model_name="mock",
            provider="openai",
            max_steps=6,
            api_key="k",
            base_url="",
            topic_idle_timeout_minutes=0,
            reasoning_effort="",
        ),
    )
    monkeypatch.setattr(engine, "assemble_system_prompt", lambda *a, **kw: "Synthetic prompt")
    monkeypatch.setattr(
        memory_manager,
        "build_hierarchical_context",
        lambda **kw: SimpleNamespace(task_prompt=kw["user_message"]),
    )
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **kw: None)

    events1 = list(
        engine.run_agent_stream(
            "default_assistant",
            "批量检查",
            run_id="run_e2e_hitl",
            approval_requester=lambda _req: "reject",
        )
    )
    appr_ev = next(e["data"] for e in events1 if e["event"] == "approval_required")
    susp_ev = next(e["data"] for e in events1 if e["event"] == "suspended")
    done_ev = next(e["data"] for e in events1 if e["event"] == "done")

    assert appr_ev["decision"] == "suspended"
    assert appr_ev["editable_args"] is True
    assert appr_ev["arguments"] == {"command": "staging", "timeout": 2}
    assert appr_ev["payload"] == {"command": "staging", "timeout": 2}
    assert susp_ev["boundary_kind"] == "waiting_approval"
    assert susp_ev["blocked_index"] == 1
    assert done_ev["status"] == "waiting_approval"
    assert r0.calls == ["A"]
    assert w1.calls == []

    store = StepCheckpointStore(db_path)
    outcome, resolved_ckpt = store.resolve_hitl_atomic(
        appr_ev["approval_id"],
        bot_id="default_assistant",
        decision="approve",
        modified_args={"command": "safe-check", "timeout": 7},
    )
    assert outcome == "decided" and resolved_ckpt is not None

    events2 = list(
        engine.run_agent_stream(
            "default_assistant",
            "批量检查",
            run_id="run_e2e_hitl",
            resume_checkpoint=resolved_ckpt,
            approval_requester=lambda _req: "reject",
            skip_user_append=True,
        )
    )
    done2 = next(e["data"] for e in events2 if e["event"] == "done")
    msg2 = next(e["data"] for e in events2 if e["event"] == "message")
    assert done2["status"] == "success"
    assert "全部完成" in msg2["content"]
    assert r0.calls == ["A"], "completed tool 0 must not replay on resume"
    assert w1.calls == [("safe-check", 7)], "blocked tool must run with modified_args"


def test_stop_run_cancels_active_hitl_checkpoint(tmp_path: Path, monkeypatch) -> None:
    from core.agent.run_manager import AgentRunManager

    db_path = _make_db(tmp_path)
    store = StepCheckpointStore(db_path)
    store.save_checkpoint(
        run_id="run_stop_hitl",
        bot_id="lead",
        step_number=1,
        boundary_kind="waiting_approval",
        resume_action=ResumeAction.WAIT_APPROVAL,
        hitl_key="appr_stop_1",
        owner_subject="alice",
        state={"task": "等待审批的任务", "pending_hitl": {"approval_id": "appr_stop_1"}},
    )

    # 1. AgentRunManager.stop_run cancels active HITL checkpoint even when worker already released
    rm = AgentRunManager(db_path=db_path)
    assert rm.stop_run("lead", user_id="alice", issuer="", tenant_id="") is True
    row = store.get_active_by_hitl_key("appr_stop_1")
    assert row is None
    latest = store.get_latest("run_stop_hitl", owner_subject="alice")
    assert latest is not None and latest["status"] == "cancelled"

    # 2. HTTP /bots/{bot_id}/stop also cancels suspended HITL checkpoint
    store.save_checkpoint(
        run_id="run_stop_http",
        bot_id="lead",
        step_number=1,
        boundary_kind="waiting_oauth",
        resume_action=ResumeAction.WAIT_OAUTH,
        hitl_key="appr_stop_oauth",
        owner_subject="alice",
        state={"task": "等待授权的任务", "pending_hitl": {"approval_id": "appr_stop_oauth"}},
    )
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    fake_user = CurrentUser(
        subject="alice",
        roles=frozenset({"admin"}),
        claims={},
    )
    app.dependency_overrides[current_user] = lambda: fake_user
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", AgentRunManager())
    monkeypatch.setattr(
        agent_dependencies,
        "bot_manager",
        SimpleNamespace(
            metadata_store=SimpleNamespace(path=db_path),
            get_bot=lambda bid: BotConfig(id=bid, name="Lead", base_prompt="sys", owner_id="alice", visibility="public"),
            bot_scope_matches=lambda *a, **kw: True,
        ),
    )
    client = TestClient(app)
    resp = client.post("/api/agent/bots/lead/stop")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["cancelled_approvals"] == 1
    latest_http = store.get_latest("run_stop_http", owner_subject="alice")
    assert latest_http is not None and latest_http["status"] == "cancelled"


def test_run_python_suspend_payload_includes_rerun_warning() -> None:
    from core.agent.model_streaming import NativeToolCall
    from core.agent.native_tool_batch import _build_suspend_payload

    tc = NativeToolCall(id="py1", name="run_python", arguments='{"code":"print(1)"}')
    payload = _build_suspend_payload(
        tc=tc,
        global_idx=0,
        coerced={"code": "print(1)"},
        request={"kind": "cloud_api", "warning": "高危调用"},
    )
    warning = str(payload["request"]["warning"])
    assert "高危调用" in warning
    assert "Python 脚本块内部" in warning
    assert "重新执行当前脚本块" in warning


def test_consecutive_hitl_resumes_do_not_double_wrap_task_prompt(tmp_path: Path, monkeypatch) -> None:
    import core.agent.engine as engine_mod
    from core.agent.bot_manager import BotManager
    from core.agent.memory import memory_manager
    from core.agent.run_manager import AgentRunManager

    manager = BotManager(data_dir=str(tmp_path / "data"))
    db_path = manager.metadata_store.path
    reset_checkpoint_schema_cache()
    bot = manager.create_bot(name="WrapBot", bot_id="wrap_bot", base_prompt="sys", owner_id="local")
    engine = engine_mod.AgentEngine(manager)
    monkeypatch.setattr(engine, "create_model", lambda _cfg: object())
    monkeypatch.setattr(memory_manager, "on_turn_completed", lambda **_kwargs: None)

    seen_tasks: list[str] = []

    class _TwoSuspendAgent:
        def __init__(self, **kwargs):
            self.python_executor = kwargs["executor"]
            self.state = {}
            self.memory = SimpleNamespace(steps=[], reset=lambda: None)
            self._activated_tool_order = []
            self._tool_clear_watermark = None
            self._auto_resume_attempts = 0
            self._question_count = 0
            self._secure_form_count = 0
            self._hydrated_step = 0

        def hydrate_from_checkpoint(self, state):
            self._hydrated_step = int(state.get("step_number") or 0)

        def run(self, task, stream=True):
            seen_tasks.append(str(task))
            if self._hydrated_step == 0:
                yield engine_mod.RunSuspendedEvent(
                    step_number=1,
                    boundary_kind="waiting_approval",
                    blocked_index=0,
                    assistant_message={"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_click", "arguments": '{"ref":"e1"}'}}]},
                    completed_tool_messages=[],
                    blocked_call_id="c1",
                    blocked_tool_name="browser_click",
                    blocked_args={"ref": "e1"},
                    request={"approval_id": "appr_wrap_1", "kind": "browser_action", "api_path": "browser:click"},
                )
            elif self._hydrated_step == 1:
                yield engine_mod.RunSuspendedEvent(
                    step_number=2,
                    boundary_kind="waiting_approval",
                    blocked_index=0,
                    assistant_message={"role": "assistant", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "browser_click", "arguments": '{"ref":"e2"}'}}]},
                    completed_tool_messages=[],
                    blocked_call_id="c2",
                    blocked_tool_name="browser_click",
                    blocked_args={"ref": "e2"},
                    request={"approval_id": "appr_wrap_2", "kind": "browser_action", "api_path": "browser:click"},
                )
            else:
                yield engine_mod.FinalAnswerEvent(content="done")

    monkeypatch.setattr(engine_mod, "NativeToolCallingAgent", _TwoSuspendAgent)
    rm = AgentRunManager(db_path=db_path)
    store = StepCheckpointStore(db_path)

    # First run -> suspend 1
    r1 = rm.start_run(bot.id, "推荐时间线", engine, manager, user_id="local")
    deadline = time.monotonic() + 10.0
    while r1.status == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert r1.stream_status == "waiting_approval"

    out1, claimed1 = store.resolve_hitl_atomic("appr_wrap_1", bot_id=bot.id, decision="approve", owner_subject="local")
    assert out1 == "decided" and claimed1 is not None
    assert claimed1["state"]["original_user_message"] == "推荐时间线"

    # Second run -> suspend 2
    r2 = rm.resume_checkpoint_run(claimed1, engine, manager, user_id="local")
    assert r2.user_message == "推荐时间线"
    deadline = time.monotonic() + 10.0
    while r2.status == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert r2.stream_status == "waiting_approval"

    out2, claimed2 = store.resolve_hitl_atomic("appr_wrap_2", bot_id=bot.id, decision="approve", owner_subject="local")
    assert out2 == "decided" and claimed2 is not None
    assert claimed2["state"]["original_user_message"] == "推荐时间线"
    assert claimed2["state"]["task"].count("【用户当前需求】") == 1
    assert claimed2["state"]["task"].count("【本轮任务边界】") == 1

    # Third run -> finishes cleanly with unwrapped user_message and single-wrapped task
    r3 = rm.resume_checkpoint_run(claimed2, engine, manager, user_id="local")
    assert r3.user_message == "推荐时间线"
    deadline = time.monotonic() + 10.0
    while r3.status == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert r3.status == "done"
    assert len(seen_tasks) == 3
    for t in seen_tasks:
        assert t.count("【用户当前需求】") == 1
        assert t.count("【本轮任务边界】") == 1
