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
from contextlib import suppress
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
    MAX_IM_ATTACHMENT_BYTES,
    download_im_attachment,
    has_attachment_download_credentials,
    has_openapi_credentials,
    send_im_openapi_reply,
    summarize_openapi_credentials,
)
from .secret_redaction import redact_secrets

logger = logging.getLogger("tim.agent.im_gateway")

SUPPORTED_IM_GATEWAY_CHANNELS: tuple[str, ...] = ("wecom", "feishu", "dingtalk")
MAX_IM_WEBHOOK_BODY_BYTES = 128 * 1024
REPLAY_WINDOW_SECONDS = 300.0
MAX_IM_INBOUND_ATTACHMENTS = 5
DEFAULT_PROGRESS_NOTIFY_SECONDS = 25
MAX_PROGRESS_NOTIFY_SECONDS = 600
MAX_IM_PROGRESS_UPDATES = 6
MAX_AGENT_FILES_PER_BOT = 1000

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
    progress_notify_seconds INTEGER NOT NULL DEFAULT 25,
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
                try:
                    connection.execute(
                        "ALTER TABLE agent_im_bindings ADD COLUMN progress_notify_seconds INTEGER NOT NULL DEFAULT 25"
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
class ImInboundAttachment:
    channel: str
    kind: str
    file_name: str = ""
    mime_type: str = ""
    media_id: str = ""
    file_key: str = ""
    download_code: str = ""
    robot_code: str = ""
    source_url: str = ""
    message_id: str = ""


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
    attachments: tuple[ImInboundAttachment, ...] = ()


def _normalize_progress_notify_seconds(value: int | None) -> int:
    if value is None:
        return DEFAULT_PROGRESS_NOTIFY_SECONDS
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("进度播报间隔必须是整数秒") from exc
    if parsed < 0 or parsed > MAX_PROGRESS_NOTIFY_SECONDS:
        raise ValueError(f"进度播报间隔必须在 0 到 {MAX_PROGRESS_NOTIFY_SECONDS} 秒之间（0 表示关闭）")
    return parsed


def _parse_generic_attachments(
    raw_items: Any,
    *,
    channel: str,
    message_id: str = "",
    robot_code: str = "",
) -> list[ImInboundAttachment]:
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return []
    out: list[ImInboundAttachment] = []
    for item in raw_items:
        if len(out) >= MAX_IM_INBOUND_ATTACHMENTS:
            break
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or item.get("type") or "file").strip().lower() or "file"
        if kind == "picture":
            kind = "image"
        att = ImInboundAttachment(
            channel=channel,
            kind=kind,
            file_name=str(item.get("file_name") or item.get("fileName") or item.get("name") or "").strip(),
            mime_type=str(item.get("mime_type") or item.get("content_type") or "").strip(),
            media_id=str(item.get("media_id") or item.get("mediaId") or "").strip(),
            file_key=str(item.get("file_key") or item.get("image_key") or "").strip(),
            download_code=str(item.get("download_code") or item.get("downloadCode") or "").strip(),
            robot_code=str(item.get("robot_code") or item.get("robotCode") or robot_code or "").strip(),
            source_url=str(item.get("source_url") or item.get("url") or item.get("pic_url") or "").strip(),
            message_id=str(item.get("message_id") or message_id or "").strip(),
        )
        if att.media_id or att.file_key or att.download_code or att.source_url:
            out.append(att)
    return out


def _extract_feishu_post_text_and_images(
    content_obj: Mapping[str, Any],
    *,
    message_id: str,
) -> tuple[str, list[ImInboundAttachment]]:
    post_body: Mapping[str, Any] | None = None
    if isinstance(content_obj.get("content"), list):
        post_body = content_obj
    else:
        for lang_key in ("zh_cn", "en_us", "ja_jp"):
            candidate = content_obj.get(lang_key)
            if isinstance(candidate, Mapping):
                post_body = candidate
                break
        if post_body is None:
            for val in content_obj.values():
                if isinstance(val, Mapping) and isinstance(val.get("content"), list):
                    post_body = val
                    break
    if post_body is None:
        return "", []
    text_parts: list[str] = []
    title = str(post_body.get("title") or "").strip()
    if title:
        text_parts.append(title)
    images: list[ImInboundAttachment] = []
    rows = post_body.get("content")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list):
                continue
            line_chunks: list[str] = []
            for elem in row:
                if not isinstance(elem, Mapping):
                    continue
                tag = str(elem.get("tag") or "").strip().lower()
                if tag in {"text", "a"} and elem.get("text"):
                    line_chunks.append(str(elem["text"]))
                elif tag == "img" and elem.get("image_key") and len(images) < MAX_IM_INBOUND_ATTACHMENTS:
                    images.append(
                        ImInboundAttachment(
                            channel="feishu",
                            kind="image",
                            file_key=str(elem["image_key"]).strip(),
                            message_id=message_id,
                        )
                    )
            line = "".join(line_chunks).strip()
            if line:
                text_parts.append(line)
    return "\n".join(text_parts).strip(), images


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
        msg_type = str(msg.get("message_type") or msg.get("msg_type") or "text").strip().lower()
        message_id = str(msg.get("message_id") or "")
        text = ""
        attachments: list[ImInboundAttachment] = []
        content_obj: Mapping[str, Any] = {}
        if isinstance(raw_content, str) and raw_content.strip():
            try:
                parsed_content = json.loads(raw_content)
                if isinstance(parsed_content, Mapping):
                    content_obj = parsed_content
                else:
                    text = raw_content
            except ValueError:
                text = raw_content
        elif isinstance(raw_content, Mapping):
            content_obj = raw_content

        if msg_type == "image":
            img_key = str(content_obj.get("image_key") or "").strip()
            if img_key:
                attachments.append(
                    ImInboundAttachment(
                        channel=norm_channel,
                        kind="image",
                        file_key=img_key,
                        file_name=str(content_obj.get("file_name") or "").strip(),
                        message_id=message_id,
                    )
                )
        elif msg_type in {"file", "media", "audio"}:
            f_key = str(content_obj.get("file_key") or content_obj.get("image_key") or "").strip()
            if f_key:
                attachments.append(
                    ImInboundAttachment(
                        channel=norm_channel,
                        kind="file" if msg_type == "file" else msg_type,
                        file_key=f_key,
                        file_name=str(content_obj.get("file_name") or "").strip(),
                        message_id=message_id,
                    )
                )
        elif msg_type == "post" and content_obj:
            post_text, post_images = _extract_feishu_post_text_and_images(
                content_obj,
                message_id=message_id,
            )
            text = post_text
            attachments.extend(post_images)
        elif content_obj:
            text = str(content_obj.get("text") or "")

        if len(attachments) < MAX_IM_INBOUND_ATTACHMENTS and body.get("attachments"):
            attachments.extend(
                _parse_generic_attachments(
                    body.get("attachments"),
                    channel=norm_channel,
                    message_id=message_id,
                )
            )
        attachments = attachments[:MAX_IM_INBOUND_ATTACHMENTS]

        text = _strip_mentions(text)
        event_id = str(
            header.get("event_id")
            or message_id
            or _synth_event_id(
                norm_channel,
                chat_id,
                sender_id,
                text or ",".join(a.file_key or a.file_name for a in attachments),
            )
        )
        chat_type = str(msg.get("chat_type") or "")
        appr_cmd = _parse_approval_command(text) if not attachments else None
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
            attachments=tuple(attachments),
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

        msg_type = str(body.get("msgtype") or "text").strip().lower()
        content_obj = body.get("content") if isinstance(body.get("content"), Mapping) else {}
        text_obj = body.get("text") if isinstance(body.get("text"), Mapping) else {}
        robot_code = str(body.get("robotCode") or content_obj.get("robotCode") or "").strip()
        msg_id = str(body.get("msgId") or "")
        text = ""
        attachments = []

        if msg_type in {"picture", "image"}:
            dl_code = str(content_obj.get("downloadCode") or body.get("downloadCode") or "").strip()
            if dl_code:
                attachments.append(
                    ImInboundAttachment(
                        channel=norm_channel,
                        kind="image",
                        file_name=str(content_obj.get("fileName") or "").strip(),
                        download_code=dl_code,
                        robot_code=robot_code,
                        message_id=msg_id,
                    )
                )
        elif msg_type == "file":
            dl_code = str(content_obj.get("downloadCode") or body.get("downloadCode") or "").strip()
            if dl_code:
                attachments.append(
                    ImInboundAttachment(
                        channel=norm_channel,
                        kind="file",
                        file_name=str(content_obj.get("fileName") or "").strip(),
                        download_code=dl_code,
                        robot_code=robot_code,
                        message_id=msg_id,
                    )
                )
        elif msg_type == "richtext":
            rich_items = content_obj.get("richText")
            rich_texts: list[str] = []
            if isinstance(rich_items, list):
                for item in rich_items:
                    if not isinstance(item, Mapping):
                        continue
                    if item.get("text"):
                        rich_texts.append(str(item["text"]))
                    dl_code = str(item.get("downloadCode") or "").strip()
                    if dl_code and len(attachments) < MAX_IM_INBOUND_ATTACHMENTS:
                        attachments.append(
                            ImInboundAttachment(
                                channel=norm_channel,
                                kind="image",
                                file_name=str(item.get("fileName") or "").strip(),
                                download_code=dl_code,
                                robot_code=robot_code,
                                message_id=msg_id,
                            )
                        )
            text = "\n".join(t.strip() for t in rich_texts if t.strip())
        else:
            raw_content = body.get("content")
            text = str(
                text_obj.get("content")
                or (raw_content if isinstance(raw_content, str) else "")
                or ""
            )

        if len(attachments) < MAX_IM_INBOUND_ATTACHMENTS and body.get("attachments"):
            attachments.extend(
                _parse_generic_attachments(
                    body.get("attachments"),
                    channel=norm_channel,
                    message_id=msg_id,
                    robot_code=robot_code,
                )
            )
        attachments = attachments[:MAX_IM_INBOUND_ATTACHMENTS]

        text = _strip_mentions(text)
        sender_id = str(body.get("senderStaffId") or body.get("senderId") or "")
        sender_name = str(body.get("senderNick") or sender_id)
        chat_id = str(body.get("conversationId") or "")
        event_id = str(
            msg_id
            or _synth_event_id(
                norm_channel,
                chat_id,
                sender_id,
                text or ",".join(a.download_code or a.file_name for a in attachments),
            )
        )
        appr_cmd = _parse_approval_command(text) if not attachments else None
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
                message_id=msg_id,
            )
        return ImInboundEvent(
            event_id=event_id,
            channel=norm_channel,
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_name,
            kind="chat",
            text=text,
            message_id=msg_id,
            attachments=tuple(attachments),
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

    wecom_msg_type = str(body.get("MsgType") or body.get("msgtype") or "").strip().lower()
    wecom_attachments: list[ImInboundAttachment] = []
    if wecom_msg_type == "image":
        media_id = str(body.get("MediaId") or body.get("media_id") or "").strip()
        pic_url = str(body.get("PicUrl") or body.get("pic_url") or "").strip()
        if media_id or pic_url:
            wecom_attachments.append(
                ImInboundAttachment(
                    channel=norm_channel,
                    kind="image",
                    file_name=str(body.get("FileName") or body.get("file_name") or "").strip(),
                    media_id=media_id,
                    source_url=pic_url,
                    message_id=wecom_msg_id,
                )
            )
    elif wecom_msg_type == "file":
        media_id = str(body.get("MediaId") or body.get("media_id") or "").strip()
        file_url = str(body.get("FileUrl") or body.get("file_url") or "").strip()
        if media_id or file_url:
            wecom_attachments.append(
                ImInboundAttachment(
                    channel=norm_channel,
                    kind="file",
                    file_name=str(
                        body.get("FileName")
                        or body.get("file_name")
                        or body.get("Title")
                        or body.get("title")
                        or ""
                    ).strip(),
                    media_id=media_id,
                    source_url=file_url,
                    message_id=wecom_msg_id,
                )
            )
    if len(wecom_attachments) < MAX_IM_INBOUND_ATTACHMENTS and body.get("attachments"):
        wecom_attachments.extend(
            _parse_generic_attachments(
                body.get("attachments"),
                channel=norm_channel,
                message_id=wecom_msg_id,
            )
        )
    wecom_attachments = wecom_attachments[:MAX_IM_INBOUND_ATTACHMENTS]

    text_obj = body.get("text") if isinstance(body.get("text"), Mapping) else {}
    text = _strip_mentions(
        str(text_obj.get("content") or body.get("content") or body.get("Content") or "")
    )
    event_id = str(
        body.get("msgid")
        or body.get("MsgId")
        or body.get("event_id")
        or _synth_event_id(
            norm_channel,
            chat_id,
            sender_id,
            text or ",".join(a.media_id or a.file_name or a.source_url for a in wecom_attachments),
        )
    )
    appr_cmd = _parse_approval_command(text) if not wecom_attachments else None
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
        attachments=tuple(wecom_attachments),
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
    try:
        raw_progress = row["progress_notify_seconds"]
        progress_notify_seconds = (
            DEFAULT_PROGRESS_NOTIFY_SECONDS if raw_progress is None else max(0, int(raw_progress))
        )
    except (KeyError, IndexError, TypeError, ValueError):
        progress_notify_seconds = DEFAULT_PROGRESS_NOTIFY_SECONDS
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
        "progress_notify_seconds": progress_notify_seconds,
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
        progress_notify_seconds: int | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        allow_http_for_tests: bool = False,
    ) -> tuple[dict[str, Any], str]:
        norm_channel = normalize_gateway_channel(channel)
        eff_progress_seconds = _normalize_progress_notify_seconds(progress_notify_seconds)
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
                    progress_notify_seconds,
                    issuer, tenant_id, owner_subject, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    eff_progress_seconds,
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
        progress_notify_seconds: int | None = None,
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
        if progress_notify_seconds is not None:
            updates.append("progress_notify_seconds = ?")
            params.append(_normalize_progress_notify_seconds(progress_notify_seconds))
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


def _safe_attachment_filename(raw_name: str, *, fallback_kind: str = "file") -> str:
    base = os.path.basename(str(raw_name or "").strip())
    if not base:
        base = "attachment.png" if fallback_kind == "image" else "attachment.bin"
    cleaned = re.sub(r"[^\w\.\-\u4e00-\u9fa5]", "_", base)
    return cleaned[:120] or "attachment.bin"


def ingest_im_attachments_to_workspace(
    *,
    bot_id: str,
    attachments: Sequence[ImInboundAttachment],
    secrets_cfg: Mapping[str, str],
    bot_manager: Any,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    download_fn: Callable[..., dict[str, Any]] | None = None,
    allow_http_for_tests: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Download inbound IM attachments safely and persist them into bot uploads + workspace/inputs."""
    from .file_parser import parse_file_summary

    items = list(attachments or ())[:MAX_IM_INBOUND_ATTACHMENTS]
    if not items:
        return [], []

    downloader = download_fn or download_im_attachment
    ingested: list[dict[str, Any]] = []
    failed_notices: list[str] = []

    bot = None
    with suppress(Exception):
        bot = bot_manager.get_bot(bot_id)

    for idx, att in enumerate(items, start=1):
        label = att.file_name or att.file_key or att.media_id or att.download_code or f"附件{idx}"
        try:
            if download_fn is None and att.channel in {"feishu", "dingtalk"} and not has_attachment_download_credentials(att.channel, secrets_cfg):
                raise ValueError("绑定未配置应用 AppID/AppSecret，无法拉取入站附件")
            downloaded = downloader(
                att.channel,
                secrets_cfg,
                kind=att.kind,
                file_name=att.file_name,
                media_id=att.media_id,
                file_key=att.file_key,
                download_code=att.download_code,
                robot_code=att.robot_code,
                message_id=att.message_id,
                source_url=att.source_url,
                max_bytes=MAX_IM_ATTACHMENT_BYTES,
                allow_http_for_tests=allow_http_for_tests,
            )
            content = downloaded.get("content")
            if not isinstance(content, (bytes, bytearray)) or len(content) == 0:
                raise ValueError("附件内容为空")
            raw_bytes = bytes(content)
            if len(raw_bytes) > MAX_IM_ATTACHMENT_BYTES:
                raise ValueError("IM 附件超过 20 MiB 限制")
            safe_name = _safe_attachment_filename(
                str(downloaded.get("file_name") or att.file_name or ""),
                fallback_kind=att.kind,
            )
            content_type = str(downloaded.get("content_type") or att.mime_type or "").strip() or None
        except Exception as exc:
            reason = redact_secrets(str(exc))[:180]
            logger.warning("IM attachment download failed for bot=%s label=%s: %s", bot_id, label, reason)
            failed_notices.append(f"{label}（{reason}）")
            continue

        file_id = f"f_{int(time.time() * 1000)}_{uuid.uuid4().hex[:12]}"
        saved_name = f"{file_id}_{safe_name}"
        runtime_dir = bot_manager._runtime_dir(bot_id)
        uploads_dir = os.path.join(runtime_dir, "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        saved_path = os.path.abspath(os.path.join(uploads_dir, saved_name))

        metadata_store = getattr(bot_manager, "metadata_store", None)
        bot_scope: dict[str, Any] = {}
        reserved = False
        if metadata_store is not None and hasattr(bot_manager, "_metadata_scope"):
            with suppress(Exception):
                bot_scope = bot_manager._metadata_scope(bot_id, user_id=owner_subject, bot=bot)
            if hasattr(metadata_store, "reserve_file_slot"):
                reserved = bool(
                    metadata_store.reserve_file_slot(
                        reservation_id=file_id,
                        bot_id=bot_id,
                        max_files=MAX_AGENT_FILES_PER_BOT,
                        **bot_scope,
                    )
                )
                if not reserved:
                    failed_notices.append(f"{safe_name}（智能体文件数量已达上限）")
                    continue

        try:
            with open(saved_path, "wb") as output:
                output.write(raw_bytes)
            parsed = parse_file_summary(saved_path, safe_name)
            if parsed.get("error") == "pdf_page_limit":
                raise ValueError(str(parsed.get("error_detail") or "PDF 页数超过安全上限"))
            content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            if hasattr(bot_manager, "register_bot_file"):
                bot_manager.register_bot_file(
                    bot_id,
                    file_id=file_id,
                    original_name=safe_name,
                    stored_name=saved_name,
                    content_type=content_type,
                    size_bytes=len(raw_bytes),
                    sha256=content_sha256,
                    user_id=owner_subject,
                )
        except Exception as exc:
            with suppress(OSError):
                os.remove(saved_path)
            if reserved and metadata_store is not None and hasattr(metadata_store, "release_file_slot"):
                with suppress(Exception):
                    metadata_store.release_file_slot(file_id, **bot_scope)
            reason = redact_secrets(str(exc))[:180]
            logger.warning("IM attachment ingest failed for bot=%s file=%s: %s", bot_id, safe_name, reason)
            failed_notices.append(f"{safe_name}（{reason}）")
            continue

        ws_meta: dict[str, Any] | None = None
        if hasattr(bot_manager, "get_workspace_dir"):
            try:
                from pathlib import PurePath
                from .agent_workspace import AgentWorkspaceService

                raw_db = getattr(metadata_store, "path", None)
                safe_db = str(raw_db) if isinstance(raw_db, (str, PurePath)) else None
                ws_svc = AgentWorkspaceService(
                    bot_manager.get_workspace_dir(bot_id, user_id=owner_subject),
                    db_path=safe_db,
                    bot_id=bot_id,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                )
                ws_meta = ws_svc.mirror_input_file(safe_name, raw_bytes, file_id=file_id)
            except Exception as exc:
                logger.warning("IM attachment workspace mirror failed for bot=%s file=%s: %s", bot_id, safe_name, exc)

        data_url = None
        if parsed.get("category") == "image" and len(raw_bytes) <= 3 * 1024 * 1024:
            mime = content_type or f"image/{parsed.get('type') or 'png'}"
            b64 = base64.b64encode(raw_bytes).decode("utf-8")
            data_url = f"data:{mime};base64,{b64}"

        file_payload: dict[str, Any] = {
            "id": file_id,
            "name": safe_name,
            "saved_name": saved_name,
            "size": len(raw_bytes),
            "size_formatted": parsed.get("size_formatted", ""),
            "type": parsed.get("type", ""),
            "category": parsed.get("category", "file"),
            "path": saved_path,
            "url": f"/api/agent/bots/{bot_id}/files/{saved_name}",
            "data_url": data_url,
            "summary": parsed.get("summary", ""),
            "preview": parsed.get("preview", ""),
            "meta": parsed.get("meta", {}),
        }
        if ws_meta:
            file_payload["workspace_path"] = ws_meta.get("path")
            file_payload["workspace_uri"] = ws_meta.get("uri")
        ingested.append(file_payload)

    return ingested, failed_notices


def _format_output_files_summary(files: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for item in list(files)[:10]:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or item.get("filename") or item.get("path") or "").strip()
        if not name:
            continue
        size_fmt = str(item.get("size_formatted") or "").strip()
        ws_path = str(item.get("workspace_path") or "").strip()
        meta_parts = [p for p in (size_fmt, ws_path) if p]
        suffix = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
        lines.append(f"- `{name}`{suffix}")
    if not lines:
        return ""
    return "### 生成文件\n" + "\n".join(lines)


def _resolve_effective_im_read_only(
    binding: Mapping[str, Any],
    *,
    db_path: str,
    bot_id: str,
    issuer: str,
    tenant_id: str,
    owner_subject: str,
) -> bool:
    requested = bool(binding.get("read_only_mode"))
    if requested:
        return True
    try:
        from .tenant_governance import resolve_effective_read_only

        lock_state = resolve_effective_read_only(
            db_path=db_path,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            requested_read_only=requested,
        )
        return bool(lock_state.get("effective_read_only"))
    except Exception:
        return requested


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
    attachment_download_fn: Callable[..., dict[str, Any]] | None = None,
    clock: Callable[[], float] = time.monotonic,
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

    attachment_labels = [
        a.file_name or ("图片" if a.kind == "image" else "文件")
        for a in (event.attachments or ())
    ]
    inbound_preview = event.text or f"{event.approval_decision}:{event.approval_id}"
    if event.kind == "chat" and attachment_labels:
        att_tag = f"[附件: {', '.join(attachment_labels[:3])}]"
        inbound_preview = f"{att_tag} {event.text}".strip() if event.text else att_tag

    claimed = store.claim_event(
        binding_id=binding_id,
        bot_id=bot_id,
        channel=channel,
        event_id=event.event_id,
        chat_id=event.chat_id,
        sender_id=event.sender_id,
        kind=event.kind,
        inbound_preview=inbound_preview,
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
    has_attachments = bool(event.attachments)
    if not prompt and not has_attachments:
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
                ingested_attachments: list[dict[str, Any]] = []
                failed_attachments: list[str] = []
                if has_attachments:
                    ingested_attachments, failed_attachments = ingest_im_attachments_to_workspace(
                        bot_id=bot_id,
                        attachments=event.attachments,
                        secrets_cfg=secrets_cfg,
                        bot_manager=bot_manager,
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=owner_subject,
                        download_fn=attachment_download_fn,
                    )
                    if not prompt and not ingested_attachments:
                        fail_msg = "未能下载或解析你发送的附件：" + "；".join(failed_attachments or ["未知错误"])
                        _send_reply("附件处理失败", fail_msg)
                        store.finish_event(
                            binding_id,
                            event.event_id,
                            status="failed",
                            reply_preview=fail_msg,
                            error_message=fail_msg,
                        )
                        return fail_msg

                effective_prompt = prompt or "请查看并分析我发送的附件。"
                effective_read_only = _resolve_effective_im_read_only(
                    binding,
                    db_path=store.db_path,
                    bot_id=bot_id,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                )
                stream_kwargs: dict[str, Any] = {"read_only_mode": effective_read_only}
                if ingested_attachments:
                    stream_kwargs["attachments"] = ingested_attachments

                raw_interval = binding.get("progress_notify_seconds", DEFAULT_PROGRESS_NOTIFY_SECONDS)
                try:
                    progress_interval = max(0, int(DEFAULT_PROGRESS_NOTIFY_SECONDS if raw_interval is None else raw_interval))
                except (TypeError, ValueError):
                    progress_interval = DEFAULT_PROGRESS_NOTIFY_SECONDS
                start_ts = clock()
                last_progress_ts = start_ts
                progress_count = 0
                latest_stage = "正在执行任务…"
                steps_seen = 0

                chunks: list[str] = []
                final_msg = ""
                output_files: list[Mapping[str, Any]] = []
                error_texts: list[str] = []
                notified_approval_ids: set[str] = set()
                waiting_status = ""
                waiting_preview = ""

                for ev in engine.run_agent_stream(
                    bot_id,
                    effective_prompt,
                    **stream_kwargs,
                ):
                    if not isinstance(ev, Mapping):
                        continue
                    etype = str(ev.get("event") or "")
                    data = ev.get("data") if isinstance(ev.get("data"), Mapping) else {}

                    if etype == "chunk" and data.get("delta"):
                        chunks.append(str(data["delta"]))
                    elif etype == "message" and data.get("content"):
                        final_msg = str(data["content"])
                    elif etype == "error" and data.get("error"):
                        error_texts.append(redact_secrets(str(data["error"]))[:300])
                    elif etype == "status":
                        msg_val = str(data.get("message") or data.get("stage") or data.get("status") or "").strip()
                        if msg_val:
                            latest_stage = msg_val[:120]
                    elif etype == "code_start":
                        steps_seen += 1
                        latest_stage = f"正在执行第 {steps_seen} 步脚本/工具操作…"
                    elif etype == "execution_result":
                        if steps_seen == 0:
                            steps_seen += 1
                        latest_stage = f"已完成第 {steps_seen} 步操作，正在继续分析…"
                    elif etype == "orchestration":
                        target_name = str(data.get("target_bot_name") or data.get("target_bot_id") or "").strip()
                        if target_name:
                            latest_stage = f"正在协同「{target_name}」处理子任务…"
                    elif etype == "plan_updated":
                        todos = data.get("todos")
                        if isinstance(todos, list) and todos:
                            done_cnt = sum(
                                1 for t in todos
                                if isinstance(t, Mapping) and str(t.get("status") or "").lower() in {"completed", "done"}
                            )
                            latest_stage = f"任务计划进度：{done_cnt}/{len(todos)}"
                    elif etype == "approval_required":
                        appr_id = str(data.get("approval_id") or data.get("id") or "").strip()
                        if appr_id and appr_id not in notified_approval_ids:
                            notified_approval_ids.add(appr_id)
                            tool_label = str(
                                data.get("tool_name")
                                or data.get("action")
                                or data.get("title")
                                or "敏感操作"
                            ).strip()
                            risk_label = str(data.get("risk_level") or "").strip()
                            risk_line = f"风险等级：{risk_label}\n" if risk_label else ""
                            summary = redact_secrets(str(data.get("description") or data.get("summary") or "")).strip()[:240]
                            summary_line = f"摘要：{summary}\n" if summary else ""
                            appr_body = (
                                f"任务暂停等待审批：**{tool_label}**\n"
                                f"{risk_line}{summary_line}"
                                f"审批单号：`{appr_id}`\n"
                                f"请回复 `/approve {appr_id}`（或 `批准 {appr_id}`）放行，回复 `/reject {appr_id}`（或 `拒绝 {appr_id}`）拒绝。"
                            )
                            _send_reply("等待人工审批", appr_body)
                            waiting_status = "waiting_approval"
                            waiting_preview = appr_body
                    elif etype in {"question_required", "secure_form_required"}:
                        kind_hint = "安全凭据表单" if etype == "secure_form_required" else "补充信息确认"
                        prompt_hint = redact_secrets(str(data.get("title") or data.get("prompt") or "")).strip()[:200]
                        hint_line = f"\n内容：{prompt_hint}" if prompt_hint else ""
                        wait_body = f"任务暂停，等待你在 Web 端完成**{kind_hint}**后继续执行。{hint_line}"
                        _send_reply("等待补充信息", wait_body)
                        if waiting_status != "waiting_approval":
                            waiting_status = "waiting_input"
                            waiting_preview = wait_body
                    elif etype == "suspended":
                        b_kind = str(data.get("boundary_kind") or "").lower()
                        if "approval" in b_kind or data.get("approval_id"):
                            waiting_status = "waiting_approval"
                        elif not waiting_status:
                            waiting_status = "waiting_input"
                    elif etype == "done":
                        if data.get("final_answer") and not final_msg:
                            final_msg = str(data["final_answer"])
                        raw_status = str(data.get("status") or "").lower()
                        if raw_status == "waiting_approval":
                            waiting_status = "waiting_approval"
                        elif raw_status in {"waiting_question", "waiting_input", "waiting_secure_form"} and not waiting_status:
                            waiting_status = "waiting_input"
                        raw_files = data.get("files") or data.get("attachments")
                        if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes)):
                            output_files = [f for f in raw_files if isinstance(f, Mapping)]

                    if (
                        progress_interval > 0
                        and not waiting_status
                        and progress_count < MAX_IM_PROGRESS_UPDATES
                        and etype in {"status", "code_start", "execution_result", "orchestration", "plan_updated"}
                    ):
                        now_mono = clock()
                        if now_mono - last_progress_ts >= progress_interval:
                            elapsed = max(1, int(now_mono - start_ts))
                            progress_count += 1
                            last_progress_ts = now_mono
                            _send_reply(
                                "任务执行进度",
                                f"任务仍在执行中（已耗时约 {elapsed}s）：{latest_stage}",
                            )

                if waiting_status:
                    store.finish_event(
                        binding_id,
                        event.event_id,
                        status=waiting_status,
                        reply_preview=waiting_preview or f"任务已挂起（{waiting_status}）",
                    )
                    return waiting_preview or waiting_status

                if error_texts and not (final_msg or "".join(chunks)).strip():
                    err_reply = "处理消息时发生异常：" + "；".join(error_texts)
                    _send_reply("处理异常", err_reply)
                    store.finish_event(
                        binding_id,
                        event.event_id,
                        status="failed",
                        reply_preview=err_reply,
                        error_message="；".join(error_texts),
                    )
                    return err_reply

                reply_parts: list[str] = []
                if failed_attachments:
                    reply_parts.append(
                        f"> 注意：有 {len(failed_attachments)} 个附件未能处理：{'；'.join(failed_attachments)}"
                    )
                main_body = (final_msg or "".join(chunks)).strip() or "任务已处理。"
                reply_parts.append(main_body)
                files_summary = _format_output_files_summary(output_files)
                if files_summary:
                    reply_parts.append(files_summary)

                reply_text = redact_secrets("\n\n".join(reply_parts))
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
    "DEFAULT_PROGRESS_NOTIFY_SECONDS",
    "IM_GATEWAY_SCHEMA_SQL",
    "ImGatewayStore",
    "ImInboundAttachment",
    "ImInboundEvent",
    "ImWebhookRateLimiter",
    "MAX_IM_INBOUND_ATTACHMENTS",
    "MAX_IM_PROGRESS_UPDATES",
    "MAX_IM_WEBHOOK_BODY_BYTES",
    "MAX_PROGRESS_NOTIFY_SECONDS",
    "REPLAY_WINDOW_SECONDS",
    "SUPPORTED_IM_GATEWAY_CHANNELS",
    "decrypt_feishu_payload",
    "decrypt_wecom_payload",
    "dispatch_im_inbound_event",
    "encrypt_feishu_payload",
    "encrypt_wecom_payload",
    "im_webhook_rate_limiter",
    "ingest_im_attachments_to_workspace",
    "normalize_gateway_channel",
    "parse_im_inbound_event",
    "parse_wecom_xml",
    "reset_im_gateway_schema_cache",
    "verify_im_request",
]
