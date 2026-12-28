"""Enterprise IM webhook notifier for WeCom, Feishu, and DingTalk."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import socket
import time
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import httpx2

from core.network_rules import is_blocked_public_ip, is_cloud_metadata_or_unusable

from .secret_redaction import redact_secrets

SUPPORTED_NOTIFY_CHANNELS: tuple[str, ...] = ("none", "wecom", "feishu", "dingtalk")
MAX_IM_NOTIFY_CHARS = 3800


def normalize_notify_channel(channel: str | None) -> str:
    clean = str(channel or "none").strip().lower()
    if clean not in SUPPORTED_NOTIFY_CHANNELS:
        raise ValueError(f"不支持的通知渠道 '{channel}'，可选：{', '.join(SUPPORTED_NOTIFY_CHANNELS)}")
    return clean


def mask_webhook_url(url: str) -> str:
    """Return a masked display string preserving host and hiding query tokens / trailing secrets."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "***"
    host = parsed.hostname or ""
    if not host:
        return "***"
    port = f":{parsed.port}" if parsed.port else ""
    parts = [p for p in (parsed.path or "").split("/") if p]
    if len(parts) >= 2:
        masked_path = "/" + "/".join(parts[:-1]) + "/***"
    elif len(parts) == 1:
        masked_path = f"/{parts[0]}"
    else:
        masked_path = ""
    query_part = ""
    if parsed.query:
        q_keys = [k for k, _ in parse_qsl(parsed.query, keep_blank_values=True)]
        if q_keys:
            query_part = "?" + "&".join(f"{k}=***" for k in q_keys[:4])
    return f"{parsed.scheme}://{host}{port}{masked_path}{query_part}"


def _format_origin_key(scheme: str, host: str, port: int) -> str:
    host_display = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    return f"{scheme}://{host_display}" + ("" if port == default_port else f":{port}")


def _load_im_deployment_network(
    db_path: str | None = None,
) -> tuple[set[tuple[str, str, int]], tuple[str, ...], bool]:
    """Load approved extension private origins, trusted intranet networks, and Fake-IP flag."""
    try:
        from core.extensions.network import origin
        from core.network_settings import deployment_network, network_store

        values = deployment_network(network_store(db_path))["values"]
        approved = {
            origin(item)
            for item in (values.get("extension_private_origins") or ())
            if str(item).strip()
        }
        trusted = tuple(
            str(item).strip()
            for item in (values.get("extension_trusted_networks") or ())
            if str(item).strip()
        )
        return approved, trusted, bool(values.get("allow_proxy_fake_ip", False))
    except Exception:
        return set(), (), False


def _resolve_notify_webhook_target(
    url: str,
    *,
    allow_http_for_tests: bool = False,
    db_path: str | None = None,
) -> tuple[str, str, int, str]:
    """Validate IM webhook URL, fail closed on DNS errors, and return pinned IP target."""
    from core.network_settings import (
        BLOCKED_TRUSTED_INFRA_PORTS,
        matches_trusted_network_address,
        matches_trusted_network_host,
    )

    raw = str(url or "").strip()
    if not raw or len(raw) > 2048:
        raise ValueError("Webhook 通知地址不能为空且不能超过 2048 个字符")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("Webhook 通知地址格式无效") from exc
    scheme = (parsed.scheme or "").lower()
    if parsed.username or parsed.password:
        raise ValueError("Webhook 通知地址不能内嵌用户名或密码")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Webhook 通知地址缺少有效主机名")
    port = parsed.port or (443 if scheme == "https" else 80)

    approved_origins, trusted_networks, allow_fake_ip = _load_im_deployment_network(db_path)
    exact_origin = _format_origin_key(scheme, host, port) if scheme in {"http", "https"} else raw
    is_approved_origin = (scheme, host, port) in approved_origins
    is_trusted_host = (
        port not in BLOCKED_TRUSTED_INFRA_PORTS
        and matches_trusted_network_host(host, trusted_networks)
    )
    has_trusted_ip_rule = (
        port not in BLOCKED_TRUSTED_INFRA_PORTS
        and any(not str(e).startswith("*.") for e in trusted_networks)
    )

    allowed_schemes = (
        {"https", "http"}
        if (allow_http_for_tests or is_approved_origin or is_trusted_host or has_trusted_ip_rule)
        else {"https"}
    )
    if scheme not in allowed_schemes:
        raise ValueError(
            "企业 IM 通知地址必须使用 HTTPS 协议"
            f"（如需连接内网私有化 HTTP 服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」批准精确来源 {exact_origin} 或配置可信内网网段/域名后缀）"
        )
    if (
        (host == "localhost" or host.endswith((".local", ".internal", ".localhost")))
        and not allow_http_for_tests
        and not is_approved_origin
        and not is_trusted_host
        and not (has_trusted_ip_rule and host != "localhost" and not host.endswith(".localhost"))
    ):
        raise ValueError(
            "禁止配置本地或内网保留域名作为 Webhook 通知目标"
            f"（如需连接内网服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」批准精确来源 {exact_origin} 或配置可信内网网段/域名后缀）"
        )

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        unwrapped = getattr(literal_ip, "ipv4_mapped", None) or literal_ip
        if is_cloud_metadata_or_unusable(unwrapped):
            raise ValueError("禁止将云元数据或保留不可用地址配置为 Webhook 通知目标")
        if not allow_http_for_tests and scheme == "http" and not is_approved_origin and not is_trusted_host:
            raise ValueError(
                "企业 IM 通知地址必须使用 HTTPS 协议"
                f"（如需连接内网私有化 HTTP 服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」批准精确来源 {exact_origin} 或配置可信内网网段/域名后缀）"
            )
        if not allow_http_for_tests and is_blocked_public_ip(literal_ip):
            is_trusted_addr = (
                port not in BLOCKED_TRUSTED_INFRA_PORTS
                and matches_trusted_network_address(host, literal_ip, trusted_networks)
            )
            if not is_approved_origin and not is_trusted_addr:
                raise ValueError(
                    "禁止将内网或保留 IP 地址配置为 Webhook 通知目标"
                    f"（如需连接内网服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」批准精确来源 {exact_origin} 或配置可信内网网段/域名后缀）"
                )
        return raw, host, port, str(literal_ip)
    if allow_http_for_tests:
        return raw, host, port, host

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Webhook 目标域名无法安全解析") from exc
    resolved_ips: list[str] = []
    all_trusted_for_http = True
    for info in infos:
        addr_raw = str(info[4][0]).split("%", 1)[0]
        try:
            resolved = ipaddress.ip_address(addr_raw)
        except ValueError:
            continue
        unwrapped = getattr(resolved, "ipv4_mapped", None) or resolved
        if is_cloud_metadata_or_unusable(unwrapped):
            raise ValueError("Webhook 目标域名解析到云元数据或不可用地址，已拒绝配置")
        is_trusted_addr = (
            port not in BLOCKED_TRUSTED_INFRA_PORTS
            and matches_trusted_network_address(host, resolved, trusted_networks)
        )
        if not is_trusted_addr:
            all_trusted_for_http = False
        if is_blocked_public_ip(
            resolved,
            allow_proxy_fake_ip=(allow_fake_ip and scheme == "https"),
        ):
            if not is_approved_origin and not is_trusted_addr:
                raise ValueError(
                    "Webhook 目标域名解析到受限内网地址，已拒绝配置"
                    f"（如需连接内网服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」批准精确来源 {exact_origin} 或配置可信内网网段/域名后缀）"
                )
        resolved_ips.append(str(resolved))
    if not resolved_ips:
        raise ValueError("Webhook 目标域名无法安全解析")
    if scheme == "http" and not is_approved_origin and not is_trusted_host and not all_trusted_for_http:
        raise ValueError(
            "企业 IM 通知地址必须使用 HTTPS 协议"
            f"（如需连接内网私有化 HTTP 服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」批准精确来源 {exact_origin} 或配置可信内网网段/域名后缀）"
        )
    return raw, host, port, resolved_ips[0]


def validate_notify_webhook_url(
    url: str,
    *,
    allow_http_for_tests: bool = False,
    db_path: str | None = None,
) -> str:
    """Validate IM webhook URL and block internal/SSRF destinations."""
    raw, _host, _port, _pinned_ip = _resolve_notify_webhook_target(
        url, allow_http_for_tests=allow_http_for_tests, db_path=db_path
    )
    return raw


class _PinnedWebhookTransport(httpx2.BaseTransport):
    """Pin DNS resolution to the validated IP while preserving Host and TLS SNI."""

    def __init__(self, *, allow_http_for_tests: bool = False) -> None:
        self._allow_http_for_tests = allow_http_for_tests
        self._transport = httpx2.HTTPTransport(trust_env=False, retries=0, http2=False)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        _raw, host, port, pinned_ip = _resolve_notify_webhook_target(
            str(request.url), allow_http_for_tests=self._allow_http_for_tests
        )
        if self._allow_http_for_tests and pinned_ip == host:
            return self._transport.handle_request(request)
        scheme = request.url.scheme.lower()
        default_port = 443 if scheme == "https" else 80
        if ":" in host:
            host_header = f"[{host}]" + (f":{port}" if port != default_port else "")
        else:
            host_header = host if port == default_port else f"{host}:{port}"
        headers = httpx2.Headers(request.headers)
        headers["Host"] = host_header
        pinned_req = httpx2.Request(
            request.method,
            request.url.copy_with(host=pinned_ip, port=port),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return self._transport.handle_request(pinned_req)

    def close(self) -> None:
        self._transport.close()


def build_im_payload(
    channel: str,
    webhook_url: str,
    *,
    title: str,
    content: str,
    secret: str = "",
    timestamp_ms: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build signed channel-specific request URL and redacted JSON body."""
    norm_channel = normalize_notify_channel(channel)
    if norm_channel == "none":
        raise ValueError("未启用通知渠道")

    safe_title = redact_secrets(str(title or "智能体自动化通知").strip())[:200]
    safe_body = redact_secrets(str(content or "").strip())
    if len(safe_body) > MAX_IM_NOTIFY_CHARS:
        safe_body = safe_body[: MAX_IM_NOTIFY_CHARS - 20].rstrip() + "\n\n...(内容已截断)"

    now_ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    clean_secret = str(secret or "").strip()

    if norm_channel == "wecom":
        return webhook_url, {
            "msgtype": "markdown",
            "markdown": {"content": f"### {safe_title}\n{safe_body}"},
        }

    if norm_channel == "feishu":
        body: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": safe_title}},
                "elements": [{"tag": "markdown", "content": safe_body}],
            },
        }
        if clean_secret:
            ts_sec = str(now_ms // 1000)
            string_to_sign = f"{ts_sec}\n{clean_secret}".encode("utf-8")
            hmac_code = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
            body["timestamp"] = ts_sec
            body["sign"] = base64.b64encode(hmac_code).decode("utf-8")
        return webhook_url, body

    # dingtalk
    target_url = webhook_url
    if clean_secret:
        string_to_sign = f"{now_ms}\n{clean_secret}".encode("utf-8")
        hmac_code = hmac.new(
            clean_secret.encode("utf-8"),
            string_to_sign,
            digestmod=hashlib.sha256,
        ).digest()
        sign = quote_plus(base64.b64encode(hmac_code).decode("utf-8"))
        parsed = urlsplit(webhook_url)
        existing_q = parse_qsl(parsed.query, keep_blank_values=True)
        existing_q.extend([("timestamp", str(now_ms)), ("sign", sign)])
        target_url = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(existing_q), "")
        )

    return target_url, {
        "msgtype": "markdown",
        "markdown": {
            "title": safe_title,
            "text": f"### {safe_title}\n\n{safe_body}",
        },
    }


def _check_channel_response(channel: str, status_code: int, payload: Any) -> tuple[bool, str]:
    if status_code < 200 or status_code >= 300:
        return False, f"HTTP {status_code}"
    if not isinstance(payload, dict):
        return True, ""
    if channel in {"wecom", "dingtalk"}:
        code = payload.get("errcode")
        if code not in (None, 0):
            return False, str(payload.get("errmsg") or f"errcode={code}")
    elif channel == "feishu":
        code = payload.get("code")
        status_c = payload.get("StatusCode")
        if code not in (None, 0):
            return False, str(payload.get("msg") or f"code={code}")
        if status_c not in (None, 0):
            return False, str(payload.get("StatusMessage") or f"StatusCode={status_c}")
    return True, ""


def send_im_notification(
    channel: str,
    webhook_url: str,
    *,
    title: str,
    content: str,
    secret: str = "",
    timeout_seconds: float = 10.0,
    http_client: Any | None = None,
    allow_http_for_tests: bool = False,
) -> dict[str, Any]:
    """Send an IM markdown/card notification synchronously with secret redaction."""
    norm_channel = normalize_notify_channel(channel)
    if norm_channel == "none":
        return {"ok": True, "channel": "none", "skipped": True, "error": ""}

    validate_notify_webhook_url(webhook_url, allow_http_for_tests=allow_http_for_tests)
    target_url, body = build_im_payload(
        norm_channel,
        webhook_url,
        title=title,
        content=content,
        secret=secret,
    )

    owns_client = http_client is None
    client = http_client or httpx2.Client(
        timeout=httpx2.Timeout(timeout_seconds, connect=5.0),
        follow_redirects=False,
        trust_env=False,
        transport=_PinnedWebhookTransport(allow_http_for_tests=allow_http_for_tests),
    )
    try:
        response = client.post(target_url, json=body)
        resp_json: Any = None
        try:
            resp_json = response.json()
        except Exception:
            resp_json = None
        ok, err = _check_channel_response(norm_channel, response.status_code, resp_json)
        return {"ok": ok, "channel": norm_channel, "error": err}
    except Exception as exc:
        return {"ok": False, "channel": norm_channel, "error": str(exc)}
    finally:
        if owns_client:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
