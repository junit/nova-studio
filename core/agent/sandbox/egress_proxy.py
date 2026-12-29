"""Allowlisted HTTPS CONNECT egress proxy factory and domain validators for Coding sandboxes."""

from __future__ import annotations

import logging
import re
import sys
from typing import Any, Callable

from core.agent.browser.egress_proxy import BrowserEgressProxy
from core.agent.browser.policy import BrowserPolicy
from core.agent.web_policy import canonical_domain
from core.network_rules import domain_pattern
from ...namespace import get_env
from .container_runtime import verify_internal_docker_network
from .protocol import SandboxConfig, SandboxUnavailableError

logger = logging.getLogger("tim.agent.sandbox.egress")

MAX_CODING_EGRESS_DOMAINS = 64
DEFAULT_CODING_EGRESS_MAX_MB = 512
MIN_CODING_EGRESS_MAX_MB = 16
MAX_CODING_EGRESS_MAX_MB = 4096
DEFAULT_CODING_EGRESS_RPM = 240
DEFAULT_CODING_EGRESS_MAX_CONNS = 32

CODING_EGRESS_PRESETS: dict[str, dict[str, Any]] = {
    "pypi": {
        "label": "PyPI (Python)",
        "domains": ["pypi.org", "files.pythonhosted.org"],
    },
    "npm": {
        "label": "npm (Node.js)",
        "domains": ["registry.npmjs.org"],
    },
    "github": {
        "label": "GitHub (Git)",
        "domains": [
            "github.com",
            "api.github.com",
            "codeload.github.com",
            "objects.githubusercontent.com",
            "raw.githubusercontent.com",
        ],
    },
    "cn_mirrors": {
        "label": "国内镜像（清华 PyPI / npmmirror）",
        "domains": ["pypi.tuna.tsinghua.edu.cn", "registry.npmmirror.com"],
    },
}

_SPLIT_RE = re.compile(r"[\s,;]+")


def normalize_coding_egress_domains(
    raw: Any,
    *,
    max_count: int = MAX_CODING_EGRESS_DOMAINS,
) -> tuple[str, ...]:
    """Validate and deduplicate an explicit allowlist of public domains (rejects ``*`` and IPs)."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        tokens = [t.strip() for t in _SPLIT_RE.split(raw) if t.strip()]
    elif isinstance(raw, (list, tuple, set)):
        tokens = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("域名白名单条目必须是字符串")
            text = item.strip()
            if text:
                tokens.append(text)
    else:
        raise ValueError("域名白名单必须是字符串或字符串列表")

    normalized: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token == "*" or token == "*.*":
            raise ValueError("Coding 沙箱出网禁止通配符 '*'，请填写明确的域名白名单")
        pat = domain_pattern(token)
        # Validate base host through canonical_domain to reject localhost, .local, .internal, IPs.
        base_host = pat[2:] if pat.startswith("*.") else pat
        canonical_domain(base_host)
        if pat not in seen:
            seen.add(pat)
            normalized.append(pat)
    if len(normalized) > max_count:
        raise ValueError(f"Coding 沙箱出网白名单最多支持 {max_count} 个域名")
    return tuple(normalized)


def validate_coding_egress_max_mb(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("Coding 沙箱单会话出网流量上限必须是整数 MB")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Coding 沙箱单会话出网流量上限必须是整数 MB") from exc
    if parsed < MIN_CODING_EGRESS_MAX_MB or parsed > MAX_CODING_EGRESS_MAX_MB:
        raise ValueError(
            f"Coding 沙箱单会话出网流量上限必须在 {MIN_CODING_EGRESS_MAX_MB} 到 {MAX_CODING_EGRESS_MAX_MB} MB 之间"
        )
    return parsed


def build_coding_egress_policy(
    allowed_domains: Any,
    *,
    denied_domains: Any = (),
    max_egress_mb: int = DEFAULT_CODING_EGRESS_MAX_MB,
    per_host_rpm: int = DEFAULT_CODING_EGRESS_RPM,
    max_concurrent_connections: int = DEFAULT_CODING_EGRESS_MAX_CONNS,
) -> BrowserPolicy:
    """Build a strict allowlist-only HTTPS/443 BrowserPolicy for Coding sandboxes."""
    allowed = normalize_coding_egress_domains(allowed_domains)
    if not allowed:
        raise ValueError("Coding 沙箱出网代理必须配置至少一个允许域名")
    denied = normalize_coding_egress_domains(denied_domains)
    return BrowserPolicy(
        mode="allowlist",
        allowed_domains=allowed,
        denied_domains=denied,
        allow_http=False,
        max_concurrent_connections=max(8, min(256, int(max_concurrent_connections))),
        per_host_requests_per_minute=max(0, min(2000, int(per_host_rpm))),
        max_egress_mb=validate_coding_egress_max_mb(max_egress_mb),
    )


def build_coding_egress_proxy(
    config: SandboxConfig,
    *,
    allow_proxy_fake_ip: bool = False,
    resolver: Callable[[str, int], list[tuple[int, tuple]]] | None = None,
) -> BrowserEgressProxy:
    policy = build_coding_egress_policy(
        config.egress_allowed_domains,
        denied_domains=config.egress_denied_domains,
        max_egress_mb=config.egress_max_mb,
    )
    return BrowserEgressProxy(
        policy,
        bind_host=(config.egress_proxy_bind_host or "127.0.0.1").strip(),
        port=0,
        allow_proxy_fake_ip=allow_proxy_fake_ip,
        resolver=resolver,
        label="Coding 沙箱",
        thread_prefix="CodingEgressProxy",
    )


def _allow_fake_ip_from_env() -> bool:
    raw = str(get_env("SANDBOX_CODING_ALLOW_FAKE_IP", default="") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def prepare_coding_egress_network(
    docker_bin: str,
    config: SandboxConfig,
    env: dict[str, str],
    *,
    platform_name: str | None = None,
    app_env: str | None = None,
    allow_proxy_fake_ip: bool | None = None,
    resolver: Callable[[str, int], list[tuple[int, tuple]]] | None = None,
) -> tuple[BrowserEgressProxy | None, str, tuple[str, ...]]:
    """Verify network isolation and start an allowlisted HTTPS proxy for a Coding container.

    Returns ``(proxy_or_none, proxy_url, extra_hosts)``.
    Always returns ``(None, "", ())`` for non-coding templates or empty allowlists.
    """
    template_id = str(getattr(config, "template", "analytics") or "analytics").strip().lower()
    if template_id != "coding" or not config.egress_allowed_domains:
        return None, "", ()

    plat = (platform_name if platform_name is not None else sys.platform).lower()
    env_mode = (
        app_env if app_env is not None else (get_env("APP_ENV", default="") or "")
    ).strip().lower()
    is_linux_prod = plat.startswith("linux") and env_mode in {"prod", "production"}
    require_internal = bool(config.egress_require_internal_network) or (
        is_linux_prod and not bool(config.egress_allow_bridge_in_production)
    )
    docker_network = (config.egress_docker_network or "").strip()
    if require_internal:
        if not docker_network:
            raise SandboxUnavailableError(
                "Coding 沙箱出网已启用，但在当前环境必须配置 --internal 隔离网络。"
                "请先执行 docker network create --internal nova-coding-internal，"
                "并设置 NOVA_STUDIO_SANDBOX_CODING_DOCKER_NETWORK=nova-coding-internal"
                "（若确需放行默认 bridge，请显式设置 NOVA_STUDIO_SANDBOX_CODING_ALLOW_BRIDGE_IN_PRODUCTION=true）。"
            )
        if not verify_internal_docker_network(docker_bin, docker_network, env):
            raise SandboxUnavailableError(
                f"Docker 网络 '{docker_network}' 不是 --internal 隔离网络，已拒绝启动带出网能力的 Coding 沙箱。"
            )
    elif docker_network:
        # Even outside Linux prod, warn only if network check explicitly requested above.
        pass

    external_url = (config.egress_external_proxy_url or "").strip()
    if external_url:
        return None, external_url, ()

    fake_ip = _allow_fake_ip_from_env() if allow_proxy_fake_ip is None else bool(allow_proxy_fake_ip)
    proxy = build_coding_egress_proxy(
        config,
        allow_proxy_fake_ip=fake_ip,
        resolver=resolver,
    )
    proxy.start()
    adv_host = (config.egress_proxy_advertised_host or "host.docker.internal").strip()
    proxy_url = f"http://{adv_host}:{proxy.bound_port}"
    extra_hosts = (f"{adv_host}:host-gateway",) if adv_host == "host.docker.internal" else ()
    logger.info(
        "Started Coding egress proxy on %s:%s (domains=%d, max_mb=%d, net=%s)",
        proxy.bind_host,
        proxy.bound_port,
        len(config.egress_allowed_domains),
        config.egress_max_mb,
        docker_network or "bridge",
    )
    return proxy, proxy_url, extra_hosts


__all__ = [
    "CODING_EGRESS_PRESETS",
    "DEFAULT_CODING_EGRESS_MAX_CONNS",
    "DEFAULT_CODING_EGRESS_MAX_MB",
    "DEFAULT_CODING_EGRESS_RPM",
    "MAX_CODING_EGRESS_DOMAINS",
    "MAX_CODING_EGRESS_MAX_MB",
    "MIN_CODING_EGRESS_MAX_MB",
    "build_coding_egress_policy",
    "build_coding_egress_proxy",
    "normalize_coding_egress_domains",
    "prepare_coding_egress_network",
    "validate_coding_egress_max_mb",
]
