"""Immutable, non-secret policy for the opt-in public-page capability."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import ConfigDict, Field, field_validator, model_validator
from core.network_rules import WebsiteRules, canonical_hostname, is_blocked_public_ip, is_proxy_fake_ip


class WebAccessError(ValueError):
    """A bounded, user-visible failure without response bodies or credentials."""


def canonical_domain(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 253:
        raise ValueError("域名必须是不含协议、路径和空白的完整主机名")
    try:
        if any(char in value for char in "/:@?#[]\\%*"):
            raise ValueError("域名不能包含协议、路径或通配符")
        host = canonical_hostname(value)
    except UnicodeError as exc:
        raise ValueError("域名编码无效") from exc
    if len(host) > 253 or "." not in host or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in host.split(".")
    ):
        raise ValueError("仅接受完整域名，不支持通配符、IP 或单标签主机名")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("网页读取不接受 IP 字面量")
    if host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("网页读取不接受本地域名")
    return host


class WebFetchPolicy(WebsiteRules):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    allow_http: bool = False
    allowed_ports: tuple[int, ...] = (443,)
    connect_timeout_seconds: int = Field(default=3, ge=1, le=10)
    total_timeout_seconds: int = Field(default=10, ge=2, le=30)
    max_response_bytes: int = Field(default=1_048_576, ge=1024, le=2_097_152)
    max_text_chars: int = Field(default=40_000, ge=100, le=100_000)
    max_concurrent_requests: int = Field(default=2, ge=1, le=8)
    requests_per_minute: int = Field(default=20, ge=1, le=120)
    max_redirects: int = Field(default=3, ge=0, le=3)
    allow_compression: bool = True

    @field_validator("allowed_ports", mode="before")
    @classmethod
    def ports(cls, value):
        if not isinstance(value, (list, tuple)) or len(value) != 1 or type(value[0]) is not int or value[0] != 443:
            raise ValueError("首版网页读取仅支持 HTTPS 443 端口")
        return (443,)

    @model_validator(mode="after")
    def deadlines(self):
        for pattern in (*self.allowed_domains, *self.denied_domains):
            canonical_domain(pattern[2:] if pattern.startswith("*.") else pattern)
        if self.connect_timeout_seconds > self.total_timeout_seconds:
            raise ValueError("连接超时不能大于整体超时")
        return self


def normalize_llm_web_url(raw_url: str) -> str:
    """Normalize an LLM-supplied URL by stripping #fragment and percent-encoding UTF-8 path/query.

    Control characters, backslashes, credentials, and host validation remain strictly
    enforced by ``validate_web_url``.
    """
    if not isinstance(raw_url, str) or not raw_url:
        return raw_url
    trimmed = raw_url.strip()
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in trimmed) or "\\" in trimmed:
        return trimmed
    try:
        parsed = urlsplit(trimmed)
        if not parsed.scheme or not parsed.netloc:
            return trimmed
        path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(parsed.query, safe="=&+%:@!$'()*,;-._~/?") if parsed.query else ""
        return urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))
    except (ValueError, UnicodeError):
        return trimmed


def validate_web_url(url: str, policy: WebFetchPolicy) -> tuple[str, str, str]:
    if not isinstance(url, str) or not url or len(url) > 4096 or any(
        ord(char) < 33 or ord(char) == 127 for char in url
    ) or "\\" in url:
        raise WebAccessError("网页 URL 格式无效或超过长度限制")
    try:
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError
        if parsed.fragment:
            raise ValueError
        if scheme == "https":
            port = parsed.port if parsed.port is not None else 443
            if port not in policy.allowed_ports:
                raise ValueError
        elif scheme == "http" and policy.allow_http:
            port = parsed.port if parsed.port is not None else 80
            if port != 80:
                raise ValueError
        else:
            raise ValueError
        host = canonical_domain(parsed.hostname)
        if not policy.allows(host):
            raise WebAccessError("目标域名未获管理员批准")
        # Reconstruct the authority once; the HTTP transport receives the host
        # and origin-form target separately and never parses a second URL.
        path = parsed.path or "/"
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError
        target = path + ("?" + parsed.query if parsed.query else "")
        target.encode("ascii")  # Require percent encoding for non-ASCII paths.
        return urlunsplit((scheme, host, path, parsed.query, "")), host, target
    except WebAccessError:
        raise
    except (ValueError, UnicodeError) as exc:
        allowed_desc = "HTTPS/443 或 HTTP/80" if policy.allow_http else "HTTPS/443"
        raise WebAccessError(f"仅允许批准域名的 {allowed_desc} URL，不接受账号密码、片段或 IP 地址") from exc


def public_address(
    value: str,
    *,
    allow_proxy_fake_ip: bool = False,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if "%" in value:
        raise WebAccessError("网页 DNS 不接受带区域标识的地址")
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise WebAccessError("DNS 返回了无效地址") from exc
    if is_blocked_public_ip(address, allow_proxy_fake_ip=allow_proxy_fake_ip):
        if is_proxy_fake_ip(address) and not allow_proxy_fake_ip:
            raise WebAccessError(
                "目标域名解析到了代理虚拟地址（198.18.0.0/15，疑似 Clash/Surge Fake-IP）。"
                "可在「系统配置 → 网络安全与代理」开启透明代理 Fake-IP 兼容，或将该域名加入代理跳过列表"
            )
        raise WebAccessError("禁止访问私网、环回、元数据、保留或转换地址")
    return address
