"""Bidirectional enterprise IM gateway for WeCom, Feishu, and DingTalk.

Extends ``im_notifier.py`` (outbound-only webhooks) with:
- encrypted channel bindings stored via ``VaultKeyring`` (no plaintext secrets in DB/API);
- constant-time signature & replay-window verification for WeCom / Feishu / DingTalk;
- atomic event deduplication via ``agent_im_events``;
- inbound chat dispatch on ``LANE_INTERACTIVE`` with outbound webhook reply;
- inbound approval callbacks (card clicks or ``/approve <id>`` / ``/reject <id>``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote_plus

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.env_vault import VaultKeyring
from core.persistence import database_path, open_database
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

from .command_lanes import LANE_INTERACTIVE, command_lane_scheduler
from .im_notifier import (
    mask_webhook_url,
    send_im_notification,
    validate_notify_webhook_url,
)
from .im_openapi import (
    has_openapi_credentials,
    send_im_openapi_reply,
    summarize_openapi_credentials,
)
from .secret_redaction import redact_secrets

logger = logging.getLogger("tim.agent.im_gateway")

SUPPORTED_IM_GATEWAY_CHANNELS: tuple[str, ...] = ("wecom", "feishu", "dingtalk")
MAX_IM_WEBHOOK_BODY_BYTES = 128 * 1024
REPLAY_WINDOW_SECONDS = 300.0

_APPROVAL_CMD_RE = re.compile(
    r"^\s*(?:/(?P<cmd>approve|reject)|(?P<zh>批准|拒绝))\s+(?P<id>[A-Za-z0-9_\-]{3,128})\s*$",
    re.IGNORECASE,
)
_MENTION_RE = re.compile(r"<at\b[^>]*>.*?</at>|@_user_\d+", re.IGNORECASE | re.DOTALL)
_LEADING_AT_RE = re.compile(r"^(?:@\S+\s+)+")

IM_GATEWAY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_im_bindings (
    binding_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    reply_webhook_masked TEXT NOT NULL DEFAULT '',
    openapi_summary TEXT NOT NULL DEFAULT '',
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

CREATE INDEX IF NOT EXISTS idx_agent_im_bindings_scope
    ON agent_im_bindings(issuer, tenant_id, owner_subject, bot_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_im_events (
    event_key TEXT PRIMARY KEY,
    binding_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    external_event_id TEXT NOT NULL,
    chat_id TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL DEFAULT 'accepted',
    inbound_preview TEXT NOT NULL DEFAULT '',
    reply_preview TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_im_events_binding
    ON agent_im_events(binding_id, created_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_im_gateway_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_im_gateway_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _INITIALIZED_SCHEMAS:
                connection.executescript(IM_GATEWAY_SCHEMA_SQL)
                commit_if_needed(connection)
                try:
                    connection.execute(
                        "ALTER TABLE agent_im_bindings ADD COLUMN openapi_summary TEXT NOT NULL DEFAULT ''"
                    )
                    commit_if_needed(connection)
                except Exception:
                    rollback_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def normalize_gateway_channel(channel: str) -> str:
    clean = str(channel or "").strip().lower()
    if clean not in SUPPORTED_IM_GATEWAY_CHANNELS:
        raise ValueError(
            f"不支持的 IM 网关渠道 '{channel}'，可选：{', '.join(SUPPORTED_IM_GATEWAY_CHANNELS)}"
        )
    return clean


@dataclass(frozen=True)
class ImInboundEvent:
    event_id: str
    channel: str
    chat_id: str
    sender_id: str
    sender_name: str
    kind: Literal["chat", "approval", "challenge"]
    text: str = ""
    approval_id: str = ""
    approval_decision: str = ""
    challenge: str = ""
    chat_type: str = ""
    message_id: str = ""


def _parse_timestamp_seconds(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if val <= 0:
        return None
    # Convert millisecond timestamps to seconds.
    if val > 10_000_000_000:
        val /= 1000.0
    return val


def _is_fresh_timestamp(raw: str, now_ts: float, window_seconds: float = REPLAY_WINDOW_SECONDS) -> bool:
    parsed = _parse_timestamp_seconds(raw)
    if parsed is None:
        return False
    return abs(now_ts - parsed) <= float(window_seconds)


def _strip_mentions(text: str) -> str:
    cleaned = _MENTION_RE.sub("", str(text or ""))
    cleaned = _LEADING_AT_RE.sub("", cleaned.strip())
    return cleaned.strip()


def _parse_approval_command(text: str) -> tuple[str, str] | None:
    match = _APPROVAL_CMD_RE.match(str(text or ""))
    if not match:
        return None
    cmd = (match.group("cmd") or "").lower()
    zh = match.group("zh") or ""
    if cmd == "approve" or zh == "批准":
        return str(match.group("id")), "approve"
    if cmd == "reject" or zh == "拒绝":
        return str(match.group("id")), "reject"
    return None


def verify_im_request(
    *,
    channel: str,
    signing_secret: str,
    headers: Mapping[str, str],
    query_params: Mapping[str, str],
    raw_body: bytes,
    parsed_body: Any = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Verify inbound IM webhook signature/token with replay-window protection."""
    clean_secret = str(signing_secret or "").strip()
    if not clean_secret:
        return False, "missing_secret"

    norm_channel = str(channel or "").strip().lower()
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    q = {str(k).lower(): str(v) for k, v in (query_params or {}).items()}
    now_ts = float(now if now is not None else time.time())
    body_bytes = bytes(raw_body or b"")
    body_dict = parsed_body if isinstance(parsed_body, Mapping) else {}

    # 1. Direct constant-time secret header (Bearer or X-IM-Secret)
    auth_header = h.get("authorization", "").strip()
    bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    direct = bearer or h.get("x-im-secret", "").strip()
    if direct and hmac.compare_digest(direct, clean_secret):
        return True, "bearer_secret"

    # 2. Generic HMAC-SHA256 header: X-IM-Timestamp + X-IM-Signature: sha256=<hex>
    gen_ts = h.get("x-im-timestamp", "").strip()
    gen_sig = h.get("x-im-signature", "").strip()
    if gen_ts and gen_sig:
        if not _is_fresh_timestamp(gen_ts, now_ts):
            return False, "timestamp_expired"
        expected = "sha256=" + hmac.new(
            clean_secret.encode("utf-8"),
            f"{gen_ts}\n".encode("utf-8") + body_bytes,
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(gen_sig, expected):
            return True, "generic_hmac"
        return False, "invalid_signature"

    # 3. Feishu (Lark): X-Lark-Signature or verification token
    if norm_channel == "feishu":
        lark_ts = h.get("x-lark-request-timestamp", "").strip()
        lark_nonce = h.get("x-lark-request-nonce", "").strip()
        lark_sig = h.get("x-lark-signature", "").strip()
        if lark_ts and lark_nonce and lark_sig:
            if not _is_fresh_timestamp(lark_ts, now_ts):
                return False, "timestamp_expired"
            payload = (lark_ts + lark_nonce + clean_secret).encode("utf-8") + body_bytes
            expected = hashlib.sha256(payload).hexdigest()
            if hmac.compare_digest(lark_sig, expected):
                return True, "feishu_signature"
            return False, "invalid_signature"
        header_obj = body_dict.get("header") if isinstance(body_dict.get("header"), Mapping) else {}
        token = str(body_dict.get("token") or header_obj.get("token") or "").strip()
        if token and hmac.compare_digest(token, clean_secret):
            return True, "feishu_token"
        return False, "invalid_signature"

    # 4. DingTalk: timestamp (ms) + sign header/query
    if norm_channel == "dingtalk":
        dt_ts = (h.get("timestamp") or q.get("timestamp") or "").strip()
        dt_sign = (h.get("sign") or q.get("sign") or "").strip()
        if not dt_ts or not dt_sign:
            return False, "missing_signature"
        if not _is_fresh_timestamp(dt_ts, now_ts):
            return False, "timestamp_expired"
        string_to_sign = f"{dt_ts}\n{clean_secret}".encode("utf-8")
        digest = hmac.new(clean_secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
        expected_b64 = base64.b64encode(digest).decode("utf-8")
        if hmac.compare_digest(dt_sign, expected_b64) or hmac.compare_digest(
            unquote_plus(dt_sign), expected_b64
        ):
            return True, "dingtalk_hmac"
        return False, "invalid_signature"

    # 5. WeCom: msg_signature + timestamp + nonce (+ echostr or encrypt/body)
    if norm_channel == "wecom":
        wc_sig = (q.get("msg_signature") or h.get("msg_signature") or h.get("x-wecom-signature") or "").strip()
        wc_ts = (q.get("timestamp") or h.get("timestamp") or h.get("x-wecom-timestamp") or "").strip()
        wc_nonce = (q.get("nonce") or h.get("nonce") or h.get("x-wecom-nonce") or "").strip()
        if not wc_sig or not wc_ts or not wc_nonce:
            return False, "missing_signature"
        if not _is_fresh_timestamp(wc_ts, now_ts):
            return False, "timestamp_expired"
        encrypt_or_echo = str(
            q.get("echostr")
            or body_dict.get("encrypt")
            or body_dict.get("Encrypt")
            or body_bytes.decode("utf-8", errors="replace")
        )
        joined = "".join(sorted([clean_secret, wc_ts, wc_nonce, encrypt_or_echo]))
        expected = hashlib.sha1(joined.encode("utf-8")).hexdigest()
        if hmac.compare_digest(wc_sig, expected):
            return True, "wecom_sha1"
        return False, "invalid_signature"

    return False, "unsupported_channel"


def _strip_pkcs7(data: bytes, block_size: int) -> bytes:
    if not data or len(data) % block_size != 0:
        raise ValueError("无效的 PKCS#7 填充长度")
    pad = data[-1]
    if pad < 1 or pad > block_size:
        raise ValueError("无效的 PKCS#7 填充字节")
    if data[-pad:] != bytes([pad]) * pad:
        raise ValueError("PKCS#7 填充校验失败")
    return data[:-pad]


def _add_pkcs7(data: bytes, block_size: int) -> bytes:
    pad = block_size - (len(data) % block_size)
    return data + bytes([pad]) * pad


def parse_wecom_xml(xml_text: str) -> dict[str, str]:
    """Safely parse a WeCom callback XML envelope, rejecting DOCTYPE/ENTITY (XXE)."""
    raw = str(xml_text or "").strip()
    if not raw:
        raise ValueError("XML 内容为空")
    upper = raw.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValueError("XML 不允许包含 DOCTYPE 或实体声明")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"XML 解析失败: {exc}") from exc
    return {str(child.tag): str(child.text or "") for child in list(root)}


def _decode_wecom_aes_key(encoding_aes_key: str) -> bytes:
    clean = str(encoding_aes_key or "").strip()
    if not clean:
        raise ValueError("缺少企业微信 EncodingAESKey")
    padded = clean if clean.endswith("=") else f"{clean}="
    try:
        key = base64.b64decode(padded, validate=True)
    except Exception as exc:
        raise ValueError("EncodingAESKey Base64 格式非法") from exc
    if len(key) != 32:
        raise ValueError("EncodingAESKey 解码后必须为 32 字节")
    return key


def encrypt_wecom_payload(
    plaintext: str,
    encoding_aes_key: str,
    *,
    receive_id: str = "",
) -> str:
    """Encrypt plaintext using WeCom WXBizMsgCrypt AES-256-CBC framing."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    aes_key = _decode_wecom_aes_key(encoding_aes_key)
    msg_bytes = str(plaintext or "").encode("utf-8")
    rid_bytes = str(receive_id or "").encode("utf-8")
    frame = secrets.token_bytes(16) + struct.pack(">I", len(msg_bytes)) + msg_bytes + rid_bytes
    padded = _add_pkcs7(frame, 32)
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16]))
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(ct).decode("ascii")


def decrypt_wecom_payload(
    encrypted_b64: str,
    encoding_aes_key: str,
    *,
    expected_receive_id: str = "",
) -> str:
    """Decrypt a WeCom WXBizMsgCrypt AES-256-CBC ciphertext and verify receive_id."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    aes_key = _decode_wecom_aes_key(encoding_aes_key)
    try:
        raw_ct = base64.b64decode(str(encrypted_b64 or "").strip(), validate=True)
    except Exception as exc:
        raise ValueError("企业微信密文 Base64 格式非法") from exc
    if not raw_ct or len(raw_ct) % 16 != 0:
        raise ValueError("企业微信密文长度非法")
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16]))
    decryptor = cipher.decryptor()
    padded = decryptor.update(raw_ct) + decryptor.finalize()
    frame = _strip_pkcs7(padded, 32)
    if len(frame) < 20:
        raise ValueError("企业微信明文帧长度非法")
    msg_len = struct.unpack(">I", frame[16:20])[0]
    if 20 + msg_len > len(frame):
        raise ValueError("企业微信明文长度字段越界")
    msg_bytes = frame[20 : 20 + msg_len]
    rid = frame[20 + msg_len :].decode("utf-8", errors="replace")
    clean_expected = str(expected_receive_id or "").strip()
    if clean_expected and not hmac.compare_digest(rid, clean_expected):
        raise ValueError("企业微信 receive_id 校验不匹配")
    return msg_bytes.decode("utf-8")


def encrypt_feishu_payload(plaintext: str, encrypt_key: str) -> str:
    """Encrypt plaintext using Feishu AES-256-CBC (key=SHA256(encrypt_key), random 16B IV)."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    clean_key = str(encrypt_key or "").strip()
    if not clean_key:
        raise ValueError("缺少飞书 Encrypt Key")
    aes_key = hashlib.sha256(clean_key.encode("utf-8")).digest()
    iv = secrets.token_bytes(16)
    padded = _add_pkcs7(str(plaintext or "").encode("utf-8"), 16)
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(iv + ct).decode("ascii")


def decrypt_feishu_payload(encrypted_b64: str, encrypt_key: str) -> str:
    """Decrypt a Feishu AES-256-CBC encrypted callback envelope."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    clean_key = str(encrypt_key or "").strip()
    if not clean_key:
        raise ValueError("缺少飞书 Encrypt Key")
    aes_key = hashlib.sha256(clean_key.encode("utf-8")).digest()
    try:
        raw = base64.b64decode(str(encrypted_b64 or "").strip(), validate=True)
    except Exception as exc:
        raise ValueError("飞书密文 Base64 格式非法") from exc
    if len(raw) < 32 or (len(raw) - 16) % 16 != 0:
        raise ValueError("飞书密文长度非法")
    iv, ct = raw[:16], raw[16:]
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ct) + decryptor.finalize()
    return _strip_pkcs7(padded, 16).decode("utf-8")


class ImWebhookRateLimiter:
    """Thread-safe per-binding sliding-window rate limiter for public IM webhooks."""

    def __init__(self, *, max_requests: int | None = None, window_seconds: float = 60.0) -> None:
        env_rpm = str(os.getenv("NOVA_STUDIO_IM_WEBHOOK_RPM") or "").strip()
        default_max = 60
        if env_rpm:
            try:
                default_max = max(1, min(6000, int(env_rpm)))
            except ValueError:
                default_max = 60
        self.max_requests = max(1, int(max_requests if max_requests is not None else default_max))
        self.window_seconds = max(1.0, float(window_seconds))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, binding_id: str, *, now: float | None = None) -> bool:
        key = str(binding_id or "").strip() or "_default"
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.window_seconds
        with self._lock:
            dq = self._hits.get(key)
            if dq is None:
                dq = deque()
                self._hits[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                return False
            dq.append(ts)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


im_webhook_rate_limiter = ImWebhookRateLimiter()


def _synth_event_id(channel: str, chat_id: str, sender_id: str, text: str) -> str:
    digest = hashlib.sha256(
        f"{channel}:{chat_id}:{sender_id}:{text}".encode("utf-8")
    ).hexdigest()
    return f"evt_{digest[:24]}"


def parse_im_inbound_event(
    channel: str,
    parsed_body: Any,
    *,
    query_params: Mapping[str, str] | None = None,
) -> ImInboundEvent:
    """Normalize a WeCom / Feishu / DingTalk callback payload into ``ImInboundEvent``."""
    norm_channel = normalize_gateway_channel(channel)
    q = {str(k).lower(): str(v) for k, v in (query_params or {}).items()}
    body = parsed_body if isinstance(parsed_body, Mapping) else {}

    if norm_channel == "feishu":
        if str(body.get("type") or "").strip() == "url_verification":
            challenge = str(body.get("challenge") or "")
            return ImInboundEvent(
                event_id=f"challenge_{hashlib.sha256(challenge.encode('utf-8')).hexdigest()[:12]}",
                channel=norm_channel,
                chat_id="",
                sender_id="",
                sender_name="",
                kind="challenge",
                challenge=challenge,
            )

        action = body.get("action") if isinstance(body.get("action"), Mapping) else {}
        action_val = action.get("value") if isinstance(action.get("value"), Mapping) else {}
        if action_val.get("approval_id") and str(action_val.get("decision") or "").lower() in {"approve", "reject"}:
            open_id = str(body.get("open_id") or "")
            chat_id = str(body.get("open_chat_id") or "")
            appr_id = str(action_val["approval_id"]).strip()
            decision = str(action_val["decision"]).strip().lower()
            event_id = str(body.get("uuid") or _synth_event_id(norm_channel, chat_id, open_id, f"{appr_id}:{decision}"))
            return ImInboundEvent(
                event_id=event_id,
                channel=norm_channel,
                chat_id=chat_id,
                sender_id=open_id,
                sender_name=open_id,
                kind="approval",
                approval_id=appr_id,
                approval_decision=decision,
                message_id=str(body.get("open_message_id") or ""),
            )

        header = body.get("header") if isinstance(body.get("header"), Mapping) else {}
        ev = body.get("event") if isinstance(body.get("event"), Mapping) else {}
        msg = ev.get("message") if isinstance(ev.get("message"), Mapping) else {}
        sender = ev.get("sender") if isinstance(ev.get("sender"), Mapping) else {}
        sender_id_obj = sender.get("sender_id") if isinstance(sender.get("sender_id"), Mapping) else {}
        sender_id = str(sender_id_obj.get("open_id") or sender_id_obj.get("user_id") or sender.get("open_id") or "")
        chat_id = str(msg.get("chat_id") or "")
        raw_content = msg.get("content")
        text = ""
        if isinstance(raw_content, str) and raw_content.strip():
            try:
                content_obj = json.loads(raw_content)
                text = str(content_obj.get("text") or "") if isinstance(content_obj, Mapping) else raw_content
            except ValueError:
                text = raw_content
        elif isinstance(raw_content, Mapping):
            text = str(raw_content.get("text") or "")
        text = _strip_mentions(text)
        event_id = str(
            header.get("event_id")
            or msg.get("message_id")
            or _synth_event_id(norm_channel, chat_id, sender_id, text)
        )
        chat_type = str(msg.get("chat_type") or "")
        message_id = str(msg.get("message_id") or "")
        appr_cmd = _parse_approval_command(text)
        if appr_cmd:
            return ImInboundEvent(
                event_id=event_id,
                channel=norm_channel,
                chat_id=chat_id,
                sender_id=sender_id,
                sender_name=sender_id,
                kind="approval",
                text=text,
                approval_id=appr_cmd[0],
                approval_decision=appr_cmd[1],
                chat_type=chat_type,
                message_id=message_id,
            )
        return ImInboundEvent(
            event_id=event_id,
            channel=norm_channel,
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_id,
            kind="chat",
            text=text,
            chat_type=chat_type,
            message_id=message_id,
        )

    if norm_channel == "dingtalk":
        if body.get("approval_id") and str(body.get("decision") or "").lower() in {"approve", "reject"}:
            sender_id = str(body.get("senderStaffId") or body.get("senderId") or "")
            chat_id = str(body.get("conversationId") or "")
            appr_id = str(body["approval_id"]).strip()
            decision = str(body["decision"]).strip().lower()
            event_id = str(body.get("msgId") or _synth_event_id(norm_channel, chat_id, sender_id, f"{appr_id}:{decision}"))
            return ImInboundEvent(
                event_id=event_id,
                channel=norm_channel,
                chat_id=chat_id,
                sender_id=sender_id,
                sender_name=str(body.get("senderNick") or sender_id),
                kind="approval",
                approval_id=appr_id,
                approval_decision=decision,
            )

        text_obj = body.get("text") if isinstance(body.get("text"), Mapping) else {}
        text = _strip_mentions(str(text_obj.get("content") or body.get("content") or ""))
        sender_id = str(body.get("senderStaffId") or body.get("senderId") or "")
        sender_name = str(body.get("senderNick") or sender_id)
        chat_id = str(body.get("conversationId") or "")
        event_id = str(body.get("msgId") or _synth_event_id(norm_channel, chat_id, sender_id, text))
        appr_cmd = _parse_approval_command(text)
        if appr_cmd:
            return ImInboundEvent(
                event_id=event_id,
                channel=norm_channel,
                chat_id=chat_id,
                sender_id=sender_id,
                sender_name=sender_name,
                kind="approval",
                text=text,
                approval_id=appr_cmd[0],
                approval_decision=appr_cmd[1],
            )
        return ImInboundEvent(
            event_id=event_id,
            channel=norm_channel,
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_name,
            kind="chat",
            text=text,
        )

    # wecom
    if q.get("echostr"):
        challenge = q["echostr"]
        return ImInboundEvent(
            event_id=f"challenge_{hashlib.sha256(challenge.encode('utf-8')).hexdigest()[:12]}",
            channel=norm_channel,
            chat_id="",
            sender_id="",
            sender_name="",
            kind="challenge",
            challenge=challenge,
        )

    sender_id = str(body.get("from_user") or body.get("FromUserName") or body.get("userid") or "")
    raw_chat = str(body.get("chatid") or body.get("chat_id") or "").strip()
    chat_id = raw_chat or sender_id
    wecom_chat_type = "group" if (raw_chat and raw_chat != sender_id) else "p2p"
    wecom_msg_id = str(body.get("msgid") or body.get("MsgId") or "")
    event_key = str(body.get("event_key") or body.get("EventKey") or "").strip()
    if event_key and ":" in event_key:
        act, _, target_id = event_key.partition(":")
        if act.lower() in {"approve", "reject"} and target_id.strip():
            appr_id = target_id.strip()
            decision = act.lower()
            event_id = str(
                body.get("msgid")
                or body.get("event_id")
                or _synth_event_id(norm_channel, chat_id, sender_id, f"{appr_id}:{decision}")
            )
            return ImInboundEvent(
                event_id=event_id,
                channel=norm_channel,
                chat_id=chat_id,
                sender_id=sender_id,
                sender_name=sender_id,
                kind="approval",
                approval_id=appr_id,
                approval_decision=decision,
                chat_type=wecom_chat_type,
                message_id=wecom_msg_id,
            )

    if body.get("approval_id") and str(body.get("decision") or "").lower() in {"approve", "reject"}:
        appr_id = str(body["approval_id"]).strip()
        decision = str(body["decision"]).strip().lower()
        event_id = str(body.get("msgid") or body.get("event_id") or _synth_event_id(norm_channel, chat_id, sender_id, f"{appr_id}:{decision}"))
        return ImInboundEvent(
            event_id=event_id,
            channel=norm_channel,
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_id,
            kind="approval",
            approval_id=appr_id,
            approval_decision=decision,
            chat_type=wecom_chat_type,
            message_id=wecom_msg_id,
        )

    text_obj = body.get("text") if isinstance(body.get("text"), Mapping) else {}
    text = _strip_mentions(
        str(text_obj.get("content") or body.get("content") or body.get("Content") or "")
    )
    event_id = str(
        body.get("msgid")
        or body.get("MsgId")
        or body.get("event_id")
        or _synth_event_id(norm_channel, chat_id, sender_id, text)
    )
    appr_cmd = _parse_approval_command(text)
    if appr_cmd:
        return ImInboundEvent(
            event_id=event_id,
            channel=norm_channel,
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_id,
            kind="approval",
            text=text,
            approval_id=appr_cmd[0],
            approval_decision=appr_cmd[1],
            chat_type=wecom_chat_type,
            message_id=wecom_msg_id,
        )
    return ImInboundEvent(
        event_id=event_id,
        channel=norm_channel,
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name=sender_id,
        kind="chat",
        text=text,
        chat_type=wecom_chat_type,
        message_id=wecom_msg_id,
    )


def _decode_binding_row(row: Any) -> dict[str, Any]:
    try:
        senders = json.loads(str(row["allowed_senders_json"] or "[]"))
    except ValueError:
        senders = []
    if not isinstance(senders, list):
        senders = []
    binding_id = str(row["binding_id"])
    masked = str(row["reply_webhook_masked"] or "")
    try:
        openapi_summary = str(row["openapi_summary"] or "")
    except (KeyError, IndexError):
        openapi_summary = ""
    reply_mode = "openapi" if openapi_summary else ("webhook" if masked else "none")
    return {
        "binding_id": binding_id,
        "bot_id": str(row["bot_id"]),
        "channel": str(row["channel"]),
        "name": str(row["name"] or ""),
        "enabled": bool(int(row["enabled"] or 0)),
        "webhook_path": f"/api/agent/hooks/im/{binding_id}",
        "reply_webhook_masked": masked,
        "has_reply_webhook": bool(masked),
        "openapi_summary": openapi_summary,
        "has_openapi_reply": bool(openapi_summary),
        "reply_mode": reply_mode,
        "allowed_senders": [str(s) for s in senders if str(s).strip()],
        "allow_approvals": bool(int(row["allow_approvals"] or 0)),
        "read_only_mode": bool(int(row["read_only_mode"] or 0)),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


def _decode_event_row(row: Any) -> dict[str, Any]:
    return {
        "event_key": str(row["event_key"]),
        "binding_id": str(row["binding_id"]),
        "bot_id": str(row["bot_id"]),
        "channel": str(row["channel"]),
        "external_event_id": str(row["external_event_id"]),
        "chat_id": str(row["chat_id"] or ""),
        "sender_id": str(row["sender_id"] or ""),
        "kind": str(row["kind"] or "chat"),
        "status": str(row["status"] or "accepted"),
        "inbound_preview": str(row["inbound_preview"] or ""),
        "reply_preview": str(row["reply_preview"] or ""),
        "error_message": str(row["error_message"] or ""),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class ImGatewayStore:
    """Encrypted SQLite/PostgreSQL store for bidirectional IM channel bindings & events."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def _keyring(self) -> VaultKeyring:
        return VaultKeyring(db_path=self.db_path)

    @staticmethod
    def _scope(issuer: str, tenant_id: str, owner_subject: str) -> AuthScope:
        return AuthScope(
            issuer=str(issuer or ""),
            tenant_id=str(tenant_id or ""),
            subject=str(owner_subject or "local"),
        )

    def create_binding(
        self,
        *,
        bot_id: str,
        channel: str,
        name: str = "",
        signing_secret: str = "",
        encoding_aes_key: str = "",
        encrypt_key: str = "",
        receive_id: str = "",
        app_id: str = "",
        app_secret: str = "",
        agent_id: str = "",
        api_base_url: str = "",
        reply_webhook_url: str = "",
        reply_secret: str = "",
        allowed_senders: Sequence[str] = (),
        allow_approvals: bool = True,
        read_only_mode: bool = False,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        allow_http_for_tests: bool = False,
    ) -> tuple[dict[str, Any], str]:
        norm_channel = normalize_gateway_channel(channel)
        clean_reply_url = ""
        masked_reply = ""
        if str(reply_webhook_url or "").strip():
            clean_reply_url = validate_notify_webhook_url(
                reply_webhook_url,
                allow_http_for_tests=allow_http_for_tests,
            )
            masked_reply = mask_webhook_url(clean_reply_url)

        clean_api_base = ""
        if str(api_base_url or "").strip():
            clean_api_base = validate_notify_webhook_url(
                api_base_url,
                allow_http_for_tests=allow_http_for_tests,
            ).rstrip("/")

        clean_agent_id = str(agent_id or "").strip()
        if norm_channel == "wecom" and clean_agent_id and not clean_agent_id.isdigit():
            raise ValueError("企业微信应用 AgentId 必须为纯数字")

        plain_signing = str(signing_secret or "").strip() or secrets.token_urlsafe(24)
        binding_id = f"imb_{uuid.uuid4().hex[:16]}"
        clean_senders = sorted({str(s).strip() for s in (allowed_senders or ()) if str(s).strip()})[:100]
        now = time.time()

        secret_dict = {
            "signing_secret": plain_signing,
            "encoding_aes_key": str(encoding_aes_key or "").strip(),
            "encrypt_key": str(encrypt_key or "").strip(),
            "receive_id": str(receive_id or "").strip(),
            "app_id": str(app_id or "").strip(),
            "app_secret": str(app_secret or "").strip(),
            "agent_id": clean_agent_id,
            "api_base_url": clean_api_base,
            "reply_webhook_url": clean_reply_url,
            "reply_secret": str(reply_secret or "").strip(),
        }
        openapi_summary = summarize_openapi_credentials(norm_channel, secret_dict)

        key_id, ciphertext = self._keyring().seal_json(
            self._scope(issuer, tenant_id, owner_subject),
            visibility="personal",
            record_kind="im_gateway_binding",
            record_id=binding_id,
            secret_dict=secret_dict,
        )

        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_im_bindings (
                    binding_id, bot_id, channel, name, enabled,
                    reply_webhook_masked, openapi_summary, secrets_key_id, secrets_ciphertext,
                    allowed_senders_json, allow_approvals, read_only_mode,
                    issuer, tenant_id, owner_subject, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    binding_id,
                    str(bot_id),
                    norm_channel,
                    str(name or f"{norm_channel}-gateway").strip()[:120],
                    masked_reply,
                    openapi_summary,
                    key_id,
                    ciphertext,
                    json.dumps(clean_senders, ensure_ascii=False),
                    1 if allow_approvals else 0,
                    1 if read_only_mode else 0,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_im_bindings WHERE binding_id = ?",
                (binding_id,),
            ).fetchone()
            return _decode_binding_row(saved), plain_signing
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_binding(
        self,
        binding_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            clauses = ["binding_id = ?"]
            params: list[Any] = [str(binding_id)]
            if issuer is not None:
                clauses.append("issuer = ?")
                params.append(str(issuer or ""))
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                params.append(str(tenant_id or ""))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_im_bindings WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_binding_row(row) if row is not None else None
        finally:
            conn.close()

    def get_binding_secrets(self, binding_id: str) -> dict[str, str]:
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT issuer, tenant_id, owner_subject, secrets_key_id, secrets_ciphertext
                FROM agent_im_bindings
                WHERE binding_id = ?
                LIMIT 1
                """,
                (str(binding_id),),
            ).fetchone()
            if row is None or not row["secrets_ciphertext"]:
                return {
                    "signing_secret": "",
                    "encoding_aes_key": "",
                    "encrypt_key": "",
                    "receive_id": "",
                    "app_id": "",
                    "app_secret": "",
                    "agent_id": "",
                    "api_base_url": "",
                    "reply_webhook_url": "",
                    "reply_secret": "",
                }
            unsealed = self._keyring().unseal_json(
                self._scope(row["issuer"], row["tenant_id"], row["owner_subject"]),
                visibility="personal",
                record_kind="im_gateway_binding",
                record_id=str(binding_id),
                key_id=str(row["secrets_key_id"] or ""),
                ciphertext=row["secrets_ciphertext"],
            )
            return {
                "signing_secret": str(unsealed.get("signing_secret") or ""),
                "encoding_aes_key": str(unsealed.get("encoding_aes_key") or ""),
                "encrypt_key": str(unsealed.get("encrypt_key") or ""),
                "receive_id": str(unsealed.get("receive_id") or ""),
                "app_id": str(unsealed.get("app_id") or ""),
                "app_secret": str(unsealed.get("app_secret") or ""),
                "agent_id": str(unsealed.get("agent_id") or ""),
                "api_base_url": str(unsealed.get("api_base_url") or ""),
                "reply_webhook_url": str(unsealed.get("reply_webhook_url") or ""),
                "reply_secret": str(unsealed.get("reply_secret") or ""),
            }
        finally:
            conn.close()

    def list_bindings(
        self,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            clauses = ["issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(issuer or ""), str(tenant_id or "")]
            if bot_id:
                clauses.append("bot_id = ?")
                params.append(str(bot_id))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            params.append(max(1, min(int(limit or 100), 200)))
            rows = conn.execute(
                f"SELECT * FROM agent_im_bindings WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_binding_row(row) for row in rows]
        finally:
            conn.close()

    def update_binding(
        self,
        binding_id: str,
        *,
        enabled: bool | None = None,
        name: str | None = None,
        encoding_aes_key: str | None = None,
        encrypt_key: str | None = None,
        receive_id: str | None = None,
        app_id: str | None = None,
        app_secret: str | None = None,
        agent_id: str | None = None,
        api_base_url: str | None = None,
        reply_webhook_url: str | None = None,
        reply_secret: str | None = None,
        allowed_senders: Sequence[str] | None = None,
        allow_approvals: bool | None = None,
        read_only_mode: bool | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        allow_http_for_tests: bool = False,
    ) -> dict[str, Any] | None:
        existing = self.get_binding(
            binding_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if existing is None:
            return None

        secrets_cfg = self.get_binding_secrets(binding_id)
        reseal = False
        next_masked = existing["reply_webhook_masked"]
        if encoding_aes_key is not None:
            secrets_cfg["encoding_aes_key"] = str(encoding_aes_key).strip()
            reseal = True
        if encrypt_key is not None:
            secrets_cfg["encrypt_key"] = str(encrypt_key).strip()
            reseal = True
        if receive_id is not None:
            secrets_cfg["receive_id"] = str(receive_id).strip()
            reseal = True
        if app_id is not None:
            secrets_cfg["app_id"] = str(app_id).strip()
            reseal = True
        if app_secret is not None:
            secrets_cfg["app_secret"] = str(app_secret).strip()
            reseal = True
        if agent_id is not None:
            clean_agent_id = str(agent_id).strip()
            if existing["channel"] == "wecom" and clean_agent_id and not clean_agent_id.isdigit():
                raise ValueError("企业微信应用 AgentId 必须为纯数字")
            secrets_cfg["agent_id"] = clean_agent_id
            reseal = True
        if api_base_url is not None:
            if str(api_base_url).strip():
                secrets_cfg["api_base_url"] = validate_notify_webhook_url(
                    api_base_url,
                    allow_http_for_tests=allow_http_for_tests,
                ).rstrip("/")
            else:
                secrets_cfg["api_base_url"] = ""
            reseal = True
        if reply_webhook_url is not None:
            if str(reply_webhook_url).strip():
                clean_url = validate_notify_webhook_url(
                    reply_webhook_url,
                    allow_http_for_tests=allow_http_for_tests,
                )
                secrets_cfg["reply_webhook_url"] = clean_url
                next_masked = mask_webhook_url(clean_url)
            else:
                secrets_cfg["reply_webhook_url"] = ""
                next_masked = ""
            reseal = True
        if reply_secret is not None:
            secrets_cfg["reply_secret"] = str(reply_secret).strip()
            reseal = True

        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        if enabled is not None:
            updates.append("enabled = ?")
            params.append(1 if enabled else 0)
        if name is not None:
            updates.append("name = ?")
            params.append(str(name).strip()[:120])
        if allowed_senders is not None:
            clean_senders = sorted({str(s).strip() for s in allowed_senders if str(s).strip()})[:100]
            updates.append("allowed_senders_json = ?")
            params.append(json.dumps(clean_senders, ensure_ascii=False))
        if allow_approvals is not None:
            updates.append("allow_approvals = ?")
            params.append(1 if allow_approvals else 0)
        if read_only_mode is not None:
            updates.append("read_only_mode = ?")
            params.append(1 if read_only_mode else 0)
        if reseal:
            openapi_summary = summarize_openapi_credentials(existing["channel"], secrets_cfg)
            key_id, ciphertext = self._keyring().seal_json(
                self._scope(existing["issuer"], existing["tenant_id"], existing["owner_subject"]),
                visibility="personal",
                record_kind="im_gateway_binding",
                record_id=binding_id,
                secret_dict=secrets_cfg,
            )
            updates.extend([
                "reply_webhook_masked = ?",
                "openapi_summary = ?",
                "secrets_key_id = ?",
                "secrets_ciphertext = ?",
            ])
            params.extend([next_masked, openapi_summary, key_id, ciphertext])

        params.append(str(binding_id))
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            conn.execute(
                f"UPDATE agent_im_bindings SET {', '.join(updates)} WHERE binding_id = ?",
                tuple(params),
            )
            commit_if_needed(conn)
            row = conn.execute(
                "SELECT * FROM agent_im_bindings WHERE binding_id = ?",
                (str(binding_id),),
            ).fetchone()
            return _decode_binding_row(row) if row is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def delete_binding(
        self,
        binding_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> bool:
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            clauses = ["binding_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(binding_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            cur = conn.execute(
                f"DELETE FROM agent_im_bindings WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def claim_event(
        self,
        *,
        binding_id: str,
        bot_id: str,
        channel: str,
        event_id: str,
        chat_id: str,
        sender_id: str,
        kind: str,
        inbound_preview: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> bool:
        """Atomically claim an inbound IM event ID; returns False on duplicate retry."""
        event_key = f"{binding_id}:{event_id}"
        now = time.time()
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_im_events (
                    event_key, binding_id, bot_id, channel, external_event_id,
                    chat_id, sender_id, kind, status, inbound_preview,
                    issuer, tenant_id, owner_subject, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'accepted', ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_key,
                    str(binding_id),
                    str(bot_id),
                    str(channel),
                    str(event_id)[:160],
                    str(chat_id or "")[:160],
                    str(sender_id or "")[:160],
                    str(kind or "chat")[:32],
                    redact_secrets(str(inbound_preview or ""))[:500],
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            return True
        except sqlite3.IntegrityError:
            rollback_if_needed(conn)
            return False
        except Exception as exc:
            rollback_if_needed(conn)
            if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
                return False
            raise
        finally:
            conn.close()

    def finish_event(
        self,
        binding_id: str,
        event_id: str,
        *,
        status: str,
        reply_preview: str = "",
        error_message: str = "",
    ) -> None:
        event_key = f"{binding_id}:{event_id}"
        now = time.time()
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            conn.execute(
                """
                UPDATE agent_im_events
                SET status = ?, reply_preview = ?, error_message = ?, updated_at = ?
                WHERE event_key = ?
                """,
                (
                    str(status or "completed")[:32],
                    redact_secrets(str(reply_preview or ""))[:500],
                    redact_secrets(str(error_message or ""))[:500],
                    now,
                    event_key,
                ),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_events(
        self,
        binding_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            clauses = ["binding_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(binding_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            params.append(max(1, min(int(limit or 50), 200)))
            rows = conn.execute(
                f"SELECT * FROM agent_im_events WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_event_row(row) for row in rows]
        finally:
            conn.close()

    def prune_old(self, max_age_seconds: float = 30 * 86400) -> int:
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_im_gateway_schema(self.db_path)
        try:
            cur = conn.execute(
                "DELETE FROM agent_im_events WHERE created_at < ?",
                (cutoff,),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


def dispatch_im_inbound_event(
    *,
    binding: Mapping[str, Any],
    secrets_cfg: Mapping[str, str],
    event: ImInboundEvent,
    store: ImGatewayStore,
    bot_manager: Any,
    engine: Any,
    run_manager: Any,
    send_fn: Callable[..., dict[str, Any]] | None = None,
    openapi_send_fn: Callable[..., dict[str, Any]] | None = None,
    run_sync: bool = False,
) -> dict[str, Any]:
    """Handle one verified inbound IM event (challenge, approval callback, or chat turn)."""
    if event.kind == "challenge":
        return {"ok": True, "kind": "challenge", "challenge": event.challenge}

    allowed_senders = [str(s) for s in (binding.get("allowed_senders") or []) if str(s).strip()]
    if allowed_senders and event.sender_id not in allowed_senders:
        raise PermissionError("发送者不在该 IM 通道白名单中")

    binding_id = str(binding["binding_id"])
    bot_id = str(binding["bot_id"])
    channel = str(binding["channel"])
    issuer = str(binding.get("issuer") or "")
    tenant_id = str(binding.get("tenant_id") or "")
    owner_subject = str(binding.get("owner_subject") or "local")

    claimed = store.claim_event(
        binding_id=binding_id,
        bot_id=bot_id,
        channel=channel,
        event_id=event.event_id,
        chat_id=event.chat_id,
        sender_id=event.sender_id,
        kind=event.kind,
        inbound_preview=event.text or f"{event.approval_decision}:{event.approval_id}",
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
    )
    if not claimed:
        return {
            "ok": True,
            "accepted": True,
            "duplicate": True,
            "event_id": event.event_id,
        }

    reply_url = str(secrets_cfg.get("reply_webhook_url") or "").strip()
    reply_secret = str(secrets_cfg.get("reply_secret") or "").strip()
    notifier = send_fn or send_im_notification
    use_openapi = (openapi_send_fn is not None) or (
        send_fn is None and has_openapi_credentials(channel, secrets_cfg)
    )

    def _send_reply(title: str, body: str) -> None:
        if use_openapi:
            sender = openapi_send_fn or send_im_openapi_reply
            try:
                sender(
                    channel,
                    secrets_cfg,
                    sender_id=event.sender_id,
                    chat_id=event.chat_id,
                    chat_type=event.chat_type,
                    message_id=event.message_id,
                    title=title,
                    content=body,
                )
                return
            except Exception as exc:
                logger.warning(
                    "IM OpenAPI reply failed for binding %s: %s",
                    binding_id,
                    redact_secrets(str(exc)),
                )
                if not reply_url:
                    return
        if not reply_url:
            return
        try:
            notifier(
                channel,
                reply_url,
                title=title,
                content=body,
                secret=reply_secret,
            )
        except Exception as exc:
            logger.warning("IM reply failed for binding %s: %s", binding_id, redact_secrets(str(exc)))

    if event.kind == "approval":
        if not bool(binding.get("allow_approvals", True)):
            store.finish_event(
                binding_id, event.event_id, status="rejected", error_message="通道未开启审批回调"
            )
            raise PermissionError("该 IM 通道未开启审批回调")

        mode = "inline"
        ok = bool(
            run_manager.resolve_approval(
                bot_id,
                event.approval_id,
                event.approval_decision,
                owner_subject,
                issuer,
                tenant_id,
            )
        )
        if not ok:
            from .checkpoint_store import StepCheckpointStore

            mode = "checkpoint"
            outcome, claimed = StepCheckpointStore(store.db_path).resolve_hitl_atomic(
                event.approval_id,
                bot_id=bot_id,
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
                decision=event.approval_decision,
                decided_by=owner_subject,
            )
            if outcome != "decided":
                store.finish_event(
                    binding_id,
                    event.event_id,
                    status="rejected",
                    error_message=f"审批回调未生效: {outcome}",
                )
                return {
                    "ok": False,
                    "accepted": True,
                    "kind": "approval",
                    "outcome": outcome,
                    "approval_id": event.approval_id,
                }
            if claimed is not None:
                run_manager.resume_checkpoint_run(
                    claimed,
                    engine,
                    bot_manager,
                    user_id=owner_subject,
                    is_admin=False,
                    is_operator=True,
                    issuer=issuer,
                    tenant_id=tenant_id,
                )

        confirm_text = (
            f"审批单 `{event.approval_id}` 已处理：**{event.approval_decision}**（模式：{mode}）"
        )
        _send_reply("审批回调已处理", confirm_text)
        store.finish_event(
            binding_id,
            event.event_id,
            status="completed",
            reply_preview=confirm_text,
        )
        return {
            "ok": True,
            "accepted": True,
            "kind": "approval",
            "mode": mode,
            "decision": event.approval_decision,
            "approval_id": event.approval_id,
        }

    prompt = str(event.text or "").strip()
    if not prompt:
        store.finish_event(binding_id, event.event_id, status="skipped", reply_preview="")
        return {"ok": True, "accepted": True, "kind": "chat", "status": "skipped"}

    def _execute_chat() -> str:
        session_key = f"im:{binding_id}:{event.chat_id or event.sender_id or 'default'}"
        scope_tok = runtime_auth_scope.set(
            AuthScope(issuer=issuer, tenant_id=tenant_id, subject=owner_subject)
        )
        user_tok = runtime_user_id.set(owner_subject)
        try:
            with command_lane_scheduler.acquire(
                LANE_INTERACTIVE,
                session_key=session_key,
                timeout_seconds=120.0,
            ):
                chunks: list[str] = []
                final_msg = ""
                for ev in engine.run_agent_stream(
                    bot_id,
                    prompt,
                    read_only_mode=bool(binding.get("read_only_mode")),
                ):
                    if not isinstance(ev, Mapping):
                        continue
                    etype = str(ev.get("event") or "")
                    data = ev.get("data") if isinstance(ev.get("data"), Mapping) else {}
                    if etype == "chunk" and data.get("delta"):
                        chunks.append(str(data["delta"]))
                    elif etype == "message" and data.get("content"):
                        final_msg = str(data["content"])
                    elif etype == "done" and data.get("final_answer") and not final_msg:
                        final_msg = str(data["final_answer"])
                reply_text = redact_secrets((final_msg or "".join(chunks)).strip() or "任务已处理。")
                _send_reply(f"{binding.get('name') or channel} 回复", reply_text)
                store.finish_event(
                    binding_id,
                    event.event_id,
                    status="completed",
                    reply_preview=reply_text,
                )
                return reply_text
        except Exception as exc:
            logger.warning("IM chat execution failed for binding %s: %s", binding_id, exc)
            store.finish_event(
                binding_id,
                event.event_id,
                status="failed",
                error_message=str(exc),
            )
            _send_reply("处理异常", f"处理消息时发生异常：{redact_secrets(str(exc))[:300]}")
            raise
        finally:
            runtime_user_id.reset(user_tok)
            runtime_auth_scope.reset(scope_tok)

    if run_sync:
        reply_text = _execute_chat()
        return {
            "ok": True,
            "accepted": True,
            "kind": "chat",
            "status": "completed",
            "event_id": event.event_id,
            "reply": reply_text,
        }

    thread = threading.Thread(
        target=_execute_chat,
        daemon=True,
        name=f"ImGateway-{binding_id}",
    )
    thread.start()
    return {
        "ok": True,
        "accepted": True,
        "kind": "chat",
        "status": "queued",
        "event_id": event.event_id,
    }


__all__ = [
    "IM_GATEWAY_SCHEMA_SQL",
    "ImGatewayStore",
    "ImInboundEvent",
    "ImWebhookRateLimiter",
    "MAX_IM_WEBHOOK_BODY_BYTES",
    "REPLAY_WINDOW_SECONDS",
    "SUPPORTED_IM_GATEWAY_CHANNELS",
    "decrypt_feishu_payload",
    "decrypt_wecom_payload",
    "dispatch_im_inbound_event",
    "encrypt_feishu_payload",
    "encrypt_wecom_payload",
    "im_webhook_rate_limiter",
    "normalize_gateway_channel",
    "parse_im_inbound_event",
    "parse_wecom_xml",
    "reset_im_gateway_schema_cache",
    "verify_im_request",
]
