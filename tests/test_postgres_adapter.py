"""Tests for PostgreSQL dual-backend adapter, SQL translator, quotas, and migration CLI."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import sqlite3

import pytest

from core import config as config_module
from core.db_backend import (
    DbIntegrityError,
    DbRow,
    PostgresConnection,
    is_postgres_url,
    mask_postgres_url,
    normalize_postgres_url,
    split_sql_statements,
    translate_sqlite_sql_to_postgres,
)
from core.env_vault import EnvVaultStore
from core.extensions.quotas import initialize_accounting
from core.extensions.store import ExtensionStore
from core.openapi_store import OpenApiServiceStore
from core.persistence import (
    SCHEMA_SQL,
    SqliteAppSettingsStore,
    SqliteBotMetadataStore,
    database_path,
)
from core.protocols import UnifiedCredentialVault, reset_unified_vault_schema_cache
from core.protocols.catalogs import ProtocolCatalogStore, reset_protocol_catalog_schema_cache
from core.runtime_context import AuthScope
from scripts.migrate_sqlite_to_postgres import (
    discover_sqlite_tables_in_order,
    migrate_sqlite_to_postgres,
)


def test_postgres_url_detection_normalization_and_masking():
    assert is_postgres_url("postgres://user:secret@pg.internal:5432/tim") is True
    assert is_postgres_url("postgresql://user:secret@pg.internal/tim") is True
    assert is_postgres_url("sqlite:///storage/nova_studio.sqlite3") is False
    assert is_postgres_url("/tmp/nova_studio.sqlite3") is False

    assert (
        normalize_postgres_url("postgres://user:secret@pg.internal:5432/tim")
        == "postgresql://user:secret@pg.internal:5432/tim"
    )
    masked = mask_postgres_url("postgres://appuser:topsecret@db.example.com:5432/novastudio")
    assert "topsecret" not in masked
    assert "postgresql://appuser:***@db.example.com:5432/novastudio" == masked

    assert database_path("postgresql://u:p@localhost:5432/appdb") == "postgresql://u:p@localhost:5432/appdb"


def test_dialect_translator_preserves_literals_and_translates_constructs():
    # ? inside string literals & comments must NOT become %s; % must double only when escaping
    sql = "SELECT * FROM bots WHERE name = '?' /* keep ? */ AND note = '100%' AND bot_id = ?"
    translated = translate_sqlite_sql_to_postgres(sql, escape_percent=True)
    assert translated == "SELECT * FROM bots WHERE name = '?' /* keep ? */ AND note = '100%%' AND bot_id = %s"

    assert translate_sqlite_sql_to_postgres("BEGIN IMMEDIATE") == "BEGIN"
    assert translate_sqlite_sql_to_postgres("PRAGMA busy_timeout = 5000") == ""
    assert translate_sqlite_sql_to_postgres("PRAGMA journal_mode = WAL") == ""

    ti = translate_sqlite_sql_to_postgres("PRAGMA table_info(batch_tasks)")
    assert "information_schema.columns" in ti
    assert "table_name = 'batch_tasks'" in ti

    sm = translate_sqlite_sql_to_postgres(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extension_storage_meta'"
    )
    assert "information_schema.tables" in sm
    assert "table_name = 'extension_storage_meta'" in sm

    upsert = translate_sqlite_sql_to_postgres(
        "INSERT OR IGNORE INTO bots(bot_id, issuer) VALUES (?, ?)",
        escape_percent=True,
    )
    assert upsert == "INSERT INTO bots(bot_id, issuer) VALUES (%s, %s) ON CONFLICT DO NOTHING"

    ddl = translate_sqlite_sql_to_postgres(
        """
        CREATE TABLE example (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            blob_data BLOB NOT NULL DEFAULT X'',
            weight REAL NOT NULL DEFAULT 1.5
        )
        """,
        escape_percent=False,
    )
    assert "BIGSERIAL PRIMARY KEY" in ddl
    assert "BYTEA NOT NULL DEFAULT '\\x'::bytea" in ddl
    assert "DOUBLE PRECISION NOT NULL DEFAULT 1.5" in ddl

    stmts = split_sql_statements(
        "CREATE FUNCTION f() RETURNS text AS $$ SELECT 'a;b'; $$ LANGUAGE sql; SELECT 1;"
    )
    assert len(stmts) == 2
    assert "SELECT 'a;b';" in stmts[0]


def test_db_row_protocol_matches_sqlite_row():
    row = DbRow(["task_id", "total", "status"], ["t1", 5, "COMPLETED"])
    assert row[0] == "t1"
    assert row["total"] == 5
    assert row["STATUS"] == "COMPLETED"
    assert list(row) == ["t1", 5, "COMPLETED"]
    assert dict(row) == {"task_id": "t1", "total": 5, "status": "COMPLETED"}
    with pytest.raises(KeyError):
        _ = row["missing_col"]


class _FakePsycopgCursor:
    def __init__(self, inner: sqlite3.Cursor) -> None:
        self._inner = inner

    @property
    def rowcount(self) -> int:
        return self._inner.rowcount

    @property
    def description(self):
        return self._inner.description

    def fetchone(self):
        return self._inner.fetchone()

    def fetchall(self):
        return self._inner.fetchall()

    def executemany(self, sql: str, seq):
        self._inner.executemany(sql, seq)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _FakePsycopgRawConnection:
    """In-memory fake psycopg connection translating PG-adapted SQL back to SQLite for behavioral parity tests."""

    def __init__(self) -> None:
        self._sqlite = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.executed_sql: list[str] = []

    @staticmethod
    def _untranslate_for_sqlite(sql: str, has_params: bool) -> str:
        out = sql
        if "information_schema.columns" in out and "table_name = '" in out:
            m = re.search(r"table_name\s*=\s*'([^']+)'", out)
            return f"PRAGMA table_info({m.group(1)})" if m else out
        if "information_schema.tables" in out and "table_name = '" in out:
            m = re.search(r"table_name\s*=\s*'([^']+)'", out)
            return f"SELECT 1 FROM sqlite_master WHERE type='table' AND name='{m.group(1)}'" if m else out
        out = out.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        out = out.replace("BYTEA NOT NULL DEFAULT '\\x'::bytea", "BLOB NOT NULL DEFAULT X''")
        out = out.replace("BYTEA", "BLOB")
        out = out.replace("DOUBLE PRECISION", "REAL")
        if has_params:
            out = re.sub(r"(?<!%)%s", "?", out)
            out = out.replace("%%", "%")
        return out

    def cursor(self):
        class _CurWrap:
            def __init__(self, outer):
                self._outer = outer

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def executemany(self, sql: str, seq):
                self._outer.executed_sql.append(sql)
                s_sql = self._outer._untranslate_for_sqlite(sql, True)
                self._outer._sqlite.executemany(s_sql, seq)

        return _CurWrap(self)

    def execute(self, sql: str, params=None):
        self.executed_sql.append(sql)
        s_sql = self._untranslate_for_sqlite(sql, params is not None)
        if params is not None:
            return _FakePsycopgCursor(self._sqlite.execute(s_sql, params))
        return _FakePsycopgCursor(self._sqlite.execute(s_sql))

    def commit(self):
        if self._sqlite.in_transaction:
            self._sqlite.execute("COMMIT")

    def rollback(self):
        if self._sqlite.in_transaction:
            self._sqlite.execute("ROLLBACK")

    def close(self):
        pass


def test_postgres_connection_executes_stores_and_translates_integrity_error():
    raw = _FakePsycopgRawConnection()
    pg = PostgresConnection("postgresql://test@localhost/db", raw_conn=raw)
    pg.executescript(SCHEMA_SQL)
    cols = {r[1] for r in pg.execute("PRAGMA table_info(batch_tasks)").fetchall()}
    assert "delay_sec" in cols

    # App settings upsert + version check
    pg.execute("BEGIN IMMEDIATE")
    pg.execute(
        """
        INSERT INTO app_settings (setting_key, issuer, tenant_id, value_json, version, updated_at, updated_by)
        VALUES (?, ?, ?, ?, 1, 1.0, 'alice')
        """,
        ("k1", "iss", "t1", '{"ok":true}'),
    )
    pg.commit()
    row = pg.execute(
        "SELECT value_json, version FROM app_settings WHERE setting_key=? AND issuer=? AND tenant_id=?",
        ("k1", "iss", "t1"),
    ).fetchone()
    assert row is not None
    assert row["value_json"] == '{"ok":true}'
    assert int(row["version"]) == 1

    # Duplicate PK raises DbIntegrityError (never leaks sqlite3-specific exception)
    with pytest.raises(DbIntegrityError):
        pg.execute(
            """
            INSERT INTO app_settings (setting_key, issuer, tenant_id, value_json, version, updated_at, updated_by)
            VALUES (?, ?, ?, ?, 1, 1.0, 'alice')
            """,
            ("k1", "iss", "t1", '{"dup":true}'),
        )

    # INSERT OR IGNORE translates to ON CONFLICT DO NOTHING
    pg.execute(
        "INSERT OR IGNORE INTO bots (bot_id, issuer, tenant_id, visibility, definition_json, created_at, updated_at) "
        "VALUES (?, ?, ?, 'private', '{}', 'now', 'now')",
        ("b1", "iss", "t1"),
    )
    pg.execute(
        "INSERT OR IGNORE INTO bots (bot_id, issuer, tenant_id, visibility, definition_json, created_at, updated_at) "
        "VALUES (?, ?, ?, 'private', '{}', 'now', 'now')",
        ("b1", "iss", "t1"),
    )
    bot_count = pg.execute("SELECT COUNT(*) FROM bots WHERE bot_id=?", ("b1",)).fetchone()[0]
    assert bot_count == 1
    assert any("ON CONFLICT DO NOTHING" in sql for sql in raw.executed_sql)
    pg.close()


def test_quotas_pg_path_generates_plpgsql_triggers():
    from core.extensions.store import SCHEMA as EXT_SCHEMA

    recorded: list[str] = []

    class _QuotaFakeRaw:
        def execute(self, sql: str, params=None):
            recorded.append(sql)
            class _Empty:
                rowcount = 0
                description = None
                def fetchone(self):
                    return None
                def fetchall(self):
                    return []
            return _Empty()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    pg = PostgresConnection("postgresql://test@localhost/db", raw_conn=_QuotaFakeRaw())
    pg.executescript(EXT_SCHEMA)
    initialize_accounting(pg)

    joined = "\n".join(recorded)
    assert "RETURNS trigger AS $$" in joined
    assert "LANGUAGE plpgsql" in joined
    assert "EXECUTE FUNCTION quota_extension_assets_owner_fn()" in joined
    assert "octet_length(coalesce(" in joined
    assert "GREATEST(" in joined


def test_migration_script_topological_order_dry_run_and_fake_pg_copy(tmp_path, monkeypatch):
    sqlite_file = tmp_path / "source.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(sqlite_file))
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(sqlite_file))
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", base64.urlsafe_b64encode(b"p" * 32).decode("ascii"))
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))

    # Seed data across multiple tables including FK parent/children, EnvVault, and OpenAPI
    ExtensionStore(str(sqlite_file))
    settings = SqliteAppSettingsStore(str(sqlite_file))
    settings.set("ui.theme", {"mode": "dark"}, issuer="https://idp", tenant_id="t1", updated_by="alice")

    bot_meta = SqliteBotMetadataStore(str(sqlite_file))
    bot_meta.upsert_bot(
        {
            "bot_id": "bot_pg_1",
            "issuer": "https://idp",
            "tenant_id": "t1",
            "owner_subject": "alice",
            "visibility": "private",
            "definition": {"name": "PG Bot"},
        }
    )
    bot_meta.replace_rag_document(
        bot_id="bot_pg_1",
        issuer="https://idp",
        tenant_id="t1",
        owner_subject="alice",
        document={"id": "doc_1", "name": "kb.txt", "enabled": True},
        chunks=[{"index": 0, "title": "Intro", "content": "chunk content", "tokens": ["chunk"]}],
    )

    scope = AuthScope(issuer="https://idp", tenant_id="t1", subject="alice")
    vault = EnvVaultStore(str(sqlite_file))
    vault.save_environment(
        {"id": "env_pg", "name": "PG Env", "secret_key": "top-secret"},
        scope=scope,
        default_env=config_module.DEFAULT_ENV,
        validate_delay_fn=config_module.validate_delay_sec,
        is_sensitive_fn=config_module.is_field_sensitive,
        is_masked_fn=config_module.is_secret_masked,
    )
    oa = OpenApiServiceStore(str(sqlite_file))
    oa.upsert_service(
        scope=scope,
        service_id="orders",
        name="Orders",
        short_name="Orders",
        description="Orders API",
        base_url="https://orders.example.com",
        spec_hash="abc",
        catalog=[{"api_id": "orders_list", "name": "List", "command": "list", "access_level": "read"}],
    )

    reset_unified_vault_schema_cache()
    reset_protocol_catalog_schema_cache()
    uv = UnifiedCredentialVault(db_path=str(sqlite_file))
    uv.upsert_provider_profile(
        profile_id="pg_ali",
        provider="alibaba_cloud",
        name="Aliyun PG",
        auth_scheme="acs3_hmac_sha256",
        auth_config={"access_key_id": "LTAI_PG"},
        auth_secrets={"access_key_secret": "pg-secret-ak"},
        activate=True,
        scope=scope,
    )
    uv.upsert_service_environment(
        service_id="pg_custom",
        env_id="default",
        protocol_id="custom_http_rpc",
        name="Prod",
        endpoint="https://custom.pg.internal",
        auth_scheme="bearer",
        auth_secrets={"token": "pg-bearer"},
        activate=True,
        scope=scope,
    )
    pcs = ProtocolCatalogStore(db_path=str(sqlite_file))
    pcs.upsert_service(
        service_id="pg_custom",
        protocol_id="custom_http_rpc",
        provider="custom",
        product="pg_custom",
        name="PG Custom",
        short_name="PGC",
        description="Custom PG service",
        default_version="1.0",
        endpoint="https://custom.pg.internal",
        doc_url="",
        spec_hash="pg1",
        catalog=[{"api_id": "pg_custom_ping", "name": "Ping", "command": "ping"}],
        scope=scope,
    )

    # Verify FK topological order puts parents before children
    with sqlite3.connect(str(sqlite_file)) as sconn:
        ordered = discover_sqlite_tables_in_order(sconn)
        assert ordered.index("bots") < ordered.index("rag_documents") < ordered.index("rag_chunks")
        assert ordered.index("batch_tasks") < ordered.index("task_events")
        assert ordered.index("extension_assets") < ordered.index("extension_versions")

    dry = migrate_sqlite_to_postgres(
        sqlite_file,
        "postgresql://miguser:secretpass@pg.internal:5432/tc",
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert "secretpass" not in dry["target"]
    assert dry["total_source_rows"] >= 5

    # Run full migration against our fake psycopg driver (ignoring PG-specific PL/pgSQL/setval calls)
    class _MigFakeRaw(_FakePsycopgRawConnection):
        def execute(self, sql: str, params=None):
            upper = sql.upper()
            if any(
                marker in upper
                for marker in (
                    "PG_GET_SERIAL_SEQUENCE",
                    "PG_ADVISORY_XACT_LOCK",
                    "CREATE OR REPLACE FUNCTION",
                    "EXECUTE FUNCTION",
                    "DROP TRIGGER IF EXISTS",
                    "EXTENSION_STORAGE_USAGE",
                    "EXTENSION_STORAGE_META",
                )
            ):
                self.executed_sql.append(sql)
                return _FakePsycopgCursor(self._sqlite.execute("SELECT 1"))
            return super().execute(sql, params)

    fake_raw = _MigFakeRaw()
    summary = migrate_sqlite_to_postgres(
        sqlite_file,
        "postgresql://miguser:secretpass@pg.internal:5432/tc",
        dry_run=False,
        pg_conn_factory=lambda dsn: PostgresConnection(dsn, raw_conn=fake_raw),
    )
    assert summary["verified"] is True
    assert summary["mismatches"] == []
    by_table = {row["table"]: row for row in summary["tables"]}
    assert by_table["rag_chunks"]["target_rows"] == 1
    assert by_table["cloud_environments"]["target_rows"] == 2
    assert by_table["openapi_services"]["target_rows"] == 1
    assert by_table["protocol_credential_profiles"]["target_rows"] == 1
    assert by_table["protocol_service_environments"]["target_rows"] == 1
    assert by_table["protocol_catalog_services"]["target_rows"] == 1


def _prepare_live_pg_env(monkeypatch, tmp_path) -> str:
    dsn = os.environ.get("NOVA_STUDIO_TEST_POSTGRES_URL", "").strip()
    if not dsn:
        pytest.skip("NOVA_STUDIO_TEST_POSTGRES_URL 未配置，跳过真实 PostgreSQL 测试")
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"p" * 32).decode("ascii"),
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    from core.persistence import initialize_database

    initialize_database(dsn)
    return dsn


def test_optional_live_postgres_roundtrip(tmp_path, monkeypatch):
    """Run comprehensive live PostgreSQL roundtrip across stores, triggers, leases, and LISTEN/NOTIFY."""
    import threading
    import uuid
    from core.agent.automations import AutomationStore
    from core.agent.delegations import DelegationStore
    from core.agent.run_state_store import AgentRunStateStore
    from core.blob_store import SharedBlobStore
    from core.db_backend import close_postgres_pools
    from core.db_pubsub import (
        CHANNEL_RUN_EVENTS,
        close_all_notification_hubs,
        get_notification_hub,
        publish_notification,
    )
    from core.extensions.admission import McpAdmission
    from core.extensions.config import McpConfig
    from core.persistence import SqliteOrchestrationStore

    dsn = _prepare_live_pg_env(monkeypatch, tmp_path)
    tag = uuid.uuid4().hex[:10]
    scope = AuthScope(issuer="https://pg.smoke", tenant_id=f"tenant-{tag}", subject="alice")
    try:
        # 1. App settings + Bots + RAG + OrchestrationEvents (no rowid)
        settings = SqliteAppSettingsStore(dsn)
        saved = settings.set(
            f"pg.live.smoke.{tag}",
            {"ok": True, "tag": tag},
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            updated_by="smoke-tester",
        )
        assert saved["version"] >= 1
        loaded = settings.get(f"pg.live.smoke.{tag}", issuer=scope.issuer, tenant_id=scope.tenant_id)
        assert loaded is not None and loaded["value"] == {"ok": True, "tag": tag}

        bot_meta = SqliteBotMetadataStore(dsn)
        bot_id = f"bot_pg_{tag}"
        bot_meta.upsert_bot(
            {
                "bot_id": bot_id,
                "issuer": scope.issuer,
                "tenant_id": scope.tenant_id,
                "owner_subject": scope.subject,
                "visibility": "private",
                "definition": {"name": "Live PG Bot"},
            }
        )
        bot_meta.replace_rag_document(
            bot_id=bot_id,
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
            document={"id": f"doc_{tag}", "name": "pg.txt", "enabled": True},
            chunks=[{"index": 0, "title": "PG", "content": "chunk pg", "tokens": ["pg"]}],
        )
        assert bot_meta.get_bot(bot_id) is not None

        orch = SqliteOrchestrationStore(dsn)
        eid = orch.append(
            {"kind": "handoff", "summary": "pg test", "tag": tag},
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
        )
        assert eid
        recent = orch.list_recent(
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
            limit=10,
        )
        assert any(item.get("tag") == tag for item in recent)

        # 2. SharedBlobStore, EnvVault, OpenAPI, UnifiedCredentialVault & ProtocolCatalogStore
        blobs = SharedBlobStore(dsn)
        blobs.put_bytes(f"blob://{tag}/demo.bin", b"pg-binary-payload", content_type="application/octet-stream")
        loaded_blob = blobs.get_bytes(f"blob://{tag}/demo.bin")
        assert loaded_blob is not None and loaded_blob[0] == b"pg-binary-payload"

        uv = UnifiedCredentialVault(db_path=dsn)
        uv.upsert_provider_profile(
            profile_id=f"prof_{tag}",
            provider="custom",
            name="PG Profile",
            auth_scheme="bearer",
            auth_config={},
            auth_secrets={"token": f"secret-{tag}"},
            activate=True,
            scope=scope,
        )
        uv.upsert_service_environment(
            service_id=f"svc_{tag}",
            env_id="prod",
            protocol_id="custom_http_rpc",
            name="Prod",
            endpoint="https://pg-service.example.com",
            auth_scheme="bearer",
            auth_secrets={"token": f"env-secret-{tag}"},
            activate=True,
            scope=scope,
        )
        resolved = uv.resolve_credential_profile(
            f"svc_{tag}",
            "custom_http_rpc",
            env_id="prod",
            scope=scope,
        )
        assert resolved is not None and resolved.auth_secrets.get("token") == f"env-secret-{tag}"

        pcs = ProtocolCatalogStore(db_path=dsn)
        pcs.upsert_service(
            service_id=f"svc_{tag}",
            protocol_id="custom_http_rpc",
            provider="custom",
            product=f"svc_{tag}",
            name="Live PG Svc",
            short_name="LPG",
            description="PG Test",
            default_version="1.0",
            endpoint="https://pg-service.example.com",
            doc_url="",
            spec_hash=tag,
            catalog=[{"api_id": f"svc_{tag}_ping", "name": "Ping", "command": "ping"}],
            scope=scope,
        )
        assert pcs.get_service(f"svc_{tag}", scope=scope) is not None

        # 3. AgentRunStateStore, DelegationStore, AutomationStore
        runs = AgentRunStateStore(dsn)
        run_id = f"run_{tag}"
        runs.register_run(
            run_id=run_id,
            bot_id=bot_id,
            run_key=f"key_{tag}",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            user_id=scope.subject,
            worker_id="w1",
            user_message="hello pg",
            snapshot={"status": "running", "stream_status": "thinking", "current_step": 1},
            start_time=100.0,
        )
        cmd_id = runs.enqueue_command(
            run_id=run_id,
            bot_id=bot_id,
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            user_id=scope.subject,
            command_type="stop",
        )
        assert cmd_id > 0
        claimed_cmds = runs.claim_pending_commands(run_id)
        assert len(claimed_cmds) == 1 and claimed_cmds[0]["id"] == cmd_id

        deleg = DelegationStore(dsn, worker_id="w1")
        adm = deleg.admit_delegation(
            root_run_id=run_id,
            caller_bot_id=bot_id,
            target_bot_id=f"child_{tag}",
            chain=[bot_id],
            task="subtask",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
        )
        assert adm.admitted is True

        auto_store = AutomationStore(dsn)
        auto_rec, _sec = auto_store.create(
            bot_id=bot_id,
            name=f"Auto {tag}",
            kind="cron",
            prompt="check status",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
            schedule_expr="*/5 * * * *",
        )
        assert auto_rec["automation_id"]

        # 4. ExtensionStore (PL/pgSQL triggers + GREATEST) + McpAdmission FIFO queue_seq
        ext_store = ExtensionStore(dsn)
        mcp_cfg = McpConfig(transport="streamable-http", url="https://mcp.example.com/sse", max_concurrency=1)
        asset = ext_store.save_asset(
            scope,
            kind="mcp",
            name=f"pg-mcp-{tag}",
            config=mcp_cfg.model_dump(mode="json"),
        )
        admission = McpAdmission(ext_store)
        t1 = admission.begin(scope, asset, mcp_cfg, duration=30.0, remote=False)
        t2 = admission.begin(scope, asset, mcp_cfg, duration=30.0, remote=False)
        assert t1.generation is not None
        assert t2.generation is None  # queued because max_concurrency=1
        assert admission.claim(scope, asset, mcp_cfg, t2, first=True) is None  # t1 still active

        # 5. PostgreSQL LISTEN/NOTIFY cross-connection fanout
        received: list[dict] = []
        done_ev = threading.Event()
        hub = get_notification_hub(dsn)

        def _on_msg(payload: dict) -> None:
            if payload.get("tag") == tag:
                received.append(payload)
                done_ev.set()

        unsub = hub.subscribe(CHANNEL_RUN_EVENTS, run_id, _on_msg)
        try:
            # Give PG LISTEN thread a brief moment to execute LISTEN on live connection
            import time as _time
            _time.sleep(0.35)
            publish_notification(dsn, CHANNEL_RUN_EVENTS, {"run_id": run_id, "tag": tag, "seq": 1})
            assert done_ev.wait(timeout=4.0), "PG LISTEN/NOTIFY did not deliver event"
            assert received and received[0]["tag"] == tag
        finally:
            unsub()
    finally:
        close_all_notification_hubs()
        close_postgres_pools()


def test_optional_live_postgres_migration_and_sequence_reset(tmp_path, monkeypatch):
    """Verify real SQLite -> PostgreSQL migration, secret roundtrip, idempotency, and BIGSERIAL sequence reset."""
    import uuid
    from core.agent.run_state_store import AgentRunStateStore, reset_run_state_schema_cache
    from core.blob_store import SharedBlobStore, reset_blob_store_schema_cache
    from core.db_backend import close_postgres_pools, open_postgres_connection
    from core.persistence import initialize_database

    dsn = _prepare_live_pg_env(monkeypatch, tmp_path)
    tag = uuid.uuid4().hex[:8]
    sqlite_file = tmp_path / "live_mig_source.sqlite3"
    initialize_database(str(sqlite_file))

    try:
        scope = AuthScope(issuer="https://mig.live", tenant_id=f"t-{tag}", subject="alice")
        ExtensionStore(str(sqlite_file))
        bot_meta = SqliteBotMetadataStore(str(sqlite_file))
        bot_meta.upsert_bot(
            {
                "bot_id": f"mig_bot_{tag}",
                "issuer": scope.issuer,
                "tenant_id": scope.tenant_id,
                "owner_subject": scope.subject,
                "visibility": "private",
                "definition": {"name": "Mig Bot"},
            }
        )
        bot_meta.replace_rag_document(
            bot_id=f"mig_bot_{tag}",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
            document={"id": "doc_m1", "name": "m.txt", "enabled": True},
            chunks=[{"index": 0, "title": "M", "content": "mig chunk", "tokens": ["mig"]}],
        )

        vault = EnvVaultStore(str(sqlite_file))
        vault.save_environment(
            {"id": f"env_{tag}", "name": "Mig Env", "secret_key": f"sk-{tag}"},
            scope=scope,
            default_env=config_module.DEFAULT_ENV,
            validate_delay_fn=config_module.validate_delay_sec,
            is_sensitive_fn=config_module.is_field_sensitive,
            is_masked_fn=config_module.is_secret_masked,
        )
        oa = OpenApiServiceStore(str(sqlite_file))
        oa.upsert_service(
            scope=scope,
            service_id=f"oa_{tag}",
            name="OA",
            short_name="OA",
            description="OA",
            base_url="https://oa.example.com",
            spec_hash=tag,
            catalog=[{"api_id": f"oa_{tag}_get", "name": "Get", "command": "get"}],
        )

        reset_unified_vault_schema_cache()
        reset_protocol_catalog_schema_cache()
        reset_blob_store_schema_cache()
        reset_run_state_schema_cache()

        uv_src = UnifiedCredentialVault(db_path=str(sqlite_file))
        uv_src.upsert_provider_profile(
            profile_id=f"mig_prof_{tag}",
            provider="alibaba_cloud",
            name="Mig Ali",
            auth_scheme="acs3_hmac_sha256",
            auth_config={"access_key_id": f"LTAI_{tag}"},
            auth_secrets={"access_key_secret": f"pg-mig-sec-{tag}"},
            activate=True,
            scope=scope,
        )
        uv_src.upsert_service_environment(
            service_id=f"mig_svc_{tag}",
            env_id="default",
            protocol_id="custom_http_rpc",
            name="Default",
            endpoint="https://mig.example.com",
            auth_scheme="bearer",
            auth_secrets={"token": f"mig-tok-{tag}"},
            activate=True,
            scope=scope,
        )
        ProtocolCatalogStore(db_path=str(sqlite_file)).upsert_service(
            service_id=f"mig_svc_{tag}",
            protocol_id="custom_http_rpc",
            provider="custom",
            product=f"mig_svc_{tag}",
            name="Mig Svc",
            short_name="MS",
            description="Mig",
            default_version="1.0",
            endpoint="https://mig.example.com",
            doc_url="",
            spec_hash=tag,
            catalog=[{"api_id": f"mig_svc_{tag}_ping", "name": "Ping", "command": "ping"}],
            scope=scope,
        )
        SharedBlobStore(str(sqlite_file)).put_bytes(f"blob://mig/{tag}", b"hello-mig")
        runs_src = AgentRunStateStore(str(sqlite_file))
        runs_src.register_run(
            run_id=f"mig_run_{tag}",
            bot_id=f"mig_bot_{tag}",
            run_key=f"mk_{tag}",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            user_id=scope.subject,
            worker_id="w0",
            user_message="mig",
            snapshot={"status": "running", "current_step": 1},
            start_time=10.0,
        )
        cmd_id_src = runs_src.enqueue_command(
            run_id=f"mig_run_{tag}",
            bot_id=f"mig_bot_{tag}",
            command_type="pause",
        )
        ext_src = ExtensionStore(str(sqlite_file))
        ext_src.save_asset(
            scope,
            kind="mcp",
            name=f"mcp_src_{tag}",
            config={"transport": "streamable-http", "url": "https://mcp.example.com/sse"},
        )

        # First full migration (truncate_target=True)
        summary = migrate_sqlite_to_postgres(sqlite_file, dsn, truncate_target=True)
        assert summary["verified"] is True
        assert summary["mismatches"] == []

        # Verify encrypted secrets decrypt properly from PostgreSQL
        reset_unified_vault_schema_cache()
        uv_pg = UnifiedCredentialVault(db_path=dsn)
        resolved_pg = uv_pg.resolve_credential_profile(
            f"mig_svc_{tag}",
            "custom_http_rpc",
            env_id="default",
            scope=scope,
        )
        assert resolved_pg is not None and resolved_pg.auth_secrets.get("token") == f"mig-tok-{tag}"

        # Append after migration to verify BIGSERIAL sequence was reset cleanly
        runs_pg = AgentRunStateStore(dsn)
        cmd_id_pg = runs_pg.enqueue_command(
            run_id=f"mig_run_{tag}",
            bot_id=f"mig_bot_{tag}",
            command_type="resume",
        )
        assert cmd_id_pg > cmd_id_src
        ext_pg = ExtensionStore(dsn)
        ext_pg.save_asset(
            scope,
            kind="mcp",
            name=f"mcp_post_{tag}",
            config={"transport": "streamable-http", "url": "https://mcp.example.com/sse"},
        )

        # Verify idempotent second migration does not fail or duplicate rows
        summary2 = migrate_sqlite_to_postgres(sqlite_file, dsn, truncate_target=False)
        assert summary2["verified"] is True
        with open_postgres_connection(dsn) as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM rag_chunks WHERE document_id = 'doc_m1'").fetchone()[0])
            assert cnt == 1
    finally:
        close_postgres_pools()


def test_optional_live_postgres_concurrent_stress(tmp_path, monkeypatch):
    """Verify pooled concurrent writes across stores under PostgreSQL without errors or tx leakage."""
    from concurrent.futures import ThreadPoolExecutor
    import uuid
    from core.agent.collab.background import BackgroundSubagentStore
    from core.agent.run_state_store import AgentRunStateStore
    from core.db_backend import close_postgres_pools
    from core.persistence import SqliteOrchestrationStore

    dsn = _prepare_live_pg_env(monkeypatch, tmp_path)
    tag = uuid.uuid4().hex[:8]
    scope = AuthScope(issuer="https://pg.stress", tenant_id=f"stress-{tag}", subject="worker")
    try:
        settings = SqliteAppSettingsStore(dsn)
        orch = SqliteOrchestrationStore(dsn)
        uv = UnifiedCredentialVault(db_path=dsn)
        runs = AgentRunStateStore(dsn)
        bg = BackgroundSubagentStore(dsn)
        run_id = f"stress_run_{tag}"
        runs.register_run(
            run_id=run_id,
            bot_id="default_assistant",
            run_key=f"sk_{tag}",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            user_id=scope.subject,
            worker_id="stress",
            user_message="stress",
            snapshot={"status": "running", "current_step": 1},
            start_time=10.0,
        )
        bg_job = bg.create_job(
            parent_bot_id="default_assistant",
            target_bot_id="default_assistant",
            role_name="stress",
            task="stress",
            parent_run_id=run_id,
            worker_id="stress",
            issuer=scope.issuer,
            tenant_id=scope.tenant_id,
            owner_subject=scope.subject,
        )
        bg_job_id = str(bg_job["job_id"])

        def _worker(idx: int) -> tuple[int, int]:
            settings.set(
                f"stress.{tag}.{idx}",
                {"idx": idx},
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                updated_by="stress-thread",
            )
            orch.append(
                {"idx": idx},
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=scope.subject,
            )
            uv.upsert_service_environment(
                service_id=f"stress_svc_{tag}",
                env_id=f"env_{idx % 4}",
                protocol_id="custom_http_rpc",
                name=f"Env {idx}",
                endpoint=f"https://stress-{idx}.example.com",
                auth_scheme="bearer",
                auth_secrets={"token": f"tok-{idx}"},
                scope=scope,
            )
            run_cmd_id = runs.enqueue_command(
                run_id=run_id,
                bot_id="default_assistant",
                command_type="ping",
                target_id=str(idx),
            )
            bg_cmd_id = bg.enqueue_command(
                bg_job_id,
                command_type="steer",
                payload={"idx": idx},
                parent_bot_id="default_assistant",
                issuer=scope.issuer,
                tenant_id=scope.tenant_id,
                owner_subject=scope.subject,
            )
            return run_cmd_id, bg_cmd_id

        with ThreadPoolExecutor(max_workers=8) as pool:
            pairs = list(pool.map(_worker, range(24)))

        cmd_ids = [r for r, _ in pairs]
        bg_cmd_ids = [b for _, b in pairs]
        assert len(cmd_ids) == 24
        assert len(set(cmd_ids)) == 24
        assert len(bg_cmd_ids) == 24
        assert len(set(bg_cmd_ids)) == 24
        claimed = runs.claim_pending_commands(run_id)
        assert len(claimed) == 24
        bg_claimed = bg.claim_pending_commands(bg_job_id)
        assert len(bg_claimed) == 24
    finally:
        close_postgres_pools()


def test_p1_checkpoint_and_background_subagent_schemas_translate_to_postgres():
    from core.agent.checkpoint_store import CHECKPOINT_INDEX_SQL, CHECKPOINT_SCHEMA_SQL
    from core.agent.collab.background import (
        BACKGROUND_SUBAGENT_INDEX_SQL,
        BACKGROUND_SUBAGENT_SCHEMA_SQL,
    )

    ckpt_sql = "\n".join([CHECKPOINT_SCHEMA_SQL, CHECKPOINT_INDEX_SQL])
    ckpt_stmts = [
        translate_sqlite_sql_to_postgres(stmt, escape_percent=False)
        for stmt in split_sql_statements(ckpt_sql)
    ]
    ckpt_joined = "\n".join(ckpt_stmts)
    assert "agent_step_checkpoints" in ckpt_joined
    assert "hitl_key" in ckpt_joined
    assert "idx_agent_step_checkpoints_hitl" in ckpt_joined
    assert "AUTOINCREMENT" not in ckpt_joined.upper()
    assert "PRAGMA" not in ckpt_joined.upper()

    bg_sql = "\n".join([BACKGROUND_SUBAGENT_SCHEMA_SQL, BACKGROUND_SUBAGENT_INDEX_SQL])
    bg_stmts = [
        translate_sqlite_sql_to_postgres(stmt, escape_percent=False)
        for stmt in split_sql_statements(bg_sql)
    ]
    bg_joined = "\n".join(bg_stmts)
    assert "agent_background_subagents" in bg_joined
    assert "worker_id" in bg_joined
    assert "heartbeat_at" in bg_joined
    assert "agent_background_subagent_commands" in bg_joined
    assert "idx_agent_bg_subagents_status_hb" in bg_joined
    assert "idx_agent_bg_subagent_cmds_pending" in bg_joined
    assert "BIGSERIAL PRIMARY KEY" in bg_joined
    assert "AUTOINCREMENT" not in bg_joined.upper()
    assert "PRAGMA" not in bg_joined.upper()

    runtime_queries = [
        """
        INSERT INTO agent_step_checkpoints (
            checkpoint_id, run_id, bot_id, issuer, tenant_id, owner_subject,
            step_number, boundary_kind, side_effect_safe, version, status,
            resume_action, retry_after, hitl_key, state_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        """
        UPDATE agent_step_checkpoints
        SET status = ?, state_json = ?, version = version + 1, updated_at = ?
        WHERE checkpoint_id = ? AND version = ? AND status = 'active'
        """,
        """
        SELECT * FROM agent_background_subagent_commands
        WHERE job_id = ? AND status = 'pending'
        ORDER BY id ASC
        """,
    ]
    for q in runtime_queries:
        translated = translate_sqlite_sql_to_postgres(q, escape_percent=True)
        assert "?" not in translated
        assert "%s" in translated

    from core.agent.memory_hybrid import MEMORY_HYBRID_SCHEMA_SQL

    mem_stmts = [
        translate_sqlite_sql_to_postgres(stmt, escape_percent=False)
        for stmt in split_sql_statements(MEMORY_HYBRID_SCHEMA_SQL)
    ]
    mem_joined = "\n".join(mem_stmts)
    assert "agent_memory_vectors" in mem_joined
    assert "agent_memory_tombstones" in mem_joined
    assert "idx_agent_mem_tomb_scope" in mem_joined
    assert "AUTOINCREMENT" not in mem_joined.upper()
    assert "PRAGMA" not in mem_joined.upper()


def test_postgres_ddl_advisory_locks_serialize_executescript_and_standalone_ddl():
    class _LockTrackingRaw:
        def __init__(self, *, fail_on: str | None = None):
            self.calls: list[tuple[str, tuple | None]] = []
            self.fail_on = fail_on

        def execute(self, sql: str, params=None):
            self.calls.append((sql, tuple(params) if params is not None else None))
            if self.fail_on and self.fail_on in sql:
                raise RuntimeError("boom during ddl")

            class _Empty:
                rowcount = 0
                description = None

                def fetchone(self):
                    return None

                def fetchall(self):
                    return []

            return _Empty()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    # executescript with leading comment + multiple DDL statements acquires once & unlocks once
    raw = _LockTrackingRaw()
    pg = PostgresConnection("postgresql://test@localhost/db", raw_conn=raw, use_ddl_advisory_lock=True)
    pg.executescript(
        "-- leading comment\n"
        "CREATE TABLE IF NOT EXISTS t_ddl (id INT PRIMARY KEY);\n"
        "CREATE INDEX IF NOT EXISTS idx_t_ddl ON t_ddl(id);\n"
    )
    sqls = [sql for sql, _ in raw.calls]
    assert sqls.count("SELECT pg_advisory_lock(%s)") == 1
    assert sqls.count("SELECT pg_advisory_unlock(%s)") == 1
    assert sqls[0] == "SELECT pg_advisory_lock(%s)"
    assert sqls[-1] == "SELECT pg_advisory_unlock(%s)"

    # standalone SELECT skips advisory lock; standalone ALTER TABLE acquires & unlocks
    raw2 = _LockTrackingRaw()
    pg2 = PostgresConnection("postgresql://test@localhost/db", raw_conn=raw2, use_ddl_advisory_lock=True)
    pg2.execute("SELECT 1")
    assert raw2.calls == [("SELECT 1", None)]
    pg2.execute("ALTER TABLE t_ddl ADD COLUMN IF NOT EXISTS note TEXT")
    sqls2 = [sql for sql, _ in raw2.calls]
    assert sqls2 == [
        "SELECT 1",
        "SELECT pg_advisory_lock(%s)",
        "ALTER TABLE t_ddl ADD COLUMN IF NOT EXISTS note TEXT",
        "SELECT pg_advisory_unlock(%s)",
    ]

    # inside BEGIN transaction, DDL uses pg_advisory_xact_lock and never calls pg_advisory_unlock
    raw3 = _LockTrackingRaw()
    pg3 = PostgresConnection("postgresql://test@localhost/db", raw_conn=raw3, use_ddl_advisory_lock=True)
    pg3.execute("BEGIN")
    pg3.execute("CREATE TABLE IF NOT EXISTS t_tx (id INT)")
    sqls3 = [sql for sql, _ in raw3.calls]
    assert "SELECT pg_advisory_xact_lock(%s)" in sqls3
    assert "SELECT pg_advisory_lock(%s)" not in sqls3
    assert "SELECT pg_advisory_unlock(%s)" not in sqls3

    # failed DDL inside executescript still releases session advisory lock
    raw4 = _LockTrackingRaw(fail_on="CREATE INDEX")
    pg4 = PostgresConnection("postgresql://test@localhost/db", raw_conn=raw4, use_ddl_advisory_lock=True)
    with pytest.raises(RuntimeError, match="boom during ddl"):
        pg4.executescript(
            "CREATE TABLE IF NOT EXISTS t_err (id INT);\n"
            "CREATE INDEX IF NOT EXISTS idx_t_err ON t_err(id);\n"
        )
    sqls4 = [sql for sql, _ in raw4.calls]
    assert sqls4.count("SELECT pg_advisory_lock(%s)") == 1
    assert sqls4.count("SELECT pg_advisory_unlock(%s)") == 1


def test_enqueue_command_uses_returning_id_and_preserves_distinct_ids(tmp_path):
    """Ensure command enqueue SQL translates RETURNING id cleanly and never duplicates IDs under threads."""
    from concurrent.futures import ThreadPoolExecutor
    from core.agent.collab.background import BackgroundSubagentStore
    from core.agent.run_state_store import AgentRunStateStore
    from core.db_backend import translate_sqlite_sql_to_postgres

    translated = translate_sqlite_sql_to_postgres(
        "INSERT INTO agent_run_commands (run_id, status, created_at) VALUES (?, 'pending', ?) RETURNING id"
    )
    assert translated == (
        "INSERT INTO agent_run_commands (run_id, status, created_at) VALUES (%s, 'pending', %s) RETURNING id"
    )

    db_file = str(tmp_path / "cmd_returning.db")
    runs = AgentRunStateStore(db_file)
    bg = BackgroundSubagentStore(db_file)
    runs.register_run(
        run_id="r_ret",
        bot_id="default_assistant",
        run_key="sk_ret",
        issuer="iss",
        tenant_id="t1",
        user_id="alice",
        worker_id="w1",
        user_message="hi",
        snapshot={"status": "running", "current_step": 1},
        start_time=1.0,
    )
    bg_job = bg.create_job(
        parent_bot_id="default_assistant",
        target_bot_id="default_assistant",
        role_name="r",
        task="t",
        parent_run_id="r_ret",
        worker_id="w1",
        issuer="iss",
        tenant_id="t1",
        owner_subject="alice",
    )
    bg_job_id = str(bg_job["job_id"])

    def _enqueue(idx: int) -> tuple[int, int]:
        return (
            runs.enqueue_command(
                run_id="r_ret",
                bot_id="default_assistant",
                command_type="ping",
                target_id=str(idx),
            ),
            bg.enqueue_command(
                bg_job_id,
                command_type="steer",
                payload={"idx": idx},
                parent_bot_id="default_assistant",
                issuer="iss",
                tenant_id="t1",
                owner_subject="alice",
            ),
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_enqueue, range(18)))

    run_ids = [r for r, _ in results]
    bg_ids = [b for _, b in results]
    assert len(set(run_ids)) == 18 and sorted(run_ids) == list(range(1, 19))
    assert len(set(bg_ids)) == 18 and sorted(bg_ids) == list(range(1, 19))
    assert len(runs.claim_pending_commands("r_ret")) == 18
    assert len(bg.claim_pending_commands(bg_job_id)) == 18
