#!/usr/bin/env python3
"""Fail-closed unified pre-deployment verifier for SQLite (single-host) and PostgreSQL (cluster) modes."""

from __future__ import annotations

import argparse
from contextlib import suppress
import importlib
import json
import os
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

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
) -> dict[str, Any]:
    resolved = database_path(target)
    if is_postgres_url(resolved):
        return check_postgres_deployment(
            resolved,
            require_master_key=require_master_key,
            bootstrap=bootstrap,
        )
    sqlite_res = check_sqlite_deployment.check(
        resolved,
        blob_root,
        results_root,
        backup_root,
        min_free_bytes,
        data_root,
        storage_root,
    )
    return {
        "backend": "sqlite",
        "target": str(sqlite_res.get("database") or resolved),
        "passed": bool(sqlite_res.get("passed")),
        "checks": sqlite_res,
        "errors": list(sqlite_res.get("errors") or []),
    }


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
    parser.add_argument("--blob-root", type=Path, default=None)
    parser.add_argument("--results-root", type=Path, default=None)
    parser.add_argument("--backup-root", type=Path, default=None)
    parser.add_argument("--min-free-bytes", type=int, default=0)
    parser.add_argument("--data-root", type=Path, default=None)
    parser.add_argument("--storage-root", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.min_free_bytes < 0:
        raise SystemExit("--min-free-bytes 不能小于 0")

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
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
