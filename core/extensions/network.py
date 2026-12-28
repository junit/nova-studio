"""Host-owned MCP HTTP transport with per-request DNS validation and address pinning."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import ipaddress
import socket
import ssl
from typing import Any, Callable
from urllib.parse import urlsplit

import anyio
import httpx2
from core.network_rules import (
    WebsiteRules,
    canonical_hostname,
    is_cloud_metadata_or_unusable,
    is_ipv6_transition_address,
    is_proxy_fake_ip,
    matches_domain,
)
from core.network_settings import (
    BLOCKED_TRUSTED_INFRA_PORTS,
    deployment_network,
    extension_rules,
    matches_trusted_network_address,
    matches_trusted_network_host,
    network_scope,
    network_store,
)
from core.runtime_context import AuthScope


def origin(url: str) -> tuple[str, str, int]:
    try:
        parsed = urlsplit(url)
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        host = canonical_hostname(parsed.hostname or "")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("扩展服务 URL 无效") from exc
    if parsed.scheme not in {"https", "http"} or not host or not 1 <= port <= 65535 or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("扩展服务 URL 必须是不含凭据或片段的 HTTP(S) 绝对地址")
    if len(url) > 2048 or any(ord(char) <= 32 or char == "\\" for char in url):
        raise ValueError("扩展服务 URL 无效")
    return parsed.scheme, host, port


class NetworkPolicyError(ValueError):
    """A deliberate denial, separate from malformed upstream data or I/O."""


class WebsitePolicyError(NetworkPolicyError):
    """A scoped website rule denied the request before deployment/DNS checks."""


class NetworkResolutionError(ValueError):
    """A safe DNS failure without resolver or local network details."""


class TransportGuardError(ValueError):
    """Host-authored safe transport guard denial."""


def _format_origin(key: tuple[str, str, int]) -> str:
    scheme, host, port = key
    host_display = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    return f"{scheme}://{host_display}" + ("" if port == default_port else f":{port}")


class NetworkPolicy:
    """Private HTTP requires a deployment allowlist; no browser user can grant it."""

    def __init__(self, *, approved_origins: list[str] | None = None,
                 trusted_networks: list[str] | tuple[str, ...] | None = None,
                 allow_proxy_fake_ip: bool | None = None,
                 scope: AuthScope | None = None,
                 database_path: str | None = None):
        self._approved = None if approved_origins is None else {origin(value) for value in approved_origins}
        self._trusted_networks = None if trusted_networks is None else tuple(str(v).strip() for v in trusted_networks if str(v).strip())
        self._allow_proxy_fake_ip = allow_proxy_fake_ip
        self.scope = scope or network_scope()
        self.store = network_store(database_path)

    @property
    def approved(self):
        if self._approved is not None:
            return self._approved
        return {origin(value) for value in self.deployment()["extension_private_origins"]}

    @property
    def trusted_networks(self) -> tuple[str, ...]:
        if self._trusted_networks is not None:
            return self._trusted_networks
        return tuple(str(v).strip() for v in (self.deployment().get("extension_trusted_networks") or ()) if str(v).strip())

    @property
    def allow_proxy_fake_ip(self) -> bool:
        if self._allow_proxy_fake_ip is not None:
            return bool(self._allow_proxy_fake_ip)
        return bool(self.deployment().get("allow_proxy_fake_ip", False))

    def deployment(self):
        return deployment_network(self.store)["values"]

    @staticmethod
    def _is_trusted_origin(key: tuple[str, str, int], trusted_networks: tuple[str, ...]) -> bool:
        if not trusted_networks or key[2] in BLOCKED_TRUSTED_INFRA_PORTS:
            return False
        return matches_trusted_network_host(key[1], trusted_networks)

    @staticmethod
    def _has_trusted_ip_rule(key: tuple[str, str, int], trusted_networks: tuple[str, ...]) -> bool:
        if not trusted_networks or key[2] in BLOCKED_TRUSTED_INFRA_PORTS:
            return False
        return any(not str(e).startswith("*.") for e in trusted_networks)

    def _approved_and_fake_ip(self) -> tuple[set[tuple[str, str, int]], tuple[str, ...], bool]:
        if self._approved is not None and self._trusted_networks is not None and self._allow_proxy_fake_ip is not None:
            return self._approved, self._trusted_networks, bool(self._allow_proxy_fake_ip)
        dep = self.deployment()
        approved = (
            self._approved
            if self._approved is not None
            else {origin(value) for value in dep.get("extension_private_origins", ())}
        )
        trusted = (
            self._trusted_networks
            if self._trusted_networks is not None
            else tuple(str(v).strip() for v in (dep.get("extension_trusted_networks") or ()) if str(v).strip())
        )
        allow_fake_ip = (
            bool(self._allow_proxy_fake_ip)
            if self._allow_proxy_fake_ip is not None
            else bool(dep.get("allow_proxy_fake_ip", False))
        )
        return approved, trusted, allow_fake_ip

    def _check_rules_and_http(
        self,
        key: tuple[str, str, int],
        approved: set[tuple[str, str, int]],
        trusted: tuple[str, ...],
        *,
        allow_deferred_http: bool = False,
    ) -> bool:
        """Check HTTP scheme & website rules. Returns True when HTTP approval is deferred to DNS."""
        is_approved = key in approved
        is_trusted_host = self._is_trusted_origin(key, trusted)
        deferred_http = False
        if key[0] != "https" and not is_approved and not is_trusted_host:
            if allow_deferred_http and self._has_trusted_ip_rule(key, trusted):
                deferred_http = True
            else:
                raise NetworkPolicyError(
                    "扩展连接默认要求 HTTPS；内部 HTTP 必须由部署管理员批准准确来源"
                    f"（请在「系统配置 → 网络访问 → 内网例外与代理兼容」添加精确来源：{_format_origin(key)} 或配置可信内网网段/域名后缀）"
                )
        rules = WebsiteRules(mode="all_public") if self._approved is not None else extension_rules(self.scope, self.store)
        if not rules.allows(key[1]):
            explicitly_denied = any(matches_domain(key[1], p) for p in rules.denied_domains)
            if rules.mode == "disabled" or explicitly_denied:
                raise WebsitePolicyError("目标网站被管理员的扩展网络访问规则拒绝")
            if not is_approved and not is_trusted_host and not deferred_http:
                raise WebsitePolicyError("目标网站被管理员的扩展网络访问规则拒绝")
        return deferred_http

    def check_resolved(self, url: str, address: str | None = None):
        approved, trusted, allow_fake_ip = self._approved_and_fake_ip()
        key = origin(url)
        deferred_http = self._check_rules_and_http(
            key, approved, trusted, allow_deferred_http=(address is not None)
        )
        if address is not None:
            self._check_address(
                address,
                key,
                approved,
                allow_proxy_fake_ip=allow_fake_ip,
                trusted_networks=trusted,
                require_trusted_match=deferred_http,
            )
        return key

    @staticmethod
    def _check_address(
        value,
        key,
        approved,
        *,
        allow_proxy_fake_ip: bool = False,
        trusted_networks: tuple[str, ...] = (),
        require_trusted_match: bool = False,
    ):
        address = ipaddress.ip_address(value)
        if getattr(address, "ipv4_mapped", None) is not None:
            address = address.ipv4_mapped
        if is_cloud_metadata_or_unusable(address):
            raise NetworkPolicyError("扩展网络目标不可用")
        try:
            ipaddress.ip_address(key[1])
            is_ip_literal = True
        except ValueError:
            is_ip_literal = False
        is_trusted_addr = (
            bool(trusted_networks)
            and key[2] not in BLOCKED_TRUSTED_INFRA_PORTS
            and matches_trusted_network_address(key[1], address, trusted_networks)
        )
        if require_trusted_match and key not in approved and not is_trusted_addr:
            raise NetworkPolicyError(
                "扩展连接默认要求 HTTPS；内部 HTTP 必须由部署管理员批准准确来源"
                f"（请在「系统配置 → 网络访问 → 内网例外与代理兼容」添加精确来源：{_format_origin(key)} 或配置可信内网网段/域名后缀）"
            )
        if not address.is_global and key not in approved and not is_trusted_addr:
            if is_proxy_fake_ip(address):
                if allow_proxy_fake_ip and key[0] == "https" and not is_ip_literal:
                    pass
                else:
                    raise NetworkPolicyError(
                        "目标域名解析到了代理虚拟地址（198.18.0.0/15，常见于 Clash/Surge 等 TUN Fake-IP 模式）。"
                        "请在「系统配置 → 网络安全与代理 → 部署级私网例外与代理兼容」开启「允许本机透明代理 Fake-IP」，"
                        "或将该来源加入批准列表/代理跳过列表"
                    )
            else:
                raise NetworkPolicyError(
                    "扩展网络禁止访问未经批准的内部地址"
                    f"（请在「系统配置 → 网络访问 → 内网例外与代理兼容」添加精确来源：{_format_origin(key)} 或配置可信内网网段/域名后缀）"
                )
        if is_ipv6_transition_address(address, include_ipv4_mapped=False):
            raise NetworkPolicyError("扩展网络不支持地址转换隧道")

    def validate_url(self, url: str) -> tuple[str, str, int]:
        approved, trusted, _allow_fake_ip = self._approved_and_fake_ip()
        key = origin(url)
        if (
            key[0] != "https"
            and key not in approved
            and not self._is_trusted_origin(key, trusted)
            and not self._has_trusted_ip_rule(key, trusted)
        ):
            raise NetworkPolicyError(
                "扩展连接默认要求 HTTPS；内部 HTTP 必须由部署管理员批准准确来源"
                f"（请在「系统配置 → 网络访问 → 内网例外与代理兼容」添加精确来源：{_format_origin(key)} 或配置可信内网网段/域名后缀）"
            )
        return key

    def _resolve_snapshot(self, url: str) -> tuple[tuple[str, str, int], set[tuple[str, str, int]], tuple[str, ...], bool, bool]:
        approved, trusted, allow_fake_ip = self._approved_and_fake_ip()
        key = origin(url)
        deferred_http = self._check_rules_and_http(key, approved, trusted, allow_deferred_http=True)
        return key, approved, trusted, allow_fake_ip, deferred_http

    async def resolve(self, url: str) -> tuple[tuple[str, str, int], str]:
        key, approved, trusted, allow_fake_ip, deferred_http = await anyio.to_thread.run_sync(self._resolve_snapshot, url)
        try:
            with anyio.fail_after(5):
                records = await anyio.getaddrinfo(key[1], key[2], type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise NetworkResolutionError("扩展域名 DNS 解析失败，请检查部署网络") from None
        addresses = sorted({record[4][0].split("%", 1)[0] for record in records})
        if not addresses or len(addresses) > 32:
            raise ValueError("扩展域名未解析到有效地址")
        for value in addresses:
            self._check_address(
                value,
                key,
                approved,
                allow_proxy_fake_ip=allow_fake_ip,
                trusted_networks=trusted,
                require_trusted_match=deferred_http,
            )
        return key, addresses[0]


class _BoundedStream(httpx2.AsyncByteStream):
    def __init__(self, source: httpx2.AsyncByteStream, limit: int, guard: Callable[[], None] | None = None):
        self.source, self.limit = source, limit
        self.guard = guard

    async def __aiter__(self):
        total = 0
        pending = None
        iterator = self.source.__aiter__()
        try:
            while True:
                if self.guard is not None:
                    await anyio.to_thread.run_sync(self.guard)
                pending = asyncio.ensure_future(anext(iterator))
                while not pending.done():
                    await asyncio.wait({pending}, timeout=0.5)
                    if self.guard is not None:
                        await anyio.to_thread.run_sync(self.guard)
                try:
                    chunk = pending.result()
                except StopAsyncIteration:
                    break
                finally:
                    if pending.done():
                        pending = None
                total += len(chunk)
                if total > self.limit:
                    raise TransportGuardError("扩展服务响应超过大小限制")
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                if pending is not None:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                        await pending
                with suppress(Exception):
                    await self.source.aclose()

    async def aclose(self):
        await self.source.aclose()


class GuardedTransport(httpx2.AsyncBaseTransport):
    def __init__(self, policy: NetworkPolicy, *, resource_url: str, secret_headers: set[str] | None = None,
                 verify: ssl.SSLContext | bool = True, max_response_bytes: int = 8 * 1024 * 1024,
                 request_guard: Callable[[], None] | None = None):
        self.policy, self.resource_origin = policy, origin(resource_url)
        self.secret_headers = {name.lower() for name in secret_headers or set()}
        self.request_guard = request_guard
        self.verify: ssl.SSLContext | bool | None = None if verify is True else verify
        self._verify_lazy = verify is True
        self.max_response_bytes = max_response_bytes
        self._transports: dict[tuple[Any, ...], httpx2.AsyncHTTPTransport] = {}

    def _build_verify_context(self) -> ssl.SSLContext:
        deployment = self.policy.deployment()
        ctx = ssl.create_default_context(cafile=deployment["extension_ca_file"] or None)
        certificate, key = deployment["extension_client_cert"], deployment["extension_client_key"]
        if bool(certificate) != bool(key):
            raise ValueError("扩展 mTLS 证书与私钥必须同时配置")
        if certificate:
            ctx.load_cert_chain(certificate, key)
        return ctx

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        key, address = await self.policy.resolve(str(request.url))
        if key != self.resource_origin and any(name in request.headers for name in self.secret_headers):
            raise ValueError("禁止向其他来源转发连接的静态凭据")
        default_port = 443 if key[0] == "https" else 80
        host_header = key[1] if key[2] == default_port else f"{key[1]}:{key[2]}"
        if ":" in key[1]:
            host_header = f"[{key[1]}]" + (f":{key[2]}" if key[2] != default_port else "")
        # A pool belongs to the original origin as well as the pinned address.
        # Two names on the same IP cannot reuse a TLS session with the wrong SNI.
        pool_key = (*key, address)
        if pool_key not in self._transports:
            if len(self._transports) >= 16:
                raise ValueError("扩展连接访问的网络目标过多")
            proxy_url = await anyio.to_thread.run_sync(
                lambda: self.policy.deployment()["extension_proxy_url"] or None
            )
            needs_tls = key[0] == "https" or bool(proxy_url and proxy_url.lower().startswith("https://"))
            if needs_tls and self._verify_lazy and self.verify is None:
                self.verify = await anyio.to_thread.run_sync(self._build_verify_context)
            self._transports[pool_key] = httpx2.AsyncHTTPTransport(
                verify=True if self.verify is None else self.verify, trust_env=False, retries=0, http2=False,
                proxy=proxy_url,
                limits=httpx2.Limits(max_connections=4, max_keepalive_connections=2),
            )
        headers = httpx2.Headers(request.headers)
        headers["Host"] = host_header
        headers["Accept-Encoding"] = "identity"
        pinned = httpx2.Request(
            request.method, request.url.copy_with(host=address), headers=headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": key[1]},
        )

        def _send_boundary_check():
            if self.request_guard is not None:
                self.request_guard()
            self.policy.check_resolved(str(request.url), address)

        await anyio.to_thread.run_sync(_send_boundary_check)
        response = await self._transports[pool_key].handle_async_request(pinned)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise TransportGuardError("扩展服务不支持压缩响应；请返回有界未压缩内容")
        response.stream = _BoundedStream(response.stream, self.max_response_bytes,
                                        lambda: self.policy.check_resolved(str(request.url), address))
        return response

    async def aclose(self) -> None:
        transports, self._transports = self._transports, {}
        for transport in transports.values():
            await transport.aclose()
