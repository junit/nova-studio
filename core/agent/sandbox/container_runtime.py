"""Shared hardened Docker container runtime primitives for Python & Browser sandboxes."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from contextlib import suppress
from dataclasses import dataclass

from ...namespace import get_env
from .protocol import SandboxUnavailableError, load_sandbox_config

logger = logging.getLogger("tim.agent.sandbox.runtime")

DEFAULT_BROWSER_IMAGE = "nova-studio-browser:latest"

_DOCKER_CLIENT_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
        "DOCKER_API_VERSION",
    }
)
_VERIFIED_IMAGES_LOCK = threading.Lock()
_VERIFIED_IMAGES: set[tuple[str, str]] = set()


def safe_docker_env() -> dict[str, str]:
    """Minimal environment for docker CLI; zero app secrets leak into daemon calls."""
    return {k: v for k, v in os.environ.items() if k in _DOCKER_CLIENT_ENV}


def validate_docker_runtime_policy(
    docker_runtime: str,
    *,
    allow_runc_in_production: bool = False,
    docker_network: str = "",
    allow_bridge_in_production: bool = False,
    require_isolated_network_in_prod: bool = False,
    platform_name: str | None = None,
    app_env: str | None = None,
    label: str = "沙箱",
) -> None:
    """Fail closed in Linux production when bare runc or non-internal egress bridge is used."""
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    env_mode = (
        app_env if app_env is not None else (get_env("APP_ENV", default="") or "")
    ).strip().lower()
    runtime = (docker_runtime or "").strip().lower()
    if plat.startswith("linux") and env_mode in {"prod", "production"} and runtime in {"", "runc"}:
        if allow_runc_in_production:
            logger.warning(
                "Linux 生产环境已显式放行默认 runc 运行时（NOVA_STUDIO_SANDBOX_ALLOW_RUNC_IN_PRODUCTION=true）；"
                "请确保该节点为单租户隔离 VM，而非多租户共享宿主机。"
            )
        else:
            raise SandboxUnavailableError(
                f"生产环境（Linux）禁止裸跑默认 runc 容器内核共享{label}。"
                "请配置隔离运行时 NOVA_STUDIO_SANDBOX_DOCKER_RUNTIME=runsc（gVisor）或 kata（Kata Containers）；"
                "若运行在单租户独立 VM 节点上确需放行，请显式设置 NOVA_STUDIO_SANDBOX_ALLOW_RUNC_IN_PRODUCTION=true。"
            )
    if (
        (label == "浏览器沙箱" or require_isolated_network_in_prod)
        and plat.startswith("linux")
        and env_mode in {"prod", "production"}
        and not (docker_network or "").strip()
    ):
        if allow_bridge_in_production:
            override_env = (
                "NOVA_STUDIO_BROWSER_ALLOW_BRIDGE_IN_PRODUCTION"
                if label == "浏览器沙箱"
                else "NOVA_STUDIO_SANDBOX_CODING_ALLOW_BRIDGE_IN_PRODUCTION"
            )
            logger.warning(
                "Linux 生产环境已显式放行%s使用默认 bridge 网络（%s=true）。",
                label,
                override_env,
            )
        elif label == "浏览器沙箱":
            raise SandboxUnavailableError(
                "生产环境（Linux）禁止浏览器沙箱在未配置 --internal 隔离网络时直接运行于默认 bridge 网络。"
                "请配置 NOVA_STUDIO_BROWSER_DOCKER_NETWORK 并启用 NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK=true；"
                "若确需放行，请显式设置 NOVA_STUDIO_BROWSER_ALLOW_BRIDGE_IN_PRODUCTION=true。"
            )
        else:
            raise SandboxUnavailableError(
                f"生产环境（Linux）禁止{label}在启用出网时未配置 --internal 隔离网络而直接运行于默认 bridge 网络。"
                "请配置 NOVA_STUDIO_SANDBOX_CODING_DOCKER_NETWORK 并启用 NOVA_STUDIO_SANDBOX_CODING_REQUIRE_INTERNAL_NETWORK=true；"
                "若确需放行，请显式设置 NOVA_STUDIO_SANDBOX_CODING_ALLOW_BRIDGE_IN_PRODUCTION=true。"
            )


def verify_docker_image(
    docker_bin: str,
    image: str,
    env: dict[str, str],
    *,
    dockerfile_hint: str = "Dockerfile.sandbox",
) -> None:
    """Confirm image exists locally and declares no implicit VOLUME outside tmpfs caps."""
    key = (docker_bin, image)
    with _VERIFIED_IMAGES_LOCK:
        if key in _VERIFIED_IMAGES:
            return
    try:
        proc = subprocess.run(
            [docker_bin, "image", "inspect", image, "--format", "{{json .Config.Volumes}}"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxUnavailableError(
            f"无法检查 Docker 沙箱镜像 '{image}': {exc}。请确认 Docker 守护进程已启动。"
        ) from exc
    if proc.returncode != 0:
        raise SandboxUnavailableError(
            f"未找到本地沙箱镜像 '{image}'。"
            f"请在项目根目录执行：docker build -f {dockerfile_hint} -t {image} ."
        )
    try:
        volumes = json.loads((proc.stdout or "").strip() or "null")
    except json.JSONDecodeError as exc:
        raise SandboxUnavailableError(f"沙箱镜像 '{image}' 配置解析失败") from exc
    if volumes not in (None, {}):
        raise SandboxUnavailableError(
            f"沙箱镜像 '{image}' 不得声明 VOLUME（只能使用受限 tmpfs）"
        )
    with _VERIFIED_IMAGES_LOCK:
        _VERIFIED_IMAGES.add(key)


def remove_container_best_effort(
    docker_bin: str | None,
    container_name: str | None,
    env: dict[str, str],
) -> None:
    if not docker_bin or not container_name:
        return
    with suppress(Exception):
        subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )


def _pos_int(raw: str | None, default: int) -> int:
    try:
        val = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def _clamp_int(raw: str | None, default: int, *, minimum: int, maximum: int) -> int:
    try:
        val = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, val))


def _env_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def verify_internal_docker_network(
    docker_bin: str,
    network_name: str,
    env: dict[str, str],
) -> bool:
    """Inspect a Docker network and return True iff it is configured as ``--internal``."""
    net = (network_name or "").strip()
    if not net:
        raise SandboxUnavailableError("未配置浏览器沙箱隔离网络名称（NOVA_STUDIO_BROWSER_DOCKER_NETWORK）。")
    try:
        proc = subprocess.run(
            [docker_bin, "network", "inspect", net, "--format", "{{json .Internal}}"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxUnavailableError(
            f"检查 Docker 网络 '{net}' 失败: {exc}。请确认 Docker 守护进程已启动。"
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        raise SandboxUnavailableError(
            f"未找到 Docker 网络 '{net}'（{detail or 'network inspect failed'}）。"
            f"请先创建隔离网络：docker network create --internal {net}"
        )
    try:
        is_internal = json.loads((proc.stdout or "").strip() or "false")
    except json.JSONDecodeError as exc:
        raise SandboxUnavailableError(f"解析 Docker 网络 '{net}' 属性失败") from exc
    return is_internal is True


@dataclass(frozen=True)
class BrowserContainerConfig:
    """Dedicated container resource profile for isolated Chromium + Playwright runs."""

    image: str = DEFAULT_BROWSER_IMAGE
    docker_runtime: str = ""
    allow_runc_in_production: bool = False
    memory_limit: str = "2048m"
    cpus: str = "2"
    pids_limit: int = 384
    shm_size: str = "512m"
    tmpfs_size: str = "256m"
    timezone: str = "Asia/Shanghai"
    proxy_bind_host: str = "127.0.0.1"
    proxy_advertised_host: str = "host.docker.internal"
    docker_network: str = ""
    require_internal_network: bool = False
    allow_bridge_in_production: bool = False
    external_proxy_url: str = ""
    warm_pool_size: int = 0
    warm_pool_ttl_seconds: int = 300
    enable_live_desktop: bool = True


def load_browser_container_config() -> BrowserContainerConfig:
    """Load BrowserContainerConfig from NOVA_STUDIO_BROWSER_* env vars, inheriting runtime policy."""
    sb = load_sandbox_config()
    return BrowserContainerConfig(
        image=(get_env("NOVA_STUDIO_BROWSER_IMAGE") or DEFAULT_BROWSER_IMAGE).strip(),
        docker_runtime=sb.docker_runtime,
        allow_runc_in_production=sb.allow_runc_in_production,
        memory_limit=(get_env("NOVA_STUDIO_BROWSER_MEMORY") or "2048m").strip(),
        cpus=(get_env("NOVA_STUDIO_BROWSER_CPUS") or "2").strip(),
        pids_limit=_pos_int(get_env("NOVA_STUDIO_BROWSER_PIDS_LIMIT"), 384),
        shm_size=(get_env("NOVA_STUDIO_BROWSER_SHM_SIZE") or "512m").strip(),
        tmpfs_size=(get_env("NOVA_STUDIO_BROWSER_TMPFS_SIZE") or "256m").strip(),
        timezone=sb.timezone or "Asia/Shanghai",
        proxy_bind_host=(get_env("NOVA_STUDIO_BROWSER_PROXY_BIND_HOST") or "127.0.0.1").strip(),
        proxy_advertised_host=(get_env("NOVA_STUDIO_BROWSER_PROXY_HOST") or "host.docker.internal").strip(),
        docker_network=(get_env("NOVA_STUDIO_BROWSER_DOCKER_NETWORK") or "").strip(),
        require_internal_network=_env_bool(get_env("NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK"), False),
        allow_bridge_in_production=_env_bool(
            get_env("NOVA_STUDIO_BROWSER_ALLOW_BRIDGE_IN_PRODUCTION"), False
        ),
        external_proxy_url=(get_env("NOVA_STUDIO_BROWSER_EXTERNAL_PROXY_URL") or "").strip(),
        warm_pool_size=_clamp_int(get_env("NOVA_STUDIO_BROWSER_WARM_POOL_SIZE"), 0, minimum=0, maximum=8),
        warm_pool_ttl_seconds=_clamp_int(
            get_env("NOVA_STUDIO_BROWSER_WARM_POOL_TTL_SECONDS"),
            300,
            minimum=30,
            maximum=3600,
        ),
        enable_live_desktop=_env_bool(get_env("NOVA_STUDIO_BROWSER_LIVE_DESKTOP"), True),
    )


def resolve_container_novnc_endpoint(
    docker_bin: str,
    container_name: str,
    env: dict[str, str],
) -> tuple[str, int] | None:
    """Resolve the host-reachable noVNC (host, port) for a running browser container."""
    try:
        proc = subprocess.run(
            [docker_bin, "port", container_name, "6080/tcp"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            for raw_line in (proc.stdout or "").splitlines():
                line = raw_line.strip()
                if not line or ":" not in line:
                    continue
                host_part, port_part = line.rsplit(":", 1)
                try:
                    port = int(port_part)
                except ValueError:
                    continue
                host_clean = host_part.strip().strip("[]")
                if host_clean in {"", "0.0.0.0", "::"}:
                    host_clean = "127.0.0.1"
                return host_clean, port
    except (OSError, subprocess.TimeoutExpired):
        pass

    # Fallback for --internal Linux networks reachable directly by container IP
    try:
        proc = subprocess.run(
            [
                docker_bin,
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                container_name,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            for token in (proc.stdout or "").split():
                ip = token.strip()
                if ip and ip != "<no value>":
                    return ip, 6080
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def build_browser_docker_run_command(
    docker_bin: str,
    config: BrowserContainerConfig,
    container_name: str,
    *,
    proxy_url: str,
    extra_hosts: tuple[str, ...] = (),
    publish_novnc_port: bool = False,
) -> list[str]:
    """Build hardened Docker run command for Browser sandbox (egress via proxy only)."""
    cmd = [
        docker_bin,
        "run",
        "--rm",
        "--pull=never",
        "--init",
        "--no-healthcheck",
        "--log-driver=none",
        "--name",
        container_name,
        "--label",
        "nova-studio.sandbox=browser",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={config.pids_limit}",
        f"--memory={config.memory_limit}",
        f"--memory-swap={config.memory_limit}",
        f"--cpus={config.cpus}",
        f"--shm-size={config.shm_size}",
        "--tmpfs",
        f"/tmp:rw,nosuid,nodev,size={config.tmpfs_size},mode=1777",
        "--tmpfs",
        f"/work:rw,noexec,nosuid,nodev,size={config.tmpfs_size},mode=1777",
        "--workdir=/work",
    ]
    if config.docker_network:
        cmd.append(f"--network={config.docker_network}")
    if publish_novnc_port:
        # Bind only to host loopback with an ephemeral random port (never 0.0.0.0)
        cmd.extend(["-p", "127.0.0.1::6080"])
    if config.docker_runtime:
        cmd.extend(["--runtime", config.docker_runtime])
    for host_entry in extra_hosts:
        if host_entry and ":" in host_entry:
            cmd.extend(["--add-host", host_entry])
    if config.timezone:
        cmd.extend(["-e", f"TZ={config.timezone}"])
    if proxy_url:
        cmd.extend(
            [
                "-e",
                f"HTTPS_PROXY={proxy_url}",
                "-e",
                f"HTTP_PROXY={proxy_url}",
                "-e",
                "NO_PROXY=localhost,127.0.0.1",
            ]
        )
    cmd.extend(["-i", config.image])
    return cmd


__all__ = [
    "BrowserContainerConfig",
    "DEFAULT_BROWSER_IMAGE",
    "build_browser_docker_run_command",
    "load_browser_container_config",
    "remove_container_best_effort",
    "resolve_container_novnc_endpoint",
    "safe_docker_env",
    "validate_docker_runtime_policy",
    "verify_docker_image",
    "verify_internal_docker_network",
]
