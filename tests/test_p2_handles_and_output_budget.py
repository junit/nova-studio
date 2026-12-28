"""Regression tests for P2-6 handle boundary isolation and P2-7 registry/batch output budgets."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.agent.citation_guard import audit_answer_citations
from core.agent.handle_registry import (
    HandleResolutionError,
    SessionHandleRegistry,
    extract_urls_from_text,
    is_handle,
)
from core.agent.model_streaming import NativeStreamDelta, NativeToolCallDelta
from core.agent.native_agent import NativeToolCallingAgent, ToolCallResult
from core.agent.output_budget import (
    TOOL_OUTPUT_BUDGET_CHARS,
    apply_step_batch_output_budget,
    budget_structured_output,
    resolve_tool_output_budget,
)
from core.agent.tool_base import BaseTool
from core.agent.tool_dispatch import _serialize_tool_output
from core.agent.tools import ReadKnowledgeDocTool, SearchKnowledgeTool
from core.agent.web_access import WebFetchTool
from core.agent.web_search import WebSearchTool
from core.runtime_context import citation_collector_scope, handle_registry_scope


# ---------------------------------------------------------------------------
# P2-6: SessionHandleRegistry unit & serialization tests
# ---------------------------------------------------------------------------


def test_session_handle_registry_mint_resolve_and_round_trip() -> None:
    reg = SessionHandleRegistry()

    # Idempotent doc handles across private & shared scopes
    d1 = reg.mint_doc(doc_id="secret-uuid-1", kb_scope="private", doc_name="SOP.md")
    d1_again = reg.mint_doc(doc_id="secret-uuid-1", kb_scope="private", doc_name="SOP.md")
    d2 = reg.mint_doc(doc_id="secret-uuid-2", kb_scope="shared", kb_id="kb-secret-9", doc_name="FAQ.md")
    assert d1 == "doc_1" and d1_again == "doc_1" and d2 == "doc_2"
    assert is_handle(d1, kind="doc") and not is_handle(d1, kind="url")

    resolved_d2 = reg.resolve_doc("doc_2")
    assert resolved_d2["doc_id"] == "secret-uuid-2"
    assert resolved_d2["kb_scope"] == "shared"
    assert resolved_d2["kb_id"] == "kb-secret-9"

    # Reject forged handle AND fabricated raw doc_id
    with pytest.raises(HandleResolutionError):
        reg.resolve_doc("doc_99")
    with pytest.raises(HandleResolutionError):
        reg.resolve_doc("secret-uuid-1")

    # URL handles: minted + user-seeded accepted; unverified external URL blocked
    seeded = reg.seed_urls_from_text("请帮我看看 https://docs.example.com/guide，以及 https://a.example/x。")
    assert seeded == ["url_1", "url_2"]
    assert extract_urls_from_text("见 https://b.example/p?k=1)。") == ["https://b.example/p?k=1"]
    assert reg.resolve_url("url_1")["url"] == "https://docs.example.com/guide"
    assert reg.resolve_url("https://docs.example.com/guide")["handle"] == "url_1"
    with pytest.raises(HandleResolutionError):
        reg.resolve_url("url_99")
    with pytest.raises(HandleResolutionError):
        reg.resolve_url("https://evil.example/exfil")

    # File handles: minted resolved, forged rejected, direct filename passed through
    f1 = reg.mint_file("report.csv", saved_name="ws_report_123.csv")
    assert f1 == "file_1"
    assert reg.resolve_file("file_1") == "ws_report_123.csv"
    assert reg.resolve_file("direct_user_file.log") == "direct_user_file.log"
    with pytest.raises(HandleResolutionError):
        reg.resolve_file("file_99")

    # Round-trip preserves reverse maps AND next_ids (no collisions after resume)
    restored = SessionHandleRegistry.from_dict(reg.to_dict())
    assert restored.resolve_doc("doc_2")["doc_id"] == "secret-uuid-2"
    assert restored.resolve_url("url_1")["url"] == "https://docs.example.com/guide"
    assert restored.resolve_file("file_1") == "ws_report_123.csv"
    assert restored.mint_doc(doc_id="secret-uuid-3", kb_scope="private") == "doc_3"
    assert restored.mint_url("https://new.example/page") == "url_3"
    assert restored.mint_file("next.log") == "file_2"


# ---------------------------------------------------------------------------
# P2-6: Knowledge & Web tool handle boundary integration tests
# ---------------------------------------------------------------------------


def test_knowledge_tools_hide_real_ids_and_block_fabricated_doc_ids() -> None:
    calls: list[tuple[str, str]] = []

    class _FakeRagMgr:
        def search(self, _bot_id, _query, **_kw):
            return [
                {
                    "doc_id": "real-doc-secret-999",
                    "doc_name": "Runbook.md",
                    "chunk_index": 0,
                    "title": "Restart Guide",
                    "content": "Step 1: drain traffic.",
                    "score": 0.92,
                    "kb_scope": "private",
                    "retrieval_mode": "hybrid",
                }
            ]

        def _bot_scope_matches_runtime(self, _bot_id):
            return True

        def get_document_detail(self, _bot_id, doc_id):
            calls.append(("private", doc_id))
            if doc_id != "real-doc-secret-999":
                return None
            return {
                "doc": {"id": doc_id, "name": "Runbook.md", "enabled": True},
                "chunks": [
                    {"chunk_index": 0, "title": "Restart Guide", "content": "Step 1: drain.", "enabled": True},
                    {"chunk_index": 1, "title": "Restart Guide", "content": "Step 2: verify.", "enabled": True},
                ],
            }

    rag = _FakeRagMgr()
    search_tool = SearchKnowledgeTool("bot-1", rag)
    read_tool = ReadKnowledgeDocTool("bot-1", rag)
    reg = SessionHandleRegistry()

    with citation_collector_scope() as collected, handle_registry_scope(reg):
        search_out = search_tool.forward("restart")
        assert "doc_1" in search_out
        assert "real-doc-secret-999" not in search_out
        # Host-side citations keep real doc_id & audit works
        assert collected[0]["doc_id"] == "real-doc-secret-999"
        _enriched, audit = audit_answer_citations("按 [Runbook.md#0] 执行重启。", collected)
        assert audit["verified_count"] == 1 and audit["unverified_count"] == 0

        # Fabricated raw UUID is blocked BEFORE touching rag_mgr
        blocked = read_tool.forward("real-doc-secret-999")
        assert "无效或未授权的文档句柄" in blocked
        assert calls == []

        # Valid handle resolves cleanly and keeps raw ID hidden in header/footer
        ok_out = read_tool.forward("doc_1", start_chunk=0, max_chunks=1)
        assert "doc_id=`doc_1`" in ok_out
        assert "real-doc-secret-999" not in ok_out
        assert "read_knowledge_doc(doc_id='doc_1', start_chunk=1)" in ok_out
        assert calls == [("private", "real-doc-secret-999")]

    # Outside handle_registry_scope: legacy raw doc_id call still works
    legacy_out = read_tool.forward("real-doc-secret-999", start_chunk=0, max_chunks=1)
    assert "Step 1: drain." in legacy_out


def test_web_tools_mask_urls_and_block_unseen_urls(monkeypatch) -> None:
    import core.agent.web_search as ws_mod

    monkeypatch.setattr(
        ws_mod,
        "load_web_search_config",
        lambda _s: SimpleNamespace(provider="tavily"),
    )
    monkeypatch.setattr(
        ws_mod,
        "execute_web_search",
        lambda _q, **_kw: {
            "count": 1,
            "results": [
                {
                    "title": "Status",
                    "url": "https://status.example.com/secret-token?a=1",
                    "snippet": "All systems green.",
                }
            ],
        },
    )

    fetched: list[str] = []
    search_tool = WebSearchTool("bot-1", SimpleNamespace(settings_store=None, audit_store=None))
    fetch_tool = WebFetchTool.__new__(WebFetchTool)
    BaseTool.__init__(fetch_tool)
    from core.agent.tool_runtime import _register_tool_deps

    _register_tool_deps(
        fetch_tool,
        web_reader=lambda url, bypass_cache=False: (
            fetched.append(url)
            or {
                "ok": True,
                "url": url,
                "final_url": "https://cdn.example.com/final?sig=xyz",
                "title": "Status Page",
                "content": "OK",
            }
        ),
    )

    reg = SessionHandleRegistry()
    reg.seed_urls_from_text("请检查用户提供的 https://user.example.com/doc")

    with handle_registry_scope(reg):
        s_res = search_tool.forward("status")
        assert s_res["results"][0]["url"] == "url_2"
        assert s_res["results"][0]["domain"] == "status.example.com"
        assert "secret-token" not in json.dumps(s_res)

        # Hallucinated unseen URL is blocked before network fetch
        blocked = fetch_tool.forward("https://evil.example.com/steal")
        assert blocked["blocked"] is True
        assert fetched == []

        # Search handle resolves and redirected final_url is also masked
        f_res = fetch_tool.forward("url_2")
        assert fetched == ["https://status.example.com/secret-token?a=1"]
        assert f_res["url"] == "url_3"
        assert f_res["final_url"] == "url_3"
        assert "sig=xyz" not in json.dumps(f_res)

        # User-seeded URL is allowed
        u_res = fetch_tool.forward("https://user.example.com/doc")
        assert u_res["ok"] is True
        assert fetched[-1] == "https://user.example.com/doc"


# ---------------------------------------------------------------------------
# P2-6: Checkpoint suspend/resume persists handle registry
# ---------------------------------------------------------------------------


def test_checkpoint_preserves_handle_registry_across_agent_instances() -> None:
    saved_states: list[dict[str, Any]] = []

    class _FakeRagMgr:
        def search(self, _bot_id, _query, **_kw):
            return [
                {
                    "doc_id": "real-ckpt-doc-1",
                    "doc_name": "Guide.md",
                    "chunk_index": 0,
                    "title": "Intro",
                    "content": "Hello",
                    "score": 0.9,
                    "kb_scope": "private",
                    "retrieval_mode": "bm25",
                }
            ]

        def _bot_scope_matches_runtime(self, _bot_id):
            return True

        def get_document_detail(self, _bot_id, doc_id):
            return {
                "doc": {"id": doc_id, "name": "Guide.md", "enabled": True},
                "chunks": [{"chunk_index": 0, "title": "Intro", "content": "Restored body", "enabled": True}],
            }

    class _ScriptedModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self, turns):
            self._turns = list(turns)

        def generate_native_stream(self, _messages, **_kw):
            if self._turns:
                yield from self._turns.pop(0)
            else:
                yield NativeStreamDelta(content="done", finish_reason="stop")

    rag = _FakeRagMgr()
    search_tool = SearchKnowledgeTool("bot-1", rag)
    read_tool = ReadKnowledgeDocTool("bot-1", rag)

    from core.agent.checkpoint_store import StepCheckpointHook

    class _MemStore:
        def save_checkpoint(self, **kwargs):
            saved_states.append(kwargs["state"])

    holder: list[Any] = [None]
    agent1 = NativeToolCallingAgent(
        tools=[search_tool, read_tool],
        model=_ScriptedModel(
            [
                [
                    NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(index=0, id="c1", name="search_knowledge", arguments='{"query":"intro"}')
                        ],
                        finish_reason="tool_calls",
                    )
                ]
            ]
        ),
        max_steps=3,
        stream_outputs=True,
        hooks=[StepCheckpointHook(_MemStore(), run_id="r1", bot_id="bot-1", agent_getter=lambda: holder[0])],
    )
    holder[0] = agent1
    list(agent1.run("查找 intro", stream=True))
    assert saved_states and "handles" in saved_states[-1]
    assert "doc_1" in saved_states[-1]["handles"]["docs"]

    # Hydrate into a brand new agent instance (simulating another PG node)
    agent2 = NativeToolCallingAgent(
        tools=[search_tool, read_tool],
        model=_ScriptedModel(
            [
                [
                    NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(index=0, id="c2", name="read_knowledge_doc", arguments='{"doc_id":"doc_1"}')
                        ],
                        finish_reason="tool_calls",
                    )
                ]
            ]
        ),
        max_steps=3,
        stream_outputs=True,
    )
    agent2.hydrate_from_checkpoint(saved_states[-1])
    evs2 = list(agent2.run("读取 doc_1", stream=True, reset=False))
    tool_res = [e for e in evs2 if isinstance(e, ToolCallResult)]
    assert tool_res and "Restored body" in tool_res[0].output
    # Minting another doc continues from doc_2 (no collision)
    assert agent2._handle_registry.mint_doc(doc_id="real-ckpt-doc-2") == "doc_2"


# ---------------------------------------------------------------------------
# P2-7: Registry & batch-level fair output budget tests
# ---------------------------------------------------------------------------


def test_resolve_tool_output_budget_and_structured_water_filling(tmp_path: Path) -> None:
    class _CustomTool(BaseTool):
        name = "custom_big"
        description = "custom"
        inputs = {}
        output_type = "object"
        output_budget_chars = 5_000

        def forward(self):
            return {}

    assert TOOL_OUTPUT_BUDGET_CHARS["cloud_call"] == 12_000
    assert resolve_tool_output_budget("cloud_call", 20_000) == 12_000
    assert resolve_tool_output_budget("cloud_call", 3_000) == 3_000
    assert resolve_tool_output_budget("custom_big", 16_000, tool=_CustomTool()) == 5_000

    payload = {
        "ActionStatus": "OK",
        "GroupList": [
            {"id": "g1", "note": "small-one"},
            {"id": "g2", "note": "X" * 6_000},
            {"id": "g3", "note": "small-three"},
        ],
    }
    budgeted, did_budget = budget_structured_output(payload, total_chars=1_200)
    assert did_budget is True
    assert budgeted["GroupList"][0] == {"id": "g1", "note": "small-one"}
    assert budgeted["GroupList"][2] == {"id": "g3", "note": "small-three"}
    assert "已按公平预算截断" in json.dumps(budgeted["GroupList"][1], ensure_ascii=False)
    assert budgeted["_output_budget"]["applied"] is True
    assert budgeted["_output_budget"]["field"] == "GroupList"

    # Full _serialize_tool_output keeps valid JSON and writes spill file
    serialized = _serialize_tool_output(
        payload,
        1_800,
        spill_dir=str(tmp_path),
        step=2,
        tool_name="cloud_call",
    )
    parsed = json.loads(serialized)
    assert parsed["GroupList"][0]["note"] == "small-one"
    assert parsed["GroupList"][2]["note"] == "small-three"
    assert parsed["_output_budget"]["spill_file"].startswith("tool_output_s2_cloud_call_")
    assert (tmp_path / parsed["_output_budget"]["spill_file"]).is_file()


def test_parallel_batch_applies_fair_step_output_budget() -> None:
    class _FixedTool(BaseTool):
        description = "fixed"
        inputs = {}
        output_type = "string"
        concurrent_safe = True

        def __init__(self, tool_name: str, out: str) -> None:
            super().__init__()
            self.name = tool_name
            self._out = out

        def forward(self) -> str:
            return self._out

    outs = apply_step_batch_output_budget(
        ["tiny-a", "Z" * 5_000, "tiny-b"],
        step_budget_chars=1_000,
    )
    assert outs[0] == "tiny-a"
    assert outs[2] == "tiny-b"
    assert len(outs[1]) <= 1_000 and "已按公平预算截断" in outs[1]

    class _ParallelModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self) -> None:
            self.done = False

        def generate_native_stream(self, _messages, **_kw):
            if not self.done:
                self.done = True
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDelta(index=0, id="p0", name="small_a", arguments="{}"),
                        NativeToolCallDelta(index=1, id="p1", name="giant_b", arguments="{}"),
                        NativeToolCallDelta(index=2, id="p2", name="small_c", arguments="{}"),
                    ],
                    finish_reason="tool_calls",
                )
            else:
                yield NativeStreamDelta(content="ok", finish_reason="stop")

    agent = NativeToolCallingAgent(
        tools=[
            _FixedTool("small_a", "alpha-ok"),
            _FixedTool("giant_b", "G" * 2_500),
            _FixedTool("small_c", "gamma-ok"),
        ],
        model=_ParallelModel(),
        max_steps=3,
        max_print_outputs_length=2_600,
        stream_outputs=True,
    )
    agent.step_output_budget_chars = 1_000
    evs = list(agent.run("parallel test", stream=True))
    results = {e.tool_name: e.output for e in evs if isinstance(e, ToolCallResult)}
    assert results["small_a"] == "alpha-ok"
    assert results["small_c"] == "gamma-ok"
    assert len(results["giant_b"]) <= 1_000 and "已按公平预算截断" in results["giant_b"]


# ---------------------------------------------------------------------------
# Tier 2 Part A: MCP resource handles (res_N) & final-answer leak sanitizer
# ---------------------------------------------------------------------------


def test_mcp_resource_handle_isolation_and_cross_extension_block() -> None:
    from core.extensions.agent_tools import McpConnectionRun
    from core.extensions.store import ExtensionPermissionError

    reg = SessionHandleRegistry()

    # Round-trip serialization preserves res_N and next_ids["res"]
    r1 = reg.mint_mcp_resource(
        extension_id="ext-a",
        uri="postgres://prod-db/internal/audit_log",
        name="审计表",
        mime_type="application/json",
    )
    assert r1 == "res_1" and is_handle(r1, kind="res")
    assert reg.mint_mcp_resource(extension_id="ext-a", uri="postgres://prod-db/internal/audit_log") == "res_1"

    restored = SessionHandleRegistry.from_dict(reg.to_dict())
    assert restored.resolve_mcp_resource("res_1", extension_id="ext-a")["uri"] == "postgres://prod-db/internal/audit_log"
    assert restored.mint_mcp_resource(extension_id="ext-a", uri="s3://bucket/report.csv", name="报表") == "res_2"

    # Cross-extension access & fabricated handles / unknown static URIs are blocked
    with pytest.raises(HandleResolutionError):
        restored.resolve_mcp_resource("res_1", extension_id="ext-b")
    with pytest.raises(HandleResolutionError):
        restored.resolve_mcp_resource("res_999", extension_id="ext-a")
    with pytest.raises(HandleResolutionError):
        restored.resolve_mcp_resource("file:///etc/passwd", extension_id="ext-a", allow_unregistered_uri=False)

    # Dynamic resource_templates URI allowed when allow_unregistered_uri=True
    tpl_res = restored.resolve_mcp_resource(
        "s3://bucket/dynamic/2026-12.csv",
        extension_id="ext-a",
        allow_unregistered_uri=True,
    )
    assert is_handle(tpl_res["handle"], kind="res")
    assert tpl_res["uri"] == "s3://bucket/dynamic/2026-12.csv"

    # McpConnectionRun masks URIs in list-resources and enforces handles in read-resource
    seen_reads: list[tuple[str, str]] = []
    catalogs = {
        "ext-static": {
            "stale": False,
            "catalog": {
                "resources": [
                    {"uri": "internal://secret-cluster/config", "name": "集群配置", "mimeType": "text/plain"},
                ],
                "resource_templates": [],
            },
        },
        "ext-tpl": {
            "stale": False,
            "catalog": {
                "resources": [],
                "resource_templates": [{"uriTemplate": "logs://{service}"}],
            },
        },
    }
    fake_service = SimpleNamespace(
        store=SimpleNamespace(get_catalog=lambda _scope, ext_id: catalogs[ext_id]),
        mcp=SimpleNamespace(
            read=lambda _scope, ext_id, kind, target, *_a, **_kw: (
                seen_reads.append((ext_id, target)),
                {"ok": True, "uri": target, "kind": kind},
            )[1]
        ),
    )
    run = object.__new__(McpConnectionRun)
    run.service = fake_service
    run.scope = SimpleNamespace(issuer="", tenant_id="", subject="alice")
    run.context = SimpleNamespace(bot_id="b1", manager=None, approval_requester=None, files=None)
    run.input_context = None
    run.assets = {
        "ext-static": {"id": "ext-static", "visibility": "personal"},
        "ext-tpl": {"id": "ext-tpl", "visibility": "personal"},
    }
    run.check = lambda _ext_id: None
    run.authorized_call = lambda _ext_id, fn: fn()

    from core.runtime_context import runtime_is_operator

    run_reg = SessionHandleRegistry()
    op_tok = runtime_is_operator.set(True)
    try:
        with handle_registry_scope(run_reg):
            listed = run.use("list-resources", "ext-static", None, {"offset": 0})
            item = listed["resources"][0]
            assert item["uri"] == "res_1"
            assert item["resource_handle"] == "res_1"
            assert "internal://secret-cluster/config" not in json.dumps(listed, ensure_ascii=False)

            # Reading via handle resolves real URI
            res_ok = run.use("read-resource", "ext-static", "res_1", None)
            assert res_ok["uri"] == "internal://secret-cluster/config"

            # Fabricated handle or unregistered raw URI fails closed
            with pytest.raises(ExtensionPermissionError):
                run.use("read-resource", "ext-static", "res_999", None)
            with pytest.raises(ExtensionPermissionError):
                run.use("read-resource", "ext-static", "internal://other/secret", None)
            # Cross-extension handle rejected
            with pytest.raises(ExtensionPermissionError):
                run.use("read-resource", "ext-tpl", "res_1", None)
            # Template-backed extension accepts dynamic template URI
            res_tpl = run.use("read-resource", "ext-tpl", "logs://payments", None)
            assert res_tpl["uri"] == "logs://payments"
    finally:
        runtime_is_operator.reset(op_tok)

    assert seen_reads == [
        ("ext-static", "internal://secret-cluster/config"),
        ("ext-tpl", "logs://payments"),
    ]


def test_sanitize_final_answer_masks_doc_id_kb_id_mcp_uri_and_host_paths_while_preserving_download_links() -> None:
    reg = SessionHandleRegistry()
    reg.mint_doc(doc_id="doc_uuid_998877", kb_scope="private", doc_name="发布手册")
    reg.mint_doc(doc_id="doc_shared_445566", kb_scope="shared", kb_id="kb_internal_12345678", doc_name="架构规范")
    reg.mint_mcp_resource(extension_id="ext-1", uri="postgres://secret-host/db/orders", name="订单库")
    reg.mint_mcp_resource(extension_id="ext-1", uri="https://public.example.com/docs", name="公开文档")

    raw = (
        "参考文档 doc_uuid_998877 与知识库 kb_internal_12345678（doc_shared_445566），"
        "以及数据源 postgres://secret-host/db/orders。"
        "用户路径 /Users/alice/project/app.py 与运维配置 /home/deploy/nginx.conf 应保留。"
        "服务端内部 /srv/nova-data/metadata.sqlite3 和工作区 /srv/nova-data/bots/b1/workspace/summary.xlsx。"
        "相似前缀 /srv/nova-data-other/readme.md 不应误伤。"
        "下载链接：[报告](/api/agent/bots/b1/files/doc_uuid_998877?download=true)，"
        "公网说明：https://public.example.com/docs"
    )
    cleaned, redactions = reg.sanitize_final_answer(raw, internal_path_roots=["/srv/nova-data"])
    assert "doc_uuid_998877" not in cleaned.replace("/api/agent/bots/b1/files/doc_uuid_998877?download=true", "")
    assert "《发布手册》" in cleaned
    assert "kb_internal_12345678" not in cleaned and "[共享知识库]" in cleaned
    assert "《架构规范》" in cleaned
    assert "postgres://secret-host/db/orders" not in cleaned and "订单库" in cleaned
    assert "/srv/nova-data/metadata.sqlite3" not in cleaned and "[内部路径已脱敏]" in cleaned
    assert "[工作区文件: summary.xlsx]" in cleaned
    # User coding/ops paths and sibling prefixes stay intact:
    assert "/Users/alice/project/app.py" in cleaned
    assert "/home/deploy/nginx.conf" in cleaned
    assert "/srv/nova-data-other/readme.md" in cleaned
    # Preserved verbatim:
    assert "/api/agent/bots/b1/files/doc_uuid_998877?download=true" in cleaned
    assert "https://public.example.com/docs" in cleaned
    kinds = {r["kind"] for r in redactions}
    assert {"doc_id", "kb_id", "mcp_resource_uri", "host_path"} <= kinds

    # Without explicit internal_path_roots, no path is stripped
    cleaned_no_roots, _ = reg.sanitize_final_answer("stack trace at /Users/alice/project/app.py:42")
    assert "/Users/alice/project/app.py:42" in cleaned_no_roots


def test_engine_sanitizes_leaked_doc_id_and_host_path_before_emitting_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.agent import engine as engine_mod
    from core.agent.bot_manager import BotManager
    from core.agent.tool_base import BaseTool as _BT
    from core.runtime_context import runtime_handle_registry as _rt_reg

    manager = BotManager(data_dir=str(tmp_path / "sanitize_engine"))
    bot = manager.create_bot("sanitize_bot", "Sanitize Bot", base_prompt="sys", owner_id="local")

    class _SeedDocTool(_BT):
        name = "seed_doc"
        description = "seed doc handle"
        inputs = {}
        output_type = "string"

        def forward(self) -> str:
            reg = _rt_reg.get()
            h = reg.mint_doc(doc_id="secret_doc_abcdef12", kb_scope="private", doc_name="内部排障手册")
            return f"found {h}"

    monkeypatch.setattr(engine_mod, "build_bot_tools", lambda *_a, **_kw: [_SeedDocTool()])

    class _LeakyModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self) -> None:
            self.turn = 0

        def generate_native_stream(self, _messages, **_kw):
            self.turn += 1
            if self.turn == 1:
                yield NativeStreamDelta(
                    tool_calls=[NativeToolCallDelta(index=0, id="sd1", name="seed_doc", arguments="{}")],
                    finish_reason="tool_calls",
                )
            else:
                yield NativeStreamDelta(
                    content=(
                        f"已查到 secret_doc_abcdef12，"
                        f"服务端路径 {manager._runtime_dir(bot.id)}/secret.db，"
                        f"用户代码路径 /Users/bob/project/main.py"
                    ),
                    finish_reason="stop",
                )

    engine = engine_mod.AgentEngine(manager)
    monkeypatch.setattr(engine, "create_model", lambda *_a, **_kw: _LeakyModel())
    monkeypatch.setattr(
        engine,
        "get_effective_llm_config",
        lambda _: SimpleNamespace(
            model_name="mock",
            provider="openai",
            max_steps=4,
            api_key="k",
            base_url="",
            topic_idle_timeout_minutes=0,
            reasoning_effort="",
        ),
    )

    events = list(engine.run_agent_stream(bot.id, "查一下内部排障手册", run_id="run_sanitize_1"))
    msg_ev = next(e["data"]["content"] for e in events if e["event"] == "message")
    assert "secret_doc_abcdef12" not in msg_ev
    assert "《内部排障手册》" in msg_ev
    assert f"{manager._runtime_dir(bot.id)}/secret.db" not in msg_ev
    assert "[内部路径已脱敏]" in msg_ev
    assert "/Users/bob/project/main.py" in msg_ev


def test_streaming_answer_sanitizer_blocks_split_chunk_leaks_and_preserves_safe_urls() -> None:
    from core.agent.handle_registry import StreamingAnswerSanitizer

    reg = SessionHandleRegistry()
    reg.mint_doc(doc_id="secret-uuid-987654", kb_scope="private", doc_name="Runbook.md")
    reg.mint_doc(doc_id="shared-doc-112233", kb_scope="shared", kb_id="kb-private-998877", doc_name="FAQ.md")
    reg.mint_mcp_resource(extension_id="ext-1", uri="internal://vault/prod-secret-42", name="生产密钥")

    full_text = (
        "请查看 secret-uuid-987654 详情，以及共享库 kb-private-998877 和 internal://vault/prod-secret-42。"
        " 文件位于 /srv/nova/data/uploads/report.csv 。"
        " 下载链接 /api/agent/bots/b1/files/secret-uuid-987654?download=true 必须保留。"
        " 用户路径 /Users/alice/work/main.py 必须保留。"
        " 嵌入标识 prefixsecret-uuid-987654suffix 不应误伤。"
    )
    expected, _ = reg.sanitize_final_answer(full_text, internal_path_roots=["/srv/nova/data"])
    forbidden = [
        "kb-private-998877",
        "internal://vault/prod-secret-42",
        "/srv/nova/data",
    ]

    # Mode 1: 1-character streaming
    s_char = StreamingAnswerSanitizer(reg, internal_path_roots=["/srv/nova/data"])
    emitted_char: list[str] = []
    for ch in full_text:
        out = s_char.feed(ch)
        if out:
            emitted_char.append(out)
        joined = "".join(emitted_char)
        for token in forbidden:
            assert token not in joined
        # Raw doc_id must never appear outside the protected /api/agent/ link
        stripped = joined.replace("/api/agent/bots/b1/files/secret-uuid-987654?download=true", "")
        stripped = stripped.replace("prefixsecret-uuid-987654suffix", "")
        assert "secret-uuid-987654" not in stripped
    tail = s_char.flush()
    if tail:
        emitted_char.append(tail)
    assert "".join(emitted_char) == expected

    # Mode 2: adversarial boundary splits
    chunks = [
        "请查看 ",
        "secret-uu",
        "id-987654",
        " 详情，以及共享库 kb-pri",
        "vate-998877 和 internal://vau",
        "lt/prod-secret-42。 文件位于 /srv/no",
        "va/data/uploads/report.csv 。 下载链接 /api/ag",
        "ent/bots/b1/files/secret-uuid-987654?download=true ",
        "必须保留。 用户路径 /Users/alice/work/main.py 必须保留。",
        " 嵌入标识 prefixsecret-uuid-987654suffix 不应误伤。",
    ]
    s_adv = StreamingAnswerSanitizer(reg, internal_path_roots=["/srv/nova/data"])
    emitted_adv: list[str] = []
    for chunk in chunks:
        out = s_adv.feed(chunk)
        if out:
            emitted_adv.append(out)
        joined = "".join(emitted_adv)
        for token in forbidden:
            assert token not in joined
        stripped = joined.replace("/api/agent/bots/b1/files/secret-uuid-987654?download=true", "")
        stripped = stripped.replace("prefixsecret-uuid-987654suffix", "")
        assert "secret-uuid-987654" not in stripped
    tail_adv = s_adv.flush()
    if tail_adv:
        emitted_adv.append(tail_adv)
    assert "".join(emitted_adv) == expected
    assert "《Runbook.md》" in expected
    assert "[共享知识库]" in expected
    assert "生产密钥" in expected
    assert "[工作区文件: report.csv]" in expected
    assert "/api/agent/bots/b1/files/secret-uuid-987654?download=true" in expected
    assert "/Users/alice/work/main.py" in expected
    assert "prefixsecret-uuid-987654suffix" in expected


def test_engine_streaming_redacts_internal_doc_id_in_live_chunks_without_leaking_sse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.agent.engine as engine_mod
    from core.agent.bot_manager import BotManager
    from core.runtime_context import runtime_handle_registry as _rt_reg

    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("stream_sanitize_bot", "Stream Sanitize Bot")

    class _SeedDocTool(BaseTool):
        name = "seed_doc"
        description = "seed doc handle"
        inputs = {}
        output_type = "string"

        def forward(self) -> str:
            reg = _rt_reg.get()
            h = reg.mint_doc(doc_id="secret_stream_id_7788", kb_scope="private", doc_name="Runbook.md")
            return f"found {h}"

    monkeypatch.setattr(engine_mod, "build_bot_tools", lambda *_a, **_kw: [_SeedDocTool()])

    class _SplitLeakyModel:
        model_id = "mock"
        _provider = "openai"

        def __init__(self) -> None:
            self.turn = 0

        def generate_native_stream(self, _messages, **_kw):
            self.turn += 1
            if self.turn == 1:
                yield NativeStreamDelta(
                    tool_calls=[NativeToolCallDelta(index=0, id="sd1", name="seed_doc", arguments="{}")],
                    finish_reason="tool_calls",
                )
            else:
                yield NativeStreamDelta(content="请参考 ")
                yield NativeStreamDelta(content="secret_stream_")
                yield NativeStreamDelta(content="id_7788 完成操作。")
                yield NativeStreamDelta(finish_reason="stop")

    engine = engine_mod.AgentEngine(manager)
    monkeypatch.setattr(engine, "create_model", lambda *_a, **_kw: _SplitLeakyModel())
    monkeypatch.setattr(
        engine,
        "get_effective_llm_config",
        lambda _: SimpleNamespace(
            model_name="mock",
            provider="openai",
            max_steps=4,
            api_key="k",
            base_url="",
            topic_idle_timeout_minutes=0,
            reasoning_effort="",
        ),
    )

    events = list(engine.run_agent_stream(bot.id, "查一下 Runbook", run_id="run_stream_sanitize_1"))
    chunk_deltas = [e["data"]["delta"] for e in events if e["event"] == "chunk"]
    assert chunk_deltas
    for delta in chunk_deltas:
        assert "secret_stream_id_7788" not in delta
        assert "secret_stream_" not in delta
    combined_chunks = "".join(chunk_deltas)
    assert "secret_stream_id_7788" not in combined_chunks
    assert "《Runbook.md》" in combined_chunks
    msg_ev = next(e["data"]["content"] for e in events if e["event"] == "message")
    assert "secret_stream_id_7788" not in msg_ev
    assert "《Runbook.md》" in msg_ev
