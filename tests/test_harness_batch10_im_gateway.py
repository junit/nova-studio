"""Batch 10 tests: bidirectional IM gateway (WeCom, Feishu, DingTalk)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_im_routes
from core.agent.im_gateway import (
    ImGatewayStore,
    dispatch_im_inbound_event,
    parse_im_inbound_event,
    reset_im_gateway_schema_cache,
    verify_im_request,
)
from core.agent.models import BotConfig
from core.auth import CurrentUser, current_user


def _make_db(tmp_path: Path) -> str:
    db_file = tmp_path / "batch10.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.close()
    reset_im_gateway_schema_cache()
    return str(db_file)


def test_verify_im_request_all_channels_and_replay_protection() -> None:
    secret = "test_signing_secret_123456"
    now = 1_750_000_000.0
    body = b'{"hello":"world"}'

    # 1. Generic HMAC + replay window
    ts_str = str(int(now))
    gen_sig = "sha256=" + hmac.new(
        secret.encode(), f"{ts_str}\n".encode() + body, hashlib.sha256
    ).hexdigest()
    assert verify_im_request(
        channel="feishu",
        signing_secret=secret,
        headers={"X-IM-Timestamp": ts_str, "X-IM-Signature": gen_sig},
        query_params={},
        raw_body=body,
        now=now,
    ) == (True, "generic_hmac")
    assert verify_im_request(
        channel="feishu",
        signing_secret=secret,
        headers={"X-IM-Timestamp": str(int(now - 600)), "X-IM-Signature": gen_sig},
        query_params={},
        raw_body=body,
        now=now,
    ) == (False, "timestamp_expired")

    # 2. Feishu Lark SHA256 signature and token
    nonce = "abc123"
    lark_sig = hashlib.sha256((ts_str + nonce + secret).encode() + body).hexdigest()
    assert verify_im_request(
        channel="feishu",
        signing_secret=secret,
        headers={
            "X-Lark-Request-Timestamp": ts_str,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": lark_sig,
        },
        query_params={},
        raw_body=body,
        now=now,
    ) == (True, "feishu_signature")
    assert verify_im_request(
        channel="feishu",
        signing_secret=secret,
        headers={},
        query_params={},
        raw_body=body,
        parsed_body={"token": secret},
        now=now,
    ) == (True, "feishu_token")

    # 3. DingTalk HMAC-SHA256 (ms timestamp)
    dt_ts = str(int(now * 1000))
    dt_digest = hmac.new(secret.encode(), f"{dt_ts}\n{secret}".encode(), hashlib.sha256).digest()
    dt_sign = base64.b64encode(dt_digest).decode()
    assert verify_im_request(
        channel="dingtalk",
        signing_secret=secret,
        headers={"timestamp": dt_ts, "sign": dt_sign},
        query_params={},
        raw_body=body,
        now=now,
    ) == (True, "dingtalk_hmac")
    assert verify_im_request(
        channel="dingtalk",
        signing_secret=secret,
        headers={"timestamp": dt_ts, "sign": "bad_sig"},
        query_params={},
        raw_body=body,
        now=now,
    ) == (False, "invalid_signature")

    # 4. WeCom SHA1 msg_signature over echostr
    echo = "echo_xyz"
    wc_sig = hashlib.sha1("".join(sorted([secret, ts_str, nonce, echo])).encode()).hexdigest()
    assert verify_im_request(
        channel="wecom",
        signing_secret=secret,
        headers={},
        query_params={"msg_signature": wc_sig, "timestamp": ts_str, "nonce": nonce, "echostr": echo},
        raw_body=b"",
        now=now,
    ) == (True, "wecom_sha1")


def test_parse_im_inbound_events() -> None:
    # Feishu challenge
    ev_ch = parse_im_inbound_event("feishu", {"type": "url_verification", "challenge": "ch_123"})
    assert ev_ch.kind == "challenge" and ev_ch.challenge == "ch_123"

    # Feishu mention stripping
    ev_fs = parse_im_inbound_event(
        "feishu",
        {
            "header": {"event_id": "e_fs_1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}},
                "message": {
                    "chat_id": "oc_1",
                    "content": json.dumps({"text": "@_user_1 查一下昨日告警"}),
                },
            },
        },
    )
    assert ev_fs.kind == "chat"
    assert ev_fs.text == "查一下昨日告警"
    assert ev_fs.sender_id == "ou_1"

    # Feishu card approval
    ev_fs_appr = parse_im_inbound_event(
        "feishu",
        {
            "open_id": "ou_1",
            "open_chat_id": "oc_1",
            "action": {"value": {"approval_id": "appr_99", "decision": "approve"}},
        },
    )
    assert ev_fs_appr.kind == "approval"
    assert ev_fs_appr.approval_id == "appr_99"
    assert ev_fs_appr.approval_decision == "approve"

    # DingTalk text approval command
    ev_dt = parse_im_inbound_event(
        "dingtalk",
        {
            "msgId": "dt_1",
            "conversationId": "conv_1",
            "senderStaffId": "staff_1",
            "text": {"content": "@小助手 /reject appr_42"},
        },
    )
    assert ev_dt.kind == "approval"
    assert ev_dt.approval_id == "appr_42"
    assert ev_dt.approval_decision == "reject"

    # WeCom card event_key
    ev_wc = parse_im_inbound_event(
        "wecom",
        {"msgid": "wc_1", "from_user": "zhangsan", "event_key": "approve:appr_77"},
    )
    assert ev_wc.kind == "approval"
    assert ev_wc.approval_id == "appr_77"
    assert ev_wc.approval_decision == "approve"


def test_im_gateway_store_encryption_dedup_and_dispatch(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    store = ImGatewayStore(db_path)

    binding, plain_secret = store.create_binding(
        bot_id="bot_1",
        channel="dingtalk",
        name="运维群机器人",
        reply_webhook_url="http://127.0.0.1:9999/webhook",
        allowed_senders=["staff_ok"],
        owner_subject="alice",
        allow_http_for_tests=True,
    )
    assert "signing_secret" not in binding
    assert plain_secret not in json.dumps(binding)
    assert binding["has_reply_webhook"] is True

    secrets_cfg = store.get_binding_secrets(binding["binding_id"])
    assert secrets_cfg["signing_secret"] == plain_secret
    assert secrets_cfg["reply_webhook_url"] == "http://127.0.0.1:9999/webhook"

    # Sender outside allowlist is rejected
    bad_ev = parse_im_inbound_event(
        "dingtalk",
        {"msgId": "m_bad", "senderStaffId": "stranger", "text": {"content": "hi"}},
    )
    with pytest.raises(PermissionError):
        dispatch_im_inbound_event(
            binding=binding,
            secrets_cfg=secrets_cfg,
            event=bad_ev,
            store=store,
            bot_manager=MagicMock(),
            engine=MagicMock(),
            run_manager=MagicMock(),
            run_sync=True,
        )

    # Valid chat runs synchronously and sends outbound reply; retry is deduplicated
    sent_replies: list[dict] = []
    fake_engine = MagicMock()
    fake_engine.run_agent_stream.return_value = iter(
        [
            {"event": "chunk", "data": {"delta": "当前服务正常"}},
            {"event": "done", "data": {"status": "success"}},
        ]
    )
    ev_chat = parse_im_inbound_event(
        "dingtalk",
        {
            "msgId": "m_ok_1",
            "conversationId": "c1",
            "senderStaffId": "staff_ok",
            "text": {"content": "状态如何"},
        },
    )
    res1 = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=ev_chat,
        store=store,
        bot_manager=MagicMock(),
        engine=fake_engine,
        run_manager=MagicMock(),
        send_fn=lambda ch, url, **kw: sent_replies.append({"ch": ch, "url": url, **kw}) or {"ok": True},
        run_sync=True,
    )
    assert res1["status"] == "completed"
    assert res1["reply"] == "当前服务正常"
    assert len(sent_replies) == 1

    res_dup = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=ev_chat,
        store=store,
        bot_manager=MagicMock(),
        engine=fake_engine,
        run_manager=MagicMock(),
        send_fn=lambda *a, **kw: sent_replies.append({"dup": True}) or {"ok": True},
        run_sync=True,
    )
    assert res_dup["duplicate"] is True
    assert len(sent_replies) == 1

    # Inline approval callback resolves approval cleanly
    fake_run_mgr = MagicMock()
    fake_run_mgr.resolve_approval.return_value = True
    ev_appr = parse_im_inbound_event(
        "dingtalk",
        {"msgId": "m_appr_1", "senderStaffId": "staff_ok", "text": {"content": "/approve appr_1"}},
    )
    res_appr = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=ev_appr,
        store=store,
        bot_manager=MagicMock(),
        engine=fake_engine,
        run_manager=fake_run_mgr,
        send_fn=lambda ch, url, **kw: sent_replies.append({"appr": kw["content"]}) or {"ok": True},
        run_sync=True,
    )
    assert res_appr["ok"] is True and res_appr["mode"] == "inline"
    fake_run_mgr.resolve_approval.assert_called_once()


def test_im_gateway_http_routes_feishu_and_wecom(tmp_path: Path, monkeypatch) -> None:
    db_path = _make_db(tmp_path)
    bot = BotConfig(id="bot_1", name="IMBot", base_prompt="sys", owner_id="alice", visibility="private")
    fake_mgr = MagicMock()
    fake_mgr.metadata_store = SimpleNamespace(path=db_path)
    fake_mgr.get_bot.return_value = bot
    fake_mgr.bot_scope_matches.return_value = True
    monkeypatch.setattr(agent_dependencies, "bot_manager", fake_mgr)
    monkeypatch.setattr(agent_dependencies, "agent_run_manager", MagicMock())
    monkeypatch.setattr(agent_dependencies, "agent_engine", MagicMock())
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(agent_im_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(subject="alice", roles=("admin",), claims={})
    client = TestClient(app)

    # Create Feishu binding
    r_fs = client.post(
        "/api/agent/bots/bot_1/im-bindings",
        json={"channel": "feishu", "name": "飞书助手"},
    )
    assert r_fs.status_code == 200
    fs_binding = r_fs.json()["binding"]
    fs_secret = r_fs.json()["signing_secret"]
    assert "signing_secret" not in client.get("/api/agent/bots/bot_1/im-bindings").json()["bindings"][0]

    # Invalid signature -> 401
    assert client.post(f"/api/agent/hooks/im/{fs_binding['binding_id']}", json={"type": "url_verification", "challenge": "c"}).status_code == 401

    # Valid Feishu challenge handshake -> 200
    r_ch = client.post(
        f"/api/agent/hooks/im/{fs_binding['binding_id']}",
        json={"type": "url_verification", "challenge": "ch_ok", "token": fs_secret},
    )
    assert r_ch.status_code == 200
    assert r_ch.json() == {"challenge": "ch_ok"}

    # Create WeCom binding and verify GET echostr
    r_wc = client.post(
        "/api/agent/bots/bot_1/im-bindings",
        json={"channel": "wecom", "name": "企微助手"},
    )
    assert r_wc.status_code == 200
    wc_binding = r_wc.json()["binding"]
    wc_secret = r_wc.json()["signing_secret"]
    ts_str = str(int(time.time()))
    nonce = "n1"
    echo = "hello_wecom"
    sig = hashlib.sha1("".join(sorted([wc_secret, ts_str, nonce, echo])).encode()).hexdigest()
    r_echo = client.get(
        f"/api/agent/hooks/im/{wc_binding['binding_id']}",
        params={"msg_signature": sig, "timestamp": ts_str, "nonce": nonce, "echostr": echo},
    )
    assert r_echo.status_code == 200
    assert r_echo.text == "hello_wecom"

    # Toggle enabled -> disabled rejects POST with 403
    assert client.patch(
        f"/api/agent/bots/bot_1/im-bindings/{fs_binding['binding_id']}",
        json={"enabled": False},
    ).status_code == 200
    assert client.post(
        f"/api/agent/hooks/im/{fs_binding['binding_id']}",
        json={"type": "url_verification", "challenge": "ch_ok", "token": fs_secret},
    ).status_code == 403

    # Delete binding
    assert client.delete(f"/api/agent/bots/bot_1/im-bindings/{fs_binding['binding_id']}").status_code == 200
    assert client.delete(f"/api/agent/bots/bot_1/im-bindings/{fs_binding['binding_id']}").status_code == 404
