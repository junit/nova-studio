"""Bounded retention of terminal metadata; recoverable jobs are never expired."""

from __future__ import annotations

from dataclasses import dataclass, fields
import json
import os
import time

from .store import ExtensionStore


def _strip_json_key(raw: str | None, key: str) -> str:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return raw or "{}"
    if isinstance(parsed, dict) and key in parsed:
        parsed.pop(key, None)
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    return raw or "{}"


@dataclass(frozen=True)
class RetentionPolicy:
    jobs_days: int = 30
    audit_days: int = 90
    oauth_hours: int = 24
    lease_hours: int = 24
    deleted_asset_days: int = 30

    @classmethod
    def from_environment(cls):
        values = {}
        for field in fields(cls):
            name = "NOVA_STUDIO_EXTENSION_RETENTION_" + field.name.upper()
            try:
                value = int(os.getenv(name, str(field.default)))
            except ValueError:
                raise ValueError(f"{name} 必须为 1–8760 的整数") from None
            if not 1 <= value <= 8760:
                raise ValueError(f"{name} 必须为 1–8760 的整数")
            values[field.name] = value
        return cls(**values)


def collect_records(store: ExtensionStore, *, dry_run: bool, limit: int, blob_cutoff: float,
                    now: float | None = None, policy: RetentionPolicy | None = None) -> dict[str, int]:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("元数据回收批次必须为 1–1000")
    policy = policy or RetentionPolicy.from_environment()
    now = time.time() if now is None else now
    targets = [
        ("jobs", "extension_jobs", ("id",), "state IN ('succeeded','failed','cancelled') AND updated_at<?", now - policy.jobs_days * 86400),
        ("audit", "extension_audit", ("id",), "created_at<?", now - policy.audit_days * 86400),
        ("oauth_states", "extension_oauth_states", ("state_hash",), "expires_at<?", now - policy.oauth_hours * 3600),
        ("leases", "extension_leases", ("issuer", "tenant_id", "owner_subject", "resource", "purpose"), "expires_at<?", now - policy.lease_hours * 3600),
    ]
    result = {}
    with store.connection(write=not dry_run) as connection:
        has_package_pins = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_package_run_pins'"
        ).fetchone() is not None
        if has_package_pins:
            # A run whose process died before releasing its lease leaves an
            # expired pin; its version FK would otherwise fail asset deletion.
            targets.append(("package_pins", "extension_package_run_pins", ("run_id", "version_id"), "expires_at<=?", now))
        has_build_inputs = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_build_inputs'"
        ).fetchone() is not None
        if has_build_inputs:
            targets.append(("expired_build_inputs", "extension_build_inputs", ("intent_id",), "expires_at<=?", now))
        planned = []
        for label, table, pk_cols, condition, cutoff in targets:
            pk_sql = ",".join(pk_cols)
            rows = [tuple(row[i] for i in range(len(pk_cols))) for row in connection.execute(
                f"SELECT {pk_sql} FROM {table} WHERE {condition} ORDER BY {pk_sql} LIMIT ?", (cutoff, limit),
            )]
            result[label] = len(rows)
            planned.append((table, pk_cols, rows))
        # Invocation owners may have died before their finally block. Expired
        # input prompts/responses are not resumable jobs: erase ciphertext and
        # release reservations in a bounded maintenance batch.
        expired_inputs = [(row[0], row[1]) for row in connection.execute(
            "SELECT id,payload_json FROM extension_jobs WHERE operation='mcp-input' AND state IN ('queued','running') "
            "AND lease_until<=? ORDER BY lease_until,id LIMIT ?", (now, limit),
        )]
        result["expired_inputs"] = len(expired_inputs)
        expired_observations = [row[0] for row in connection.execute(
            "SELECT id FROM extension_jobs WHERE (operation='mcp-watch' AND state IN ('queued','running','reconnecting') "
            "AND CAST(json_extract(payload_json,'$.expires_at') AS REAL)<=?) OR (operation='mcp-activity' AND state='running' AND lease_until<=?) "
            "ORDER BY id LIMIT ?", (now, now, limit),
        )]
        result["expired_observations"] = len(expired_observations)
        expired_validations = [row[0] for row in connection.execute(
            "SELECT id FROM extension_jobs WHERE operation='validation' AND state IN ('queued','running') "
            "AND lease_until<=? ORDER BY lease_until,id LIMIT ?", (now, limit),
        )]
        result["expired_validations"] = len(expired_validations)
        expired_revocations = [row[0] for row in connection.execute(
            "SELECT asset_id FROM extension_oauth_revocations WHERE expires_at<=? AND length(ciphertext)>0 ORDER BY expires_at,asset_id LIMIT ?", (now, limit),
        )]
        result["expired_revocations"] = len(expired_revocations)
        has_build_intents = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_build_intents'"
        ).fetchone() is not None
        # Personal intent retention is independent of a shared image's users.
        # A second owner retaining the image must not retain this owner's slot.
        terminal_intents = [row[0] for row in connection.execute(
            "SELECT i.id FROM extension_build_intents i WHERE ("
            "(i.state IN ('removed','failed','cancelled') AND i.updated_at<?) OR "
            "(i.state='installed' AND EXISTS(SELECT 1 FROM extension_assets a "
            "WHERE a.id=i.asset_id AND a.deleted=1 AND a.updated_at<?))) "
            "AND NOT EXISTS(SELECT 1 FROM extension_assets x JOIN extension_build_artifacts a "
            "ON json_extract(x.config_json,'$.build_artifact_id')=a.id WHERE a.build_id=i.build_id "
            "AND x.deleted=0 AND x.issuer=i.issuer AND x.tenant_id=i.tenant_id AND x.owner_subject=i.owner_subject) "
            "ORDER BY i.id LIMIT ?", (now - 86400, now - 86400, limit),
        )] if has_build_intents else []
        result["build_intents"] = len(terminal_intents)
        # Older stores may not have initialized package builds. Only terminal
        # intent references can be detached; a queued publication still owns it.
        build_guard = (
            "AND NOT EXISTS(SELECT 1 FROM extension_build_intents b WHERE b.asset_id=a.id "
            "AND b.state NOT IN ('installed','removed','failed','cancelled')) "
        ) if has_build_intents else ""
        pin_guard = (
            "AND NOT EXISTS(SELECT 1 FROM extension_package_run_pins p JOIN extension_versions v ON v.id=p.version_id "
            "WHERE v.asset_id=a.id AND p.expires_at>?) "
        ) if has_package_pins else ""
        # Preserve deletion grace even when a deployment chooses a longer blob
        # grace than metadata retention. Never delete a still-referenced version.
        asset_params: list[object] = [min(blob_cutoff, now - policy.deleted_asset_days * 86400)]
        if has_package_pins:
            asset_params.append(now)
        asset_params.append(min(limit, 10))
        assets = connection.execute(
            "SELECT id FROM extension_assets a WHERE deleted=1 AND updated_at<? "
            "AND NOT EXISTS(SELECT 1 FROM extension_jobs j WHERE j.asset_id=a.id) "
            "AND NOT EXISTS(SELECT 1 FROM extension_installs i WHERE i.asset_id=a.id) "
            + build_guard + pin_guard + "ORDER BY updated_at,id LIMIT ?",
            tuple(asset_params),
        ).fetchall()
        result["deleted_assets"] = len(assets)
        if not dry_run:
            # Preview and apply choose from the same pre-deletion facts. An
            # asset whose final job is removed now becomes eligible next batch.
            for table, pk_cols, rows in planned:
                if rows:
                    where_pk = " AND ".join(f"{col}=?" for col in pk_cols)
                    connection.executemany(f"DELETE FROM {table} WHERE {where_pk}", rows)
            connection.executemany(
                "UPDATE extension_jobs SET state='failed',result_json=NULL,payload_json=?,"
                "error_code='expired',updated_at=? WHERE id=?",
                [(_strip_json_key(payload, "prompt_sealed"), now, row_id) for row_id, payload in expired_inputs],
            )
            connection.executemany(
                "UPDATE extension_jobs SET state='failed',result_json=NULL,"
                "error_code=CASE WHEN operation='mcp-watch' THEN 'expired' ELSE 'worker_lost' END,updated_at=? WHERE id=?",
                [(now, row_id) for row_id in expired_observations],
            )
            connection.executemany(
                "UPDATE extension_jobs SET state='failed',result_json=NULL,lease_id=NULL,lease_until=NULL,error_code='worker_lost',updated_at=? WHERE id=?",
                [(now, row_id) for row_id in expired_validations],
            )
            connection.executemany("DELETE FROM extension_build_intents WHERE id=?", [(row_id,) for row_id in terminal_intents])
            connection.executemany(
                "UPDATE extension_oauth_revocations SET state='expired',ciphertext=X'',key_id='',lease_id=NULL,lease_until=NULL,updated_at=? WHERE asset_id=?",
                [(now, row_id) for row_id in expired_revocations],
            )
            for asset in assets:
                if has_build_intents:
                    # Keep the historical removal fact, without retaining an FK
                    # to an asset past its grace period or restoring entitlement.
                    connection.execute(
                        "UPDATE extension_build_intents SET asset_id=NULL,"
                        "state=CASE WHEN state='installed' THEN 'removed' ELSE state END,updated_at=? "
                        "WHERE asset_id=? AND state IN ('installed','removed','failed','cancelled')",
                        (now, asset[0]),
                    )
                connection.execute("DELETE FROM extension_catalog_revisions WHERE asset_id=?", (asset[0],))
                connection.execute("DELETE FROM extension_mcp_health WHERE asset_id=?", (asset[0],))
                connection.execute("DELETE FROM extension_oauth_revocations WHERE asset_id=?", (asset[0],))
                if has_package_pins:
                    # Expired pins beyond this batch's bounded sweep.
                    connection.execute(
                        "DELETE FROM extension_package_run_pins WHERE expires_at<=? AND version_id IN "
                        "(SELECT id FROM extension_versions WHERE asset_id=?)", (now, asset[0]),
                    )
                connection.execute("DELETE FROM extension_versions WHERE asset_id=?", (asset[0],))
                connection.execute("DELETE FROM extension_assets WHERE id=?", (asset[0],))
            columns = ("assets", "records", "metadata_bytes", "package_bytes", "audits")
            connection.execute("DELETE FROM extension_storage_usage WHERE scope_kind='owner' AND " + " AND ".join(f"{column}=0" for column in columns))
    return result
