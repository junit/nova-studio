"""Database-backed lightweight runtime quotas and live diagnostics for sandboxes."""

from __future__ import annotations

import math
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, replace
from typing import Any

import httpx2

from .container_runtime import (
    load_browser_container_config,
    validate_docker_runtime_policy as validate_container_runtime,
)
from .docker_backend import (
    DockerSandboxExecutor,
    safe_docker_env,
    validate_docker_runtime_policy,
    verify_docker_image,
)
from .protocol import (
    DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    SANDBOX_PREINSTALLED_PACKAGES,
    SandboxConfig,
    SandboxUnavailableError,
    _TIMEZONE_RE,
    load_sandbox_config,
)
from .gateway_registry import (
    SandboxGatewayRegistryStore,
    is_auto_gateway_url,
    is_gateway_registry_enabled,
)
from .remote_backend import (
    RemoteSandboxExecutor,
    _derive_remote_http_base,
    parse_remote_sandbox_urls,
)

SANDBOX_SETTINGS_KEY = "agent.sandbox.runtime_settings"
MIN_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 180.0
DEFAULT_SKILL_TIMEOUT_SECONDS = 25.0
COMMON_TIMEZONES: tuple[str, ...] = (
    "Asia/Shanghai",
    "UTC",
    "Asia/Singapore",
    "Asia/Tokyo",
    "Europe/London",
    "America/New_York",
)
VALID_BROWSER_DISPLAY_MODES: tuple[str, ...] = ("auto", "desktop", "headless")


@dataclass(frozen=True)
class SandboxRuntimeSettings:
    code_timeout_seconds: float = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS
    skill_timeout_seconds: float = DEFAULT_SKILL_TIMEOUT_SECONDS
    timezone: str = ""
    browser_display_mode: str = "auto"
    browser_warm_pool_size: int = -1
    browser_idle_ttl_seconds: int = -1
    coding_egress_domains: tuple[str, ...] = ()
    coding_egress_max_mb: int = 512

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["coding_egress_domains"] = list(self.coding_egress_domains)
        return data


def _validate_idle_ttl_seconds(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("浏览器空闲保活时长必须是整数")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("浏览器空闲保活时长必须是整数") from exc
    if parsed in {-1, 0} or (60 <= parsed <= 1800):
        return parsed
    raise ValueError("浏览器空闲保活时长仅支持 -1（跟随环境）、0（单轮结束即销毁）或 60~1800 秒")


def resolve_effective_browser_idle_ttl(rt: SandboxRuntimeSettings) -> int:
    """Resolve effective browser idle TTL in seconds (0 disables cross-turn persistence)."""
    if rt.browser_idle_ttl_seconds == 0:
        return 0
    if rt.browser_idle_ttl_seconds == -1:
        from ..browser.session import _resolve_idle_ttl_seconds

        return int(_resolve_idle_ttl_seconds())
    return int(rt.browser_idle_ttl_seconds)


def _validate_warm_pool_size(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("浏览器预热池数量必须是整数")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("浏览器预热池数量必须是整数") from exc
    if parsed < -1 or parsed > 4:
        raise ValueError("浏览器预热池数量仅支持 -1（跟随环境）或 0~4")
    return parsed


def _validate_browser_display_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "auto"
    if text not in VALID_BROWSER_DISPLAY_MODES:
        raise ValueError("浏览器显示模式无效（仅支持 auto / desktop / headless）")
    return text


def _validate_timeout(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是数字")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是有效数字") from exc
    if not math.isfinite(parsed) or parsed < MIN_TIMEOUT_SECONDS or parsed > MAX_TIMEOUT_SECONDS:
        raise ValueError(
            f"{label} 必须在 {MIN_TIMEOUT_SECONDS:g} 到 {MAX_TIMEOUT_SECONDS:g} 秒之间"
        )
    return round(parsed, 1)


def _validate_timezone(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if not _TIMEZONE_RE.fullmatch(text):
        raise ValueError("时区格式无效（示例：Asia/Shanghai、UTC）")
    return text


def load_sandbox_runtime_settings(settings_store: Any | None) -> SandboxRuntimeSettings:
    """Safely load admin-tunable sandbox quotas from app_settings, falling back to defaults."""
    if settings_store is None or not hasattr(settings_store, "get"):
        return SandboxRuntimeSettings()
    try:
        raw = settings_store.get(SANDBOX_SETTINGS_KEY)
    except Exception:
        return SandboxRuntimeSettings()
    if not isinstance(raw, dict):
        return SandboxRuntimeSettings()
    payload = raw["value"] if isinstance(raw.get("value"), dict) else raw
    try:
        code_timeout = _validate_timeout(
            payload.get("code_timeout_seconds", DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS),
            "代码执行超时",
        )
    except ValueError:
        code_timeout = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS
    try:
        skill_timeout = _validate_timeout(
            payload.get("skill_timeout_seconds", DEFAULT_SKILL_TIMEOUT_SECONDS),
            "脚本技能超时",
        )
    except ValueError:
        skill_timeout = DEFAULT_SKILL_TIMEOUT_SECONDS
    try:
        tz = _validate_timezone(payload.get("timezone", ""))
    except ValueError:
        tz = ""
    try:
        display_mode = _validate_browser_display_mode(payload.get("browser_display_mode", "auto"))
    except ValueError:
        display_mode = "auto"
    try:
        warm_pool_size = _validate_warm_pool_size(payload.get("browser_warm_pool_size", -1))
    except ValueError:
        warm_pool_size = -1
    try:
        idle_ttl_seconds = _validate_idle_ttl_seconds(payload.get("browser_idle_ttl_seconds", -1))
    except ValueError:
        idle_ttl_seconds = -1
    from .egress_proxy import (
        DEFAULT_CODING_EGRESS_MAX_MB,
        normalize_coding_egress_domains,
        validate_coding_egress_max_mb,
    )

    try:
        coding_egress_domains = normalize_coding_egress_domains(payload.get("coding_egress_domains"))
    except ValueError:
        coding_egress_domains = ()
    try:
        coding_egress_max_mb = validate_coding_egress_max_mb(
            payload.get("coding_egress_max_mb", DEFAULT_CODING_EGRESS_MAX_MB)
        )
    except ValueError:
        coding_egress_max_mb = DEFAULT_CODING_EGRESS_MAX_MB
    return SandboxRuntimeSettings(
        code_timeout_seconds=code_timeout,
        skill_timeout_seconds=skill_timeout,
        timezone=tz,
        browser_display_mode=display_mode,
        browser_warm_pool_size=warm_pool_size,
        browser_idle_ttl_seconds=idle_ttl_seconds,
        coding_egress_domains=coding_egress_domains,
        coding_egress_max_mb=coding_egress_max_mb,
    )


def save_sandbox_runtime_settings(
    settings_store: Any,
    *,
    code_timeout_seconds: float,
    skill_timeout_seconds: float,
    timezone: str = "",
    browser_display_mode: str = "auto",
    browser_warm_pool_size: int = -1,
    browser_idle_ttl_seconds: int = -1,
    coding_egress_domains: Any = None,
    coding_egress_max_mb: int | None = None,
) -> SandboxRuntimeSettings:
    """Validate and persist lightweight sandbox quotas in app_settings."""
    from .egress_proxy import (
        normalize_coding_egress_domains,
        validate_coding_egress_max_mb,
    )

    existing = (
        load_sandbox_runtime_settings(settings_store)
        if (coding_egress_domains is None or coding_egress_max_mb is None)
        else None
    )
    resolved_domains = (
        existing.coding_egress_domains
        if coding_egress_domains is None and existing is not None
        else normalize_coding_egress_domains(coding_egress_domains)
    )
    resolved_max_mb = (
        existing.coding_egress_max_mb
        if coding_egress_max_mb is None and existing is not None
        else validate_coding_egress_max_mb(coding_egress_max_mb)
    )

    validated = SandboxRuntimeSettings(
        code_timeout_seconds=_validate_timeout(code_timeout_seconds, "代码执行超时"),
        skill_timeout_seconds=_validate_timeout(skill_timeout_seconds, "脚本技能超时"),
        timezone=_validate_timezone(timezone),
        browser_display_mode=_validate_browser_display_mode(browser_display_mode),
        browser_warm_pool_size=_validate_warm_pool_size(browser_warm_pool_size),
        browser_idle_ttl_seconds=_validate_idle_ttl_seconds(browser_idle_ttl_seconds),
        coding_egress_domains=resolved_domains,
        coding_egress_max_mb=resolved_max_mb,
    )
    settings_store.set(SANDBOX_SETTINGS_KEY, validated.to_dict())
    return validated


def effective_browser_container_config(
    settings_store: Any | None = None,
) -> tuple[Any, SandboxRuntimeSettings]:
    """Combine deployment-level BrowserContainerConfig with DB-backed display mode, warm pool & timezone."""
    bcfg = load_browser_container_config()
    rt = load_sandbox_runtime_settings(settings_store)
    if rt.browser_display_mode == "desktop":
        bcfg = replace(bcfg, enable_live_desktop=True)
    elif rt.browser_display_mode == "headless":
        bcfg = replace(bcfg, enable_live_desktop=False)
    if rt.browser_warm_pool_size >= 0:
        bcfg = replace(bcfg, warm_pool_size=rt.browser_warm_pool_size)
    if rt.timezone:
        bcfg = replace(bcfg, timezone=rt.timezone)
    return bcfg, rt


def effective_sandbox_config(
    settings_store: Any | None = None,
    *,
    template: str | None = None,
) -> tuple[SandboxConfig, SandboxRuntimeSettings]:
    """Combine deployment-level SandboxConfig with DB-backed runtime settings and template."""
    from .templates import resolve_sandbox_config_for_template

    cfg = load_sandbox_config()
    rt = load_sandbox_runtime_settings(settings_store)
    if rt.timezone:
        cfg = replace(cfg, timezone=rt.timezone)
    if template is not None:
        cfg = resolve_sandbox_config_for_template(cfg, template)
        if cfg.template == "coding":
            updates: dict[str, Any] = {"egress_max_mb": rt.coding_egress_max_mb}
            if rt.coding_egress_domains:
                updates["egress_allowed_domains"] = rt.coding_egress_domains
            cfg = replace(cfg, **updates)
    return cfg, rt


def _derive_gateway_health_url(remote_url: str) -> str | None:
    base = _derive_remote_http_base(remote_url)
    return f"{base}/healthz" if base else None


def _make_executor(cfg: SandboxConfig, timeout_seconds: float):
    if cfg.backend == "remote":
        return RemoteSandboxExecutor(config=cfg, timeout_seconds=timeout_seconds)
    return DockerSandboxExecutor(config=cfg, timeout_seconds=timeout_seconds)


def _probe_templates_summary(base_cfg: SandboxConfig) -> list[dict[str, Any]]:
    from .templates import list_sandbox_templates_public

    items = list_sandbox_templates_public(base_cfg)
    if base_cfg.backend == "docker":
        docker_bin = shutil.which("docker")
        docker_env = safe_docker_env()
        for item in items:
            ready = False
            if docker_bin:
                try:
                    verify_docker_image(
                        docker_bin,
                        str(item["image"]),
                        docker_env,
                        dockerfile_hint=str(item["dockerfile"]),
                    )
                    ready = True
                except SandboxUnavailableError:
                    ready = False
            item["image_ready"] = ready
    return items


def probe_sandbox_status(
    settings_store: Any | None = None,
    *,
    run_smoke_test: bool = False,
) -> dict[str, Any]:
    """Inspect sandbox deployment posture, connectivity, and optional live smoke test."""
    rt = load_sandbox_runtime_settings(settings_store)
    config_error: str | None = None
    env_cfg: SandboxConfig | None = None
    try:
        env_cfg = load_sandbox_config()
    except SandboxUnavailableError as exc:
        config_error = str(exc)

    if env_cfg is None:
        return {
            "health": {
                "status": "unavailable",
                "error": config_error,
                "fix_hint": "请检查环境变量 NOVA_STUDIO_SANDBOX_BACKEND（仅支持 docker 或 remote）。",
            },
            "runtime_policy": {"ok": False, "error": config_error},
            "deployment": None,
            "settings": rt.to_dict(),
            "limits": {
                "min_timeout_seconds": MIN_TIMEOUT_SECONDS,
                "max_timeout_seconds": MAX_TIMEOUT_SECONDS,
                "common_timezones": list(COMMON_TIMEZONES),
            },
            "smoke_test": None,
        }

    cfg = replace(env_cfg, timezone=rt.timezone) if rt.timezone else env_cfg
    policy_ok = True
    policy_error: str | None = None
    try:
        validate_docker_runtime_policy(cfg)
    except SandboxUnavailableError as exc:
        policy_ok = False
        policy_error = str(exc)

    deployment: dict[str, Any] = {
        "backend": cfg.backend,
        "image": cfg.image,
        "docker_runtime": cfg.docker_runtime or "default",
        "allow_runc_in_production": cfg.allow_runc_in_production,
        "memory_limit": cfg.memory_limit,
        "cpus": cfg.cpus,
        "pids_limit": cfg.pids_limit,
        "tmpfs_size": cfg.tmpfs_size,
        "timezone": cfg.timezone,
        "env_timezone": env_cfg.timezone,
        "remote_url": cfg.remote_url if cfg.backend == "remote" else "",
        "remote_urls": list(parse_remote_sandbox_urls(cfg.remote_url)) if cfg.backend == "remote" else [],
        "remote_token_configured": bool(cfg.remote_token),
        "warm_pool_size": cfg.warm_pool_size,
        "warm_pool_ttl_seconds": cfg.warm_pool_ttl_seconds,
        "preimport_modules": list(cfg.preimport_modules),
        "preinstalled_packages": list(SANDBOX_PREINSTALLED_PACKAGES),
        "templates": _probe_templates_summary(cfg),
        "security_flags": [
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
        ],
    }

    health: dict[str, Any]
    if cfg.backend == "docker":
        docker_bin = shutil.which("docker")
        docker_env = safe_docker_env()
        docker_installed = bool(docker_bin)
        daemon_reachable = False
        docker_version = ""
        image_ready = False
        error_msg: str | None = None
        fix_hint: str | None = None

        if not docker_bin:
            error_msg = "未检测到 docker 客户端命令。"
            fix_hint = "请安装并启动 Docker Desktop / Docker Engine，或切换为 remote 远程沙箱网关。"
        else:
            try:
                proc = subprocess.run(
                    [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                    env=docker_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if proc.returncode == 0:
                    daemon_reachable = True
                    docker_version = (proc.stdout or "").strip()
                else:
                    error_msg = (proc.stderr or proc.stdout or "Docker 守护进程未响应").strip()[:200]
                    fix_hint = "请确认 Docker 服务已启动且当前进程有权限访问 Docker Socket。"
            except (OSError, subprocess.TimeoutExpired) as exc:
                error_msg = f"检查 Docker 服务失败: {exc}"
                fix_hint = "请确认 Docker 服务运行正常后重试。"

            if daemon_reachable:
                try:
                    verify_docker_image(docker_bin, cfg.image, docker_env)
                    image_ready = True
                except SandboxUnavailableError as exc:
                    error_msg = str(exc)
                    fix_hint = f"docker build -f Dockerfile.sandbox -t {cfg.image} ."

        status = (
            "healthy"
            if (docker_installed and daemon_reachable and image_ready and policy_ok)
            else ("degraded" if (docker_installed and daemon_reachable and image_ready and not policy_ok) else "unavailable")
        )
        health = {
            "status": status,
            "docker_installed": docker_installed,
            "daemon_reachable": daemon_reachable,
            "docker_version": docker_version,
            "image_ready": image_ready,
            "error": error_msg or policy_error,
            "fix_hint": fix_hint,
        }
    else:
        static_urls = list(parse_remote_sandbox_urls(cfg.remote_url))
        node_meta: dict[str, dict[str, Any]] = {}
        if static_urls:
            discovery_mode = "static"
            remote_urls = static_urls
        elif is_auto_gateway_url(cfg.remote_url) or is_gateway_registry_enabled():
            discovery_mode = "registry"
            live_nodes = SandboxGatewayRegistryStore().list_live_nodes(kind="code", include_draining=True)
            remote_urls = [node["ws_url"] for node in live_nodes]
            node_meta = {node["ws_url"]: node for node in live_nodes}
        else:
            discovery_mode = "static"
            remote_urls = []
        deployment["discovery_mode"] = discovery_mode
        deployment["remote_urls"] = remote_urls
        gateways: list[dict[str, Any]] = []
        gateway_health: dict[str, Any] | None = None
        first_error: str | None = None
        fix_hint: str | None = None
        if not remote_urls:
            if discovery_mode == "registry":
                first_error = "数据库注册表中暂无可用远程沙箱网关。"
                fix_hint = "请确认 nova_sandbox_gateway.py 已配置 NOVA_STUDIO_SANDBOX_GATEWAY_ADVERTISE_URL 与数据库地址并上报心跳。"
            else:
                first_error = "未配置有效的远程沙箱网关地址（需为 ws:// 或 wss://）。"
                fix_hint = "请检查环境变量 NOVA_STUDIO_SANDBOX_REMOTE_URL（可填 auto 启用数据库自注册发现）。"
        else:
            with httpx2.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
                for raw_url in remote_urls:
                    meta = node_meta.get(raw_url, {})
                    health_url = _derive_gateway_health_url(raw_url)
                    if not health_url:
                        err = f"无效的远程沙箱网关地址 ({raw_url})，需为 ws:// 或 wss://。"
                        if first_error is None:
                            first_error = err
                            fix_hint = "请检查环境变量 NOVA_STUDIO_SANDBOX_REMOTE_URL。"
                        gateways.append(
                            {
                                "url": raw_url,
                                "health_url": None,
                                "gateway_id": str(meta.get("gateway_id") or ""),
                                "gateway_status": str(meta.get("status") or ""),
                                "reachable": False,
                                "status": "unavailable",
                                "image": "",
                                "runtime": "",
                                "warm_pool_size": 0,
                                "warm_pool_ready": 0,
                                "persistent_sessions": {},
                                "error": err,
                            }
                        )
                        continue
                    try:
                        resp = client.get(health_url)
                        payload = resp.json()
                        if isinstance(payload, dict) and payload.get("status") == "ok":
                            pstats = payload.get("persistent_sessions")
                            gw_entry = {
                                "url": raw_url,
                                "health_url": health_url,
                                "gateway_id": str(payload.get("gateway_id") or meta.get("gateway_id") or ""),
                                "gateway_status": str(payload.get("gateway_status") or meta.get("status") or "active"),
                                "reachable": True,
                                "status": "healthy",
                                "image": str(payload.get("image", "") or ""),
                                "runtime": str(payload.get("runtime", "") or "default"),
                                "warm_pool_size": int(payload.get("warm_pool_size", 0) or 0),
                                "warm_pool_ready": int(payload.get("warm_pool_ready", 0) or 0),
                                "persistent_sessions": dict(pstats) if isinstance(pstats, dict) else {},
                                "error": None,
                            }
                            gateways.append(gw_entry)
                            if gateway_health is None:
                                gateway_health = {
                                    "image": gw_entry["image"],
                                    "runtime": gw_entry["runtime"],
                                    "warm_pool_size": gw_entry["warm_pool_size"],
                                    "warm_pool_ready": gw_entry["warm_pool_ready"],
                                    "preimport": list(payload.get("preimport") or []),
                                }
                            else:
                                gateway_health["warm_pool_size"] += gw_entry["warm_pool_size"]
                                gateway_health["warm_pool_ready"] += gw_entry["warm_pool_ready"]
                        else:
                            err = "远程沙箱网关 /healthz 返回异常状态。"
                            if first_error is None:
                                first_error = err
                            gateways.append(
                                {
                                    "url": raw_url,
                                    "health_url": health_url,
                                    "gateway_id": str(meta.get("gateway_id") or ""),
                                    "gateway_status": str(meta.get("status") or ""),
                                    "reachable": False,
                                    "status": "unavailable",
                                    "image": "",
                                    "runtime": "",
                                    "warm_pool_size": 0,
                                    "warm_pool_ready": 0,
                                    "persistent_sessions": {},
                                    "error": err,
                                }
                            )
                    except (httpx2.HTTPError, TimeoutError, OSError, ValueError) as exc:
                        err = f"无法连接远程沙箱网关 ({health_url}): {exc}"
                        if first_error is None:
                            first_error = err
                            fix_hint = "请确认 nova_sandbox_gateway.py 进程已启动且网络可达。"
                        gateways.append(
                            {
                                "url": raw_url,
                                "health_url": health_url,
                                "gateway_id": str(meta.get("gateway_id") or ""),
                                "gateway_status": str(meta.get("status") or ""),
                                "reachable": False,
                                "status": "unavailable",
                                "image": "",
                                "runtime": "",
                                "warm_pool_size": 0,
                                "warm_pool_ready": 0,
                                "persistent_sessions": {},
                                "error": err,
                            }
                        )

        healthy_count = sum(1 for g in gateways if g["reachable"])
        if gateways and healthy_count == len(gateways):
            agg_status = "healthy"
            error_msg = None
            fix_hint = None
        elif healthy_count > 0:
            agg_status = "degraded"
            error_msg = first_error
        else:
            agg_status = "unavailable"
            error_msg = first_error

        health = {
            "status": agg_status,
            "discovery_mode": discovery_mode,
            "gateway_reachable": healthy_count > 0,
            "gateway_count": len(gateways),
            "healthy_gateway_count": healthy_count,
            "gateways": gateways,
            "gateway_health": gateway_health,
            "error": error_msg,
            "fix_hint": fix_hint,
        }

    smoke_test: dict[str, Any] | None = None
    if run_smoke_test:
        started = time.monotonic()
        executor = None
        try:
            executor = _make_executor(cfg, 10.0)
            executor.send_tools({})
            out = executor(
                "import datetime, os, sys\n"
                "try:\n"
                "    import pandas\n"
                "    has_pandas = True\n"
                "except Exception:\n"
                "    has_pandas = False\n"
                "offset = datetime.datetime.now().astimezone().utcoffset()\n"
                "{\n"
                "    'uid': os.getuid(),\n"
                "    'python_version': sys.version.split()[0],\n"
                "    'tz_offset_hours': round(offset.total_seconds() / 3600, 1) if offset is not None else 0,\n"
                "    'has_pandas': has_pandas,\n"
                "}\n"
            )
            elapsed_ms = round((time.monotonic() - started) * 1000)
            smoke_test = {
                "ok": True,
                "latency_ms": elapsed_ms,
                **(out.output if isinstance(out.output, dict) else {}),
            }
        except Exception as exc:
            smoke_test = {
                "ok": False,
                "latency_ms": round((time.monotonic() - started) * 1000),
                "error": str(exc),
            }
        finally:
            if executor is not None:
                executor.close()

    env_bcfg = load_browser_container_config()
    bcfg, _ = effective_browser_container_config(settings_store)
    browser_policy_ok = True
    browser_policy_error: str | None = None
    try:
        validate_container_runtime(
            bcfg.docker_runtime,
            allow_runc_in_production=bcfg.allow_runc_in_production,
            label="浏览器沙箱",
        )
    except SandboxUnavailableError as exc:
        browser_policy_ok = False
        browser_policy_error = str(exc)

    from ..browser.remote_client import (
        RemoteBrowserGatewayClient,
        is_remote_browser_enabled,
        parse_remote_browser_urls,
    )

    remote_browser_enabled = is_remote_browser_enabled()
    browser_image_ready = False
    internal_network_verified: bool | None = None
    if not remote_browser_enabled and cfg.backend == "docker" and health.get("daemon_reachable"):
        docker_bin_b = shutil.which("docker")
        if docker_bin_b:
            try:
                verify_docker_image(
                    docker_bin_b,
                    bcfg.image,
                    safe_docker_env(),
                    dockerfile_hint="Dockerfile.browser",
                )
                browser_image_ready = True
            except SandboxUnavailableError:
                browser_image_ready = False
            if bcfg.docker_network:
                from .container_runtime import verify_internal_docker_network

                try:
                    internal_network_verified = verify_internal_docker_network(
                        docker_bin_b,
                        bcfg.docker_network,
                        safe_docker_env(),
                    )
                except SandboxUnavailableError:
                    internal_network_verified = False

    warm_pool_ready = 0
    if bcfg.warm_pool_size > 0:
        from ..browser.session import get_browser_warm_pool

        try:
            pool = get_browser_warm_pool(bcfg)
            if pool is not None:
                warm_pool_ready = int(pool.stats().get("ready", 0))
        except Exception:
            warm_pool_ready = 0

    capability_enabled: bool | None = None
    policy_mode: str | None = None
    policy_max_conns: int | None = None
    policy_per_host_rpm: int | None = None
    policy_max_egress_mb: int | None = None
    policy_allow_http: bool | None = None
    try:
        from ..bot_manager import bot_manager
        from ..capabilities import load_capability_snapshot

        snap = load_capability_snapshot(bot_manager)
        capability_enabled = bool(snap.enabled("browser", "agent"))
        policy_mode = str(snap.browser.mode)
        policy_max_conns = int(snap.browser.max_concurrent_connections)
        policy_per_host_rpm = int(snap.browser.per_host_requests_per_minute)
        policy_max_egress_mb = int(snap.browser.max_egress_mb)
        policy_allow_http = bool(snap.browser.allow_http)
    except Exception:
        capability_enabled = None
        policy_mode = None
        policy_max_conns = None
        policy_per_host_rpm = None
        policy_max_egress_mb = None
        policy_allow_http = None

    from ..browser.session import _resolve_idle_ttl_seconds, persistent_browser_sessions

    remote_browser_probe: dict[str, Any] | None = None
    remote_browser_urls: list[str] = []
    browser_active_sessions = int(persistent_browser_sessions.stats()["active_sessions"])
    if remote_browser_enabled:
        remote_client = RemoteBrowserGatewayClient()
        remote_browser_urls = list(parse_remote_browser_urls(remote_client.config.remote_url))
        remote_browser_probe = remote_client.probe_health()
        browser_active_sessions = int(remote_browser_probe.get("active_sessions", 0) or 0)
        browser_image_ready = bool(remote_browser_probe.get("gateway_reachable"))

    browser_sandbox: dict[str, Any] = {
        "backend": "remote" if remote_browser_enabled else "docker",
        "image": bcfg.image,
        "image_ready": browser_image_ready,
        "capability_enabled": capability_enabled,
        "policy_mode": policy_mode,
        "max_concurrent_connections": policy_max_conns,
        "per_host_requests_per_minute": policy_per_host_rpm,
        "max_egress_mb": policy_max_egress_mb,
        "allow_http": policy_allow_http,
        "live_desktop_enabled": bool(bcfg.enable_live_desktop),
        "env_live_desktop": bool(env_bcfg.enable_live_desktop),
        "runtime_policy_ok": browser_policy_ok,
        "runtime_policy_error": browser_policy_error,
        "memory_limit": bcfg.memory_limit,
        "cpus": bcfg.cpus,
        "pids_limit": bcfg.pids_limit,
        "shm_size": bcfg.shm_size,
        "tmpfs_size": bcfg.tmpfs_size,
        "docker_network": bcfg.docker_network,
        "require_internal_network": bcfg.require_internal_network,
        "internal_network_verified": internal_network_verified,
        "external_proxy_configured": bool(bcfg.external_proxy_url),
        "warm_pool_size": bcfg.warm_pool_size,
        "warm_pool_ready": warm_pool_ready,
        "env_warm_pool_size": int(env_bcfg.warm_pool_size),
        "idle_ttl_seconds": resolve_effective_browser_idle_ttl(rt),
        "env_idle_ttl_seconds": int(_resolve_idle_ttl_seconds()),
        "active_sessions": browser_active_sessions,
        "fix_hint": (
            remote_browser_probe.get("error")
            if remote_browser_enabled and remote_browser_probe is not None and not remote_browser_probe.get("gateway_reachable")
            else (
                f"docker build -f Dockerfile.browser -t {bcfg.image} ."
                if (not remote_browser_enabled and not browser_image_ready)
                else None
            )
        ),
    }
    if remote_browser_enabled and remote_browser_probe is not None:
        browser_sandbox.update(
            {
                "discovery_mode": str(remote_browser_probe.get("discovery_mode") or "static"),
                "remote_urls": list(remote_browser_probe.get("remote_urls") or remote_browser_urls),
                "gateway_reachable": bool(remote_browser_probe.get("gateway_reachable")),
                "gateway_count": int(remote_browser_probe.get("gateway_count", 0) or 0),
                "healthy_gateway_count": int(remote_browser_probe.get("healthy_gateway_count", 0) or 0),
                "gateways": list(remote_browser_probe.get("gateways") or []),
            }
        )

    from .egress_proxy import CODING_EGRESS_PRESETS

    coding_sandbox: dict[str, Any] = {
        "image": "",
        "image_ready": False,
        "egress_enabled": False,
        "egress_domains": [],
        "egress_max_mb": rt.coding_egress_max_mb,
        "egress_presets": CODING_EGRESS_PRESETS,
        "docker_network": "",
        "require_internal_network": False,
        "internal_network_verified": None,
        "external_proxy_configured": False,
        "runtime_policy_ok": True,
        "runtime_policy_error": None,
    }
    try:
        coding_cfg, _ = effective_sandbox_config(settings_store, template="coding")
        coding_policy_ok = True
        coding_policy_error: str | None = None
        try:
            validate_docker_runtime_policy(coding_cfg)
        except SandboxUnavailableError as exc:
            coding_policy_ok = False
            coding_policy_error = str(exc)
        coding_image_ready = False
        coding_net_verified: bool | None = None
        if cfg.backend == "docker" and health.get("daemon_reachable"):
            docker_bin_c = shutil.which("docker")
            if docker_bin_c:
                try:
                    verify_docker_image(
                        docker_bin_c,
                        coding_cfg.image,
                        safe_docker_env(),
                        dockerfile_hint="Dockerfile.sandbox.coding",
                    )
                    coding_image_ready = True
                except SandboxUnavailableError:
                    coding_image_ready = False
                if coding_cfg.egress_docker_network:
                    from .container_runtime import verify_internal_docker_network

                    try:
                        coding_net_verified = verify_internal_docker_network(
                            docker_bin_c,
                            coding_cfg.egress_docker_network,
                            safe_docker_env(),
                        )
                    except SandboxUnavailableError:
                        coding_net_verified = False
        coding_sandbox.update(
            {
                "image": coding_cfg.image,
                "image_ready": coding_image_ready,
                "egress_enabled": bool(coding_cfg.egress_allowed_domains),
                "egress_domains": list(coding_cfg.egress_allowed_domains),
                "egress_max_mb": int(coding_cfg.egress_max_mb),
                "docker_network": coding_cfg.egress_docker_network,
                "require_internal_network": bool(coding_cfg.egress_require_internal_network),
                "internal_network_verified": coding_net_verified,
                "external_proxy_configured": bool(coding_cfg.egress_external_proxy_url),
                "runtime_policy_ok": coding_policy_ok,
                "runtime_policy_error": coding_policy_error,
            }
        )
    except SandboxUnavailableError as exc:
        coding_sandbox["runtime_policy_ok"] = False
        coding_sandbox["runtime_policy_error"] = str(exc)

    return {
        "health": health,
        "runtime_policy": {"ok": policy_ok, "error": policy_error},
        "deployment": deployment,
        "coding_sandbox": coding_sandbox,
        "browser_sandbox": browser_sandbox,
        "settings": rt.to_dict(),
        "limits": {
            "min_timeout_seconds": MIN_TIMEOUT_SECONDS,
            "max_timeout_seconds": MAX_TIMEOUT_SECONDS,
            "common_timezones": list(COMMON_TIMEZONES),
        },
        "smoke_test": smoke_test,
    }


__all__ = [
    "COMMON_TIMEZONES",
    "DEFAULT_SKILL_TIMEOUT_SECONDS",
    "MAX_TIMEOUT_SECONDS",
    "MIN_TIMEOUT_SECONDS",
    "SANDBOX_SETTINGS_KEY",
    "SandboxRuntimeSettings",
    "VALID_BROWSER_DISPLAY_MODES",
    "effective_browser_container_config",
    "effective_sandbox_config",
    "load_sandbox_runtime_settings",
    "probe_sandbox_status",
    "resolve_effective_browser_idle_ttl",
    "save_sandbox_runtime_settings",
]
