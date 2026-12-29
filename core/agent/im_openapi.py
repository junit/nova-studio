"""Enterprise IM OpenAPI precise reply helpers for WeCom and Feishu.

Supports:
- Thread-safe ``access_token`` / ``tenant_access_token`` caching with early refresh;
- 1-on-1 DM, group chat, and threaded message replies (WeCom ``message/send`` &
  ``appchat/send``, Feishu ``im/v1/messages`` & ``im/v1/messages/{id}/reply``);
- One-shot token invalidation and retry on expired-token error codes;
- DNS-pinned HTTPS transport via ``_PinnedWebhookTransport`` (SSRF defense).
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, unquote

import httpx2

from .im_notifier import _PinnedWebhookTransport, validate_notify_webhook_url
from .secret_redaction import redact_secrets

DEFAULT_WECOM_API_BASE = "https://qyapi.weixin.qq.com"
DEFAULT_FEISHU_API_BASE = "https://open.feishu.cn"
DEFAULT_DINGTALK_API_BASE = "https://api.dingtalk.com"

WECOM_TOKEN_EXPIRED_CODES = frozenset({40014, 42001})
FEISHU_TOKEN_EXPIRED_CODES = frozenset({99991663, 99991668})
DINGTALK_TOKEN_EXPIRED_CODES = frozenset({"InvalidAuthentication", "invalidAuthentication", "40014"})

MAX_WECOM_MARKDOWN_BYTES = 2000
MAX_FEISHU_CARD_CHARS = 3800
MAX_IM_ATTACHMENT_BYTES = 20 * 1024 * 1024

_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;\r\n]+)", re.IGNORECASE)
_FILENAME_PLAIN_RE = re.compile(r'filename\s*=\s*"?([^";\r\n]+)"?', re.IGNORECASE)


def _truncate_utf8_bytes(
    text: str,
    max_bytes: int,
    suffix: str = "\n...(内容过长已截断)",
) -> str:
    raw = str(text or "")
    if len(raw.encode("utf-8")) <= max_bytes:
        return raw
    suffix_bytes = len(suffix.encode("utf-8"))
    budget = max(0, max_bytes - suffix_bytes)
    out_chars: list[str] = []
    used = 0
    for ch in raw:
        ch_bytes = len(ch.encode("utf-8"))
        if used + ch_bytes > budget:
            break
        out_chars.append(ch)
        used += ch_bytes
    return "".join(out_chars) + suffix


def has_openapi_credentials(channel: str, secrets_cfg: Mapping[str, str]) -> bool:
    clean_ch = str(channel or "").strip().lower()
    if clean_ch == "wecom":
        corp_id = str(secrets_cfg.get("app_id") or secrets_cfg.get("receive_id") or "").strip()
        corp_secret = str(secrets_cfg.get("app_secret") or "").strip()
        agent_id = str(secrets_cfg.get("agent_id") or "").strip()
        return bool(corp_id and corp_secret and agent_id.isdigit())
    if clean_ch == "feishu":
        app_id = str(secrets_cfg.get("app_id") or "").strip()
        app_secret = str(secrets_cfg.get("app_secret") or "").strip()
        return bool(app_id and app_secret)
    return False


def has_attachment_download_credentials(channel: str, secrets_cfg: Mapping[str, str]) -> bool:
    """Whether the binding holds app credentials capable of fetching inbound attachments."""
    clean_ch = str(channel or "").strip().lower()
    if clean_ch in {"wecom", "feishu"}:
        if clean_ch == "wecom":
            corp_id = str(secrets_cfg.get("app_id") or secrets_cfg.get("receive_id") or "").strip()
            corp_secret = str(secrets_cfg.get("app_secret") or "").strip()
            return bool(corp_id and corp_secret)
        return has_openapi_credentials(clean_ch, secrets_cfg)
    if clean_ch == "dingtalk":
        app_id = str(secrets_cfg.get("app_id") or "").strip()
        app_secret = str(secrets_cfg.get("app_secret") or "").strip()
        return bool(app_id and app_secret)
    return False


def summarize_openapi_credentials(channel: str, secrets_cfg: Mapping[str, str]) -> str:
    clean_ch = str(channel or "").strip().lower()
    if not has_openapi_credentials(clean_ch, secrets_cfg):
        return ""
    if clean_ch == "wecom":
        agent_id = str(secrets_cfg.get("agent_id") or "").strip()
        return f"wecom:agent={agent_id}"
    if clean_ch == "feishu":
        app_id = str(secrets_cfg.get("app_id") or "").strip()
        prefix = app_id[:6] if len(app_id) > 6 else app_id[:3]
        return f"feishu:{prefix}***"
    return ""


def _resolve_api_base(
    channel: str,
    raw_base: str,
    *,
    allow_http_for_tests: bool = False,
) -> str:
    clean = str(raw_base or "").strip()
    if not clean:
        if channel == "wecom":
            return DEFAULT_WECOM_API_BASE
        if channel == "dingtalk":
            return DEFAULT_DINGTALK_API_BASE
        return DEFAULT_FEISHU_API_BASE
    validated = validate_notify_webhook_url(clean, allow_http_for_tests=allow_http_for_tests)
    return validated.rstrip("/")


class ImAccessTokenCache:
    """Thread-safe in-memory access token cache with early-expiry buffer."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str, str, str], tuple[str, float]] = {}

    @staticmethod
    def build_key(channel: str, api_base: str, app_id: str, app_secret: str) -> tuple[str, str, str, str]:
        secret_hash = hashlib.sha256(str(app_secret or "").encode("utf-8")).hexdigest()[:16]
        return (str(channel), str(api_base), str(app_id), secret_hash)

    def get(self, key: tuple[str, str, str, str]) -> str | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            token, expires_at = entry
            if time.monotonic() >= expires_at:
                self._entries.pop(key, None)
                return None
            return token

    def set(self, key: tuple[str, str, str, str], token: str, expires_in: float) -> None:
        ttl = max(30.0, float(expires_in or 0.0) - 120.0)
        with self._lock:
            self._entries[key] = (str(token), time.monotonic() + ttl)

    def invalidate(self, key: tuple[str, str, str, str]) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


im_access_token_cache = ImAccessTokenCache()


def _parse_json_response(resp: httpx2.Response, *, context: str) -> dict[str, Any]:
    if resp.status_code >= 400:
        snippet = redact_secrets((resp.text or "")[:240])
        raise RuntimeError(f"{context} 请求失败 (HTTP {resp.status_code}): {snippet}")
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(f"{context} 返回非 JSON 响应") from exc
    if not isinstance(data, Mapping):
        raise RuntimeError(f"{context} 返回结构异常")
    return dict(data)


def _format_wecom_markdown(title: str, content: str) -> str:
    clean_title = redact_secrets(str(title or "").strip())
    clean_body = redact_secrets(str(content or "").strip())
    if clean_title and clean_body:
        combined = f"### {clean_title}\n\n{clean_body}"
    else:
        combined = clean_title or clean_body or "任务已处理。"
    return _truncate_utf8_bytes(combined, MAX_WECOM_MARKDOWN_BYTES)


def _build_feishu_card(title: str, content: str) -> dict[str, Any]:
    clean_title = redact_secrets(str(title or "").strip() or "智能体回复")[:120]
    clean_body = redact_secrets(str(content or "").strip() or "任务已处理。")[:MAX_FEISHU_CARD_CHARS]
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": clean_title},
            "template": "blue",
        },
        "elements": [
            {"tag": "markdown", "content": clean_body},
        ],
    }


def _fetch_wecom_token(
    client: httpx2.Client,
    api_base: str,
    corp_id: str,
    corp_secret: str,
    cache: ImAccessTokenCache,
    *,
    force_refresh: bool = False,
) -> tuple[str, tuple[str, str, str, str]]:
    key = cache.build_key("wecom", api_base, corp_id, corp_secret)
    if not force_refresh:
        cached = cache.get(key)
        if cached:
            return cached, key
    resp = client.get(
        f"{api_base}/cgi-bin/gettoken",
        params={"corpid": corp_id, "corpsecret": corp_secret},
    )
    data = _parse_json_response(resp, context="企业微信 gettoken")
    errcode = int(data.get("errcode", -1))
    token = str(data.get("access_token") or "").strip()
    if errcode != 0 or not token:
        errmsg = redact_secrets(str(data.get("errmsg") or "unknown"))[:200]
        raise RuntimeError(f"企业微信获取 access_token 失败 (errcode={errcode}): {errmsg}")
    cache.set(key, token, float(data.get("expires_in") or 7200))
    return token, key


def send_wecom_openapi_reply(
    secrets_cfg: Mapping[str, str],
    *,
    sender_id: str,
    chat_id: str = "",
    chat_type: str = "",
    title: str = "",
    content: str = "",
    timeout_seconds: float = 15.0,
    http_client: httpx2.Client | None = None,
    allow_http_for_tests: bool = False,
    token_cache: ImAccessTokenCache | None = None,
) -> dict[str, Any]:
    corp_id = str(secrets_cfg.get("app_id") or secrets_cfg.get("receive_id") or "").strip()
    corp_secret = str(secrets_cfg.get("app_secret") or "").strip()
    raw_agent_id = str(secrets_cfg.get("agent_id") or "").strip()
    if not corp_id or not corp_secret or not raw_agent_id:
        raise ValueError("企业微信 OpenAPI 凭据不完整（需要 corp_id/receive_id、app_secret、agent_id）")
    try:
        agent_id = int(raw_agent_id)
    except ValueError as exc:
        raise ValueError("企业微信 agent_id 必须是整数") from exc

    api_base = _resolve_api_base(
        "wecom",
        str(secrets_cfg.get("api_base_url") or ""),
        allow_http_for_tests=allow_http_for_tests,
    )
    cache = token_cache or im_access_token_cache
    md = _format_wecom_markdown(title, content)
    clean_sender = str(sender_id or "").strip()
    clean_chat = str(chat_id or "").strip()
    is_group = str(chat_type or "").strip().lower() == "group" and bool(clean_chat) and clean_chat != clean_sender
    if not is_group and not clean_sender:
        raise ValueError("缺少企业微信接收用户 sender_id")

    owns_client = http_client is None
    client = http_client or httpx2.Client(
        transport=_PinnedWebhookTransport(allow_http_for_tests=allow_http_for_tests),
        timeout=timeout_seconds,
        follow_redirects=False,
    )
    try:
        for attempt in range(2):
            token, key = _fetch_wecom_token(
                client,
                api_base,
                corp_id,
                corp_secret,
                cache,
                force_refresh=(attempt > 0),
            )
            if is_group:
                resp = client.post(
                    f"{api_base}/cgi-bin/appchat/send",
                    params={"access_token": token},
                    json={"chatid": clean_chat, "msgtype": "markdown", "markdown": {"content": md}},
                )
                data = _parse_json_response(resp, context="企业微信 appchat/send")
                errcode = int(data.get("errcode", -1))
                if errcode == 0:
                    return {
                        "ok": True,
                        "mode": "openapi",
                        "channel": "wecom",
                        "target_type": "group",
                        "target": clean_chat,
                        "msgid": str(data.get("msgid") or ""),
                    }
                if errcode in WECOM_TOKEN_EXPIRED_CODES and attempt == 0:
                    cache.invalidate(key)
                    continue
                if not clean_sender:
                    errmsg = redact_secrets(str(data.get("errmsg") or "unknown"))[:200]
                    raise RuntimeError(f"企业微信群消息发送失败 (errcode={errcode}): {errmsg}")
                # Fallback from group appchat/send to direct message/send when sender_id is available.
                dm_resp = client.post(
                    f"{api_base}/cgi-bin/message/send",
                    params={"access_token": token},
                    json={
                        "touser": clean_sender,
                        "msgtype": "markdown",
                        "agentid": agent_id,
                        "markdown": {"content": md},
                    },
                )
                dm_data = _parse_json_response(dm_resp, context="企业微信 message/send")
                dm_err = int(dm_data.get("errcode", -1))
                if dm_err == 0:
                    return {
                        "ok": True,
                        "mode": "openapi",
                        "channel": "wecom",
                        "target_type": "dm",
                        "target": clean_sender,
                        "msgid": str(dm_data.get("msgid") or ""),
                        "fallback_from_group": True,
                    }
                if dm_err in WECOM_TOKEN_EXPIRED_CODES and attempt == 0:
                    cache.invalidate(key)
                    continue
                errmsg = redact_secrets(str(dm_data.get("errmsg") or "unknown"))[:200]
                raise RuntimeError(f"企业微信消息发送失败 (errcode={dm_err}): {errmsg}")

            resp = client.post(
                f"{api_base}/cgi-bin/message/send",
                params={"access_token": token},
                json={
                    "touser": clean_sender,
                    "msgtype": "markdown",
                    "agentid": agent_id,
                    "markdown": {"content": md},
                },
            )
            data = _parse_json_response(resp, context="企业微信 message/send")
            errcode = int(data.get("errcode", -1))
            if errcode == 0:
                return {
                    "ok": True,
                    "mode": "openapi",
                    "channel": "wecom",
                    "target_type": "dm",
                    "target": clean_sender,
                    "msgid": str(data.get("msgid") or ""),
                }
            if errcode in WECOM_TOKEN_EXPIRED_CODES and attempt == 0:
                cache.invalidate(key)
                continue
            errmsg = redact_secrets(str(data.get("errmsg") or "unknown"))[:200]
            raise RuntimeError(f"企业微信私聊发送失败 (errcode={errcode}): {errmsg}")

        raise RuntimeError("企业微信 OpenAPI 消息发送重试后仍失败")
    finally:
        if owns_client:
            client.close()


def _fetch_feishu_token(
    client: httpx2.Client,
    api_base: str,
    app_id: str,
    app_secret: str,
    cache: ImAccessTokenCache,
    *,
    force_refresh: bool = False,
) -> tuple[str, tuple[str, str, str, str]]:
    key = cache.build_key("feishu", api_base, app_id, app_secret)
    if not force_refresh:
        cached = cache.get(key)
        if cached:
            return cached, key
    resp = client.post(
        f"{api_base}/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
    )
    data = _parse_json_response(resp, context="飞书 tenant_access_token")
    code = int(data.get("code", -1))
    token = str(data.get("tenant_access_token") or "").strip()
    if code != 0 or not token:
        msg = redact_secrets(str(data.get("msg") or "unknown"))[:200]
        raise RuntimeError(f"飞书获取 tenant_access_token 失败 (code={code}): {msg}")
    cache.set(key, token, float(data.get("expire") or 7200))
    return token, key


def send_feishu_openapi_reply(
    secrets_cfg: Mapping[str, str],
    *,
    sender_id: str,
    chat_id: str = "",
    chat_type: str = "",
    message_id: str = "",
    title: str = "",
    content: str = "",
    timeout_seconds: float = 15.0,
    http_client: httpx2.Client | None = None,
    allow_http_for_tests: bool = False,
    token_cache: ImAccessTokenCache | None = None,
) -> dict[str, Any]:
    app_id = str(secrets_cfg.get("app_id") or "").strip()
    app_secret = str(secrets_cfg.get("app_secret") or "").strip()
    if not app_id or not app_secret:
        raise ValueError("飞书 OpenAPI 凭据不完整（需要 app_id、app_secret）")

    api_base = _resolve_api_base(
        "feishu",
        str(secrets_cfg.get("api_base_url") or ""),
        allow_http_for_tests=allow_http_for_tests,
    )
    cache = token_cache or im_access_token_cache
    card_json = json.dumps(_build_feishu_card(title, content), ensure_ascii=False)
    clean_msg_id = str(message_id or "").strip()
    clean_sender = str(sender_id or "").strip()
    clean_chat = str(chat_id or "").strip()
    clean_chat_type = str(chat_type or "").strip().lower()

    if not clean_msg_id:
        if clean_chat_type == "group" and clean_chat:
            receive_id_type, receive_id, target_type = "chat_id", clean_chat, "group"
        elif clean_sender:
            receive_id_type = "open_id" if clean_sender.startswith("ou_") else "user_id"
            receive_id, target_type = clean_sender, "dm"
        elif clean_chat:
            receive_id_type, receive_id, target_type = "chat_id", clean_chat, "group"
        else:
            raise ValueError("缺少飞书接收目标（message_id / sender_id / chat_id）")
    else:
        receive_id_type, receive_id, target_type = "", clean_msg_id, "reply"

    owns_client = http_client is None
    client = http_client or httpx2.Client(
        transport=_PinnedWebhookTransport(allow_http_for_tests=allow_http_for_tests),
        timeout=timeout_seconds,
        follow_redirects=False,
    )
    try:
        for attempt in range(2):
            token, key = _fetch_feishu_token(
                client,
                api_base,
                app_id,
                app_secret,
                cache,
                force_refresh=(attempt > 0),
            )
            headers = {"Authorization": f"Bearer {token}"}
            if clean_msg_id:
                resp = client.post(
                    f"{api_base}/open-apis/im/v1/messages/{quote(clean_msg_id, safe='')}/reply",
                    headers=headers,
                    json={"msg_type": "interactive", "content": card_json},
                )
                data = _parse_json_response(resp, context="飞书 messages/reply")
            else:
                resp = client.post(
                    f"{api_base}/open-apis/im/v1/messages",
                    params={"receive_id_type": receive_id_type},
                    headers=headers,
                    json={
                        "receive_id": receive_id,
                        "msg_type": "interactive",
                        "content": card_json,
                    },
                )
                data = _parse_json_response(resp, context="飞书 im/v1/messages")

            code = int(data.get("code", -1))
            if code == 0:
                resp_data = data.get("data") if isinstance(data.get("data"), Mapping) else {}
                return {
                    "ok": True,
                    "mode": "openapi",
                    "channel": "feishu",
                    "target_type": target_type,
                    "target": receive_id,
                    "message_id": str(resp_data.get("message_id") or ""),
                }
            if code in FEISHU_TOKEN_EXPIRED_CODES and attempt == 0:
                cache.invalidate(key)
                continue
            msg = redact_secrets(str(data.get("msg") or "unknown"))[:200]
            raise RuntimeError(f"飞书消息发送失败 (code={code}): {msg}")

        raise RuntimeError("飞书 OpenAPI 消息发送重试后仍失败")
    finally:
        if owns_client:
            client.close()


def send_im_openapi_reply(
    channel: str,
    secrets_cfg: Mapping[str, str],
    *,
    sender_id: str,
    chat_id: str = "",
    chat_type: str = "",
    message_id: str = "",
    title: str = "",
    content: str = "",
    timeout_seconds: float = 15.0,
    http_client: httpx2.Client | None = None,
    allow_http_for_tests: bool = False,
    token_cache: ImAccessTokenCache | None = None,
) -> dict[str, Any]:
    clean_ch = str(channel or "").strip().lower()
    if clean_ch == "wecom":
        return send_wecom_openapi_reply(
            secrets_cfg,
            sender_id=sender_id,
            chat_id=chat_id,
            chat_type=chat_type,
            title=title,
            content=content,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            allow_http_for_tests=allow_http_for_tests,
            token_cache=token_cache,
        )
    if clean_ch == "feishu":
        return send_feishu_openapi_reply(
            secrets_cfg,
            sender_id=sender_id,
            chat_id=chat_id,
            chat_type=chat_type,
            message_id=message_id,
            title=title,
            content=content,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            allow_http_for_tests=allow_http_for_tests,
            token_cache=token_cache,
        )
    raise ValueError(f"渠道 '{channel}' 暂不支持 OpenAPI 精准回复")


def _fetch_dingtalk_token(
    client: httpx2.Client,
    api_base: str,
    app_key: str,
    app_secret: str,
    cache: ImAccessTokenCache,
    *,
    force_refresh: bool = False,
) -> tuple[str, tuple[str, str, str, str]]:
    key = cache.build_key("dingtalk", api_base, app_key, app_secret)
    if not force_refresh:
        cached = cache.get(key)
        if cached:
            return cached, key
    resp = client.post(
        f"{api_base}/v1.0/oauth2/accessToken",
        json={"appKey": app_key, "appSecret": app_secret},
    )
    data = _parse_json_response(resp, context="钉钉 oauth2/accessToken")
    token = str(data.get("accessToken") or "").strip()
    if not token:
        msg = redact_secrets(str(data.get("message") or data.get("errmsg") or "unknown"))[:200]
        raise RuntimeError(f"钉钉获取 accessToken 失败: {msg}")
    cache.set(key, token, float(data.get("expireIn") or 7200))
    return token, key


def _extract_filename_from_disposition(header_val: str | None) -> str:
    raw = str(header_val or "").strip()
    if not raw:
        return ""
    star_match = _FILENAME_STAR_RE.search(raw)
    if star_match:
        return unquote(star_match.group(1).strip().strip('"'))
    plain_match = _FILENAME_PLAIN_RE.search(raw)
    if plain_match:
        return plain_match.group(1).strip().strip('"')
    return ""


def _read_bounded_response_bytes(resp: httpx2.Response, max_bytes: int) -> bytes:
    limit = max(1, int(max_bytes))
    raw_len = str(resp.headers.get("content-length") or "").strip()
    if raw_len.isdigit() and int(raw_len) > limit:
        raise ValueError("IM 附件超过大小限制")
    buf = bytearray()
    for chunk in resp.iter_bytes():
        if not chunk:
            continue
        if len(buf) + len(chunk) > limit:
            raise ValueError("IM 附件超过大小限制")
        buf.extend(chunk)
    return bytes(buf)


def _guess_attachment_filename(
    raw_name: str,
    *,
    kind: str,
    content_type: str,
    fallback_stem: str = "im_attachment",
) -> str:
    clean = str(raw_name or "").strip()
    if clean:
        return clean
    ct = str(content_type or "").split(";", 1)[0].strip().lower()
    ext_map = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "application/pdf": ".pdf",
        "text/plain": ".txt",
        "text/csv": ".csv",
        "application/json": ".json",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "audio/mpeg": ".mp3",
        "audio/ogg": ".ogg",
        "video/mp4": ".mp4",
    }
    ext = ext_map.get(ct) or (".png" if kind == "image" else ".bin")
    return f"{fallback_stem}{ext}"


def _stream_download_url(
    client: httpx2.Client,
    raw_url: str,
    *,
    fallback_name: str,
    kind: str,
    max_bytes: int,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    allow_http_for_tests: bool = False,
    validate_target: bool = True,
) -> tuple[bytes, str, str]:
    target_url = (
        validate_notify_webhook_url(raw_url, allow_http_for_tests=allow_http_for_tests)
        if validate_target
        else raw_url
    )
    with client.stream("GET", target_url, headers=dict(headers or {}), params=dict(params or {})) as resp:
        if resp.status_code >= 400:
            snippet = ""
            try:
                snippet = redact_secrets(resp.read()[:240].decode("utf-8", errors="replace"))
            except Exception:
                snippet = ""
            raise RuntimeError(f"IM 附件下载失败 (HTTP {resp.status_code}): {snippet}")
        content_type = str(resp.headers.get("content-type") or "").strip()
        disp_name = _extract_filename_from_disposition(resp.headers.get("content-disposition"))
        raw_bytes = _read_bounded_response_bytes(resp, max_bytes)
    resolved_name = _guess_attachment_filename(
        disp_name or fallback_name,
        kind=kind,
        content_type=content_type,
    )
    return raw_bytes, resolved_name, content_type


def download_im_attachment(
    channel: str,
    secrets_cfg: Mapping[str, str],
    *,
    kind: str,
    file_name: str = "",
    media_id: str = "",
    file_key: str = "",
    download_code: str = "",
    robot_code: str = "",
    message_id: str = "",
    source_url: str = "",
    max_bytes: int = MAX_IM_ATTACHMENT_BYTES,
    timeout_seconds: float = 30.0,
    http_client: httpx2.Client | None = None,
    allow_http_for_tests: bool = False,
    token_cache: ImAccessTokenCache | None = None,
) -> dict[str, Any]:
    """Download one inbound WeCom / Feishu / DingTalk attachment with SSRF & size guards."""
    clean_ch = str(channel or "").strip().lower()
    clean_kind = str(kind or "file").strip().lower() or "file"
    cache = token_cache or im_access_token_cache
    limit = max(1, min(int(max_bytes or MAX_IM_ATTACHMENT_BYTES), MAX_IM_ATTACHMENT_BYTES))

    owns_client = http_client is None
    client = http_client or httpx2.Client(
        transport=_PinnedWebhookTransport(allow_http_for_tests=allow_http_for_tests),
        timeout=timeout_seconds,
        follow_redirects=False,
    )
    try:
        if clean_ch == "wecom":
            corp_id = str(secrets_cfg.get("app_id") or secrets_cfg.get("receive_id") or "").strip()
            corp_secret = str(secrets_cfg.get("app_secret") or "").strip()
            if media_id and corp_id and corp_secret:
                api_base = _resolve_api_base(
                    "wecom",
                    str(secrets_cfg.get("api_base_url") or ""),
                    allow_http_for_tests=allow_http_for_tests,
                )
                for attempt in range(2):
                    token, key = _fetch_wecom_token(
                        client,
                        api_base,
                        corp_id,
                        corp_secret,
                        cache,
                        force_refresh=(attempt > 0),
                    )
                    content, resolved_name, content_type = _stream_download_url(
                        client,
                        f"{api_base}/cgi-bin/media/get",
                        fallback_name=file_name,
                        kind=clean_kind,
                        max_bytes=limit,
                        params={"access_token": token, "media_id": str(media_id).strip()},
                        allow_http_for_tests=allow_http_for_tests,
                        validate_target=False,
                    )
                    ct_base = content_type.split(";", 1)[0].strip().lower()
                    if ct_base == "application/json" and content.lstrip().startswith(b"{"):
                        try:
                            err_obj = json.loads(content.decode("utf-8", errors="replace"))
                        except ValueError:
                            err_obj = None
                        if isinstance(err_obj, Mapping) and int(err_obj.get("errcode", 0) or 0) != 0:
                            errcode = int(err_obj.get("errcode", -1))
                            if errcode in WECOM_TOKEN_EXPIRED_CODES and attempt == 0:
                                cache.invalidate(key)
                                continue
                            errmsg = redact_secrets(str(err_obj.get("errmsg") or "unknown"))[:200]
                            raise RuntimeError(f"企业微信 media/get 失败 (errcode={errcode}): {errmsg}")
                    return {"content": content, "file_name": resolved_name, "content_type": content_type}
                raise RuntimeError("企业微信附件下载重试后仍失败")
            if source_url:
                content, resolved_name, content_type = _stream_download_url(
                    client,
                    str(source_url).strip(),
                    fallback_name=file_name,
                    kind=clean_kind,
                    max_bytes=limit,
                    allow_http_for_tests=allow_http_for_tests,
                    validate_target=True,
                )
                return {"content": content, "file_name": resolved_name, "content_type": content_type}
            raise ValueError("缺少企业微信附件下载凭据（需 app_id/corp_secret + media_id 或可信 source_url）")

        if clean_ch == "feishu":
            app_id = str(secrets_cfg.get("app_id") or "").strip()
            app_secret = str(secrets_cfg.get("app_secret") or "").strip()
            if not app_id or not app_secret:
                raise ValueError("飞书下载附件需要配置 app_id 与 app_secret")
            clean_key = str(file_key or "").strip()
            clean_msg_id = str(message_id or "").strip()
            if not clean_key:
                raise ValueError("飞书附件缺少 file_key / image_key")
            api_base = _resolve_api_base(
                "feishu",
                str(secrets_cfg.get("api_base_url") or ""),
                allow_http_for_tests=allow_http_for_tests,
            )
            res_type = "image" if clean_kind == "image" else "file"
            if clean_msg_id:
                dl_url = f"{api_base}/open-apis/im/v1/messages/{quote(clean_msg_id, safe='')}/resources/{quote(clean_key, safe='')}"
                dl_params: dict[str, str] = {"type": res_type}
            elif clean_kind == "image":
                dl_url = f"{api_base}/open-apis/im/v1/images/{quote(clean_key, safe='')}"
                dl_params = {}
            else:
                raise ValueError("飞书非图片附件下载需要 message_id 与 file_key")

            for attempt in range(2):
                token, key = _fetch_feishu_token(
                    client,
                    api_base,
                    app_id,
                    app_secret,
                    cache,
                    force_refresh=(attempt > 0),
                )
                content, resolved_name, content_type = _stream_download_url(
                    client,
                    dl_url,
                    fallback_name=file_name,
                    kind=clean_kind,
                    max_bytes=limit,
                    headers={"Authorization": f"Bearer {token}"},
                    params=dl_params,
                    allow_http_for_tests=allow_http_for_tests,
                    validate_target=False,
                )
                ct_base = content_type.split(";", 1)[0].strip().lower()
                if ct_base == "application/json" and content.lstrip().startswith(b"{"):
                    try:
                        err_obj = json.loads(content.decode("utf-8", errors="replace"))
                    except ValueError:
                        err_obj = None
                    if isinstance(err_obj, Mapping) and int(err_obj.get("code", 0) or 0) != 0:
                        code = int(err_obj.get("code", -1))
                        if code in FEISHU_TOKEN_EXPIRED_CODES and attempt == 0:
                            cache.invalidate(key)
                            continue
                        msg = redact_secrets(str(err_obj.get("msg") or "unknown"))[:200]
                        raise RuntimeError(f"飞书资源下载失败 (code={code}): {msg}")
                return {"content": content, "file_name": resolved_name, "content_type": content_type}
            raise RuntimeError("飞书附件下载重试后仍失败")

        if clean_ch == "dingtalk":
            app_id = str(secrets_cfg.get("app_id") or "").strip()
            app_secret = str(secrets_cfg.get("app_secret") or "").strip()
            clean_code = str(download_code or "").strip()
            if not app_id or not app_secret:
                raise ValueError("钉钉下载附件需要配置 AppKey (app_id) 与 AppSecret (app_secret)")
            if not clean_code:
                raise ValueError("钉钉附件缺少 downloadCode")
            api_base = _resolve_api_base(
                "dingtalk",
                str(secrets_cfg.get("api_base_url") or ""),
                allow_http_for_tests=allow_http_for_tests,
            )
            dl_url = ""
            for attempt in range(2):
                token, key = _fetch_dingtalk_token(
                    client,
                    api_base,
                    app_id,
                    app_secret,
                    cache,
                    force_refresh=(attempt > 0),
                )
                resp = client.post(
                    f"{api_base}/v1.0/robot/messageFiles/download",
                    headers={"x-acs-dingtalk-access-token": token},
                    json={"downloadCode": clean_code, "robotCode": str(robot_code or app_id).strip()},
                )
                if resp.status_code in {401, 403} and attempt == 0:
                    cache.invalidate(key)
                    continue
                data = _parse_json_response(resp, context="钉钉 messageFiles/download")
                err_code = str(data.get("code") or "")
                if err_code in DINGTALK_TOKEN_EXPIRED_CODES and attempt == 0:
                    cache.invalidate(key)
                    continue
                dl_url = str(data.get("downloadUrl") or "").strip()
                if not dl_url:
                    msg = redact_secrets(str(data.get("message") or data.get("errmsg") or "unknown"))[:200]
                    raise RuntimeError(f"钉钉获取下载链接失败: {msg}")
                break
            if not dl_url:
                raise RuntimeError("钉钉获取下载链接重试后仍失败")
            content, resolved_name, content_type = _stream_download_url(
                client,
                dl_url,
                fallback_name=file_name,
                kind=clean_kind,
                max_bytes=limit,
                allow_http_for_tests=allow_http_for_tests,
                validate_target=True,
            )
            return {"content": content, "file_name": resolved_name, "content_type": content_type}

        raise ValueError(f"渠道 '{channel}' 暂不支持附件下载")
    finally:
        if owns_client:
            client.close()


__all__ = [
    "DEFAULT_DINGTALK_API_BASE",
    "DEFAULT_FEISHU_API_BASE",
    "DEFAULT_WECOM_API_BASE",
    "FEISHU_TOKEN_EXPIRED_CODES",
    "ImAccessTokenCache",
    "MAX_FEISHU_CARD_CHARS",
    "MAX_IM_ATTACHMENT_BYTES",
    "MAX_WECOM_MARKDOWN_BYTES",
    "WECOM_TOKEN_EXPIRED_CODES",
    "download_im_attachment",
    "has_attachment_download_credentials",
    "has_openapi_credentials",
    "im_access_token_cache",
    "send_feishu_openapi_reply",
    "send_im_openapi_reply",
    "send_wecom_openapi_reply",
    "summarize_openapi_credentials",
]
