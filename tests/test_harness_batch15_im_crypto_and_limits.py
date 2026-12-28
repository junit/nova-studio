"""Batch D backend regression tests:
1. WeCom WXBizMsgCrypt XML safe parsing (XXE blocked) and AES-256-CBC roundtrip + receive_id check.
2. Feishu AES-256-CBC roundtrip and tamper rejection.
3. End-to-end FastAPI tests for encrypted WeCom GET echostr, encrypted WeCom POST XML,
   encrypted Feishu POST challenge & chat, and per-binding sliding-window rate limiting (429).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_im_routes
from core.agent.bot_manager import BotManager
from core.agent.im_gateway import (
    ImGatewayStore,
    ImWebhookRateLimiter,
    decrypt_feishu_payload,
    decrypt_wecom_payload,
    encrypt_feishu_payload,
    encrypt_wecom_payload,
    im_webhook_rate_limiter,
    parse_wecom_xml,
)
from core.agent.models import BotConfig
from core.auth import CurrentUser, current_user
from core.persistence import SqliteBotMetadataStore


def _make_wecom_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")


def _wecom_sig(token: str, ts: str, nonce: str, encrypt_val: str) -> str:
    joined = "".join(sorted([token, ts, nonce, encrypt_val]))
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()


def _make_test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = str(tmp_path / "im_crypto.db")
    meta = SqliteBotMetadataStore(db_path)
    bots_root = tmp_path / "bots"
    bots_root.mkdir()
    bot = BotConfig(id="bot_im", name="IMBot", base_prompt="sys", owner_id="alice", visibility="private")
    meta.upsert_bot(
        {
            "bot_id": bot.id,
            "owner_subject": "alice",
            "visibility": "private",
            "definition": bot.model_dump(),
        }
    )

    mgr = BotManager.__new__(BotManager)
    mgr.bots_dir = str(bots_root)
    mgr.metadata_store = meta
    mgr._lock = __import__("threading").RLock()
    mgr._history_locks = {}
    mgr._history_file_lock_state = __import__("threading").local()
    mgr._history_clear_epochs = {}
    mgr.get_bot = lambda bid: bot if bid == "bot_im" else None  # type: ignore[method-assign]
    mgr.bot_scope_matches = lambda *a, **kw: True  # type: ignore[method-assign]
    mgr._metadata_scope = lambda bid, user_id=None, bot=None: {  # type: ignore[method-assign]
        "issuer": "",
        "tenant_id": "",
        "owner_subject": str(user_id or "alice"),
    }

    monkeypatch.setattr(agent_dependencies, "bot_manager", mgr)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *a, **kw: None)
    monkeypatch.setattr(agent_im_routes, "dispatch_im_inbound_event", lambda **kw: {
        "ok": True,
        "accepted": True,
        "kind": kw["event"].kind,
        "text": kw["event"].text,
        "sender_id": kw["event"].sender_id,
    })

    app = FastAPI()
    app.include_router(agent_im_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        subject="alice", claims={"iss": "", "tenant_id": ""}, roles=frozenset({"admin"})
    )
    im_webhook_rate_limiter.reset()
    return db_path, TestClient(app)


def test_wecom_xml_xxe_block_and_aes_roundtrip():
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_wecom_xml('<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><xml><Encrypt>abc</Encrypt></xml>')

    parsed = parse_wecom_xml("<xml><ToUserName><![CDATA[corp]]></ToUserName><Encrypt>cipher123</Encrypt></xml>")
    assert parsed == {"ToUserName": "corp", "Encrypt": "cipher123"}

    aes_key = _make_wecom_key()
    plain = "<xml><Content><![CDATA[巡检直播流]]></Content></xml>"
    ct = encrypt_wecom_payload(plain, aes_key, receive_id="ww_corp_123")
    assert decrypt_wecom_payload(ct, aes_key, expected_receive_id="ww_corp_123") == plain

    with pytest.raises(ValueError, match="receive_id"):
        decrypt_wecom_payload(ct, aes_key, expected_receive_id="ww_other_corp")


def test_feishu_aes_cbc_roundtrip_and_tamper_reject():
    key = "feishu-encrypt-secret-key"
    payload = json.dumps({"type": "url_verification", "challenge": "chal_xyz"})
    ct = encrypt_feishu_payload(payload, key)
    assert decrypt_feishu_payload(ct, key) == payload

    raw = bytearray(base64.b64decode(ct))
    raw[-1] ^= 0xFF
    tampered = base64.b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(ValueError):
        decrypt_feishu_payload(tampered, key)


def test_im_routes_wecom_encrypted_handshake_and_xml_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _db_path, client = _make_test_env(tmp_path, monkeypatch)
    aes_key = _make_wecom_key()
    token = "wecom_tok_123"
    corp_id = "ww_corp_99"

    r_create = client.post(
        "/api/agent/bots/bot_im/im-bindings",
        json={
            "channel": "wecom",
            "name": "企微加密通道",
            "signing_secret": token,
            "encoding_aes_key": aes_key,
            "receive_id": corp_id,
        },
    )
    assert r_create.status_code == 200
    binding_id = r_create.json()["binding"]["binding_id"]
    # Secrets never leaked in binding response
    assert "encoding_aes_key" not in r_create.json()["binding"]

    ts = str(int(time.time()))
    nonce = "nonce123"
    enc_echo = encrypt_wecom_payload("echo_ok_plain", aes_key, receive_id=corp_id)
    sig = _wecom_sig(token, ts, nonce, enc_echo)
    r_get = client.get(
        f"/api/agent/hooks/im/{binding_id}",
        params={"msg_signature": sig, "timestamp": ts, "nonce": nonce, "echostr": enc_echo},
    )
    assert r_get.status_code == 200
    assert r_get.text == "echo_ok_plain"

    inner_xml = (
        "<xml>"
        "<ToUserName><![CDATA[ww_corp_99]]></ToUserName>"
        "<FromUserName><![CDATA[zhangsan]]></FromUserName>"
        "<MsgType><![CDATA[text]]></MsgType>"
        "<Content><![CDATA[检查异常流]]></Content>"
        "<MsgId>123456</MsgId>"
        "</xml>"
    )
    enc_msg = encrypt_wecom_payload(inner_xml, aes_key, receive_id=corp_id)
    sig_post = _wecom_sig(token, ts, nonce, enc_msg)
    outer_xml = f"<xml><ToUserName><![CDATA[{corp_id}]]></ToUserName><Encrypt><![CDATA[{enc_msg}]]></Encrypt></xml>"
    r_post = client.post(
        f"/api/agent/hooks/im/{binding_id}",
        params={"msg_signature": sig_post, "timestamp": ts, "nonce": nonce},
        content=outer_xml.encode("utf-8"),
        headers={"Content-Type": "application/xml"},
    )
    assert r_post.status_code == 200
    assert r_post.json()["text"] == "检查异常流"
    assert r_post.json()["sender_id"] == "zhangsan"


def test_im_routes_feishu_encrypted_challenge_chat_and_rate_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _db_path, client = _make_test_env(tmp_path, monkeypatch)
    enc_key = "lark_enc_key_demo"
    verify_tok = "lark_verify_tok"

    r_create = client.post(
        "/api/agent/bots/bot_im/im-bindings",
        json={
            "channel": "feishu",
            "name": "飞书加密通道",
            "signing_secret": verify_tok,
            "encrypt_key": enc_key,
        },
    )
    assert r_create.status_code == 200
    binding_id = r_create.json()["binding"]["binding_id"]

    def _signed_feishu_post(plain_dict: dict):
        enc_b64 = encrypt_feishu_payload(json.dumps(plain_dict), enc_key)
        raw = json.dumps({"encrypt": enc_b64}).encode("utf-8")
        ts = str(int(time.time()))
        nonce = "larkn1"
        sig = hashlib.sha256((ts + nonce + verify_tok).encode("utf-8") + raw).hexdigest()
        return client.post(
            f"/api/agent/hooks/im/{binding_id}",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Lark-Request-Timestamp": ts,
                "X-Lark-Request-Nonce": nonce,
                "X-Lark-Signature": sig,
            },
        )

    r_chal = _signed_feishu_post({"type": "url_verification", "challenge": "lark_chal_88"})
    assert r_chal.status_code == 200
    assert r_chal.json() == {"challenge": "lark_chal_88"}

    r_chat = _signed_feishu_post(
        {
            "header": {"event_id": "fev_1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_alice"}},
                "message": {"chat_id": "oc_1", "content": json.dumps({"text": "拉取今日报表"})},
            },
        }
    )
    assert r_chat.status_code == 200
    assert r_chat.json()["text"] == "拉取今日报表"
    assert r_chat.json()["sender_id"] == "ou_alice"

    # Rate limit returns 429 when exceeded
    tight_limiter = ImWebhookRateLimiter(max_requests=2, window_seconds=60.0)
    monkeypatch.setattr(agent_im_routes, "im_webhook_rate_limiter", tight_limiter)
    assert _signed_feishu_post({"type": "url_verification", "challenge": "c1"}).status_code == 200
    assert _signed_feishu_post({"type": "url_verification", "challenge": "c2"}).status_code == 200
    assert _signed_feishu_post({"type": "url_verification", "challenge": "c3"}).status_code == 429
