"""Tests for Phase 6:
1. Sandbox workspace file exploration (grep_files / read_file_lines) and controlled shell execution.
2. VLM side-channel vision bridge (config masking, OpenAI/Anthropic/Gemini bridge, auto-fallback, inspect_image).
3. Experience tri-store linkage (unified recall, search_experience, turn distillation, API commit).
4. One-click replay evaluation store, deterministic/live replay, and comparison APIs.
"""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_eval_routes, agent_lifecycle, agent_runtime_routes
from core.agent.bot_manager import BotManager
from core.agent.capabilities import CAPABILITY_CATALOG
from core.agent.eval_store import (
    EvalStore,
    compare_eval_runs,
    run_captured_replay_and_save,
    run_offline_golden_and_save,
)
from core.agent.experience_hub import (
    SearchExperienceTool,
    distill_turn_experience,
    recall_unified_experience,
)
from core.agent.models import LearnedGuideline, LLMConfig, MemoryItem, ScriptSkillItem, VisionConfig
from core.agent.native_agent import NativeToolCallingAgent
from core.agent.sandbox.worker import _SandboxSession
from core.agent.tool_workspace import GrepFilesTool, ReadFileLinesTool, SandboxShellTool, _safe_workspace_file
from core.agent.vision_bridge import InspectImageTool, describe_images_with_vlm
from core.auth import CurrentUser, current_user
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_admin, runtime_user_id


def _enter_scope(subject: str = "admin", tenant: str = "t1", is_admin: bool = True):
    return (
        runtime_auth_scope.set(AuthScope(issuer="https://idp.test", tenant_id=tenant, subject=subject)),
        runtime_user_id.set(subject),
        runtime_is_admin.set(is_admin),
    )


def _exit_scope(tokens):
    ts, tu, ta = tokens
    runtime_is_admin.reset(ta)
    runtime_user_id.reset(tu)
    runtime_auth_scope.reset(ts)


# ---------------------------------------------------------------------------
# Pillar 1: Workspace File & Sandbox Shell
# ---------------------------------------------------------------------------


def test_workspace_grep_and_read_lines_and_traversal_guard(tmp_path: Path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    log_file = uploads / "live_error.log"
    log_file.write_text(
        "line 1 info\nline 2 RequestId=abc-123 ERROR stream timeout\nline 3 ok\nline 4 ERROR retry failed\n",
        encoding="utf-8",
    )
    bin_file = uploads / "sample.bin"
    bin_file.write_bytes(b"\x00\x01\x02ERROR\x00")

    class _FakeMgr:
        def get_uploads_dir(self, _bot_id: str) -> str:
            return str(uploads)

        def list_bot_files(self, _bot_id: str):
            return [
                {"name": "live_error.log", "saved_name": "live_error.log", "original_name": "live_error.log"},
                {"name": "sample.bin", "saved_name": "sample.bin", "original_name": "sample.bin"},
            ]

    mgr = _FakeMgr()
    grep = GrepFilesTool("bot_1", mgr)
    res = grep.forward("ERROR", context_lines=1)
    assert res["files_searched"] == 1
    assert res["total_matches"] == 2
    assert res["matches"][0]["line"] == 2
    assert res["matches"][0]["context_before"] == ["line 1 info"]

    reader = ReadFileLinesTool("bot_1", mgr)
    lines_res = reader.forward("live_error.log", start_line=2, end_line=3)
    assert lines_res["total_lines"] == 4
    assert lines_res["truncated"] is True
    assert "L2: line 2 RequestId=abc-123" in lines_res["content"]

    with pytest.raises(ValueError):
        _safe_workspace_file(str(uploads), "../secret.txt")
    with pytest.raises(ValueError):
        _safe_workspace_file(str(uploads), "sub/file.txt")


def test_sandbox_worker_run_shell_and_sync_files(tmp_path: Path):
    channel = MagicMock()
    session = _SandboxSession(channel)
    session._work_dir = str(tmp_path / "work")

    b64 = base64.b64encode(b"alpha\nbeta\ngamma\n").decode("ascii")
    res = session.run_shell(
        "wc -l < inputs/data.txt && cat inputs/data.txt | grep beta",
        timeout_seconds=10,
        sync_files=[{"name": "data.txt", "content_b64": b64}],
    )
    assert res["kind"] == "shell_result"
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert "beta" in res["output"]
    assert "inputs/data.txt" in res["work_files"]

    bad = session.run_shell("echo hi", sync_files=[{"name": "../evil.sh", "content_b64": b64}])
    assert bad["ok"] is False
    assert "非法" in bad["error"]

    timed_out = session.run_shell("sleep 3", timeout_seconds=1.0)
    assert timed_out["ok"] is False
    assert "超时" in (timed_out.get("error") or "")


def test_sandbox_shell_tool_and_capabilities_registered(tmp_path: Path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "note.txt").write_text("hello world", encoding="utf-8")

    fake_mgr = SimpleNamespace(get_uploads_dir=lambda _b: str(uploads))
    fake_executor = MagicMock()
    fake_executor.execute_shell.return_value = {
        "ok": True,
        "exit_code": 0,
        "output": "hello world\n",
        "duration_ms": 12,
        "cwd": "/work",
        "work_files": ["inputs/note.txt"],
    }
    tool = SandboxShellTool("bot_1", fake_mgr, executor_getter=lambda: fake_executor)
    out = tool.forward("cat inputs/note.txt", sync_files=["note.txt"])
    assert out["ok"] is True
    assert out["output"] == "hello world\n"
    fake_executor.execute_shell.assert_called_once()

    cap_ids = {d.id for d in CAPABILITY_CATALOG.definitions()}
    assert "sandbox_shell" in cap_ids
    files_def = next(d for d in CAPABILITY_CATALOG.definitions() if d.id == "files")
    assert {"grep_files", "read_file_lines", "inspect_image"}.issubset(set(files_def.tool_names))


# ---------------------------------------------------------------------------
# Pillar 2: VLM Side-Channel Vision Bridge
# ---------------------------------------------------------------------------


def test_vision_config_masking_and_describe_vlm(tmp_path: Path):
    mgr = BotManager(data_dir=str(tmp_path))
    cfg = LLMConfig(
        provider="deepseek",
        model_name="deepseek-chat",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-main-secret-1234",
        vision=VisionConfig(
            enabled=True,
            provider="custom",
            model_name="glm-4v-flash",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            api_key="sk-vlm-secret-9876",
        ),
    )
    mgr.save_llm_config(cfg)
    masked = mgr.get_masked_llm_config()
    assert masked["vision"]["api_key"] == ""
    assert masked["vision"]["has_api_key"] is True
    assert "9876" in masked["vision"]["api_key_masked"]

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": "检测到 HTTP 502 Bad Gateway 报错与延迟尖刺。"}}]
    }
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.post.return_value = fake_resp

    with (
        patch("core.agent.vision_bridge.validate_model_base_url", return_value="https://open.bigmodel.cn/api/paas/v4"),
        patch("core.agent.vision_bridge.httpx2.Client", return_value=fake_client),
    ):
        text, err = describe_images_with_vlm(
            cfg,
            [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}],
            prompt_hint="截图里有什么错误？",
        )
    assert err is None
    assert "502 Bad Gateway" in (text or "")


def test_native_agent_vision_auto_fallback_uses_vlm_bridge():
    from core.agent.model_streaming import NativeStreamDelta

    class _FakeModel:
        model_id = "deepseek-chat"
        _provider = "deepseek"
        api_base = "https://api.deepseek.com/v1"

        def __init__(self):
            self.calls = 0

        def generate_native_stream(self, messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Invalid request: unknown variant image_url, expected string")
            # Second call should carry VLM summary in user message
            serialized = str(messages)
            assert "VLM 旁路读图解析结果" in serialized
            assert "错误码 1004" in serialized
            yield NativeStreamDelta(content="已根据截图定位为错误码 1004。")

    agent = NativeToolCallingAgent(
        tools=[],
        model=_FakeModel(),
        instructions="你是测试助手",
        max_steps=3,
        stream_outputs=True,
        vision_bridge=lambda _imgs, _prompt: ("截图显示错误码 1004（权限不足）", None),
    )
    agent.current_turn_images = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    result = agent.run("请分析这张截图")
    assert "1004" in str(result)
    assert "VLM 旁路" in agent.vision_fallback_notice


def test_inspect_image_tool_without_vlm_returns_hint(tmp_path: Path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "shot.png").write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
    )
    mgr = SimpleNamespace(
        get_uploads_dir=lambda _b: str(uploads),
        get_llm_config=lambda: LLMConfig(),
    )
    tool = InspectImageTool("bot_1", mgr)
    res = tool.forward("shot.png", question="看下报错")
    assert res["ok"] is False
    assert "VLM" in res["hint"]


# ---------------------------------------------------------------------------
# Pillar 3: Experience Tri-Store Linkage
# ---------------------------------------------------------------------------


def test_experience_unified_recall_and_distill_and_routes(tmp_path: Path):
    tokens = _enter_scope()
    try:
        mgr = BotManager(data_dir=str(tmp_path))
        bot = mgr.create_bot(bot_id="exp_bot", name="经验测试助手", base_prompt="测试")
        mgr.save_memory(bot.id, "live_domain", "线上推流域名是 push.example.com")
        mgr.add_learned_guideline(bot.id, "查直播状态前先校验 DomainName 参数", "历史踩坑")
        mgr.save_script_skill(
            bot.id,
            name="check_live_stream",
            description="检查直播流质量与推流域名状态",
            code="def execute(DomainName=''):\n    return {'ok': True, 'domain': DomainName}\n",
            input_schema={"DomainName": "域名"},
        )

        res = recall_unified_experience(
            query="帮我查直播流质量 DomainName",
            bot_id=bot.id,
            memories=mgr.list_memories(bot.id),
            guidelines=mgr.get_bot(bot.id).learned_guidelines,
            skills=mgr.list_script_skills(bot.id),
            rag_manager_obj=None,
            knowledge_enabled=False,
        )
        assert res["counts"]["skill"] >= 1
        assert "经验三库联动" in res["prompt_section"]

        tool = SearchExperienceTool(bot.id, mgr)
        tool_out = tool.forward("push.example.com")
        assert tool_out["counts"]["memory"] >= 1

        distilled = distill_turn_experience(
            user_prompt="直播流卡顿怎么排查",
            assistant_content="- 建议先检查推流域名 push.example.com 帧率\n- 注意避免同时调用 sk-1234567890abcdef123456",
            code_blocks=[{"step": 1, "code": "res = live_call('DescribeLiveStreamState', {'DomainName': 'push.example.com'})"}],
            existing_memories=mgr.list_memories(bot.id),
            existing_guidelines=mgr.get_bot(bot.id).learned_guidelines,
            existing_skills=mgr.list_script_skills(bot.id),
        )
        assert distilled["skill_draft"] is not None
        assert len(distilled["guidelines"]) >= 1
        assert len(distilled["memories"]) >= 1
        assert "sk-1234567890abcdef123456" not in distilled["knowledge_doc"]["content"]

        app = FastAPI()
        app.include_router(agent_lifecycle.router, prefix="/api/agent")
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            subject="admin", roles=frozenset({"admin"}), claims={"iss": "https://idp.test", "tid": "t1"}
        )
        from core.agent.rag_manager import RagManager

        isolated_rag = RagManager(data_root=str(tmp_path / "rag_bots"))
        with (
            patch.object(agent_dependencies, "bot_manager", mgr),
            patch("core.agent.rag_manager.rag_manager", isolated_rag),
        ):
            client = TestClient(app)
            r_dist = client.post(
                f"/api/agent/bots/{bot.id}/experience/distill",
                json={"user_prompt": "直播排查", "assistant_content": "- 建议检查推流域名和帧率"},
            )
            assert r_dist.status_code == 200
            r_commit = client.post(
                f"/api/agent/bots/{bot.id}/experience/commit",
                json={
                    "memories": [{"key": "exp_bitrate_tip", "content": "码率低于 500kbps 会卡顿"}],
                    "guidelines": [{"instruction": "排查卡顿时优先拉取帧率与码率", "reason": "复盘"}],
                    "knowledge_doc": {"filename": "live_lag.md", "content": "# 直播卡顿排查\n检查推流码率与帧率。", "tags": ["经验复盘"]},
                },
            )
            assert r_commit.status_code == 200
            body = r_commit.json()
            assert len(body["saved_memories"]) == 1
            assert len(body["saved_guidelines"]) == 1
            assert body["saved_knowledge_doc"] is not None

            r_search = client.get(f"/api/agent/bots/{bot.id}/experience/search?q=码率")
            assert r_search.status_code == 200
            assert r_search.json()["counts"]["memory"] >= 1
    finally:
        _exit_scope(tokens)


# ---------------------------------------------------------------------------
# Pillar 4: One-Click Replay Eval Store & Routes
# ---------------------------------------------------------------------------


def test_eval_store_replay_and_compare_routes(tmp_path: Path):
    tokens = _enter_scope()
    try:
        db_file = str(tmp_path / "evals.db")
        mgr = BotManager(data_dir=str(tmp_path))
        bot = mgr.create_bot(bot_id="eval_bot", name="评测助手", base_prompt="测试")
        store = EvalStore(db_path=db_file)

        case = store.capture_case(
            bot_id=bot.id,
            bot_name=bot.name,
            prompt="查一下群列表",
            expected_tools=["cloud_search_apis"],
            expected_keywords=["群"],
            baseline_metrics={"steps": 2, "duration_s": 1.5},
            owner_id="admin",
        )
        assert case["case_id"].startswith("evalcase_")
        assert len(store.list_cases()) == 1

        det_run = run_captured_replay_and_save(
            store, mgr, MagicMock(), execution_mode="deterministic_check", created_by="admin"
        )
        assert det_run["passed"] == 1
        assert det_run["overall_score"] == 1.0

        fake_engine = MagicMock()
        fake_engine.run_agent_stream.return_value = iter(
            [
                {"event": "code_start", "data": {"tool_name": "cloud_search_apis"}},
                {"event": "chunk", "data": {"delta": "共找到 3 个群组"}},
                {"event": "done", "data": {"content": "共找到 3 个群组", "metrics": {"prompt_tokens": 120, "cached_tokens": 80}}},
            ]
        )
        live_run = run_captured_replay_and_save(
            store,
            mgr,
            fake_engine,
            execution_mode="live_replay",
            model_override="glm-5.3-flash",
            reasoning_effort="low",
            created_by="admin",
        )
        assert live_run["passed"] == 1
        # Ensure live replay never commits history
        _, kwargs = fake_engine.run_agent_stream.call_args
        assert kwargs["skip_user_append"] is True
        with kwargs["commit_guard"]() as can_commit:
            assert can_commit is False
        assert kwargs["llm_override"] == {"model_name": "glm-5.3-flash", "reasoning_effort": "low"}

        diff = compare_eval_runs(det_run, live_run)
        assert diff["baseline_run_id"] == det_run["run_id"]
        assert diff["candidate_run_id"] == live_run["run_id"]

        golden_run = run_offline_golden_and_save(store, created_by="admin")
        assert golden_run["total"] >= 30

        app = FastAPI()
        app.include_router(agent_eval_routes.router, prefix="/api/agent")
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            subject="admin", roles=frozenset({"admin"}), claims={"iss": "https://idp.test", "tid": "t1"}
        )
        with (
            patch.object(agent_dependencies, "bot_manager", mgr),
            patch.object(agent_dependencies, "agent_engine", fake_engine),
            patch.object(agent_eval_routes, "_get_eval_store", return_value=store),
        ):
            client = TestClient(app)
            assert client.get("/api/agent/evals/cases").status_code == 200
            assert len(client.get("/api/agent/evals/runs").json()["runs"]) >= 3
            r_cmp = client.post(
                "/api/agent/evals/compare",
                json={"baseline_run_id": det_run["run_id"], "candidate_run_id": live_run["run_id"]},
            )
            assert r_cmp.status_code == 200
            r_del = client.delete(f"/api/agent/evals/cases/{case['case_id']}")
            assert r_del.status_code == 200
            assert store.list_cases() == []
    finally:
        _exit_scope(tokens)


def test_batch2_search_experience_snapshot_and_eval_replay_metrics(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from core.agent.eval_store import EvalStore, run_captured_replay_and_save
    from core.agent.experience_hub import SearchExperienceTool

    # 1. SearchExperienceTool respects CapabilitySnapshot
    tokens = _enter_scope()
    try:
        mgr = MagicMock()
        mgr.get_bot.return_value = SimpleNamespace(
            id="bot_snap",
            visibility="public",
            learned_guidelines=[],
        )
        mgr.list_memories.return_value = []
        mgr.list_script_skills.return_value = []
        snap = MagicMock()
        snap.enabled.side_effect = lambda cap, _kind="agent": cap == "knowledge"
        tool = SearchExperienceTool("bot_snap", mgr, capability_snapshot=snap)
        with patch("core.agent.experience_hub.recall_unified_experience", return_value={"counts": {}, "hits": []}) as rec:
            tool.forward("deploy error")
        assert rec.call_args.kwargs["memory_enabled"] is False
        assert rec.call_args.kwargs["prompt_enabled"] is False
        assert rec.call_args.kwargs["skills_enabled"] is False
        assert rec.call_args.kwargs["knowledge_enabled"] is True

        # 2. Eval replay resets chunks on answer_start(reset=True) and maps input_tokens / cached_input_tokens
        store = EvalStore(str(tmp_path / "eval_metrics.sqlite3"))
        case = store.capture_case(
            bot_id="bot_snap",
            prompt="hello",
            expected_keywords=["FINAL"],
            baseline_metrics={"elapsed_seconds": 2.0, "steps": [{"step": 1}]},
        )
        fake_engine = MagicMock()
        fake_engine.run_agent_stream.return_value = iter(
            [
                {"event": "chunk", "data": {"delta": "STALE_DRAFT"}},
                {"event": "answer_start", "data": {"reset": True}},
                {"event": "chunk", "data": {"delta": "FINAL_OK"}},
                {
                    "event": "done",
                    "data": {
                        "metrics": {
                            "input_tokens": 333,
                            "cached_input_tokens": 111,
                            "elapsed_seconds": 1.2,
                        }
                    },
                },
            ]
        )
        run = run_captured_replay_and_save(
            store,
            mgr,
            fake_engine,
            case_ids=[case["case_id"]],
            execution_mode="live_replay",
        )
        assert run["passed"] == 1
        res_metrics = run["report"]["results"][0]["metrics"]
        assert res_metrics["input_tokens"] == 333
        assert res_metrics["cached_input_tokens"] == 111
        assert res_metrics["elapsed_seconds"] == 1.2
    finally:
        _exit_scope(tokens)
