"""Phase 4 harness tests: skills index delta hook, quiet/backoff & doubling gates,
eval-gated evolution verification, revision detection, 3-layer sleep memory consolidation,
and FastAPI lifecycle endpoints.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_lifecycle
from core.agent.bot_manager import BotManager
from core.agent.evolution import (
    BACKOFF_DAYS,
    EvolutionStore,
    SkillsIndexDeltaTracker,
    SleepBackoffTracker,
    analyze_turn_for_evolution,
    apply_sleep_consolidation,
    consolidate_bot_memories,
    detect_skill_revision_target,
    evaluate_skill_proposal,
    reset_evolution_schema_cache,
)
from core.agent.loop_hooks import LoopHookContext
from core.auth import CurrentUser, current_user
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_admin, runtime_user_id


def test_skills_index_delta_tracker_emits_only_diffs():
    skills: list[dict] = [
        {"name": "s_one", "description": "first", "revision": 1},
    ]
    tracker = SkillsIndexDeltaTracker(lambda: skills)
    ctx = LoopHookContext(step_number=1, task="t")

    # Baseline round emits nothing.
    assert tracker.on_round_start(ctx) is None
    # Unchanged round emits nothing (zero cache impact).
    assert tracker.on_round_start(ctx) is None

    # Add + update + remove mid-run -> single concise delta notice.
    skills.clear()
    skills.extend([
        {"name": "s_one", "description": "first updated", "revision": 2},
        {"name": "s_two", "description": "second", "revision": 1},
    ])
    delta1 = tracker.on_round_start(ctx)
    assert delta1 is not None
    assert "+ 新增: s_two" in delta1
    assert "~ 更新: s_one" in delta1

    # Remove skill.
    skills.pop(0)
    delta2 = tracker.on_round_start(ctx)
    assert delta2 is not None and "- 移除: s_one" in delta2
    # Next unchanged round emits nothing again.
    assert tracker.on_round_start(ctx) is None


def test_evolution_store_gates_backoff_and_reset(tmp_path):
    reset_evolution_schema_cache()
    store = EvolutionStore(str(tmp_path / "evo.db"))
    t0 = 1_700_000_000.0

    # Incognito & <5 tool calls blocked.
    assert store.should_analyze_turn("b1", "t1", total_tool_calls=10, incognito=True, now=t0) == (False, "incognito")
    assert store.should_analyze_turn("b1", "t1", total_tool_calls=4, now=t0) == (False, "below_min_tool_calls")
    assert store.should_analyze_turn("b1", "t1", total_tool_calls=5, now=t0) == (True, "eligible")

    # Doubling gate after first analysis at 5 calls -> need >= 10 total calls (5 fresh).
    store.record_analyzed("b1", "t1", total_tool_calls=5, now=t0)
    assert store.should_analyze_turn("b1", "t1", total_tool_calls=8, now=t0) == (False, "below_doubling_threshold")
    assert store.should_analyze_turn("b1", "t1", total_tool_calls=10, now=t0) == (True, "eligible")

    # Dismiss silences thread permanently and triggers 1 -> 3 -> 7 day cross-chat backoff.
    p1 = store.save_proposal(
        bot_id="b1", topic_id="t1", proposal_kind="create", target_skill_name="sk_1",
        draft={"name": "sk_1", "python_code": "def execute(**kw): return kw"},
        eval_gate={"passed": True},
        now=t0,
    )
    d1 = store.dismiss_proposal(p1["proposal_id"], now=t0)
    assert d1 is not None and d1["backoff_days"] == BACKOFF_DAYS[0]
    assert store.should_analyze_turn("b1", "t1", total_tool_calls=20, now=t0 + 10 * 86400) == (False, "thread_silenced")
    assert store.should_analyze_turn("b1", "t2", total_tool_calls=20, now=t0 + 3600) == (False, "backoff_active")
    assert store.should_analyze_turn("b1", "t2", total_tool_calls=20, now=t0 + 2 * 86400) == (True, "eligible")

    # Second dismiss escalates to 3 days.
    p2 = store.save_proposal(
        bot_id="b1", topic_id="t2", proposal_kind="create", target_skill_name="sk_2",
        draft={"name": "sk_2", "python_code": "def execute(**kw): return kw"},
        eval_gate={"passed": True},
        now=t0 + 2 * 86400,
    )
    d2 = store.dismiss_proposal(p2["proposal_id"], now=t0 + 2 * 86400)
    assert d2 is not None and d2["backoff_days"] == BACKOFF_DAYS[1]

    # Accepting one proposal resets streak and clears backoff immediately.
    p3 = store.save_proposal(
        bot_id="b1", topic_id="t3", proposal_kind="create", target_skill_name="sk_3",
        draft={"name": "sk_3", "python_code": "def execute(**kw): return kw"},
        eval_gate={"passed": True},
        now=t0 + 2 * 86400,
    )
    store.accept_proposal(p3["proposal_id"], now=t0 + 2 * 86400)
    st = store.get_scope_state()
    assert st["dismiss_streak"] == 0 and st["quiet_until"] == 0.0 and st["accepted_count"] == 1


def test_eval_gate_blocks_unsafe_and_regressing_proposals(tmp_path):
    reset_evolution_schema_cache()
    # 1. Static AST error rejected.
    bad_ast = evaluate_skill_proposal({"ast_error": "syntax error", "security_scan": {"verdict": "safe"}})
    assert bad_ast.passed is False

    # 2. High-risk scan verdict rejected.
    dangerous = evaluate_skill_proposal({"ast_error": None, "security_scan": {"verdict": "dangerous"}})
    assert dangerous.passed is False

    # 3. Eval regression rejected.
    bundle = {"ast_error": None, "security_scan": {"verdict": "safe"}, "draft": {"name": "s1"}}
    cases = [{"case_id": "c1"}, {"case_id": "c2"}]
    reg = evaluate_skill_proposal(
        bundle,
        eval_cases=cases,
        replay_fn=lambda case, _d: {
            "baseline_passed": True,
            "candidate_passed": case["case_id"] == "c1",
            "baseline_steps": 3,
            "candidate_steps": 3,
        },
    )
    assert reg.passed is False
    assert reg.mode == "static_and_eval"
    assert reg.candidate_pass_rate == 0.5

    # 4. Step regression > 1.15x at equal pass rate rejected.
    slow = evaluate_skill_proposal(
        bundle,
        eval_cases=cases,
        replay_fn=lambda _case, _d: {
            "baseline_passed": True,
            "candidate_passed": True,
            "baseline_steps": 4,
            "candidate_steps": 6,
        },
    )
    assert slow.passed is False

    # 5. Improved pass rate & lower steps passes with empirical proof.
    good = evaluate_skill_proposal(
        bundle,
        eval_cases=cases,
        replay_fn=lambda case, _d: {
            "baseline_passed": case["case_id"] == "c1",
            "candidate_passed": True,
            "baseline_steps": 6,
            "candidate_steps": 4,
        },
    )
    assert good.passed is True
    assert good.baseline_pass_rate == 0.5 and good.candidate_pass_rate == 1.0
    assert good.candidate_avg_steps == 4.0

    # End-to-end analyze_turn_for_evolution detects revision target.
    existing = [SimpleNamespace(name="inspect_group")]
    tool_calls = [
        {"name": "run_script_skill", "args": {"skill_name": "inspect_group"}},
        {"name": "run_python", "args": {"code": "print(1)"}},
        {"name": "read_file", "args": {}},
        {"name": "list_files", "args": {}},
        {"name": "cloud_call", "args": {}},
    ]
    assert detect_skill_revision_target(tool_calls, existing) == "inspect_group"

    store = EvolutionStore(str(tmp_path / "evo_rev.db"))
    res = analyze_turn_for_evolution(
        store=store,
        bot_id="b1",
        topic_id="tp1",
        user_prompt="check group",
        assistant_content="done",
        tool_calls=tool_calls,
        code_blocks=[{"status": "success", "code": "res = cloud_call('GetGroup', {'GroupId': '@TGS#1'})"}],
        existing_skills=existing,
    )
    assert res["analyzed"] is True
    assert res["proposal"]["proposal_kind"] == "revise"
    assert res["proposal"]["target_skill_name"] == "inspect_group"
    assert res["proposal"]["status"] == "pending"


def test_three_layer_sleep_memory_consolidation_and_backoff():
    now_ts = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc).timestamp()
    old_iso = (datetime(2026, 1, 1, tzinfo=timezone.utc)).isoformat()
    recent_iso = (datetime(2026, 12, 24, tzinfo=timezone.utc)).isoformat()

    memories = [
        # L1 exact dup (NFC + whitespace)
        {"key": "k_dup1", "content": "线上报警群 ID 是 @TGS#ABC", "importance": 1, "updated_at": recent_iso},
        {"key": "k_dup2", "content": "线上报警群  ID 是\n@TGS#ABC", "importance": 5, "updated_at": recent_iso},
        # L1 TTL expired (non-permanent) vs permanent preserved
        {"key": "k_old", "content": "临时排查记录 123", "permanent": False, "updated_at": old_iso},
        {"key": "k_perm", "content": "长期值班规约：先止血再复盘", "permanent": True, "updated_at": old_iso},
        # L2 high cosine cluster
        {"key": "k_hi1", "content": "直播推流域名使用 push.example.com 配置鉴权", "importance": 2, "updated_at": recent_iso},
        {"key": "k_hi2", "content": "直播推流域名使用 push.example.com 配置鉴权方式", "importance": 1, "updated_at": recent_iso},
        # L3 borderline pair (tested with explicit dense embeddings)
        {"key": "k_b1", "content": "用户偏好简洁中文结论", "importance": 2, "updated_at": recent_iso},
        {"key": "k_b2", "content": "回复请优先用中文总结重点", "importance": 1, "updated_at": recent_iso},
    ]

    def fake_embed(texts: list[str]) -> list[list[float]]:
        vecs = []
        for t in texts:
            if "线上报警群" in t:
                vecs.append([1.0, 0.0, 0.0, 0.0])
            elif "值班规约" in t:
                vecs.append([0.0, 1.0, 0.0, 0.0])
            elif "推流域名" in t:
                vecs.append([0.0, 0.0, 1.0, 0.0])
            elif "偏好简洁" in t:
                vecs.append([0.0, 0.0, 0.0, 1.0])
            elif "中文总结" in t:
                vecs.append([0.0, 0.0, 0.65, 0.76])  # cos ~ 0.76 (borderline)
            else:
                vecs.append([0.2, 0.2, 0.2, 0.2])
        return vecs

    plan = consolidate_bot_memories(
        memories,
        ttl_days=90,
        embed_fn=fake_embed,
        merge_llm_fn=lambda a, b: f"{a['content']}；{b['content']}",
        backoff_tracker=SleepBackoffTracker(),
        scope_key="s1",
        now=now_ts,
    )
    assert plan.l1_deduped == 1
    assert plan.l1_expired == 1
    assert "k_old" in plan.deleted_keys
    assert "k_dup1" in plan.deleted_keys  # higher-importance k_dup2 survives
    assert any(m["key"] == "k_perm" for m in plan.survivors)
    assert plan.l2_clustered == 1
    assert "k_hi2" in plan.deleted_keys
    assert plan.l3_merged == 1
    assert "k_b2" in plan.deleted_keys

    # L3 daily failure backoff skips LLM on same day, recovers next day.
    tracker = SleepBackoffTracker()
    calls = {"n": 0}

    def failing_merge(_a, _b):
        calls["n"] += 1
        raise RuntimeError("llm down")

    p_fail = consolidate_bot_memories(
        memories[-2:],
        embed_fn=fake_embed,
        merge_llm_fn=failing_merge,
        backoff_tracker=tracker,
        scope_key="s-fail",
        now=now_ts,
    )
    assert p_fail.l3_backed_off is True and calls["n"] == 1
    p_skip = consolidate_bot_memories(
        memories[-2:],
        embed_fn=fake_embed,
        merge_llm_fn=failing_merge,
        backoff_tracker=tracker,
        scope_key="s-fail",
        now=now_ts + 3600,
    )
    assert p_skip.l3_backed_off is True and calls["n"] == 1
    assert tracker.should_back_off("s-fail", now_ts=now_ts + 86400 + 60) is False


def test_lifecycle_evolution_and_memory_consolidate_routes(tmp_path, monkeypatch):
    reset_evolution_schema_cache()
    manager = BotManager(data_dir=str(tmp_path / "bots"))
    tok_s = runtime_auth_scope.set(AuthScope("iss-e", "t-e", "alice"))
    tok_u = runtime_user_id.set("alice")
    tok_a = runtime_is_admin.set(True)
    try:
        bot = manager.create_bot("evo_bot", name="EvoBot", owner_id="alice", service_scope="none")
        manager.save_memory(bot.id, "m1", "重复记忆 内容")
        manager.save_memory(bot.id, "m2", "重复记忆  内容")

        store = EvolutionStore(manager.metadata_store.path)
        prop = store.save_proposal(
            bot_id=bot.id,
            topic_id="tp_route",
            proposal_kind="create",
            target_skill_name="skill_hello",
            draft={
                "name": "skill_hello",
                "description": "hello skill",
                "python_code": "def execute(**kwargs):\n    return {'ok': True, 'params': dict(kwargs)}\n",
                "input_schema": {},
                "schema_format": "description-map",
            },
            eval_gate={"passed": True, "mode": "static_only"},
            issuer="iss-e",
            tenant_id="t-e",
            owner_subject="alice",
        )

        monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
        app = FastAPI()
        app.include_router(agent_lifecycle.router, prefix="/api/agent")
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            subject="alice",
            roles=frozenset({"admin"}),
            claims={"iss": "iss-e", "tenant_id": "t-e"},
        )
        client = TestClient(app)

        listed = client.get(f"/api/agent/bots/{bot.id}/evolution/proposals")
        assert listed.status_code == 200
        assert len(listed.json()["proposals"]) == 1

        accepted = client.post(f"/api/agent/bots/{bot.id}/evolution/proposals/{prop['proposal_id']}/accept")
        assert accepted.status_code == 200
        assert accepted.json()["skill"]["name"] == "skill_hello"
        assert manager.get_script_skill(bot.id, "skill_hello") is not None

        prop2 = store.save_proposal(
            bot_id=bot.id,
            topic_id="tp_dismiss",
            proposal_kind="create",
            target_skill_name="skill_skip",
            draft={"name": "skill_skip", "python_code": "def execute(**kw): return kw"},
            eval_gate={"passed": True},
            issuer="iss-e",
            tenant_id="t-e",
            owner_subject="alice",
        )
        dismissed = client.post(f"/api/agent/bots/{bot.id}/evolution/proposals/{prop2['proposal_id']}/dismiss")
        assert dismissed.status_code == 200
        assert dismissed.json()["proposal"]["backoff_days"] == 1

        # Dry run leaves memories untouched; real run dedupes.
        dry = client.post(f"/api/agent/bots/{bot.id}/memory/consolidate?dry_run=true")
        assert dry.status_code == 200
        assert dry.json()["l1_deduped"] == 1
        assert len(manager.list_memories(bot.id)) == 2

        real = client.post(f"/api/agent/bots/{bot.id}/memory/consolidate")
        assert real.status_code == 200
        assert real.json()["after_count"] == 1
        assert len(manager.list_memories(bot.id)) == 1
    finally:
        runtime_is_admin.reset(tok_a)
        runtime_user_id.reset(tok_u)
        runtime_auth_scope.reset(tok_s)
