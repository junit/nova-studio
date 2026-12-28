"""Tests for Tier-3 lightweight RAG enhancements: env tuning, conditional query rewrite/expansion, reparse job cancel, and RAG tracing."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from apis import agent_dependencies
from core.agent.bot_manager import BotManager
from core.agent.experience_hub import recall_unified_experience
from core.agent.rag_embeddings import resolve_rag_tuning_params
from core.agent.rag_jobs import RagReparseJobTracker
from core.agent.rag_manager import RagManager
from core.agent.rag_query_rewrite import (
    expand_query_locally,
    needs_context_query_rewrite,
    rewrite_query_with_history,
)
from core.agent.shared_kb import SharedKnowledgeService
from core.agent.tracing import RunTracePayload, build_langfuse_batch_payload, build_otlp_payload
from core.auth import AuthScope, runtime_auth_scope, runtime_user_id
from core.runtime_context import rag_trace_collector_scope


def _setup_app(monkeypatch, tmp_path: Path):
    import app as app_module
    import core.agent.bot_manager as bot_module
    import core.auth as auth

    db_file = tmp_path / "tier3.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()

    manager = BotManager(data_dir=str(tmp_path / "data"))
    rag = RagManager(data_root=manager.bots_dir, database_url=str(db_file))
    monkeypatch.setattr(bot_module, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setattr(agent_dependencies, "rag_manager", rag)
    return app_module, manager, rag


def test_env_rag_tuning_params_and_clamps(monkeypatch):
    monkeypatch.setenv("NOVA_RAG_RRF_K", "999")
    monkeypatch.setenv("NOVA_RAG_VECTOR_MIN_SIM", "-0.5")
    monkeypatch.setenv("NOVA_RAG_RERANK_MODEL_WEIGHT", "0.8")
    monkeypatch.setenv("NOVA_RAG_RERANK_PRIMARY", "0.4")
    monkeypatch.setenv("NOVA_RAG_RERANK_DEGRADED", "0.2")
    monkeypatch.setenv("NOVA_RAG_RERANK_FALLBACK_TOP1", "0.05")
    monkeypatch.setenv("NOVA_RAG_MMR_LAMBDA", "0.0")

    p = resolve_rag_tuning_params()
    assert p["rrf_k"] == 200
    assert p["vector_min_sim"] == 0.0
    assert p["rerank_model_weight"] == 0.8
    assert p["rerank_base_weight"] == 0.2
    assert p["rerank_primary"] == 0.4
    assert p["rerank_degraded"] == 0.2
    assert p["rerank_fallback_top1"] == 0.05
    assert p["mmr_lambda"] == 0.1

    monkeypatch.setenv("NOVA_RAG_RRF_K", "invalid")
    assert resolve_rag_tuning_params()["rrf_k"] == 60


def test_conditional_query_rewrite_and_local_expansion(monkeypatch):
    hist = [{"role": "user", "content": "线上直播推流一直卡顿"}, {"role": "assistant", "content": "建议先看码率"}]
    # No history or standalone query -> no rewrite
    assert needs_context_query_rewrite("那错误码 10007 呢？", []) is False
    assert needs_context_query_rewrite("请帮我完整说明一下腾讯云 IM 群组解散规范与审批流程以及回滚方案", hist) is False
    # Elliptical/anaphoric follow-up -> rewrite
    assert needs_context_query_rewrite("那错误码 10007 呢？", hist) is True
    assert needs_context_query_rewrite("它怎么处理", hist) is True

    monkeypatch.setenv("NOVA_RAG_QUERY_REWRITE", "off")
    assert needs_context_query_rewrite("那错误码 10007 呢？", hist) is False
    monkeypatch.setenv("NOVA_RAG_QUERY_REWRITE", "auto")

    # Mocked LLM rewrite succeeds
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"choices": [{"message": {"content": "直播推流 错误码 10007 排查"}}]}
    fake_client = MagicMock()
    fake_client.post.return_value = fake_resp
    cfg = MagicMock(summary_model_name="qwen-mini", model_name="main", base_url="https://llm.example/v1", api_key="k")
    assert rewrite_query_with_history("那错误码 10007 呢？", hist, llm_cfg=cfg, http_client=fake_client) == "直播推流 错误码 10007 排查"

    # Fail-open on error
    fake_client.post.side_effect = RuntimeError("timeout")
    assert rewrite_query_with_history("那错误码 10007 呢？", hist, llm_cfg=cfg, http_client=fake_client) == "那错误码 10007 呢？"

    # Zero-cost local expansion
    exp = expand_query_locally("请问 HTTP-502 怎么排查？")
    assert exp is not None
    assert "http-502" in exp.lower()
    assert "502" in exp.lower()
    assert "请问" not in exp

    # recall_unified_experience falls back to local expansion on 0 hits
    fake_rag = MagicMock()
    fake_rag.search.side_effect = [[], [{"chunk_id": "c1", "doc_name": "d.md", "content": "502 fix", "score": 0.5}]]
    res = recall_unified_experience(
        query="请问 HTTP-502 怎么排查？",
        bot_id="b1",
        memories=[],
        guidelines=[],
        skills=[],
        rag_manager_obj=fake_rag,
        knowledge_enabled=True,
    )
    assert res["counts"]["knowledge"] == 1
    assert fake_rag.search.call_count == 2


def test_reparse_job_progress_cancel_restores_chunks_and_status(monkeypatch, tmp_path: Path):
    app_module, manager, rag = _setup_app(monkeypatch, tmp_path)
    bot = manager.create_bot("job_bot", "Job Bot", avatar="🤖", description="d", base_prompt="p")
    client = TestClient(app_module.app)

    d1 = rag.add_document(bot.id, "j1.md", "# J1\nKEEP_CHUNK_J1。\n".encode("utf-8"))
    d2 = rag.add_document(bot.id, "j2.md", "# J2\nKEEP_CHUNK_J2。\n".encode("utf-8"))

    # Unit check tracker scoping
    tracker = RagReparseJobTracker()
    jid, _ev, snap = tracker.create_job("private", bot.id, total_docs=2, queued_docs=2, skipped_docs=0, issuer="i1", tenant_id="t1")
    assert snap["status"] == "running"
    assert tracker.get_job(jid, scope_type="private", scope_id=bot.id, issuer="other", tenant_id="t1") is None
    assert tracker.cancel_job(jid, scope_type="private", scope_id=bot.id, issuer="i1", tenant_id="t1")["cancel_requested"] is True

    # Gate the worker using cancel_event already set before execution by patching _submit_index_worker
    captured: list[tuple[str, str, threading.Event]] = []
    orig_submit = rag._submit_index_worker

    def _paused_submit(b_id, doc_id, *, job_id=None, cancel_event=None):
        captured.append((doc_id, job_id, cancel_event))
        return None

    monkeypatch.setattr(rag, "_submit_index_worker", _paused_submit)
    resp = client.post(f"/api/agent/bots/{bot.id}/knowledge/reparse-all?async_reparse=true")
    assert resp.status_code == 200
    body = resp.json()
    job_id = body["job_id"]
    assert body["queued_docs"] == 2

    # Cancel while queued
    c_res = client.post(f"/api/agent/bots/{bot.id}/knowledge/reparse-jobs/{job_id}/cancel")
    assert c_res.status_code == 200
    assert c_res.json()["job"]["cancel_requested"] is True

    # Now let workers execute with cancel_event already set -> restore ENABLED with chunks intact
    monkeypatch.setattr(rag, "_submit_index_worker", orig_submit)
    for doc_id, j_id, c_ev in captured:
        rag._index_document_worker(bot.id, doc_id, job_id=j_id, cancel_event=c_ev)

    poll = client.get(f"/api/agent/bots/{bot.id}/knowledge/reparse-jobs/{job_id}")
    assert poll.status_code == 200
    assert poll.json()["job"]["status"] == "cancelled"
    assert poll.json()["job"]["cancelled_docs"] == 2

    # Both docs restored to ENABLED/ready and chunks preserved (still searchable!)
    assert rag.get_document(bot.id, d1["id"])["enabled"] is True
    assert rag.get_document(bot.id, d1["id"])["index_status"] == "ready"
    assert rag.get_document(bot.id, d2["id"])["enabled"] is True
    assert len(rag.search(bot.id, "KEEP_CHUNK_J1", top_k=2)) == 1

    # Shared KB job endpoints work (and 404 on unknown job)
    kb = client.post("/api/agent/knowledge-bases", json={"name": "任务共享库"}).json()["knowledge_base"]
    client.post(
        f"/api/agent/knowledge-bases/{kb['kb_id']}/upload",
        files={"file": ("sj.md", "# SJ\nSHARED_JOB_OK。\n".encode("utf-8"), "text/markdown")},
    )
    sr = client.post(f"/api/agent/knowledge-bases/{kb['kb_id']}/reparse-all?async_reparse=true")
    assert sr.status_code == 200
    s_job_id = sr.json()["job_id"]
    SharedKnowledgeService(rag).wait_for_indexing(timeout=10.0)
    sp = client.get(f"/api/agent/knowledge-bases/{kb['kb_id']}/reparse-jobs/{s_job_id}")
    assert sp.status_code == 200
    assert sp.json()["job"]["status"] == "completed"
    assert client.get(f"/api/agent/knowledge-bases/{kb['kb_id']}/reparse-jobs/missing").status_code == 404


def test_rag_trace_collector_emits_otlp_and_langfuse_spans(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "trace.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    rag = RagManager(data_root=str(tmp_path / "bots"), database_url=str(db_file))
    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        rag.add_document("tb", "trace.md", "# 追踪\nTRACE_TOKEN_11。\n".encode("utf-8"))
        with rag_trace_collector_scope() as traces:
            hits = rag.search("tb", "TRACE_TOKEN_11", top_k=2)
            assert len(hits) == 1
        assert len(traces) == 1
        assert traces[0]["backend"] == "sqlite_fts5"
        assert traces[0]["mode"] == "bm25"
        assert traces[0]["result_count"] == 1
        assert traces[0]["elapsed_ms"] >= 0

        payload = RunTracePayload(
            run_id="run-123",
            bot_id="tb",
            bot_name="Trace Bot",
            user_id="u1",
            model="m",
            provider="p",
            status="success",
            started_at_ns=1_000_000_000,
            ended_at_ns=2_000_000_000,
            rag_traces=traces,
        )
        otlp = build_otlp_payload(payload)
        span_names = [s["name"] for s in otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]]
        assert "rag.search" in span_names

        lf = build_langfuse_batch_payload(payload)
        lf_names = [e["body"]["name"] for e in lf["batch"]]
        assert "rag.search" in lf_names
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)
