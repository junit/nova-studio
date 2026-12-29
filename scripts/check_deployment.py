#!/usr/bin/env python3
"""Fail-closed unified pre-deployment verifier for SQLite (single-host) and PostgreSQL (cluster) modes."""

from __future__ import annotations

import argparse
from contextlib import suppress
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.agent.sandbox.container_runtime import (  # noqa: E402
    load_browser_container_config,
    safe_docker_env,
    validate_docker_runtime_policy,
    verify_docker_image,
    verify_internal_docker_network,
)
from core.agent.sandbox.protocol import (  # noqa: E402
    SandboxUnavailableError,
    load_sandbox_config,
)
from core.agent.sandbox.templates import (  # noqa: E402
    SANDBOX_TEMPLATE_CODING,
    resolve_sandbox_config_for_template,
)
from core.blob_store import is_db_blob_store_enabled  # noqa: E402
from core.db_backend import (  # noqa: E402
    PostgresConnection,
    ensure_postgres_compat_functions,
    is_postgres_url,
    mask_postgres_url,
    normalize_postgres_url,
)
from core.env_vault import EnvVaultConfigurationError, VaultKeyring  # noqa: E402
from core.extensions.quotas import initialize_accounting as initialize_quota_accounting  # noqa: E402
from core.persistence import database_path  # noqa: E402
from scripts import check_sqlite_deployment  # noqa: E402
from scripts.migrate_sqlite_to_postgres import _bootstrap_postgres_schemas  # noqa: E402

REQUIRED_PG_TABLES: tuple[str, ...] = (
    "app_settings",
    "bots",
    "protocol_credential_profiles",
    "protocol_service_environments",
    "protocol_catalog_services",
    "shared_blobs",
    "agent_runs",
    "agent_run_commands",
    "extension_leases",
    "extension_storage_meta",
)
MIN_POSTGRES_VERSION_NUM = 140000


def check_postgres_deployment(
    postgres_dsn: str,
    *,
    require_master_key: bool = True,
    bootstrap: bool = False,
) -> dict[str, Any]:
    """Run fail-closed readiness checks against a target PostgreSQL deployment."""
    norm_dsn = normalize_postgres_url(postgres_dsn)
    masked_target = mask_postgres_url(norm_dsn)
    checks: dict[str, Any] = {}
    errors: list[str] = []

    # 1. Driver check
    missing_drivers: list[str] = []
    for mod in ("psycopg", "psycopg_pool"):
        try:
            importlib.import_module(mod)
        except ImportError:
            missing_drivers.append(mod)
    checks["driver"] = {
        "ok": not missing_drivers,
        "missing": missing_drivers,
    }
    if missing_drivers:
        errors.append(
            f"缺少 PostgreSQL 运行驱动 ({', '.join(missing_drivers)})，请安装 psycopg[binary] 与 psycopg-pool"
        )

    # 2. Shared Vault master key check
    raw_master_key = (
        os.environ.get("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", "").strip()
        or os.environ.get("NOVA_STUDIO_EXTENSION_MASTER_KEY", "").strip()
    )
    key_ok = True
    key_error = ""
    if require_master_key and not raw_master_key:
        key_ok = False
        key_error = "多副本/PostgreSQL 部署必须显式配置 NOVA_STUDIO_CREDENTIAL_MASTER_KEY（32 字节 Base64 主密钥）"
    else:
        try:
            VaultKeyring(db_path=norm_dsn)
        except EnvVaultConfigurationError as exc:
            key_ok = False
            key_error = str(exc)
    checks["master_key"] = {
        "ok": key_ok,
        "explicit_env_configured": bool(raw_master_key),
        "required": bool(require_master_key),
        **({"error": key_error} if key_error else {}),
    }
    if not key_ok:
        errors.append(key_error)

    # 3. Blob store check
    blob_db_enabled = is_db_blob_store_enabled(norm_dsn)
    checks["blob_store"] = {
        "ok": blob_db_enabled,
        "mode": "db" if blob_db_enabled else "local",
    }
    if not blob_db_enabled:
        errors.append("PostgreSQL 集群模式不能禁用共享数据库 Blob 存储 (NOVA_STUDIO_BLOB_STORE)")

    # 4 & 5. Connectivity, PG version, and schema/functions check
    connectivity_ok = False
    server_version_num: int | None = None
    schema_ok = False
    missing_tables: list[str] = list(REQUIRED_PG_TABLES)
    has_json_extract = False
    has_lease_queue_seq = False

    if not missing_drivers:
        conn = None
        try:
            psycopg = importlib.import_module("psycopg")
            raw_conn = psycopg.connect(norm_dsn, connect_timeout=3, autocommit=True)
            conn = PostgresConnection(norm_dsn, raw_conn=raw_conn)
            ping_row = conn.execute("SELECT 1").fetchone()
            ver_row = conn.execute("SHOW server_version_num").fetchone()
            if ver_row is not None:
                with suppress(TypeError, ValueError):
                    server_version_num = int(str(ver_row[0]).strip())
            if ping_row is None or int(ping_row[0]) != 1:
                errors.append("PostgreSQL SELECT 1 探活异常")
            elif server_version_num is None or server_version_num < MIN_POSTGRES_VERSION_NUM:
                errors.append(
                    f"PostgreSQL 版本过低 ({server_version_num})，要求 >= 14.0 ({MIN_POSTGRES_VERSION_NUM})"
                )
            else:
                connectivity_ok = True

            if bootstrap:
                ensure_postgres_compat_functions(conn, norm_dsn)
                _bootstrap_postgres_schemas(conn)
                initialize_quota_accounting(conn)

            fn_row = conn.execute(
                "SELECT 1 FROM pg_proc WHERE proname = 'json_extract' LIMIT 1"
            ).fetchone()
            has_json_extract = fn_row is not None

            table_rows = conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
            ).fetchall()
            present_tables = {str(r[0]).lower() for r in table_rows}
            missing_tables = [t for t in REQUIRED_PG_TABLES if t not in present_tables]

            col_rows = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'extension_leases'"
            ).fetchall()
            lease_cols = {str(r[0]).lower() for r in col_rows}
            has_lease_queue_seq = "queue_seq" in lease_cols

            schema_ok = has_json_extract and not missing_tables and has_lease_queue_seq
            if not has_json_extract:
                errors.append("PostgreSQL 缺少 json_extract(TEXT, TEXT) 兼容函数")
            if missing_tables:
                errors.append("PostgreSQL 缺少核心业务表: " + ", ".join(missing_tables))
            elif not has_lease_queue_seq:
                errors.append("extension_leases 表缺少 queue_seq 列，请执行迁移/Schema 升级")
        except Exception as exc:
            errors.append(f"PostgreSQL 连接或校验失败: {type(exc).__name__}")
        finally:
            if conn is not None:
                with suppress(Exception):
                    conn.close()

    checks["connectivity"] = {
        "ok": connectivity_ok,
        "server_version_num": server_version_num,
        "min_required_version_num": MIN_POSTGRES_VERSION_NUM,
    }
    checks["schema"] = {
        "ok": schema_ok,
        "has_json_extract": has_json_extract,
        "has_lease_queue_seq": has_lease_queue_seq,
        "missing_tables": missing_tables,
        "bootstrapped": bool(bootstrap),
    }

    return {
        "backend": "postgresql",
        "target": masked_target,
        "passed": len(errors) == 0,
        "checks": checks,
        "errors": errors,
    }


def _inspect_docker_runtime_registered(
    docker_bin: str,
    runtime_name: str,
    env: dict[str, str],
) -> tuple[bool, list[str], str]:
    """Verify dockerd has registered the requested OCI runtime (e.g. runsc or kata)."""
    try:
        proc = subprocess.run(
            [docker_bin, "info", "--format", "{{json .Runtimes}}"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, [], f"无法连接 Docker 守护进程检查 runtime '{runtime_name}': {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        return False, [], f"docker info 失败（{detail or 'returncode != 0'}）"
    try:
        runtimes = json.loads((proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        return False, [], "docker info 返回的 .Runtimes JSON 无法解析"
    if not isinstance(runtimes, dict):
        return False, [], "docker info 返回的 .Runtimes 结构异常"
    names = sorted(str(k) for k in runtimes.keys())
    lower_map = {name.lower() for name in names}
    if runtime_name.strip().lower() not in lower_map:
        return (
            False,
            names,
            f"Docker 未注册运行时 '{runtime_name}'（当前已注册：{', '.join(names) or '无'}）。"
            "请检查 /etc/docker/daemon.json 并重启 dockerd。",
        )
    return True, names, ""


def check_sandbox_isolation(
    *,
    platform_name: str | None = None,
    app_env: str | None = None,
    check_coding: bool = False,
    check_browser: bool = False,
    check_docker_daemon: bool = True,
    docker_bin: str | None = None,
) -> dict[str, Any]:
    """Fail-closed sandbox isolation verifier for Linux gVisor (runsc) / Kata / internal networks."""
    eff_platform = (platform_name if platform_name is not None else sys.platform).lower()
    eff_env = (
        app_env
        if app_env is not None
        else (os.environ.get("NOVA_STUDIO_APP_ENV") or os.environ.get("APP_ENV") or "")
    ).strip().lower()
    errors: list[str] = []
    warnings: list[str] = []
    subchecks: dict[str, Any] = {}

    try:
        cfg = load_sandbox_config()
    except SandboxUnavailableError as exc:
        return {
            "ok": False,
            "backend": "invalid",
            "platform": eff_platform,
            "app_env": eff_env,
            "docker_runtime": "",
            "subchecks": {"config": {"ok": False, "error": str(exc)}},
            "errors": [str(exc)],
            "warnings": warnings,
        }

    subchecks["config"] = {
        "ok": True,
        "backend": cfg.backend,
        "image": cfg.image,
        "docker_runtime": cfg.docker_runtime,
        "allow_runc_in_production": cfg.allow_runc_in_production,
    }

    if cfg.backend == "remote":
        token_ok = True
        if cfg.remote_url:
            if eff_env in {"prod", "production"} and not cfg.remote_token:
                token_ok = False
                errors.append(
                    "生产环境配置了 NOVA_STUDIO_SANDBOX_REMOTE_URL 时必须同时配置 NOVA_STUDIO_SANDBOX_REMOTE_TOKEN。"
                )
            subchecks["remote"] = {
                "ok": token_ok,
                "mode": "static_url",
                "remote_token_configured": bool(cfg.remote_token),
            }
        else:
            warnings.append(
                "未配置静态 NOVA_STUDIO_SANDBOX_REMOTE_URL，将使用 PostgreSQL 网关自注册与调度模式；"
                "请在各独立网关节点执行 check_deployment.py --sandbox-only 核查 runsc/kata 与隔离网络。"
            )
            subchecks["remote"] = {
                "ok": True,
                "mode": "pg_gateway_discovery",
                "remote_token_configured": bool(cfg.remote_token),
            }
        return {
            "ok": len(errors) == 0,
            "backend": cfg.backend,
            "platform": eff_platform,
            "app_env": eff_env,
            "docker_runtime": cfg.docker_runtime,
            "subchecks": subchecks,
            "errors": errors,
            "warnings": warnings,
        }

    # Docker backend policy checks (analytics code sandbox)
    try:
        validate_docker_runtime_policy(
            cfg.docker_runtime,
            allow_runc_in_production=cfg.allow_runc_in_production,
            platform_name=eff_platform,
            app_env=eff_env,
            label="沙箱",
        )
        subchecks["runtime_policy"] = {
            "ok": True,
            "docker_runtime": cfg.docker_runtime or "runc(default)",
        }
        if (
            eff_platform.startswith("linux")
            and eff_env in {"prod", "production"}
            and (cfg.docker_runtime or "").strip().lower() in {"", "runc"}
            and cfg.allow_runc_in_production
        ):
            warnings.append("已显式放行 Linux 生产默认 runc；请确认仅用于单租户独立 VM 节点。")
    except SandboxUnavailableError as exc:
        subchecks["runtime_policy"] = {"ok": False, "error": str(exc)}
        errors.append(str(exc))

    coding_cfg = None
    if check_coding:
        try:
            coding_cfg = resolve_sandbox_config_for_template(cfg, SANDBOX_TEMPLATE_CODING)
            if coding_cfg.egress_allowed_domains or coding_cfg.egress_require_internal_network:
                validate_docker_runtime_policy(
                    coding_cfg.docker_runtime,
                    allow_runc_in_production=coding_cfg.allow_runc_in_production,
                    docker_network=coding_cfg.egress_docker_network,
                    allow_bridge_in_production=coding_cfg.egress_allow_bridge_in_production,
                    require_isolated_network_in_prod=bool(coding_cfg.egress_allowed_domains),
                    platform_name=eff_platform,
                    app_env=eff_env,
                    label="Coding 沙箱",
                )
            subchecks["coding_policy"] = {
                "ok": True,
                "image": coding_cfg.image,
                "egress_enabled": bool(coding_cfg.egress_allowed_domains),
                "docker_network": coding_cfg.egress_docker_network,
                "require_internal_network": coding_cfg.egress_require_internal_network,
            }
        except SandboxUnavailableError as exc:
            subchecks["coding_policy"] = {"ok": False, "error": str(exc)}
            errors.append(str(exc))

    browser_cfg = None
    if check_browser:
        try:
            browser_cfg = load_browser_container_config()
            validate_docker_runtime_policy(
                browser_cfg.docker_runtime,
                allow_runc_in_production=browser_cfg.allow_runc_in_production,
                docker_network=browser_cfg.docker_network,
                allow_bridge_in_production=browser_cfg.allow_bridge_in_production,
                platform_name=eff_platform,
                app_env=eff_env,
                label="浏览器沙箱",
            )
            subchecks["browser_policy"] = {
                "ok": True,
                "image": browser_cfg.image,
                "docker_network": browser_cfg.docker_network,
                "require_internal_network": browser_cfg.require_internal_network,
            }
        except SandboxUnavailableError as exc:
            subchecks["browser_policy"] = {"ok": False, "error": str(exc)}
            errors.append(str(exc))

    if check_docker_daemon:
        resolved_docker = docker_bin or shutil.which("docker")
        if not resolved_docker:
            msg = "未找到 docker CLI，无法检查容器运行时、镜像与隔离网络。"
            subchecks["docker_cli"] = {"ok": False, "error": msg}
            errors.append(msg)
        else:
            subchecks["docker_cli"] = {"ok": True, "path": resolved_docker}
            env = safe_docker_env()
            if (cfg.docker_runtime or "").strip():
                rt_ok, registered, rt_err = _inspect_docker_runtime_registered(
                    resolved_docker,
                    cfg.docker_runtime.strip(),
                    env,
                )
                subchecks["docker_runtime_registered"] = {
                    "ok": rt_ok,
                    "requested": cfg.docker_runtime.strip(),
                    "registered": registered,
                    **({"error": rt_err} if rt_err else {}),
                }
                if not rt_ok:
                    errors.append(rt_err)

            image_checks: dict[str, Any] = {}
            image_targets: list[tuple[str, str, str]] = [
                ("analytics", cfg.image, "Dockerfile.sandbox"),
            ]
            if coding_cfg is not None:
                image_targets.append(("coding", coding_cfg.image, "Dockerfile.sandbox.coding"))
            if browser_cfg is not None:
                image_targets.append(("browser", browser_cfg.image, "Dockerfile.browser"))
            for key, image, dockerfile_hint in image_targets:
                try:
                    verify_docker_image(resolved_docker, image, env, dockerfile_hint=dockerfile_hint)
                    image_checks[key] = {"ok": True, "image": image}
                except SandboxUnavailableError as exc:
                    image_checks[key] = {"ok": False, "image": image, "error": str(exc)}
                    errors.append(str(exc))
            subchecks["images"] = image_checks

            net_targets: list[tuple[str, str, bool]] = []
            if coding_cfg is not None and (
                coding_cfg.egress_docker_network
                or coding_cfg.egress_require_internal_network
            ):
                net_targets.append(
                    (
                        "coding_network",
                        coding_cfg.egress_docker_network,
                        coding_cfg.egress_require_internal_network or bool(coding_cfg.egress_allowed_domains),
                    )
                )
            if browser_cfg is not None and (
                browser_cfg.docker_network or browser_cfg.require_internal_network
            ):
                net_targets.append(
                    ("browser_network", browser_cfg.docker_network, browser_cfg.require_internal_network)
                )
            net_checks: dict[str, Any] = {}
            for key, net_name, must_be_internal in net_targets:
                if not net_name:
                    msg = f"{key} 已启用 --internal 强校验，但未配置隔离网络名称。"
                    net_checks[key] = {"ok": False, "error": msg}
                    errors.append(msg)
                    continue
                try:
                    is_internal = verify_internal_docker_network(resolved_docker, net_name, env)
                    if must_be_internal and not is_internal:
                        msg = (
                            f"Docker 网络 '{net_name}' 未启用 --internal。"
                            f"请重建隔离网络：docker network create --internal {net_name}"
                        )
                        net_checks[key] = {"ok": False, "network": net_name, "internal": False, "error": msg}
                        errors.append(msg)
                    else:
                        net_checks[key] = {"ok": True, "network": net_name, "internal": is_internal}
                        if not is_internal:
                            warnings.append(f"Docker 网络 '{net_name}' 非 --internal 网络。")
                except SandboxUnavailableError as exc:
                    net_checks[key] = {"ok": False, "network": net_name, "error": str(exc)}
                    errors.append(str(exc))
            if net_checks:
                subchecks["networks"] = net_checks
    else:
        subchecks["docker_daemon_skipped"] = True

    return {
        "ok": len(errors) == 0,
        "backend": cfg.backend,
        "platform": eff_platform,
        "app_env": eff_env,
        "docker_runtime": cfg.docker_runtime,
        "subchecks": subchecks,
        "errors": errors,
        "warnings": warnings,
    }


def check_deployment(
    target: str | None = None,
    *,
    require_master_key: bool = True,
    bootstrap: bool = False,
    blob_root: Path | None = None,
    results_root: Path | None = None,
    backup_root: Path | None = None,
    min_free_bytes: int = 0,
    data_root: Path | None = None,
    storage_root: Path | None = None,
    check_sandbox: bool = False,
    check_coding_sandbox: bool = False,
    check_browser_sandbox: bool = False,
    check_docker_daemon: bool = True,
    platform_name: str | None = None,
    app_env: str | None = None,
) -> dict[str, Any]:
    resolved = database_path(target)
    if is_postgres_url(resolved):
        report = check_postgres_deployment(
            resolved,
            require_master_key=require_master_key,
            bootstrap=bootstrap,
        )
    else:
        sqlite_res = check_sqlite_deployment.check(
            resolved,
            blob_root,
            results_root,
            backup_root,
            min_free_bytes,
            data_root,
            storage_root,
        )
        report = {
            "backend": "sqlite",
            "target": str(sqlite_res.get("database") or resolved),
            "passed": bool(sqlite_res.get("passed")),
            "checks": sqlite_res,
            "errors": list(sqlite_res.get("errors") or []),
        }

    if check_sandbox or check_coding_sandbox or check_browser_sandbox:
        sb_res = check_sandbox_isolation(
            platform_name=platform_name,
            app_env=app_env,
            check_coding=bool(check_coding_sandbox),
            check_browser=bool(check_browser_sandbox),
            check_docker_daemon=bool(check_docker_daemon),
        )
        report["checks"]["sandbox_isolation"] = sb_res
        if not sb_res["ok"]:
            report["errors"].extend(sb_res["errors"])
            report["passed"] = False
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default=None, help="SQLite 文件路径或 PostgreSQL DSN（默认读取配置）")
    parser.add_argument(
        "--require-master-key",
        action="store_true",
        default=True,
        help="PostgreSQL 模式要求显式设置 NOVA_STUDIO_CREDENTIAL_MASTER_KEY（默认开启）",
    )
    parser.add_argument(
        "--allow-ephemeral-key",
        action="store_true",
        help="仅限本地开发：允许不显式设置主密钥",
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="PostgreSQL 模式下校验前自动创建缺失 Schema 与触发器",
    )
    parser.add_argument("--check-sandbox", action="store_true", help="同时校验沙箱隔离运行时与镜像")
    parser.add_argument("--check-coding-sandbox", action="store_true", help="同时校验 Coding 沙箱模板与出网隔离网络")
    parser.add_argument("--check-browser-sandbox", action="store_true", help="同时校验浏览器沙箱镜像与 --internal 网络")
    parser.add_argument("--skip-docker-inspect", action="store_true", help="跳过 docker daemon / 镜像 / 网络实查，仅校验策略与环境变量")
    parser.add_argument("--sandbox-only", action="store_true", help="仅执行沙箱强隔离预检（适用于独立沙箱网关节点）")
    parser.add_argument("--blob-root", type=Path, default=None)
    parser.add_argument("--results-root", type=Path, default=None)
    parser.add_argument("--backup-root", type=Path, default=None)
    parser.add_argument("--min-free-bytes", type=int, default=0)
    parser.add_argument("--data-root", type=Path, default=None)
    parser.add_argument("--storage-root", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.min_free_bytes < 0:
        raise SystemExit("--min-free-bytes 不能小于 0")

    if args.sandbox_only:
        sb_report = check_sandbox_isolation(
            check_coding=bool(args.check_coding_sandbox),
            check_browser=bool(args.check_browser_sandbox),
            check_docker_daemon=not bool(args.skip_docker_inspect),
        )
        print(json.dumps(sb_report, ensure_ascii=False, indent=2))
        return 0 if sb_report["ok"] else 1

    report = check_deployment(
        args.database,
        require_master_key=False if args.allow_ephemeral_key else bool(args.require_master_key),
        bootstrap=bool(args.bootstrap),
        blob_root=args.blob_root,
        results_root=args.results_root,
        backup_root=args.backup_root,
        min_free_bytes=args.min_free_bytes,
        data_root=args.data_root,
        storage_root=args.storage_root,
        check_sandbox=bool(args.check_sandbox),
        check_coding_sandbox=bool(args.check_coding_sandbox),
        check_browser_sandbox=bool(args.check_browser_sandbox),
        check_docker_daemon=not bool(args.skip_docker_inspect),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
