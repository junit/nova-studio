"""Batch F regression tests: Enterprise IM OpenAPI precise reply (WeCom & Feishu).

Covers:
1. ImAccessTokenCache hit / expiry / invalidation behavior.
2. WeCom OpenAPI via httpx2.MockTransport:
   - DM reply (gettoken cached across calls + message/send touser + UTF-8 byte truncation);
   - Group reply (appchat/send) with automatic fallback to message/send on non-token error;
   - One-shot token refresh and retry on errcode 42001.
3. Feishu OpenAPI via httpx2.MockTransport:
   - Threaded reply (tenant_access_token cached + im/v1/messages/{id}/reply interactive card);
   - DM reply (open_id) and group reply (chat_id) when message_id is absent;
   - One-shot token refresh and retry on code 99991663.
4. ImGatewayStore & FastAPI routes: VaultKeyring sealing, zero secret leakage, validation of
   non-numeric WeCom agent_id and SSRF-blocked api_base_url, plus legacy DB column migration.
5. dispatch_im_inbound_event prefers OpenAPI precise reply with full chat_type/message_id and
   gracefully falls back to reply_webhook_url when OpenAPI raises.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_im_routes
from core.agent.bot_manager import BotManager
from core.agent.im_gateway import (
    ImGatewayStore,
    ImInboundEvent,
    dispatch_im_inbound_event,
    parse_im_inbound_event,
    reset_im_gateway_schema_cache,
)
from core.agent.im_openapi import (
    ImAccessTokenCache,
    MAX_WECOM_MARKDOWN_BYTES,
    _truncate_utf8_bytes,
    send_feishu_openapi_reply,
    send_wecom_openapi_reply,
)
from core.agent.models import BotConfig
from core.auth import CurrentUser, current_user
from core.persistence import SqliteBotMetadataStore


# ---------------------------------------------------------------------------
# 1. Token cache & UTF-8 truncation
# ---------------------------------------------------------------------------

def test_token_cache_and_utf8_truncation():
    cache = ImAccessTokenCache()
    key = cache.build_key("wecom", "https://qyapi.weixin.qq.com", "ww123", "secret")
    assert cache.get(key) is None
    cache.set(key, "tok_abc", expires_in=7200)
    assert cache.get(key) == "tok_abc"
    cache.invalidate(key)
    assert cache.get(key) is None

    # Force short TTL floor check
    cache.set(key, "tok_short", expires_in=10)
    assert cache.get(key) == "tok_short"
    cache.clear()
    assert cache.get(key) is None

    long_zh = "中文长消息" * 500
    truncated = _truncate_utf8_bytes(long_zh, MAX_WECOM_MARKDOWN_BYTES)
    assert len(truncated.encode("utf-8")) <= MAX_WECOM_MARKDOWN_BYTES
    assert truncated.endswith("...(内容过长已截断)")


# ---------------------------------------------------------------------------
# 2. WeCom OpenAPI replies (DM caching, group fallback, 42001 retry)
# ---------------------------------------------------------------------------

def test_wecom_openapi_dm_group_fallback_and_token_retry():
    cache = ImAccessTokenCache()
    calls: list[tuple[str, str, dict | None]] = []
    state = {"token_seq": 0, "fail_next_send_expired": False, "fail_appchat": False}

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, path, body))
        if path == "/cgi-bin/gettoken":
            state["token_seq"] += 1
            return httpx2.Response(
                200,
                json={"errcode": 0, "access_token": f"wc_tok_{state['token_seq']}", "expires_in": 7200},
            )
        if path == "/cgi-bin/appchat/send":
            if state["fail_appchat"]:
                return httpx2.Response(200, json={"errcode": 86006, "errmsg": "chat not found"})
            return httpx2.Response(200, json={"errcode": 0, "errmsg": "ok"})
        if path == "/cgi-bin/message/send":
            if state["fail_next_send_expired"]:
                state["fail_next_send_expired"] = False
                return httpx2.Response(200, json={"errcode": 42001, "errmsg": "access_token expired"})
            assert len(body["markdown"]["content"].encode("utf-8")) <= MAX_WECOM_MARKDOWN_BYTES
            return httpx2.Response(200, json={"errcode": 0, "errmsg": "ok", "msgid": "wc_msg_1"})
        return httpx2.Response(404, json={"errcode": 404})

    secrets_cfg = {
        "receive_id": "ww_corp_01",
        "app_secret": "corp_secret_xyz",
        "agent_id": "1000002",
    }
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        # 2 consecutive DM calls reuse cached access_token
        r1 = send_wecom_openapi_reply(
            secrets_cfg,
            sender_id="zhangsan",
            chat_type="p2p",
            title="巡检报告",
            content="超长文本" * 600,
            http_client=client,
            token_cache=cache,
        )
        assert r1["ok"] is True and r1["target_type"] == "dm" and r1["target"] == "zhangsan"
        r2 = send_wecom_openapi_reply(
            secrets_cfg,
            sender_id="lisi",
            chat_type="p2p",
            title="OK",
            content="done",
            http_client=client,
            token_cache=cache,
        )
        assert r2["ok"] is True and state["token_seq"] == 1

        # Group send falls back to DM when appchat/send returns non-token error
        state["fail_appchat"] = True
        r3 = send_wecom_openapi_reply(
            secrets_cfg,
            sender_id="wangwu",
            chat_id="grp_ops",
            chat_type="group",
            title="告警",
            content="hi",
            http_client=client,
            token_cache=cache,
        )
        assert r3["ok"] is True and r3["target_type"] == "dm" and r3.get("fallback_from_group") is True

        # Expired token 42001 triggers invalidation + single refresh retry
        state["fail_next_send_expired"] = True
        r4 = send_wecom_openapi_reply(
            secrets_cfg,
            sender_id="zhangsan",
            title="重试",
            content="hello",
            http_client=client,
            token_cache=cache,
        )
        assert r4["ok"] is True and state["token_seq"] == 2


# ---------------------------------------------------------------------------
# 3. Feishu OpenAPI replies (threaded reply, DM/group, 99991663 retry)
# ---------------------------------------------------------------------------

def test_feishu_openapi_reply_dm_group_and_token_retry():
    cache = ImAccessTokenCache()
    calls: list[tuple[str, str, str, dict | None]] = []
    state = {"token_seq": 0, "expire_once": False}

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, path, str(request.url.query), body))
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            state["token_seq"] += 1
            return httpx2.Response(
                200,
                json={"code": 0, "tenant_access_token": f"fs_tok_{state['token_seq']}", "expire": 7200},
            )
        if path.startswith("/open-apis/im/v1/messages/") and path.endswith("/reply"):
            if state["expire_once"]:
                state["expire_once"] = False
                return httpx2.Response(200, json={"code": 99991663, "msg": "token expired"})
            return httpx2.Response(200, json={"code": 0, "data": {"message_id": "om_reply_1"}})
        if path == "/open-apis/im/v1/messages":
            return httpx2.Response(200, json={"code": 0, "data": {"message_id": "om_send_1"}})
        return httpx2.Response(404)

    secrets_cfg = {"app_id": "cli_abcdef123456", "app_secret": "fs_secret_999"}
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        # Threaded reply when message_id present
        r1 = send_feishu_openapi_reply(
            secrets_cfg,
            sender_id="ou_user1",
            chat_id="oc_chat1",
            chat_type="group",
            message_id="om_orig_123",
            title="结论",
            content="一切正常",
            http_client=client,
            token_cache=cache,
        )
        assert r1["target_type"] == "reply" and r1["target"] == "om_orig_123"
        assert calls[-1][3]["msg_type"] == "interactive"

        # DM uses open_id when sender starts with ou_
        r2 = send_feishu_openapi_reply(
            secrets_cfg,
            sender_id="ou_user1",
            chat_type="p2p",
            title="私聊",
            content="done",
            http_client=client,
            token_cache=cache,
        )
        assert r2["target_type"] == "dm"
        assert "receive_id_type=open_id" in calls[-1][2]
        assert state["token_seq"] == 1

        # Group uses chat_id
        r3 = send_feishu_openapi_reply(
            secrets_cfg,
            sender_id="ou_user1",
            chat_id="oc_grp_9",
            chat_type="group",
            title="群消息",
            content="hi",
            http_client=client,
            token_cache=cache,
        )
        assert r3["target_type"] == "group"
        assert "receive_id_type=chat_id" in calls[-1][2]

        # 99991663 refreshes token once and retries
        state["expire_once"] = True
        r4 = send_feishu_openapi_reply(
            secrets_cfg,
            sender_id="ou_user1",
            message_id="om_orig_456",
            title="重试",
            content="ok",
            http_client=client,
            token_cache=cache,
        )
        assert r4["ok"] is True and state["token_seq"] == 2


# ---------------------------------------------------------------------------
# 4. Store sealing, validation, legacy migration, and FastAPI endpoints
# ---------------------------------------------------------------------------

def test_store_sealing_validation_and_http_crud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = str(tmp_path / "im_openapi.db")
    reset_im_gateway_schema_cache()

    # Simulate legacy table WITHOUT openapi_summary column first
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE agent_im_bindings (
            binding_id TEXT PRIMARY KEY,
            bot_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            reply_webhook_masked TEXT NOT NULL DEFAULT '',
            secrets_key_id TEXT NOT NULL DEFAULT '',
            secrets_ciphertext BLOB,
            allowed_senders_json TEXT NOT NULL DEFAULT '[]',
            allow_approvals INTEGER NOT NULL DEFAULT 1,
            read_only_mode INTEGER NOT NULL DEFAULT 0,
            issuer TEXT NOT NULL DEFAULT '',
            tenant_id TEXT NOT NULL DEFAULT '',
            owner_subject TEXT NOT NULL DEFAULT 'local',
            created_at DOUBLE PRECISION NOT NULL,
            updated_at DOUBLE PRECISION NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    meta = SqliteBotMetadataStore(db_path)
    bots_root = tmp_path / "bots"
    bots_root.mkdir()
    bot = BotConfig(id="bot_im", name="IMBot", base_prompt="sys", owner_id="alice", visibility="private")
    meta.upsert_bot({"bot_id": bot.id, "owner_subject": "alice", "visibility": "private", "definition": bot.model_dump()})

    mgr = BotManager.__new__(BotManager)
    mgr.bots_dir = str(bots_root)
    mgr.metadata_store = meta
    mgr._lock = threading.RLock()
    mgr.get_bot = lambda bid: bot if bid == "bot_im" else None  # type: ignore[method-assign]
    mgr.bot_scope_matches = lambda *a, **kw: True  # type: ignore[method-assign]
    mgr._metadata_scope = lambda bid, user_id=None, bot=None: {  # type: ignore[method-assign]
        "issuer": "",
        "tenant_id": "",
        "owner_subject": str(user_id or "alice"),
    }

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(agent_im_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="alice", claims={"iss": "", "tenant_id": ""}, roles=frozenset({"admin"})
    )
    client = TestClient(app)

    # Validation rejects non-numeric WeCom agent_id
    bad_agent = client.post(
        "/api/agent/bots/bot_im/im-bindings",
        json={
            "channel": "wecom",
            "receive_id": "ww123",
            "app_secret": "sec",
            "agent_id": "not-a-number",
        },
    )
    assert bad_agent.status_code == 400

    # Validation rejects SSRF/internal api_base_url
    bad_ssrf = client.post(
        "/api/agent/bots/bot_im/im-bindings",
        json={
            "channel": "feishu",
            "app_id": "cli_12345678",
            "app_secret": "sec",
            "api_base_url": "https://127.0.0.1:8080",
        },
    )
    assert bad_ssrf.status_code == 400

    # Valid WeCom OpenAPI binding seals secrets & exposes only non-secret summary
    ok_resp = client.post(
        "/api/agent/bots/bot_im/im-bindings",
        json={
            "channel": "wecom",
            "name": "企微自建应用",
            "receive_id": "ww_corp_01",
            "app_id": "ww_corp_01",
            "app_secret": "SUPER_SECRET_CORP_KEY",
            "agent_id": "1000002",
        },
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert "SUPER_SECRET_CORP_KEY" not in json.dumps(body)
    assert body["binding"]["has_openapi_reply"] is True
    assert body["binding"]["openapi_summary"] == "wecom:agent=1000002"
    assert body["binding"]["reply_mode"] == "openapi"

    store = ImGatewayStore(db_path)
    unsealed = store.get_binding_secrets(body["binding"]["binding_id"])
    assert unsealed["app_secret"] == "SUPER_SECRET_CORP_KEY"
    assert unsealed["agent_id"] == "1000002"


# ---------------------------------------------------------------------------
# 5. dispatch_im_inbound_event prefers OpenAPI and falls back to webhook
# ---------------------------------------------------------------------------

def test_dispatch_prefers_openapi_and_falls_back_to_webhook(tmp_path: Path):
    db_path = str(tmp_path / "im_dispatch.db")
    store = ImGatewayStore(db_path)
    binding, _secret = store.create_binding(
        bot_id="bot_d",
        channel="feishu",
        name="飞书应用",
        app_id="cli_1234567890",
        app_secret="sec_abc",
        reply_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/mock",
        owner_subject="alice",
        allow_http_for_tests=True,
    )
    secrets_cfg = store.get_binding_secrets(binding["binding_id"])

    event = parse_im_inbound_event(
        "feishu",
        {
            "header": {"event_id": "ev_1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}},
                "message": {
                    "message_id": "om_orig_1",
                    "chat_id": "oc_chat_1",
                    "chat_type": "p2p",
                    "content": json.dumps({"text": "查一下状态"}),
                },
            },
        },
    )
    assert event.chat_type == "p2p" and event.message_id == "om_orig_1"

    fake_engine = MagicMock()
    fake_engine.run_agent_stream.return_value = [{"event": "message", "data": {"content": "系统正常"}}]

    openapi_calls: list[dict] = []
    def fake_openapi(channel, cfg, **kwargs):
        openapi_calls.append({"channel": channel, **kwargs})
        return {"ok": True}

    res = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=event,
        store=store,
        bot_manager=MagicMock(),
        engine=fake_engine,
        run_manager=MagicMock(),
        openapi_send_fn=fake_openapi,
        run_sync=True,
    )
    assert res["status"] == "completed"
    assert len(openapi_calls) == 1
    assert openapi_calls[0]["sender_id"] == "ou_alice"
    assert openapi_calls[0]["message_id"] == "om_orig_1"
    assert openapi_calls[0]["chat_type"] == "p2p"

    # When OpenAPI fails, gracefully fall back to group webhook
    fallback_calls: list[dict] = []
    def failing_openapi(*args, **kwargs):
        raise RuntimeError("openapi down")

    def fake_webhook(channel, url, **kwargs):
        fallback_calls.append({"channel": channel, "url": url, **kwargs})
        return {"ok": True}

    event2 = ImInboundEvent(
        event_id="ev_2",
        channel="feishu",
        chat_id="oc_chat_1",
        sender_id="ou_alice",
        sender_name="ou_alice",
        kind="chat",
        text="再查一次",
        chat_type="p2p",
        message_id="om_orig_2",
    )
    res2 = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=event2,
        store=store,
        bot_manager=MagicMock(),
        engine=fake_engine,
        run_manager=MagicMock(),
        send_fn=fake_webhook,
        openapi_send_fn=failing_openapi,
        run_sync=True,
    )
    assert res2["status"] == "completed"
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["content"] == "系统正常"
