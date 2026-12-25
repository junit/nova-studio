"""Tests for P1-5 RAG citation tracking and P1-6 read-only safety mode."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from core.agent.browser import BrowserPolicy, BrowserSessionManager, build_browser_tools
from core.agent.tool_cloud import CloudCallTool
from core.agent.tool_workspace import SandboxShellTool
from core.agent.tools import SearchKnowledgeTool
from core.runtime_context import (
    citation_collector_scope,
    is_read_only_mode,
    read_only_mode_scope,
)


def test_citation_collector_records_deduped_chunks_from_search_knowledge():
    fake_rag = MagicMock()
    fake_rag.search.return_value = [
        {
            "doc_name": "runbook.md",
            "chunk_index": 2,
            "citation": "[runbook.md#2]",
            "title": "帧率异常排查",
            "content": "优先检查上行码率与 GOP 间隔。",
            "score": 0.9123,
            "retrieval_mode": "hybrid+rerank",
        },
        {
            "doc_name": "runbook.md",
            "chunk_index": 2,
            "citation": "[runbook.md#2]",
            "title": "重复项",
            "content": "should be deduped",
            "score": 0.5,
            "retrieval_mode": "bm25",
        },
        {
            "doc_name": "faq.md",
            "chunk_index": 0,
            "title": "错误码 10007",
            "content": "检查群组权限与成员身份。",
            "score": 0.72,
            "retrieval_mode": "bm25",
        },
    ]

    tool = SearchKnowledgeTool("bot_cite", rag_mgr=fake_rag)
    with citation_collector_scope() as collected:
        output = tool.forward("帧率异常")
        assert "runbook.md#2" in output
        assert len(collected) == 2
        assert collected[0]["citation"] == "[runbook.md#2]"
        assert collected[0]["retrieval_mode"] == "hybrid+rerank"
        assert collected[1]["citation"] == "[faq.md#0]"


def test_read_only_mode_blocks_cloud_writes_browser_interactions_and_shell(monkeypatch, tmp_path):
    write_meta = SimpleNamespace(
        api_id="im_write_test",
        service_type="im",
        command="v4/group_open_http_svc/modify_group_base_info",
        access_level="write",
        is_read_only=False,
        summary_fields=(),
        build_payload=lambda p: dict(p),
    )
    read_meta = SimpleNamespace(
        api_id="im_read_test",
        service_type="im",
        command="v4/group_open_http_svc/get_group_info",
        access_level="read",
        is_read_only=True,
        summary_fields=(),
        build_payload=lambda p: dict(p),
    )
    monkeypatch.setattr(
        "core.agent.tool_cloud.resolve_cloud_api",
        lambda name, service=None: write_meta if "modify" in name else read_meta,
    )

    approvals = []
    fake_client = MagicMock()
    fake_client.invoke_api.return_value = {"ActionStatus": "OK", "ErrorCode": 0}
    fake_client.config = {"active_env_id": "env_ro"}
    cloud_tool = CloudCallTool(
        cloud_client=fake_client,
        approval_requester=lambda req: (approvals.append(req) or "approve"),
        allowed_services=["im"],
    )

    fake_rpc = MagicMock()
    fake_rpc.call.side_effect = lambda kind, payload=None, timeout=30.0: (
        {"ok": True, "data": {"url": "https://console.example.com", "title": "控制台", "status": 200}}
        if kind == "open"
        else {"ok": True, "data": {"url": "https://console.example.com", "title": "控制台", "content": "ok", "refs": []}}
    )
    session = BrowserSessionManager(
        BrowserPolicy(
            mode="allowlist",
            allowed_domains=("console.example.com",),
            allow_interactions=True,
            allow_downloads=True,
        ),
        quarantine_dir=str(tmp_path / "q"),
        rpc_client=fake_rpc,
    )
    btools = {t.name: t for t in build_browser_tools(session, approval_requester=lambda _r: "approve")}
    shell_tool = SandboxShellTool("bot_ro", MagicMock())

    assert not is_read_only_mode()
    with read_only_mode_scope(True):
        assert is_read_only_mode()

        # Cloud read allowed
        r_read = cloud_tool.forward("v4/group_open_http_svc/get_group_info", {"GroupId": "g1"}, service="im")
        assert r_read["ActionStatus"] == "OK"

        # Cloud write hard-blocked without triggering approval
        r_write = cloud_tool.forward("v4/group_open_http_svc/modify_group_base_info", {"GroupId": "g1"}, service="im")
        assert r_write["ActionStatus"] == "CANCELLED"
        assert r_write["ErrorCode"] == -996
        assert r_write["ReadOnlyBlocked"] is True
        assert approvals == []

        # Browser read allowed (open & snapshot)
        assert btools["browser_open"].forward("https://console.example.com")["status"] == 200
        assert "<untrusted_webpage_data>" in btools["browser_snapshot"].forward()["content"]

        # Browser interactions & downloads hard-blocked
        assert btools["browser_click"].forward("e1")["blocked"] is True
        assert btools["browser_type"].forward("e1", "hello")["blocked"] is True
        assert btools["browser_download"].forward("e1")["blocked"] is True

        # Sandbox shell allows read-only analysis inside container, blocks publish_files
        fake_exec = MagicMock()
        fake_exec.execute_shell.return_value = {"ok": True, "exit_code": 0, "output": "hi", "work_files": []}
        shell_ro = SandboxShellTool("bot_ro", MagicMock(), executor_getter=lambda: fake_exec)
        r_shell_ok = shell_ro.forward("echo hi")
        assert r_shell_ok["ok"] is True
        r_shell_pub = shell_tool.forward("echo hi > out.txt", publish_files=["out.txt"])
        assert r_shell_pub["success"] is False
        assert "只读安全模式" in r_shell_pub["error"]

    assert not is_read_only_mode()


def test_arch2_centralized_mutates_state_guard_and_no_urllib_urlopen() -> None:
    import ast
    from pathlib import Path
    from core.agent.native_agent import _run_tool_call_in_worker
    from core.agent.tool_base import BaseTool

    called = []

    class _DummyMutatingTool(BaseTool):
        name = "dummy_write"
        description = "test"
        inputs = {}
        mutates_state = True

        def forward(self) -> dict:
            called.append(True)
            return {"ok": True}

    tool = _DummyMutatingTool()
    with read_only_mode_scope(True):
        out, is_err, exc = _run_tool_call_in_worker(
            tool, {}, "dummy_write", 1, 4000, None, "call_1"
        )
    assert is_err is False and exc is None
    assert "只读安全模式" in out
    assert called == []

    # Verify zero urllib.request.urlopen calls remain anywhere under core/agent/
    offenders: list[str] = []
    for path in sorted(Path("core/agent").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "urlopen":
                offenders.append(f"{path}:{node.lineno}")
    assert offenders == [], f"Unexpected urlopen calls: {offenders}"
