"""共享的模型出站地址 SSRF 守卫。

apis/agent.py 的 API 层校验与 core 层（engine / bot_manager）的实际出站请求
都必须经过同一份校验逻辑，避免"仅发现接口校验、执行路径绕过"的缺口。
"""

from __future__ import annotations

import ipaddress
import os
import socket
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx2

from core.agent.providers import OFFICIAL_MODEL_HOSTS, TRUSTED_OFFICIAL_HOSTS
from core.namespace import get_env
from core.network_rules import is_blocked_public_ip

# 环回地址上默认禁止作为本地模型端口访问的高危基础设施端口
BLOCKED_LOCAL_INFRA_PORTS: frozenset[int] = frozenset(
    {22, 25, 53, 2375, 2376, 3306, 5432, 5672, 6379, 9200, 11211, 27017}
)
# 生产或开启鉴权模式下的默认常用本地模型/网关端口
PRODUCTION_LOCAL_MODEL_DEFAULT_PORTS: frozenset[int] = frozenset(
    {11434, 8080, 1234, 3000, 4000, 8000, 8317, 30000}
)
# 向后兼容别名
LOCAL_MODEL_ALLOWED_PORTS = PRODUCTION_LOCAL_MODEL_DEFAULT_PORTS
LOCAL_MODEL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PRIVATE_MODEL_HOSTS_ENV = "ALLOW_PRIVATE_MODEL_HOSTS"

_OFFICIAL_MODEL_HOSTS = OFFICIAL_MODEL_HOSTS
_TRUSTED_OFFICIAL_HOSTS = TRUSTED_OFFICIAL_HOSTS
_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)


class UnsafeModelUrlError(ValueError):
    """模型 Base URL 指向被禁止的网络位置时抛出。"""


def _configured_private_model_hosts(
    db_path: str | None = None,
) -> tuple[set[str], tuple[ipaddress._BaseNetwork, ...]]:
    """读取显式信任的私有模型/搜索/追踪主机（env > network.toml > SQLite UI）。

    The value is deliberately an exact host/IP (or CIDR) allowlist.  Wildcards
    are not supported because they would turn a typo in an internal DNS name
    into a broad SSRF exception.
    """
    hosts: set[str] = set()
    networks: list[ipaddress._BaseNetwork] = []
    raw_entries: list[str]
    try:
        from core.network_settings import configured_private_model_hosts

        raw_entries = list(configured_private_model_hosts(db_path))
    except Exception:
        raw_hosts = get_env(PRIVATE_MODEL_HOSTS_ENV, default="") or ""
        raw_entries = [item.strip() for item in raw_hosts.split(",") if item.strip()]
    for raw_host in raw_entries:
        host = raw_host.strip().lower().rstrip(".")
        if not host:
            continue
        # Environment values are hosts, not URLs.  Permit bracketed IPv6 for
        # consistency with URL notation while rejecting host:port entries.
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            if "/" in host:
                networks.append(ipaddress.ip_network(host, strict=False))
            else:
                ipaddress.ip_address(host)
                hosts.add(host)
        except ValueError:
            # A non-IP value is an exact DNS name.  Invalid-looking values are
            # ignored rather than accidentally broadening the exception.
            if ":" not in host and "/" not in host and " " not in host:
                hosts.add(host)
    return hosts, tuple(networks)


def _is_private_network_address(address: ipaddress._BaseAddress) -> bool:
    """Return whether an address is a usable RFC1918/unique-local target."""
    return (
        address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_reserved
        and not address.is_multicast
        and not address.is_unspecified
    )


def _is_configured_private_host(
    host: str,
    addresses: set[ipaddress._BaseAddress],
    *,
    db_path: str | None = None,
) -> bool:
    """Check an explicit host/CIDR allowlist without allowing public DNS."""
    configured_hosts, configured_networks = _configured_private_model_hosts(db_path=db_path)
    host_matches = host in configured_hosts
    if not host_matches:
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        host_matches = literal is not None and any(literal in network for network in configured_networks)
    return host_matches and bool(addresses) and all(_is_private_network_address(address) for address in addresses)


def _is_trusted_official_model_host(host: str, addresses: set[ipaddress._BaseAddress]) -> bool:
    """对已知的官方公共模型服务进行安全放行（免配置开箱即用）。

    当宿主机运行 Clash、Surge 等开启 TUN 模式的透明代理时，公网域名常被映射至
    RFC 2544 测量/Fake-IP 保留网段 198.18.0.0/15。
    只要目标域名严格属于内置官方公网服务域名列表，且未被重定向至
    环回（127.0.0.1）或链路本地（169.254.x.x）等高危内网目标，即自动予以信任放行。
    """
    if host not in _TRUSTED_OFFICIAL_HOSTS:
        return False
    if not addresses:
        return False
    for address in addresses:
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
        ):
            return False
        # 允许真正的公网 IP 或 Clash/Surge 常见的 198.18.0.0/15 Fake-IP 保留网段
        is_fake_ip = any(address in net for net in _FAKE_IP_NETWORKS)
        if address.is_private and not is_fake_ip:
            return False
    return True


def _is_local_dev_unauthenticated_mode() -> bool:
    """判断当前是否处于本地开发免鉴权模式。"""
    app_env = (get_env("APP_ENV", default="development") or "development").strip().lower()
    auth_enabled = (get_env("AUTH_ENABLED", default="false") or "false").strip().lower()
    return app_env in {"development", "dev", "local", "test"} and auth_enabled not in {"1", "true", "yes", "on"}


def _is_local_model_port_allowed(port: int, *, db_path: str | None = None) -> tuple[bool, str]:
    """分层校验本地模型端口：env > network.toml > SQLite > 环境默认策略。"""
    from core.network_settings import (
        NetworkConfigurationError,
        configured_local_model_allowed_ports,
        normalize_local_model_allowed_ports,
    )

    spec = ""
    if "NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS" in os.environ:
        raw_env = os.environ["NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS"].strip()
        try:
            spec = normalize_local_model_allowed_ports(raw_env)
        except ValueError as exc:
            raise UnsafeModelUrlError(
                "NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置无效，仅支持 1~65535 逗号分隔端口或 *"
            ) from exc
    else:
        try:
            spec = configured_local_model_allowed_ports(db_path)
        except NetworkConfigurationError as exc:
            raise UnsafeModelUrlError(str(exc)) from exc
        except Exception:
            spec = ""

    if spec:
        if spec.lower() in {"*", "all"}:
            if 1024 <= port <= 65535 and port not in BLOCKED_LOCAL_INFRA_PORTS:
                return True, ""
            return (
                False,
                f"本地模型端口 {port} 不在允许列表（* 模式仍默认拦截系统保留端口与高危本地基础设施端口）；"
                "如需显式放行，请在「系统配置 → 网络代理」或通过 NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置具体端口",
            )
        try:
            normalized = normalize_local_model_allowed_ports(spec)
        except ValueError as exc:
            raise UnsafeModelUrlError(
                "NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置无效，仅支持 1~65535 逗号分隔端口或 *"
            ) from exc
        explicit_ports = {int(item) for item in normalized.split(",") if item}
        if port in explicit_ports:
            return True, ""
        allowed_text = ", ".join(str(item) for item in sorted(explicit_ports))
        return (
            False,
            f"本地模型端口 {port} 不在允许列表，仅支持：{allowed_text}；"
            "可在「系统配置 → 网络代理」或通过 NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置",
        )

    if _is_local_dev_unauthenticated_mode():
        if 1024 <= port <= 65535 and port not in BLOCKED_LOCAL_INFRA_PORTS:
            return True, ""
        return (
            False,
            f"本地模型端口 {port} 不在允许列表（默认拦截系统保留端口与高危本地基础设施端口）；"
            "如需显式放行，请在「系统配置 → 网络代理」或通过 NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置",
        )

    if port in PRODUCTION_LOCAL_MODEL_DEFAULT_PORTS:
        return True, ""
    allowed_text = ", ".join(str(item) for item in sorted(PRODUCTION_LOCAL_MODEL_DEFAULT_PORTS))
    return (
        False,
        f"本地模型端口 {port} 不在允许列表，生产环境默认仅支持：{allowed_text}；"
        "可在「系统配置 → 网络代理」或通过 NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS 配置",
    )


def is_local_model_port_allowed(port: int, *, db_path: str | None = None) -> bool:
    """Return whether a loopback port is permitted for local model requests."""
    allowed, _ = _is_local_model_port_allowed(port, db_path=db_path)
    return allowed


def resolve_safe_model_target(base_url: str, *, db_path: str | None = None) -> tuple[str, str, int, str]:
    """Validate a model URL and return (normalized_url, host, port, pinned_ip)."""
    try:
        parsed = urlparse(base_url)
        host = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise UnsafeModelUrlError("Base URL 必须是有效的 http(s) 地址") from exc
    if parsed.scheme not in {"http", "https"} or not host:
        raise UnsafeModelUrlError("Base URL 必须是有效的 http(s) 地址")
    if parsed.username or parsed.password:
        raise UnsafeModelUrlError("Base URL 不得包含账号密码")

    host = host.lower().rstrip(".")
    if host in LOCAL_MODEL_HOSTS:
        effective_port = 11434 if port is None else port
        allowed, reason = _is_local_model_port_allowed(effective_port, db_path=db_path)
        if not allowed:
            raise UnsafeModelUrlError(reason)
        normalized = base_url.rstrip("/")
        if port is None:
            netloc = parsed.hostname
            if ":" in netloc and not netloc.startswith("["):
                netloc = f"[{netloc}]"
            normalized = urlunparse(parsed._replace(netloc=f"{netloc}:11434")).rstrip("/")
        try:
            literal_local = ipaddress.ip_address(host)
            pinned_ip = str(literal_local)
        except ValueError:
            pinned_ip = "127.0.0.1"
        return normalized, host, effective_port, pinned_ip

    effective_port = (443 if parsed.scheme == "https" else 80) if port is None else port
    try:
        literal_address = ipaddress.ip_address(host)
    except ValueError:
        literal_address = None

    try:
        if literal_address is not None:
            ordered_addresses = [literal_address]
        else:
            ordered_addresses = [
                ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
                for info in socket.getaddrinfo(host, effective_port, type=socket.SOCK_STREAM)
            ]
        addresses = set(ordered_addresses)
    except (OSError, ValueError) as exc:
        raise UnsafeModelUrlError("Base URL 域名无法安全解析") from exc

    if not addresses:
        raise UnsafeModelUrlError("Base URL 域名无法安全解析")

    if _is_configured_private_host(host, addresses, db_path=db_path):
        return base_url.rstrip("/"), host, effective_port, str(ordered_addresses[0])

    if _is_trusted_official_model_host(host, addresses):
        return base_url.rstrip("/"), host, effective_port, str(ordered_addresses[0])

    if any(_is_blocked_public_address(address) for address in addresses):
        raise UnsafeModelUrlError(
            "禁止访问内网、环回、链路本地或保留地址"
            "（如需连接内网私有模型、联网搜索或追踪服务，请在「系统配置 → 网络访问 → 内网例外与代理兼容」添加「内网模型、联网搜索与链路追踪私有主机」）"
        )
    return base_url.rstrip("/"), host, effective_port, str(ordered_addresses[0])


def validate_model_base_url(base_url: str, *, db_path: str | None = None) -> str:
    """允许公网模型端点与分层策略放行的本地端口，拒绝 SSRF 目标。"""
    normalized, _host, _port, _pinned_ip = resolve_safe_model_target(base_url, db_path=db_path)
    return normalized


def _is_blocked_public_address(address: ipaddress._BaseAddress) -> bool:
    return is_blocked_public_ip(address)


class _PinnedModelTransport(httpx2.BaseTransport):
    """Validate URL + DNS once and pin connection IP with matching Host/SNI."""

    def __init__(self) -> None:
        self._transports: dict[tuple[str, str, int, str], httpx2.HTTPTransport] = {}

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        _normalized, host, port, pinned_ip = resolve_safe_model_target(str(request.url))
        scheme = request.url.scheme.lower()
        default_port = 443 if scheme == "https" else 80
        if ":" in host:
            host_header = f"[{host}]" + (f":{port}" if port != default_port else "")
        else:
            host_header = host if port == default_port else f"{host}:{port}"
        pool_key = (scheme, host, port, pinned_ip)
        transport = self._transports.get(pool_key)
        if transport is None:
            if len(self._transports) >= 16:
                oldest_key = next(iter(self._transports))
                old_transport = self._transports.pop(oldest_key)
                old_transport.close()
            transport = httpx2.HTTPTransport(trust_env=False, retries=0, http2=False)
            self._transports[pool_key] = transport
        headers = httpx2.Headers(request.headers)
        headers["Host"] = host_header
        pinned_req = httpx2.Request(
            request.method,
            request.url.copy_with(host=pinned_ip, port=port),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return transport.handle_request(pinned_req)

    def close(self) -> None:
        transports, self._transports = self._transports, {}
        for transport in transports.values():
            transport.close()


def create_guarded_httpx_client(*, timeout: Any) -> httpx2.Client:
    """Create a redirect-disabled, IP-pinned HTTP client that re-validates on send."""
    return httpx2.Client(
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
        transport=_PinnedModelTransport(),
    )


def is_local_model_base_url(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower().rstrip(".")
    configured_hosts, configured_networks = _configured_private_model_hosts()
    if host in configured_hosts or host in LOCAL_MODEL_HOSTS:
        return True
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(literal in network for network in configured_networks)


def is_official_model_base_url(provider: str, base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower().rstrip(".")
    normalized_provider = (provider or "").strip().lower()
    if normalized_provider == "ollama":
        return False
    return host in _OFFICIAL_MODEL_HOSTS.get(normalized_provider, set())
