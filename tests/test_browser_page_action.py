from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from core.agent.browser.local_hub import LocalBrowserHub
from core.agent.browser.local_session import LocalExtensionBrowserSession
from core.agent.browser.local_store import LocalBrowserStore
from core.agent.browser.policy import BrowserAccessError, BrowserPolicy
from core.agent.browser.tools import BrowserPageActionTool, build_browser_tools
from core.agent.execution_guard import ApprovalDenialBreaker
from core.agent.permission_policy import extract_tool_action_and_resources
from core.agent.run_entity import AgentRun
from core.runtime_context import (
    is_untrusted_web_tainted,
    runtime_read_only_mode,
    untrusted_web_taint_scope,
)


class _FakeLocalSession:
    backend_kind = "local"

    def __init__(
        self,
        *,
        policy: BrowserPolicy | None = None,
        active_tab: dict | None = None,
        read_result: dict | None = None,
        fill_result: dict | None = None,
        pick_result: dict | None = None,
    ):
        self.policy = policy or BrowserPolicy(
            mode="all_public",
            allow_interactions=True,
        )
        self._active_tab = active_tab
        self._read_result = read_result or {
            "tab_id": 11,
            "url": "https://example.com/app",
            "title": "App",
            "content": "<untrusted_web_content>hello</untrusted_web_content>",
            "refs_count": 3,
            "live_session_id": "lbsess_1",
            "browser_backend": "local",
        }
        self._fill_result = fill_result or {
            "tab_id": 11,
            "url": "https://example.com/app",
            "title": "App",
            "filled_count": 1,
            "total": 1,
            "results": [{"target": "title", "ok": True}],
        }
        self._pick_result = pick_result or {
            "tab_id": 11,
            "picked": True,
            "url": "https://example.com/app",
            "title": "App",
            "element": {"tag": "button", "selector": "#ok", "text": "确定"},
        }
        self.calls: list[tuple[str, dict]] = []

    def get_active_browser_tab(self):
        return self._active_tab

    def manage_tabs(self, action: str, **_kwargs):
        assert action == "list"
        return {"tabs": [self._active_tab] if self._active_tab else []}

    def page_action_read(self, *, tab_id: int | None = None, max_chars: int = 12000):
        self.calls.append(("read", {"tab_id": tab_id, "max_chars": max_chars}))
        return dict(self._read_result)

    def page_action_fill(self, fields: list[dict[str, str]], *, tab_id: int | None = None):
        self.calls.append(("fill", {"tab_id": tab_id, "fields": fields}))
        return dict(self._fill_result)

    def page_action_pick(self, *, tab_id: int | None = None, prompt: str = "", timeout_seconds: int = 20):
        self.calls.append(("pick", {"tab_id": tab_id, "prompt": prompt, "timeout_seconds": timeout_seconds}))
        return dict(self._pick_result)


def _make_run() -> AgentRun:
    run = AgentRun(
        run_id="run_pa_01",
        bot_id="bot_pa",
        user_message="看一眼当前页",
        user_id="alice",
        issuer="https://issuer.test",
        tenant_id="t1",
    )
    return run


def test_non_blocking_timeout_and_reject_and_approve_via_agent_run(monkeypatch):
    monkeypatch.setattr("core.agent.run_entity.time.sleep", time.sleep)
    tab = {"tab_id": 11, "url": "https://example.com/app", "title": "工单页"}

    # 1. Timeout returns structured status without stopping or suspending the run.
    run_timeout = _make_run()
    session_t = _FakeLocalSession(active_tab=tab)

    def short_wait(req: dict):
        return run_timeout.request_approval({**req, "timeout_seconds": 0.2})

    tool_t = BrowserPageActionTool(session_t, approval_requester=short_wait)
    res_t = tool_t.forward(action="read_page", reason="看看当前报错", timeout_seconds=5)
    assert res_t["ok"] is False
    assert res_t["status"] == "timeout"
    assert res_t["non_blocking"] is True
    assert run_timeout.status == "running"
    assert run_timeout.stream_status == "executing"
    assert session_t.calls == []
    events_t = {e["event"]: e["data"] for e in run_timeout.events}
    assert "approval_required" in events_t
    assert events_t["approval_required"]["non_blocking"] is True
    assert events_t["approval_required"]["allow_always"] is False
    assert events_t["approval_required"]["expires_at"] > events_t["approval_required"]["requested_at"]
    assert events_t["approval_resolved"]["non_blocking"] is True
    assert events_t["approval_resolved"]["kind"] == "page_action"
    assert events_t["approval_resolved"]["decision"] == "timeout"

    def _resolve_when_pending(run_obj: AgentRun, approval_id: str, decision: str) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if run_obj.resolve_approval(approval_id, decision):
                return
            time.sleep(0.01)

    # 2. Reject wakes immediately and keeps run alive.
    run_reject = _make_run()
    session_r = _FakeLocalSession(active_tab=tab)
    captured_ids: list[str] = []

    def ask_and_reject(req: dict):
        captured_ids.append(req["approval_id"])

        threading.Thread(
            target=_resolve_when_pending,
            args=(run_reject, req["approval_id"], "reject"),
            daemon=True,
        ).start()
        return run_reject.request_approval({**req, "timeout_seconds": 5.0})

    tool_r = BrowserPageActionTool(session_r, approval_requester=ask_and_reject)
    res_r = tool_r.forward(action="read_page", reason="确认读取")
    assert res_r["ok"] is False
    assert res_r["status"] == "rejected"
    assert res_r["non_blocking"] is True
    assert run_reject.status == "running"
    assert run_reject.stream_status == "executing"
    assert len(captured_ids) == 1
    assert session_r.calls == []

    # 3. Approve wakes immediately and runs read_page / fill_page / pick_element.
    for action, extra in [
        ("read_page", {"max_chars": 4000}),
        ("fill_page", {"fields": [{"target": "title", "value": "Bug #1"}]}),
        ("pick_element", {"prompt": "请点选提交按钮"}),
    ]:
        run_ok = _make_run()
        session_ok = _FakeLocalSession(active_tab=tab)

        def ask_and_approve(req: dict, _run=run_ok):
            threading.Thread(
                target=_resolve_when_pending,
                args=(_run, req["approval_id"], "approve"),
                daemon=True,
            ).start()
            return _run.request_approval({**req, "timeout_seconds": 5.0})

        tool_ok = BrowserPageActionTool(session_ok, approval_requester=ask_and_approve)
        res_ok = tool_ok.forward(action=action, reason="协助处理", **extra)
        assert res_ok["ok"] is True, (action, res_ok)
        assert res_ok["status"] == "completed"
        assert res_ok["non_blocking"] is True
        assert len(session_ok.calls) == 1


def test_page_action_guards_policies_and_circuit_breaker():
    # 1. Permission policy mapping.
    assert extract_tool_action_and_resources(
        "browser_page_action",
        {"action": "fill_page", "tab_id": 7},
    ) == ("browser_page_action:fill_page", ["7"])

    # 2. Sandbox backend rejects page_action cleanly and build_browser_tools hides it.
    sandbox_session = SimpleNamespace(backend_kind="sandbox")
    assert all(t.name != "browser_page_action" for t in build_browser_tools(sandbox_session))
    local_stub = _FakeLocalSession(active_tab={"tab_id": 1, "url": "https://example.com", "title": "Home"})
    assert any(t.name == "browser_page_action" for t in build_browser_tools(local_stub))
    res_sandbox = BrowserPageActionTool(sandbox_session).forward(action="read_page", reason="test")
    assert res_sandbox["ok"] is False and res_sandbox["status"] == "unsupported"

    # 3. read_only_mode blocks fill_page without prompting.
    asked = []
    ro_tok = runtime_read_only_mode.set(True)
    try:
        res_ro = BrowserPageActionTool(local_stub, approval_requester=lambda r: asked.append(r) or "approve").forward(
            action="fill_page",
            reason="填写表单",
            fields=[{"target": "title", "value": "x"}],
        )
    finally:
        runtime_read_only_mode.reset(ro_tok)
    assert res_ro["ok"] is False and res_ro["status"] == "blocked"
    assert asked == []

    # 4. Dangerous URL and denylisted domain are rejected BEFORE prompting user.
    for bad_url in ("chrome://settings", "file:///etc/passwd"):
        bad_session = _FakeLocalSession(active_tab={"tab_id": 2, "url": bad_url, "title": "bad"})
        res_bad = BrowserPageActionTool(bad_session, approval_requester=lambda r: asked.append(r) or "approve").forward(
            action="read_page", reason="read"
        )
        assert res_bad["ok"] is False and res_bad["status"] == "blocked"
    deny_policy = BrowserPolicy(mode="all_public", denied_domains=("internal.corp",))
    deny_session = _FakeLocalSession(
        policy=deny_policy,
        active_tab={"tab_id": 3, "url": "https://internal.corp/admin", "title": "corp"},
    )
    res_deny = BrowserPageActionTool(deny_session, approval_requester=lambda r: asked.append(r) or "approve").forward(
        action="read_page", reason="read"
    )
    assert res_deny["ok"] is False and res_deny["status"] == "blocked"
    assert asked == []

    # 5. Sensitive field value preview is redacted before showing approval card.
    preview_reqs: list[dict] = []
    fill_tool = BrowserPageActionTool(
        local_stub,
        approval_requester=lambda r: preview_reqs.append(r) or "reject",
    )
    fill_tool.forward(
        action="fill_page",
        reason="填写字段",
        fields=[
            {"target": "username", "value": "alice"},
            {"target": "api_token", "value": "super-secret"},
        ],
    )
    assert preview_reqs[0]["allow_always"] is False
    assert preview_reqs[0]["payload"]["fields_preview"] == [
        {"target": "username", "value": "alice"},
        {"target": "api_token", "value": "[已脱敏]"},
    ]

    # 6. ApprovalDenialBreaker stops repeated page_action spam cleanly.
    breaker = ApprovalDenialBreaker(limit=2)
    guarded = breaker.wrap_requester(lambda _r: "reject")
    b_tool = BrowserPageActionTool(local_stub, approval_requester=guarded)
    assert b_tool.forward(action="read_page", reason="1")["status"] == "rejected"
    assert b_tool.forward(action="read_page", reason="2")["status"] == "rejected"
    assert b_tool.forward(action="read_page", reason="3")["status"] == "blocked"


def test_local_hub_and_session_page_action_end_to_end_and_old_extension_error(tmp_path):
    db_file = str(tmp_path / "pa.db")
    hub = LocalBrowserHub()
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    ws_holder: list[object] = []

    class _FakeWs:
        async def send_json(self, payload: dict):
            req_id = payload.get("req_id")
            method = payload.get("method")
            params = payload.get("params") or {}
            if method == "page_action_active_tab":
                resp = {"tab_id": 42, "url": "https://example.com/issue/1", "title": "Issue #1", "in_task": False}
            elif method == "page_action_read":
                resp = {
                    "tab_id": 42,
                    "url": "https://example.com/issue/1",
                    "title": "Issue #1",
                    "content": "报错信息 502",
                    "refs": [{"ref": "e1"}],
                }
            elif method == "page_action_fill":
                resp = {
                    "tab_id": 42,
                    "url": "https://example.com/issue/1",
                    "title": "Issue #1",
                    "filled_count": len(params.get("fields") or []),
                    "total": len(params.get("fields") or []),
                    "results": [{"target": "summary", "ok": True}],
                }
            elif method == "page_action_pick":
                resp = {
                    "tab_id": 42,
                    "url": "https://example.com/issue/1",
                    "title": "Issue #1",
                    "picked": True,
                    "element": {"tag": "button", "selector": "#save", "text": "保存"},
                }
            else:
                asyncio.get_running_loop().call_soon(
                    lambda: asyncio.create_task(
                        conn.handle_message(
                            {
                                "type": "rpc_response",
                                "req_id": req_id,
                                "ok": False,
                                "error": f"本机浏览器扩展不支持的命令: {method}",
                            }
                        )
                    )
                )
                return
            asyncio.get_running_loop().call_soon(
                lambda: asyncio.create_task(
                    conn.handle_message({"type": "rpc_response", "req_id": req_id, "ok": True, "data": resp})
                )
            )

    def _run_loop():
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    th = threading.Thread(target=_run_loop, daemon=True)
    th.start()
    ready.wait(timeout=2)

    store = LocalBrowserStore(db_file)
    pair = store.create_pairing_code(
        issuer="iss", tenant_id="t1", owner_subject="alice", label="TestChrome"
    )
    exchanged = store.exchange_pairing_code(
        pair["pairing_code"],
        label="TestChrome",
        extension_version="0.3.0",
        browser_name="Chrome 135",
    )
    dev_id = exchanged["device_id"]

    ws = _FakeWs()
    ws_holder.append(ws)
    conn = hub.register_connection(
        device_id=dev_id,
        issuer="iss",
        tenant_id="t1",
        owner_subject="alice",
        websocket=ws,
        loop=loop,
        db_path=db_file,
        extension_version="0.3.0",
        browser_name="Chrome 135",
    )
    assert conn is not None
    try:
        session = LocalExtensionBrowserSession(
            BrowserPolicy(mode="all_public", allow_interactions=True),
            bot_id="bot_pa",
            owner_subject="alice",
            issuer="iss",
            tenant_id="t1",
            db_path=db_file,
            hub=hub,
        )
        tool = BrowserPageActionTool(session, approval_requester=lambda _r: "approve")

        with untrusted_web_taint_scope():
            read_res = tool.forward(action="read_page", reason="看一下报错")
            assert read_res["ok"] is True
            assert "报错信息 502" in read_res["content"]
            assert "untrusted" in read_res["content"].lower()
            assert is_untrusted_web_tainted() is True

        # Hub task state MUST NOT flip active=True after ephemeral page_action calls.
        status = hub.get_task_status(
            issuer="iss", tenant_id="t1", owner_subject="alice", bot_id="bot_pa", db_path=db_file
        )
        assert status["active"] is False

        fill_res = tool.forward(
            action="fill_page",
            reason="填入摘要",
            fields=[{"target": "summary", "value": "502 异常"}],
        )
        assert fill_res["ok"] is True and fill_res["filled_count"] == 1

        pick_res = tool.forward(action="pick_element", reason="选择按钮", prompt="点击保存")
        assert pick_res["ok"] is True and pick_res["element"]["selector"] == "#save"

        # Old extension error translation.
        with pytest.raises(BrowserAccessError, match="v0.3.0"):
            session._call_page_action_rpc("page_action_unknown", {})
    finally:
        hub.unregister_connection(conn, db_path=db_file)
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)
        loop.close()
