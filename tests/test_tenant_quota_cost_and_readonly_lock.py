"""Tests for Stage 3D: tenant hard quotas, token/cost/cache ledger, and persistent read-only locks."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_chat_routes, agent_dependencies, agent_sandbox_terminal, auth_governance_routes
from core.agent.bot_manager import BotManager
from core.agent.run_manager import AgentRunManager
from core.agent.run_state_store import AgentRunStateStore
from core.agent.tenant_governance import (
    TenantQuotaExceededError,
    check_and_reserve_sandbox_quota,
    check_tenant_run_quota,
    clear_tenant_quota_policy_cache,
    estimate_token_cost,
    get_tenant_usage_analytics,
    load_tenant_quota_policy,
    record_tenant_token_usage,
    release_sandbox_quota_lease,
    reset_tenant_governance_schema_cache,
    resolve_effective_read_only,
    save_tenant_quota_policy,
    set_session_read_only_lock,
)
from core.api_keys import required_scope_for_request
from core.auth import CurrentUser, current_user


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_tenant_quota_policy_cache()
    reset_tenant_governance_schema_cache()
    yield
    clear_tenant_quota_policy_cache()
    reset_tenant_governance_schema_cache()


def test_quota_policy_isolation_and_validation(tmp_path: Path):
    db = str(tmp_path / "gov.db")
    p_a = save_tenant_quota_policy(
        {
            "enabled": True,
            "force_read_only": False,
            "max_concurrent_runs": 2,
            "max_concurrent_sandboxes": 1,
            "daily_token_limit": 5000,
            "monthly_token_limit": 50000,
            "daily_cost_limit_usd": 1.5,
            "monthly_cost_limit_usd": 10.0,
        },
        actor_subject="admin-a",
        issuer="iss-a",
        tenant_id="team-a",
        db_path=db,
    )
    assert p_a.enabled is True
    assert p_a.max_concurrent_runs == 2

    loaded_a = load_tenant_quota_policy("iss-a", "team-a", db_path=db)
    loaded_b = load_tenant_quota_policy("iss-a", "team-b", db_path=db)
    assert loaded_a.max_concurrent_runs == 2
    assert loaded_b.enabled is False
    assert loaded_b.max_concurrent_runs == 0

    with pytest.raises(ValueError):
        save_tenant_quota_policy(
            {"enabled": True, "max_concurrent_runs": -1},
            issuer="iss-a",
            tenant_id="team-a",
            db_path=db,
        )


def test_run_and_sandbox_concurrency_quotas_isolated_by_tenant(tmp_path: Path):
    db = str(tmp_path / "quota.db")
    save_tenant_quota_policy(
        {
            "enabled": True,
            "max_concurrent_runs": 1,
            "max_concurrent_sandboxes": 1,
        },
        issuer="iss",
        tenant_id="t1",
        db_path=db,
    )

    # Active run in t1 blocks a second concurrent run in t1, not in t2 or when replacing same run.
    AgentRunStateStore(db).register_run(
        run_id="r1",
        bot_id="b1",
        run_key="b1:u1",
        issuer="iss",
        tenant_id="t1",
        user_id="u1",
        worker_id="w1",
        user_message="hi",
        snapshot={"status": "running"},
        start_time=1000.0,
    )
    with pytest.raises(TenantQuotaExceededError) as exc_run:
        check_tenant_run_quota(db_path=db, issuer="iss", tenant_id="t1")
    assert exc_run.value.code == "run_concurrency_limit"
    # Replacing r1 itself is allowed.
    check_tenant_run_quota(db_path=db, issuer="iss", tenant_id="t1", excluding_run_id="r1")
    # Other tenant is unaffected.
    check_tenant_run_quota(db_path=db, issuer="iss", tenant_id="t2")

    # Sandbox quota: first session ok, renewing same session ok, second session blocked until release.
    check_and_reserve_sandbox_quota(
        db_path=db, issuer="iss", tenant_id="t1", session_key="b1:u1", bot_id="b1", owner_subject="u1"
    )
    check_and_reserve_sandbox_quota(
        db_path=db, issuer="iss", tenant_id="t1", session_key="b1:u1", bot_id="b1", owner_subject="u1"
    )
    with pytest.raises(TenantQuotaExceededError) as exc_sb:
        check_and_reserve_sandbox_quota(
            db_path=db, issuer="iss", tenant_id="t1", session_key="b2:u2", bot_id="b2", owner_subject="u2"
        )
    assert exc_sb.value.code == "sandbox_concurrency_limit"
    # Other tenant unaffected.
    check_and_reserve_sandbox_quota(
        db_path=db, issuer="iss", tenant_id="t2", session_key="b2:u2", bot_id="b2", owner_subject="u2"
    )
    assert release_sandbox_quota_lease(db_path=db, issuer="iss", tenant_id="t1", session_key="b1:u1") is True
    check_and_reserve_sandbox_quota(
        db_path=db, issuer="iss", tenant_id="t1", session_key="b2:u2", bot_id="b2", owner_subject="u2"
    )


def test_token_cost_cache_accounting_and_budget_breaker(tmp_path: Path):
    db = str(tmp_path / "usage.db")
    save_tenant_quota_policy(
        {
            "enabled": True,
            "daily_token_limit": 1_500_000,
            "monthly_token_limit": 5_000_000,
            "daily_cost_limit_usd": 2.0,
            "monthly_cost_limit_usd": 20.0,
        },
        issuer="iss",
        tenant_id="t1",
        db_path=db,
    )

    cost, savings = estimate_token_cost(
        "gpt-4o",
        input_tokens=1_000_000,
        cached_input_tokens=500_000,
        output_tokens=100_000,
    )
    # 500k uncached * $2.5 + 500k cached * $1.25 + 100k out * $10 = $1.25 + $0.625 + $1.0 = $2.875
    assert cost == pytest.approx(2.875, abs=1e-6)
    assert savings == pytest.approx(0.625, abs=1e-6)

    record_tenant_token_usage(
        db_path=db,
        issuer="iss",
        tenant_id="t1",
        owner_subject="alice",
        bot_id="coder",
        run_id="r1",
        model_name="gpt-4o",
        input_tokens=600_000,
        cached_input_tokens=400_000,
        output_tokens=100_000,
        kind="main",
    )
    record_tenant_token_usage(
        db_path=db,
        issuer="iss",
        tenant_id="t1",
        owner_subject="bob",
        bot_id="analyst",
        run_id="r2",
        model_name="deepseek-chat",
        input_tokens=400_000,
        cached_input_tokens=100_000,
        output_tokens=50_000,
        kind="subagent",
    )

    analytics = get_tenant_usage_analytics(db_path=db, issuer="iss", tenant_id="t1", days=7)
    assert analytics["summary"]["calls"] == 2
    assert analytics["summary"]["total_tokens"] == 1_150_000
    assert analytics["summary"]["cached_input_tokens"] == 500_000
    assert analytics["summary"]["cache_hit_ratio"] == pytest.approx(0.5, abs=1e-4)
    assert analytics["summary"]["estimated_cache_savings_usd"] > 0.5
    assert len(analytics["daily_trend"]) == 7
    assert {r["key"] for r in analytics["by_model"]} == {"gpt-4o", "deepseek-chat"}
    assert {r["key"] for r in analytics["by_bot"]} == {"coder", "analyst"}
    assert {r["key"] for r in analytics["by_user"]} == {"alice", "bob"}

    # Daily cost exceeded (600k gpt-4o -> 0.5+0.5+1.0=$2.00 + deepseek).
    with pytest.raises(TenantQuotaExceededError) as exc_cost:
        check_tenant_run_quota(db_path=db, issuer="iss", tenant_id="t1")
    assert exc_cost.value.code == "daily_cost_limit_usd"

    # Tighten daily token limit to verify token breaker too.
    save_tenant_quota_policy(
        {
            "enabled": True,
            "daily_token_limit": 1_000_000,
            "daily_cost_limit_usd": 0.0,
        },
        issuer="iss",
        tenant_id="t1",
        db_path=db,
    )
    with pytest.raises(TenantQuotaExceededError) as exc_tok:
        check_tenant_run_quota(db_path=db, issuer="iss", tenant_id="t1")
    assert exc_tok.value.code == "daily_token_limit"


def test_persistent_read_only_locks_and_http_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    mgr = BotManager(data_dir=str(data_dir))
    bot = mgr.create_bot(bot_id="ops_bot", name="Ops", description="ops", base_prompt="hi")
    db_path = mgr.metadata_store.path

    # Point default database resolution to temp db for auth_governance_routes.
    monkeypatch.setattr("apis.auth_governance_routes.load_tenant_quota_policy",
                        lambda issuer="", tenant_id="", **_kw: load_tenant_quota_policy(issuer, tenant_id, db_path=db_path, **_kw))
    monkeypatch.setattr("apis.auth_governance_routes.save_tenant_quota_policy",
                        lambda p, actor_subject="local", issuer="", tenant_id="": save_tenant_quota_policy(p, actor_subject=actor_subject, issuer=issuer, tenant_id=tenant_id, db_path=db_path))
    monkeypatch.setattr("apis.auth_governance_routes.get_tenant_live_quota_usage",
                        lambda issuer="", tenant_id="": __import__("core.agent.tenant_governance", fromlist=["get_tenant_live_quota_usage"]).get_tenant_live_quota_usage(db_path=db_path, issuer=issuer, tenant_id=tenant_id))
    monkeypatch.setattr("apis.auth_governance_routes.get_tenant_usage_analytics",
                        lambda issuer="", tenant_id="", days=14: get_tenant_usage_analytics(db_path=db_path, issuer=issuer, tenant_id=tenant_id, days=days))

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    run_mgr = AgentRunManager(db_path=db_path)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", run_mgr)
    monkeypatch.setattr(agent_dependencies, "agent_engine", SimpleNamespace(
        get_sandbox_session_key=lambda bid, user_id=None, **_kw: f"{bid}:{user_id or 'local'}",
        clear_sandbox=lambda *_a, **_kw: None,
    ))
    monkeypatch.setattr(agent_sandbox_terminal, "_resolve_sandbox_cfg", lambda *a, **kw: SimpleNamespace(backend="docker", template="analytics"))
    monkeypatch.setattr(agent_sandbox_terminal, "_ensure_local_container", lambda k, c: ("c1", False, None))

    active_user = {
        "user": CurrentUser("alice", frozenset({"operator"}), claims={"iss": "iss", "tenant_id": "t1"})
    }
    app = FastAPI()
    app.include_router(agent_chat_routes.router, prefix="/api/agent")
    app.include_router(agent_sandbox_terminal.router, prefix="/api/agent")
    app.include_router(auth_governance_routes.router)
    app.dependency_overrides[current_user] = lambda: active_user["user"]
    app.dependency_overrides[agent_dependencies.require_bot_access] = lambda: None

    # Scope mappings.
    assert required_scope_for_request("GET", "/api/auth/tenant-quota") == "admin:system"
    assert required_scope_for_request("PUT", "/api/auth/tenant-quota") == "admin:system"
    assert required_scope_for_request("GET", "/api/auth/usage-analytics") == "admin:system"
    assert required_scope_for_request("GET", "/api/agent/bots/ops_bot/read-only-lock") == "chat"
    assert required_scope_for_request("PUT", "/api/agent/bots/ops_bot/read-only-lock") == "chat"

    with TestClient(app) as client:
        # Operator enables persistent session read-only lock.
        r_lock = client.put(
            f"/api/agent/bots/{bot.id}/read-only-lock",
            json={"locked": True, "reason": "变更封网"},
        )
        assert r_lock.status_code == 200
        assert r_lock.json()["effective_read_only"] is True
        assert r_lock.json()["source"] == "session_lock"

        # Terminal ticket ignores read_only=False bypass and stays locked.
        r_tick = client.post(
            f"/api/agent/bots/{bot.id}/sandbox/terminal/ticket",
            json={"read_only": False, "sync_workspace": False},
        )
        assert r_tick.status_code == 200
        assert r_tick.json()["read_only"] is True
        assert r_tick.json()["forced_read_only"] is True

        # Reset/push/pull/export-patch blocked while locked.
        assert client.post(f"/api/agent/bots/{bot.id}/sandbox/terminal/reset").status_code == 403
        assert client.post(f"/api/agent/bots/{bot.id}/sandbox/workspace/push", json={}).status_code == 403
        assert client.post(f"/api/agent/bots/{bot.id}/sandbox/workspace/pull", json={"read_only": False}).status_code == 403
        assert client.post(f"/api/agent/bots/{bot.id}/sandbox/coding/export-patch", json={}).status_code == 403

        # AgentRunManager.start_run enforces server lock even if read_only_mode=False.
        monkeypatch.setattr("core.agent.run_manager.execute_run_worker", lambda *_a, **_kw: None)
        started_run = run_mgr.start_run(
            bot_id=bot.id,
            user_message="try write",
            engine=agent_dependencies.agent_engine,
            bot_manager=mgr,
            user_id="alice",
            is_operator=True,
            is_admin=False,
            issuer="iss",
            tenant_id="t1",
            read_only_mode=False,
        )
        assert started_run.read_only_mode is True

        # Admin upgrades to hard admin_lock; operator cannot unlock it.
        set_session_read_only_lock(
            db_path=db_path,
            issuer="iss",
            tenant_id="t1",
            bot_id=bot.id,
            owner_subject="alice",
            locked=True,
            actor_subject="root",
            actor_is_admin=True,
            actor_is_operator=True,
            reason="应急封禁",
            admin_lock=True,
        )
        r_unlock_fail = client.put(
            f"/api/agent/bots/{bot.id}/read-only-lock",
            json={"locked": False},
        )
        assert r_unlock_fail.status_code == 403

        # Non-admin denied tenant-quota endpoints.
        assert client.get("/api/auth/tenant-quota").status_code == 403
        assert client.get("/api/auth/usage-analytics").status_code == 403

        # Admin enables tenant-wide force_read_only & checks analytics.
        active_user["user"] = CurrentUser(
            "root", frozenset({"admin", "operator"}), claims={"iss": "iss", "tenant_id": "t1"}
        )
        r_put_q = client.put(
            "/api/auth/tenant-quota",
            json={"enabled": True, "force_read_only": True, "max_concurrent_runs": 5},
        )
        assert r_put_q.status_code == 200
        assert r_put_q.json()["policy"]["force_read_only"] is True
        assert client.get("/api/auth/usage-analytics?days=7").status_code == 200

        eff = resolve_effective_read_only(
            db_path=db_path,
            issuer="iss",
            tenant_id="t1",
            bot_id="another_bot",
            owner_subject="someone",
            is_operator=True,
            is_admin=True,
        )
        assert eff["effective_read_only"] is True
        assert eff["source"] == "tenant_policy"
