"""Regression tests for scoped API keys and unified DB-backed API rate limiting."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from apis.auth_governance_routes import router as auth_governance_router
from core import auth
from core.api_keys import (
    ApiKeyPermissionError,
    ApiKeyStore,
    hash_api_key,
    required_scope_for_request,
)
from core.auth import AuthenticationMiddleware, CurrentUser, current_user, require_admin
from core.persistence import cleanup_retention_records, open_database
from core.rate_limit import (
    ApiRateLimiter,
    ApiRateLimitPolicy,
    clear_rate_limit_policy_cache,
)


@pytest.fixture()
def isolated_auth_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    db_file = str(tmp_path / "auth_gov.db")
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", db_file)
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    monkeypatch.setenv("NOVA_STUDIO_API_RATE_LIMIT_ENABLED", "false")
    auth.reload_auth_settings()
    clear_rate_limit_policy_cache()
    try:
        yield db_file
    finally:
        clear_rate_limit_policy_cache()
        auth.reload_auth_settings()


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware)
    app.include_router(auth_governance_router)

    @app.get("/api/agent/bots")
    def list_bots(user: CurrentUser = Depends(current_user)):
        return {"ok": True, "subject": user.subject, "scopes": sorted(user.scopes) if user.scopes is not None else None}

    @app.post("/api/agent/bots/{bot_id}/chat")
    def chat_bot(bot_id: str, user: CurrentUser = Depends(current_user)):
        return {"ok": True, "bot_id": bot_id, "subject": user.subject}

    @app.get("/api/mcp-server/policy")
    def get_mcp_policy(_user: CurrentUser = Depends(require_admin)):
        return {"ok": True}

    @app.get("/api/services")
    def get_services(user: CurrentUser = Depends(current_user)):
        return {"ok": True, "subject": user.subject}

    @app.post("/mcp")
    def mcp_endpoint(user: CurrentUser = Depends(current_user)):
        return {"ok": True, "subject": user.subject}

    return app


def test_api_key_crud_hashing_single_reveal_expiry_and_revoke(isolated_auth_db: str) -> None:
    store = ApiKeyStore(isolated_auth_db)
    created = store.create_key(
        name="ci-runner",
        scopes=["bots:read", "knowledge:read"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
        issuer="https://idp.example",
        tenant_id="tenant-a",
        expires_in_days=30,
    )
    raw_key = created["api_key"]
    meta = created["key"]
    assert raw_key.startswith("nsk_")
    assert meta["key_prefix"] == raw_key[:12]
    assert meta["status"] == "active"
    assert meta["roles"] == []
    assert "key_hash" not in meta

    # Verify DB stores only SHA-256 hash, never plaintext
    conn = open_database(isolated_auth_db)
    try:
        row = conn.execute("SELECT key_hash FROM api_keys WHERE key_id = ?", (meta["key_id"],)).fetchone()
        assert row is not None
        assert row["key_hash"] == hash_api_key(raw_key)
        assert row["key_hash"] != raw_key
    finally:
        conn.close()

    # Authenticate returns identity and scopes
    authed = store.authenticate(raw_key)
    assert authed is not None
    assert authed["owner_subject"] == "alice"
    assert authed["issuer"] == "https://idp.example"
    assert authed["tenant_id"] == "tenant-a"
    assert authed["scopes"] == frozenset({"bots:read", "knowledge:read"})

    # List never exposes plaintext or hash
    listed = store.list_keys(issuer="https://idp.example", tenant_id="tenant-a", owner_subject="alice")
    assert len(listed) == 1
    assert "api_key" not in listed[0]
    assert "key_hash" not in listed[0]

    # Expired key is rejected
    conn = open_database(isolated_auth_db)
    try:
        conn.execute("UPDATE api_keys SET expires_at = ? WHERE key_id = ?", (time.time() - 5, meta["key_id"]))
        conn.commit()
    finally:
        conn.close()
    assert store.authenticate(raw_key) is None

    # Restore expiry, then revoke
    conn = open_database(isolated_auth_db)
    try:
        conn.execute("UPDATE api_keys SET expires_at = NULL WHERE key_id = ?", (meta["key_id"],))
        conn.commit()
    finally:
        conn.close()
    assert store.authenticate(raw_key) is not None

    revoked = store.revoke_key(
        meta["key_id"],
        issuer="https://idp.example",
        tenant_id="tenant-a",
        actor_subject="alice",
        is_admin=False,
    )
    assert revoked is not None and revoked["status"] == "revoked"
    assert store.authenticate(raw_key) is None
    assert store.list_keys(issuer="https://idp.example", tenant_id="tenant-a", owner_subject="alice") == []
    assert len(
        store.list_keys(
            issuer="https://idp.example",
            tenant_id="tenant-a",
            owner_subject="alice",
            include_revoked=True,
        )
    ) == 1


def test_api_key_privilege_ceiling_and_tenant_isolation(isolated_auth_db: str) -> None:
    store = ApiKeyStore(isolated_auth_db)

    # Operator cannot mint admin scopes or admin role
    for forbidden_scope in ("admin:system", "admin:api_keys", "*"):
        with pytest.raises(ApiKeyPermissionError):
            store.create_key(
                name="bad-op",
                scopes=[forbidden_scope],
                creator_subject="op",
                creator_roles=frozenset({"operator"}),
            )
    with pytest.raises(ApiKeyPermissionError):
        store.create_key(
            name="bad-role",
            scopes=["bots:read"],
            creator_subject="op",
            creator_roles=frozenset({"operator"}),
            roles=["admin"],
        )

    # Read-only user cannot mint write/execute scopes or operator role
    for write_scope in ("chat", "bots:write", "workbench:execute", "mcp:use"):
        with pytest.raises(ApiKeyPermissionError):
            store.create_key(
                name="bad-ro",
                scopes=[write_scope],
                creator_subject="viewer",
                creator_roles=frozenset(),
            )
    with pytest.raises(ApiKeyPermissionError):
        store.create_key(
            name="bad-ro-role",
            scopes=["bots:read"],
            creator_subject="viewer",
            creator_roles=frozenset(),
            roles=["operator"],
        )

    # Narrow API key with admin:api_keys + chat cannot escalate to admin:system or *
    for escalate_scope in ("admin:system", "*"):
        with pytest.raises(ApiKeyPermissionError):
            store.create_key(
                name="escalate",
                scopes=[escalate_scope],
                creator_subject="admin",
                creator_roles=frozenset({"admin", "operator"}),
                creator_scopes=frozenset({"admin:api_keys", "chat"}),
            )

    # Cross-user and cross-tenant revoke protections
    alice_key = store.create_key(
        name="alice-key",
        scopes=["bots:read"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
        issuer="https://idp.example",
        tenant_id="tenant-a",
    )["key"]
    with pytest.raises(ApiKeyPermissionError):
        store.revoke_key(
            alice_key["key_id"],
            issuer="https://idp.example",
            tenant_id="tenant-a",
            actor_subject="bob",
            is_admin=False,
        )
    assert (
        store.revoke_key(
            alice_key["key_id"],
            issuer="https://idp.example",
            tenant_id="tenant-b",
            actor_subject="admin",
            is_admin=True,
        )
        is None
    )


def test_middleware_scope_enforcement_both_headers_and_auth_modes(
    isolated_auth_db: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ApiKeyStore(isolated_auth_db)
    app = _build_test_app()
    client = TestClient(app)

    ro_key = store.create_key(
        name="ro",
        scopes=["bots:read"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]
    chat_key = store.create_key(
        name="chat-only",
        scopes=["chat"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]
    mcp_key = store.create_key(
        name="mcp-only",
        scopes=["mcp:use"],
        creator_subject="alice",
        creator_roles=frozenset({"operator"}),
    )["api_key"]
    wild_created = store.create_key(
        name="wildcard",
        scopes=["*"],
        creator_subject="admin",
        creator_roles=frozenset({"admin", "operator"}),
    )
    wild_key = wild_created["api_key"]
    revoked_created = store.create_key(
        name="revoked",
        scopes=["*"],
        creator_subject="admin",
        creator_roles=frozenset({"admin", "operator"}),
    )
    store.revoke_key(revoked_created["key"]["key_id"], actor_subject="admin", is_admin=True)

    for auth_enabled in ("false", "true"):
        monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", auth_enabled)
        auth.reload_auth_settings()
        clear_rate_limit_policy_cache()
        monkeypatch.setenv("NOVA_STUDIO_API_RATE_LIMIT_ENABLED", "false")

        # X-API-Key header with bots:read
        assert client.get("/api/agent/bots", headers={"X-API-Key": ro_key}).status_code == 200
        denied_chat = client.post("/api/agent/bots/b1/chat", headers={"X-API-Key": ro_key})
        assert denied_chat.status_code == 403
        assert denied_chat.json()["required_scope"] == "chat"
        denied_admin = client.get("/api/mcp-server/policy", headers={"X-API-Key": ro_key})
        assert denied_admin.status_code == 403
        assert denied_admin.json()["required_scope"] == "admin:system"

        # Authorization: Bearer nsk_... with chat
        assert client.post(
            "/api/agent/bots/b1/chat",
            headers={"Authorization": f"Bearer {chat_key}"},
        ).status_code == 200
        denied_revoke = client.delete(
            "/api/auth/api-keys/ak_x",
            headers={"Authorization": f"Bearer {chat_key}"},
        )
        assert denied_revoke.status_code == 403
        assert denied_revoke.json()["required_scope"] == "admin:api_keys"

        # mcp:use scope
        assert client.post("/mcp", headers={"X-API-Key": mcp_key}).status_code == 200
        assert client.get("/api/services", headers={"X-API-Key": mcp_key}).status_code == 403

        # Wildcard key allowed everywhere
        assert client.get("/api/mcp-server/policy", headers={"Authorization": f"Bearer {wild_key}"}).status_code == 200
        assert client.get("/api/services", headers={"X-API-Key": wild_key}).status_code == 200

        # Revoked key must return 401 even when AUTH_ENABLED=false
        assert client.get("/api/agent/bots", headers={"X-API-Key": revoked_created["api_key"]}).status_code == 401

    assert required_scope_for_request("GET", "/api/agent/capabilities") == "bots:read"
    assert required_scope_for_request("PUT", "/api/agent/capabilities") == "admin:system"
    assert required_scope_for_request("GET", "/api/agent/bots/b1/knowledge/docs") == "knowledge:read"
    assert required_scope_for_request("POST", "/api/agent/bots/b1/knowledge/docs") == "knowledge:write"
    assert required_scope_for_request("POST", "/api/agent/bots/b1/sandbox/terminal/ticket") == "chat"
    assert required_scope_for_request("GET", "/api/agent/bots/b1/sandbox/workspace/status") == "chat"
    assert required_scope_for_request("POST", "/api/agent/bots/b1/sandbox/workspace/pull") == "chat"
    assert required_scope_for_request("GET", "/api/agent/sandbox/status") == "admin:system"
    assert required_scope_for_request("PUT", "/api/agent/sandbox/settings") == "admin:system"
    assert required_scope_for_request("POST", "/api/unknown/mutating") == "admin:system"


def test_api_key_governance_rest_routes(isolated_auth_db: str) -> None:
    app = _build_test_app()
    client = TestClient(app)

    scopes_resp = client.get("/api/auth/api-keys/scopes")
    assert scopes_resp.status_code == 200
    scope_ids = {item["id"] for item in scopes_resp.json()["scopes"]}
    assert {"chat", "bots:read", "knowledge:write", "mcp:use", "admin:api_keys", "admin:system", "*"} <= scope_ids

    create_resp = client.post(
        "/api/auth/api-keys",
        json={"name": "ops-bot", "scopes": ["bots:read", "chat"], "rate_limit_rpm": 5},
    )
    assert create_resp.status_code == 200
    body = create_resp.json()
    assert body["success"] is True
    key_id = body["key"]["key_id"]
    raw_key = body["api_key"]

    # Bad scope returns 422
    assert client.post("/api/auth/api-keys", json={"name": "bad", "scopes": ["nope"]}).status_code == 422

    # Key list omits plaintext
    list_resp = client.get("/api/auth/api-keys")
    assert list_resp.status_code == 200
    assert list_resp.json()["keys"][0]["key_id"] == key_id
    assert raw_key not in list_resp.text

    # Revoke via REST
    del_resp = client.delete(f"/api/auth/api-keys/{key_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["key"]["status"] == "revoked"
    assert client.delete("/api/auth/api-keys/ak_missing").status_code == 404


def test_unified_rate_limiter_buckets_headers_rollover_and_retention(
    isolated_auth_db: str,
) -> None:
    limiter = ApiRateLimiter(isolated_auth_db)
    base_ts = 1_700_000_040.0  # aligned cleanly inside one minute window
    policy = ApiRateLimitPolicy(enabled=True, user_rpm=3, write_rpm=2, tenant_rpm=4)

    # 2 writes allowed for alice, 3rd write blocked by write bucket
    d1 = limiter.check_request(
        method="POST", issuer="iss", tenant_id="t1", subject="alice", policy=policy, now=base_ts
    )
    assert d1 is not None and d1.allowed and d1.limit == 2 and d1.remaining == 1
    d2 = limiter.check_request(
        method="POST", issuer="iss", tenant_id="t1", subject="alice", policy=policy, now=base_ts + 1
    )
    assert d2 is not None and d2.allowed and d2.remaining == 0
    d3 = limiter.check_request(
        method="POST", issuer="iss", tenant_id="t1", subject="alice", policy=policy, now=base_ts + 2
    )
    assert d3 is not None and not d3.allowed and d3.exceeded_bucket == "write" and d3.retry_after >= 1

    # GET still allowed until user_rpm=3 hit
    d4 = limiter.check_request(
        method="GET", issuer="iss", tenant_id="t1", subject="alice", policy=policy, now=base_ts + 3
    )
    assert d4 is not None and d4.allowed and d4.remaining == 0
    d5 = limiter.check_request(
        method="GET", issuer="iss", tenant_id="t1", subject="alice", policy=policy, now=base_ts + 4
    )
    assert d5 is not None and not d5.allowed and d5.exceeded_bucket == "user"

    # Tenant bucket blocks bob after total tenant_rpm=4 reached
    d6 = limiter.check_request(
        method="GET", issuer="iss", tenant_id="t1", subject="bob", policy=policy, now=base_ts + 5
    )
    assert d6 is not None and d6.allowed
    d7 = limiter.check_request(
        method="GET", issuer="iss", tenant_id="t1", subject="bob", policy=policy, now=base_ts + 6
    )
    assert d7 is not None and not d7.allowed and d7.exceeded_bucket == "tenant"

    # Next minute window resets quota
    d_next = limiter.check_request(
        method="POST", issuer="iss", tenant_id="t1", subject="alice", policy=policy, now=base_ts + 61
    )
    assert d_next is not None and d_next.allowed

    # Retention cleanup prunes old api_rate_limits rows
    conn = open_database(isolated_auth_db)
    try:
        conn.execute(
            "INSERT INTO api_rate_limits (bucket_key, window_start, request_count) VALUES (?, ?, ?)",
            ("stale:bucket", int(time.time()) - 7200, 9),
        )
        conn.commit()
    finally:
        conn.close()
    gc = cleanup_retention_records(isolated_auth_db)
    assert gc["api_rate_limits"] >= 1


def test_rate_limit_middleware_per_key_and_rest_policy(isolated_auth_db: str) -> None:
    app = _build_test_app()
    client = TestClient(app)

    # Per-API-key rate_limit_rpm enforced even when global limiter is disabled
    key_resp = client.post(
        "/api/auth/api-keys",
        json={"name": "limited-key", "scopes": ["bots:read"], "rate_limit_rpm": 2},
    )
    assert key_resp.status_code == 200
    raw_key = key_resp.json()["api_key"]

    r1 = client.get("/api/agent/bots", headers={"X-API-Key": raw_key})
    r2 = client.get("/api/agent/bots", headers={"X-API-Key": raw_key})
    r3 = client.get("/api/agent/bots", headers={"X-API-Key": raw_key})
    assert r1.status_code == 200 and r1.headers["x-ratelimit-limit"] == "2" and r1.headers["x-ratelimit-remaining"] == "1"
    assert r2.status_code == 200 and r2.headers["x-ratelimit-remaining"] == "0"
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1
    assert r3.headers["x-ratelimit-remaining"] == "0"
    assert r3.json()["bucket"] == "api_key"

    # PUT/GET /api/auth/rate-limit persists and takes effect immediately
    upd = client.put(
        "/api/auth/rate-limit",
        json={"enabled": True, "user_rpm": 3, "write_rpm": 1, "tenant_rpm": 10},
    )
    assert upd.status_code == 200
    got = client.get("/api/auth/rate-limit")
    assert got.status_code == 200
    assert got.json()["policy"] == {"enabled": True, "user_rpm": 3, "write_rpm": 1, "tenant_rpm": 10}
    assert got.headers["x-ratelimit-limit"] == "3" and got.headers["x-ratelimit-remaining"] == "2"

    # Global user_rpm=3 now enforced on regular requests (GET /api/auth/rate-limit consumed 1 slot)
    g1 = client.get("/api/agent/bots")
    g2 = client.get("/api/agent/bots")
    g3 = client.get("/api/agent/bots")
    assert g1.status_code == 200 and g1.headers["x-ratelimit-limit"] == "3" and g1.headers["x-ratelimit-remaining"] == "1"
    assert g2.status_code == 200 and g2.headers["x-ratelimit-remaining"] == "0"
    assert g3.status_code == 429
    assert g3.json()["bucket"] == "user"


@pytest.mark.asyncio
async def test_rate_limit_check_runs_off_event_loop(
    isolated_auth_db: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_tid = threading.get_ident()
    seen_threads: list[int] = []

    def _slow_limit(_method: str, _user: CurrentUser) -> Any:
        seen_threads.append(threading.get_ident())
        time.sleep(0.12)
        return None

    async def _down_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    monkeypatch.setattr(auth, "_check_rate_limit_for_request", _slow_limit)
    mw = AuthenticationMiddleware(_down_app)

    ticks = 0

    async def _heartbeat():
        nonlocal ticks
        for _ in range(8):
            await asyncio.sleep(0.01)
            ticks += 1

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/ping",
        "headers": [],
        "query_string": b"",
    }
    sent: list[dict[str, Any]] = []

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg):
        sent.append(msg)

    await asyncio.gather(mw(scope, _receive, _send), _heartbeat())
    assert ticks >= 4
    assert sent[0]["status"] == 200
    assert seen_threads and seen_threads[0] != loop_tid
