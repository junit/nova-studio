"""Tests for tenant audit query/export and Linux gVisor/Kata production preflight."""

from __future__ import annotations

import csv
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import auth_governance_routes
from core.api_keys import required_scope_for_request
from core.auth import CurrentUser, current_user
from core.persistence import initialize_database
from core.persistence_platform import (
    SqliteAuditStore,
    format_audit_events_csv,
    format_audit_events_jsonl,
)
from scripts import check_deployment as cd


def _seed_audit_events(db_path: Path) -> SqliteAuditStore:
    store = SqliteAuditStore(str(db_path))
    store.append(
        action="auth.api_key.create",
        resource_type="api_key",
        resource_id="ak_100%",
        outcome="SUCCESS",
        actor_subject="alice",
        issuer="iss-a",
        tenant_id="tenant-1",
        metadata={"name": "=SUM(1,2)", "note": "alpha_key"},
    )
    store.append(
        action="mcp.endpoint.publish",
        resource_type="mcp_endpoint",
        resource_id="pg-ops",
        outcome="DENIED",
        actor_subject="bob",
        issuer="iss-a",
        tenant_id="tenant-1",
        metadata={"slug": "pg-ops", "reason": "+danger"},
    )
    store.append(
        action="auth.tenant_quota.update",
        resource_type="tenant_quota_policy",
        resource_id="default",
        outcome="FAILED",
        actor_subject="alice",
        issuer="iss-a",
        tenant_id="tenant-1",
        metadata={"daily_token_limit": 100000, "tag": "bang!mark"},
    )
    # Other tenant / issuer (MUST NEVER leak into tenant-1 queries)
    store.append(
        action="auth.api_key.create",
        resource_type="api_key",
        resource_id="ak_secret_t2",
        outcome="SUCCESS",
        actor_subject="eve",
        issuer="iss-a",
        tenant_id="tenant-2",
        metadata={"secret_marker": "TENANT2_ONLY"},
    )
    store.append(
        action="auth.api_key.create",
        resource_type="api_key",
        resource_id="ak_secret_iss_b",
        outcome="SUCCESS",
        actor_subject="mallory",
        issuer="iss-b",
        tenant_id="tenant-1",
        metadata={"secret_marker": "ISSUER_B_ONLY"},
    )
    return store


def test_audit_store_query_isolation_filters_pagination_and_escape(tmp_path: Path):
    db_path = tmp_path / "audit.sqlite3"
    initialize_database(str(db_path))
    store = _seed_audit_events(db_path)

    full = store.query_events(issuer="iss-a", tenant_id="tenant-1", limit=2, offset=0)
    assert full["total"] == 3
    assert full["limit"] == 2
    assert full["offset"] == 0
    assert full["has_more"] is True
    assert len(full["events"]) == 2
    assert full["facets"]["resource_types"] == ["api_key", "mcp_endpoint", "tenant_quota_policy"]
    assert full["facets"]["outcomes"] == ["DENIED", "FAILED", "SUCCESS"]
    assert len(full["facets"]["actions"]) == 3

    page2 = store.query_events(issuer="iss-a", tenant_id="tenant-1", limit=2, offset=2)
    assert page2["total"] == 3
    assert page2["has_more"] is False
    assert len(page2["events"]) == 1

    # Strict cross-tenant & cross-issuer isolation
    all_t1 = store.query_events(issuer="iss-a", tenant_id="tenant-1", limit=50)
    blob = json.dumps(all_t1)
    assert "TENANT2_ONLY" not in blob
    assert "ISSUER_B_ONLY" not in blob

    # Filters & LIKE wildcard escaping (%, _, !)
    by_actor = store.query_events(issuer="iss-a", tenant_id="tenant-1", actor_subject="bob")
    assert by_actor["total"] == 1
    assert by_actor["events"][0]["action"] == "mcp.endpoint.publish"

    by_prefix = store.query_events(issuer="iss-a", tenant_id="tenant-1", action_prefix="auth.")
    assert by_prefix["total"] == 2

    by_outcome = store.query_events(issuer="iss-a", tenant_id="tenant-1", outcome="denied")
    assert by_outcome["total"] == 1

    by_rtype = store.query_events(issuer="iss-a", tenant_id="tenant-1", resource_type="api_key")
    assert by_rtype["total"] == 1

    by_pct = store.query_events(issuer="iss-a", tenant_id="tenant-1", search="100%")
    assert by_pct["total"] == 1
    assert by_pct["events"][0]["resource_id"] == "ak_100%"

    by_underscore = store.query_events(issuer="iss-a", tenant_id="tenant-1", search="alpha_key")
    assert by_underscore["total"] == 1

    by_bang = store.query_events(issuer="iss-a", tenant_id="tenant-1", search="bang!mark")
    assert by_bang["total"] == 1

    # Time range filtering
    future = store.query_events(issuer="iss-a", tenant_id="tenant-1", since_ts=9_999_999_999.0)
    assert future["total"] == 0


def test_audit_formatters_csv_formula_neutralization_and_jsonl():
    assert format_audit_events_jsonl([]) == ""
    events = [
        {
            "event_id": "e1",
            "created_at_iso": "2026-12-29T08:00:00Z",
            "created_at": 1798531200.0,
            "actor_subject": "=cmd|' /C calc'!A0",
            "action": "+action",
            "resource_type": "-type",
            "resource_id": "@id",
            "outcome": "  =SUM(1)",
            "metadata": {"tab": "\t=1", "cr": "\r+2"},
        }
    ]
    csv_text = format_audit_events_csv(events)
    assert csv_text.startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    assert rows[0] == [
        "event_id",
        "created_at_iso",
        "created_at",
        "actor_subject",
        "action",
        "resource_type",
        "resource_id",
        "outcome",
        "metadata_json",
    ]
    assert rows[1][3].startswith("'=")
    assert rows[1][4].startswith("'+")
    assert rows[1][5].startswith("'-")
    assert rows[1][6].startswith("'@")
    assert rows[1][7].startswith("'  =SUM")

    jsonl_text = format_audit_events_jsonl(events)
    lines = jsonl_text.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["event_id"] == "e1"


def test_audit_http_routes_rbac_scope_isolation_and_self_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "http_audit.sqlite3"
    initialize_database(str(db_path))
    store = _seed_audit_events(db_path)
    monkeypatch.setattr(auth_governance_routes, "SqliteAuditStore", lambda: store)

    assert required_scope_for_request("GET", "/api/auth/audit-events") == "admin:system"
    assert required_scope_for_request("GET", "/api/auth/audit-events/export") == "admin:system"

    active_user = {
        "user": CurrentUser("alice", frozenset({"operator"}), claims={"iss": "iss-a", "tenant_id": "tenant-1"})
    }
    app = FastAPI()
    app.include_router(auth_governance_routes.router)
    app.dependency_overrides[current_user] = lambda: active_user["user"]
    client = TestClient(app)

    # Non-admin denied
    assert client.get("/api/auth/audit-events").status_code == 403
    assert client.get("/api/auth/audit-events/export?format=csv").status_code == 403

    # Admin allowed, tenant isolated
    active_user["user"] = CurrentUser(
        "admin-a", frozenset({"admin"}), claims={"iss": "iss-a", "tenant_id": "tenant-1"}
    )
    res_list = client.get("/api/auth/audit-events?days=7&outcome=SUCCESS")
    assert res_list.status_code == 200
    body = res_list.json()
    assert body["success"] is True
    assert body["total"] == 1
    assert body["events"][0]["resource_id"] == "ak_100%"
    assert "TENANT2_ONLY" not in res_list.text

    # Export CSV records self-audit event & sets headers
    res_csv = client.get("/api/auth/audit-events/export?format=csv&days=7")
    assert res_csv.status_code == 200
    assert res_csv.headers["content-type"].startswith("text/csv")
    assert 'filename="nova-audit-' in res_csv.headers["content-disposition"]
    assert res_csv.headers["cache-control"] == "no-store"
    assert res_csv.headers["x-audit-export-count"] == "3"
    assert res_csv.headers["x-audit-total-matches"] == "3"
    assert res_csv.text.startswith("\ufeff")
    assert "TENANT2_ONLY" not in res_csv.text

    # Export JSONL now includes the previous export audit record
    res_jsonl = client.get("/api/auth/audit-events/export?format=jsonl")
    assert res_jsonl.status_code == 200
    assert res_jsonl.headers["content-type"].startswith("application/x-ndjson")
    exported_rows = [json.loads(line) for line in res_jsonl.text.splitlines() if line.strip()]
    assert any(r["action"] == "auth.audit_events.export" for r in exported_rows)
    assert all(r["tenant_id"] == "tenant-1" and r["issuer"] == "iss-a" for r in exported_rows)


def _clear_sandbox_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "NOVA_STUDIO_APP_ENV",
        "APP_ENV",
        "NOVA_STUDIO_SANDBOX_BACKEND",
        "NOVA_STUDIO_CODE_EXECUTOR_MODE",
        "NOVA_STUDIO_SANDBOX_DOCKER_RUNTIME",
        "NOVA_STUDIO_SANDBOX_ALLOW_RUNC_IN_PRODUCTION",
        "NOVA_STUDIO_SANDBOX_REMOTE_URL",
        "NOVA_STUDIO_SANDBOX_REMOTE_TOKEN",
        "NOVA_STUDIO_SANDBOX_CODING_EGRESS_DOMAINS",
        "NOVA_STUDIO_SANDBOX_CODING_DOCKER_NETWORK",
        "NOVA_STUDIO_SANDBOX_CODING_REQUIRE_INTERNAL_NETWORK",
        "NOVA_STUDIO_SANDBOX_CODING_ALLOW_BRIDGE_IN_PRODUCTION",
        "NOVA_STUDIO_BROWSER_DOCKER_NETWORK",
        "NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK",
        "NOVA_STUDIO_BROWSER_ALLOW_BRIDGE_IN_PRODUCTION",
    ):
        monkeypatch.delenv(key, raising=False)


def test_check_sandbox_isolation_linux_production_policies(monkeypatch: pytest.MonkeyPatch):
    _clear_sandbox_env(monkeypatch)
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "docker")

    # 1. Bare runc rejected on Linux production
    res_runc = cd.check_sandbox_isolation(
        platform_name="linux", app_env="production", check_docker_daemon=False
    )
    assert res_runc["ok"] is False
    assert any("runc" in err for err in res_runc["errors"])

    # 2. runsc accepted at policy layer when daemon check skipped
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_DOCKER_RUNTIME", "runsc")
    res_policy_ok = cd.check_sandbox_isolation(
        platform_name="linux", app_env="production", check_docker_daemon=False
    )
    assert res_policy_ok["ok"] is True

    # 3. Coding egress without --internal network rejected in Linux production
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_EGRESS_DOMAINS", "pypi.org")
    res_coding_bad = cd.check_sandbox_isolation(
        platform_name="linux", app_env="production", check_coding=True, check_docker_daemon=False
    )
    assert res_coding_bad["ok"] is False
    assert res_coding_bad["subchecks"]["coding_policy"]["ok"] is False

    # 4. Browser without --internal network rejected in Linux production
    res_browser_bad = cd.check_sandbox_isolation(
        platform_name="linux", app_env="production", check_browser=True, check_docker_daemon=False
    )
    assert res_browser_bad["ok"] is False
    assert res_browser_bad["subchecks"]["browser_policy"]["ok"] is False

    # 5. With both isolated networks configured, policy layer passes
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_DOCKER_NETWORK", "nova-coding-isolated")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_REQUIRE_INTERNAL_NETWORK", "true")
    monkeypatch.setenv("NOVA_STUDIO_BROWSER_DOCKER_NETWORK", "nova-browser-isolated")
    monkeypatch.setenv("NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK", "true")
    res_all_policy = cd.check_sandbox_isolation(
        platform_name="linux",
        app_env="production",
        check_coding=True,
        check_browser=True,
        check_docker_daemon=False,
    )
    assert res_all_policy["ok"] is True


def test_check_sandbox_isolation_docker_daemon_and_remote_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    _clear_sandbox_env(monkeypatch)
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "production")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "docker")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_DOCKER_RUNTIME", "runsc")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_EGRESS_DOMAINS", "github.com")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_DOCKER_NETWORK", "nova-coding-isolated")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_REQUIRE_INTERNAL_NETWORK", "true")
    monkeypatch.setenv("NOVA_STUDIO_BROWSER_DOCKER_NETWORK", "nova-browser-isolated")
    monkeypatch.setenv("NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK", "true")

    fake_state = {"runtimes": '{"runc":{}}', "internal": "true"}

    real_run = subprocess.run

    def _fake_run(cmd, **kw):
        if cmd and str(cmd[0]).endswith("docker"):
            if cmd[1:3] == ["info", "--format"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_state["runtimes"], stderr="")
            if cmd[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="null", stderr="")
            if cmd[1:3] == ["network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_state["internal"], stderr="")
            raise AssertionError(f"Unexpected docker command: {cmd}")
        return real_run(cmd, **kw)

    import core.agent.sandbox.container_runtime as container_runtime

    monkeypatch.setattr(cd.subprocess, "run", _fake_run)
    monkeypatch.setattr(container_runtime.subprocess, "run", _fake_run)
    monkeypatch.setattr(cd, "verify_docker_image", lambda *_a, **_kw: None)

    # runsc missing from docker info -> fail closed
    res_missing_rt = cd.check_sandbox_isolation(
        platform_name="linux",
        app_env="production",
        check_coding=True,
        check_browser=True,
        check_docker_daemon=True,
        docker_bin="/usr/bin/docker",
    )
    assert res_missing_rt["ok"] is False
    assert res_missing_rt["subchecks"]["docker_runtime_registered"]["ok"] is False

    # runsc registered + internal networks -> pass
    fake_state["runtimes"] = '{"runc":{},"runsc":{"path":"/usr/bin/runsc"}}'
    res_ok = cd.check_sandbox_isolation(
        platform_name="linux",
        app_env="production",
        check_coding=True,
        check_browser=True,
        check_docker_daemon=True,
        docker_bin="/usr/bin/docker",
    )
    assert res_ok["ok"] is True
    assert res_ok["subchecks"]["networks"]["coding_network"]["internal"] is True
    assert res_ok["subchecks"]["networks"]["browser_network"]["internal"] is True

    # Remote backend with static URL and no token rejected in production
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", "remote")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_REMOTE_URL", "http://gw.internal:8765")
    assert cd.main(["--sandbox-only", "--skip-docker-inspect"]) == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False

    # Remote backend without static URL uses PG discovery mode (ok with warning)
    monkeypatch.delenv("NOVA_STUDIO_SANDBOX_REMOTE_URL", raising=False)
    assert cd.main(["--sandbox-only", "--skip-docker-inspect"]) == 0
    out_pg = json.loads(capsys.readouterr().out)
    assert out_pg["ok"] is True
    assert out_pg["subchecks"]["remote"]["mode"] == "pg_gateway_discovery"
    assert out_pg["warnings"]

    # Combined check_deployment(check_sandbox=True) integrates cleanly with SQLite
    db_file = tmp_path / "combo.sqlite3"
    initialize_database(str(db_file))
    combo = cd.check_deployment(
        str(db_file),
        check_sandbox=True,
        check_docker_daemon=False,
        platform_name="linux",
        app_env="production",
    )
    assert combo["backend"] == "sqlite"
    assert combo["checks"]["sandbox_isolation"]["ok"] is True
