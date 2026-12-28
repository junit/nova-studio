"""Regression tests for bugs found in runs fb501308 and ff674261."""

from __future__ import annotations

import base64
import json
import os
import secrets
from types import SimpleNamespace

import pytest

from core.agent.bot_manager import BotManager
from core.agent.native_tools import SearchToolsTool
from core.agent.response_formatting import format_execution_observation
from core.agent.tool_dispatch import _spill_and_truncate_output
from core.agent.tool_workspace import GrepFilesTool, ReadFileLinesTool
from core.agent.tools import _register_tool_deps
from core.extensions.agent_tools import (
    DiscoverMcpToolsTool,
    McpConnectionRun,
    UseMcpConnectionTool,
    summarize_mcp_tool_groups,
)
from core.extensions.mcp_runtime import definition_digest
from core.extensions.service import ExtensionService
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator


def _make_scope(subject: str = "u-diag") -> AuthScope:
    return AuthScope(issuer="local", tenant_id="default", subject=subject)


def _seed_multigroup_mcp(service: ExtensionService, scope: AuthScope, bot_id: str):
    asset = service.save_mcp(
        scope,
        name="magpie",
        config={
            "transport": "streamable-http",
            "url": "https://mcp.example.com/magpie",
            "auth_type": "none",
            "usage_instructions": (
                "magpie 服务使用说明: 适用阿里云 ACK 容器集群 (list_clusters/ack_kubectl/query_prometheus) "
                "与 FinOps 云上账单查询。"
            ),
        },
        visibility="personal",
        enabled=True,
    )
    tools: list[dict] = []
    for i in range(1, 6):
        tools.append(
            {
                "name": f"aliyun-ack__tool_{i:02d}" if i != 3 else "aliyun-ack__query_inspect_report",
                "title": f"ACK Tool {i}",
                "description": "ACK 集群健康巡检报告" if i == 3 else f"ACK 集群操作 {i}",
                "inputSchema": {"type": "object", "properties": {"cluster_id": {"type": "string"}}},
                "outputSchema": {"type": "object", "properties": {"huge": {"type": "string"}}},
            }
        )
    for i in range(1, 11):
        tools.append(
            {
                "name": f"aliyun-finops__bill_{i:02d}",
                "title": f"FinOps Bill {i}",
                "description": f"查询云账单明细 {i}",
                "inputSchema": {"type": "object", "properties": {"billing_cycle": {"type": "string"}}},
                "outputSchema": {"type": "object", "properties": {"rows": {"type": "array"}}},
            }
        )
    for i in range(1, 21):
        tools.append(
            {
                "name": f"linear__issue_{i:02d}",
                "title": f"Linear Issue {i}",
                "description": f"Manage Linear issue {i}",
                "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
                "outputSchema": {"type": "object", "properties": {"result": {"type": "string"}}},
            }
        )
    for i in range(1, 11):
        tools.append(
            {
                "name": f"notion__page_{i:02d}",
                "title": f"Notion Page {i}",
                "description": f"Fetch Notion page {i}",
                "inputSchema": {"type": "object", "properties": {"page_id": {"type": "string"}}},
                "outputSchema": {"type": "object", "properties": {"content": {"type": "string"}}},
            }
        )

    catalog = {
        "protocol_version": "2025-06-18",
        "server": {"name": "magpie", "version": "1.0.0"},
        "instructions": "Multi-group hub",
        "tools": tools,
        "resources": [],
        "resource_templates": [],
        "prompts": [],
    }
    rev = service.store.catalog_revision(scope, asset["id"])
    service.store.save_catalog(
        scope,
        asset["id"],
        catalog,
        version=asset["version"],
        credential_version=asset["credential_version"],
        revision=rev,
    )
    policies = {
        t["name"]: {
            "schema_digest": definition_digest(t),
            "enabled": True,
            "risk": "read",
            "require_approval": False,
        }
        for t in tools
    }
    service.store.set_tool_policies(
        scope, asset["id"], policies, expected_version=asset["version"], bot_id=bot_id
    )
    return asset, tools


def test_grep_and_read_lines_support_session_scratch_files_safely(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("Scratch Bot", "test")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    spilled_name = "tool_output_s5_use_mcp_connection_deadbeef.txt"
    spilled_path = work_dir / spilled_name
    spilled_path.write_text(
        "line1 alpha\nline2 aliyun-ack__query_inspect_report\nline3 omega\n",
        encoding="utf-8",
    )
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    symlink_path = work_dir / "link.txt"
    symlink_path.symlink_to(outside)

    gen_files = SimpleNamespace(work_dir=str(work_dir))
    grep_tool = GrepFilesTool(bot.id, manager)
    read_lines_tool = ReadFileLinesTool(bot.id, manager)
    _register_tool_deps(grep_tool, generated_files=gen_files)
    _register_tool_deps(read_lines_tool, generated_files=gen_files)

    grep_res = grep_tool.forward(
        query="aliyun-ack__[a-z_]+",
        filename=spilled_name,
        is_regex=True,
        context_lines=0,
    )
    assert grep_res["total_matches"] == 1
    assert grep_res["matches"][0]["line"] == 2
    assert "query_inspect_report" in grep_res["matches"][0]["text"]

    lines_res = read_lines_tool.forward(filename=spilled_name, start_line=2, end_line=3)
    assert lines_res["total_lines"] == 3
    assert "L2: line2 aliyun-ack__query_inspect_report" in lines_res["content"]

    with pytest.raises(FileNotFoundError):
        read_lines_tool.forward(filename="link.txt")
    with pytest.raises((FileNotFoundError, ValueError)):
        read_lines_tool.forward(filename="../secret.txt")

    truncated = _spill_and_truncate_output(
        "x" * 1200, limit=500, spill_dir=str(work_dir), step=5, tool_name="use_mcp_connection"
    )
    assert "grep_files(" in truncated


def test_format_execution_observation_avoids_false_error_alerts():
    truncated_json_sample = (
        '{\n  "error": null,\n  "description": "Handle failed retries cleanly",\n'
        '  "summary": "0 failed, 12 succeeded"\n'
        '... [已省略中间 1000 字符] ...'
    )
    formatted_ok = format_execution_observation(truncated_json_sample)
    assert "沙箱执行告警" not in formatted_ok
    assert formatted_ok.startswith("```bash")

    tb = "Traceback (most recent call last):\n  File 'a.py', line 1\nValueError: boom"
    assert "沙箱执行告警" in format_execution_observation(tb)

    tool_err = "工具执行异常 (FileNotFoundError): 工作区文件不存在: foo.txt"
    assert "沙箱执行告警" in format_execution_observation(tool_err)

    bare_err = "ValueError: invalid offset"
    assert "沙箱执行告警" in format_execution_observation(bare_err)


def test_mcp_search_scoring_groups_pagination_and_schema_trim(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_MASTER_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("Hub Bot", "test")
    scope = _make_scope("alice")
    service = ExtensionService.for_manager(manager)
    asset, tools = _seed_multigroup_mcp(service, scope, bot.id)
    assert len(tools) == 45

    tok_scope = runtime_auth_scope.set(scope)
    tok_op = runtime_is_operator.set(True)
    try:
        ctx = SimpleNamespace(manager=manager, bot_id=bot.id, kind="agent")
        run = McpConnectionRun(ctx)

        # Directory exposes tool_groups for large hubs.
        directory = run.directory("mcp")
        conn_entry = directory["mcp_connections"][0]
        assert conn_entry["tool_count"] == 45
        groups = {g["group"]: g["count"] for g in conn_entry["tool_groups"]}
        assert groups == {"linear": 20, "aliyun-finops": 10, "notion": 10, "aliyun-ack": 5}

        # search_catalog_tools('ack') must NOT match unrelated tools just because usage_instructions says ACK.
        discover = DiscoverMcpToolsTool(run)
        res_ack = discover.forward(query="ack", limit=20)
        assert res_ack["total_matched"] == 5
        assert all(item["remote_name"].startswith("aliyun-ack__") for item in res_ack["activated"])
        assert res_ack["connections"][0]["tool_groups"][0] == {"group": "linear", "count": 20}

        # Searching by connection name still falls back to returning tools from that connection.
        res_conn = discover.forward(query="magpie", limit=5)
        assert res_conn["total_matched"] == 45

        # list-tools accepts top-level offset, strips outputSchema, returns tool_groups & pagination_hint.
        use_tool = UseMcpConnectionTool(run)
        page0 = use_tool.forward(action="list-tools", connection_id=asset["id"])
        assert len(page0["tools"]) == 32
        assert page0["total"] == 45
        assert page0["next_offset"] == 32
        assert "pagination_hint" in page0
        assert "tool_groups" in page0
        assert all("outputSchema" not in t and "output_schema" not in t for t in page0["tools"])

        page1_top = use_tool.forward(action="list-tools", connection_id=asset["id"], offset=32)
        assert len(page1_top["tools"]) == 13
        assert page1_top["next_offset"] is None
        assert "tool_groups" not in page1_top

        page1_arg = use_tool.forward(
            action="list-tools", connection_id=asset["id"], arguments={"offset": 32}
        )
        assert [t["name"] for t in page1_arg["tools"]] == [t["name"] for t in page1_top["tools"]]

        # SearchToolsTool uses token boundaries ('ack' does not match 'package'/'background') and searches MCP.
        def _mk_tool(name: str, desc: str):
            return SimpleNamespace(name=name, description=desc, inputs={})

        fake_agent = SimpleNamespace(
            tools={
                "list_skill_packages": _mk_tool("list_skill_packages", "列出技能包 packages"),
                "call_agent": _mk_tool("call_agent", "支持 background 后台执行"),
                "dummy_1": _mk_tool("dummy_1", "无关工具"),
            },
            _mcp_connection_run=run,
            _activate_tool=lambda name: None,
        )
        st = SearchToolsTool(fake_agent)
        payload = json.loads(st.forward("aliyun ack 集群健康巡检"))
        names = [item["name"] for item in payload["activated"]]
        assert "list_skill_packages" not in names
        assert "call_agent" not in names
        assert any("query_inspect_report" in item["description"] for item in payload["activated"])
    finally:
        runtime_is_operator.reset(tok_op)
        runtime_auth_scope.reset(tok_scope)


def test_summarize_mcp_tool_groups_handles_mixed_names():
    out = summarize_mcp_tool_groups(
        [
            {"name": "linear__a"},
            {"name": "linear__b"},
            {"name": "git_status"},
            {"name": "ping"},
        ]
    )
    assert out == [
        {"group": "linear", "count": 2},
        {"group": "git", "count": 1},
        {"group": "other", "count": 1},
    ]
