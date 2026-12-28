"""PostgreSQL dual-backend adapter, SQLite-to-PG dialect translator, and connection pooling."""

from __future__ import annotations

from contextlib import contextmanager, suppress
import importlib
import os
import re
import sqlite3
import threading
import time
from typing import Any, Iterator, Sequence
from urllib.parse import urlsplit, urlunsplit

_PG_POOL_LOCK = threading.RLock()
_PG_POOLS: dict[str, Any] = {}
_PG_COMPAT_LOCK = threading.RLock()
_PG_COMPAT_INITIALIZED: set[str] = set()

POSTGRES_COMPAT_FUNCTIONS_SQL = """
CREATE OR REPLACE FUNCTION json_extract(doc TEXT, path TEXT)
RETURNS TEXT
LANGUAGE sql
IMMUTABLE STRICT
AS $$
  SELECT CASE
    WHEN doc IS NULL OR btrim(doc) = '' OR path IS NULL OR substr(path, 1, 2) <> '$.' THEN NULL
    ELSE doc::jsonb #>> string_to_array(substr(path, 3), '.')
  END
$$;
"""

_PRAGMA_TABLE_INFO_RE = re.compile(
    r'^\s*PRAGMA\s+table_info\s*\(\s*(?:["`\']?([A-Za-z_][A-Za-z0-9_]*)["`\']?)\s*\)\s*;?\s*$',
    re.IGNORECASE,
)
_PRAGMA_NOOP_RE = re.compile(
    r"^\s*PRAGMA\s+(?:busy_timeout|foreign_keys|journal_mode|synchronous)\b",
    re.IGNORECASE,
)
_SQLITE_MASTER_TABLE_RE = re.compile(
    r"^\s*SELECT\s+(.+?)\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*'([^']+)'\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_BEGIN_VARIANT_RE = re.compile(r"^\s*BEGIN\s+(?:IMMEDIATE|EXCLUSIVE|DEFERRED)\s*;?\s*$", re.IGNORECASE)
_INSERT_OR_IGNORE_HEAD_RE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_PG_DDL_ADVISORY_LOCK_KEY = 6_492_081_743_219_001
_PG_DDL_START_RE = re.compile(r"^(?:CREATE|ALTER|DROP)\b", re.IGNORECASE)


def _is_pg_ddl_statement(sql: str) -> bool:
    for kind, text in _scan_sql_tokens(sql):
        if kind != "code":
            continue
        stripped = text.lstrip()
        if stripped:
            return bool(_PG_DDL_START_RE.match(stripped))
    return False


class DbError(Exception):
    """Base cross-backend database exception."""


class DbOperationalError(DbError):
    """Cross-backend transient/connection/lock operational error."""


class DbIntegrityError(DbError):
    """Cross-backend unique/foreign-key/check constraint violation."""


def is_db_error(exc: BaseException) -> bool:
    if isinstance(exc, (sqlite3.Error, DbError)):
        return True
    cls = type(exc)
    return cls.__module__.startswith("psycopg") and "Error" in cls.__name__


def is_operational_error(exc: BaseException) -> bool:
    if isinstance(exc, (sqlite3.OperationalError, DbOperationalError)):
        return True
    cls = type(exc)
    return cls.__module__.startswith("psycopg") and (
        "Operational" in cls.__name__ or "Interface" in cls.__name__ or "PoolTimeout" in cls.__name__
    )


def is_postgres_connection(conn: Any) -> bool:
    return isinstance(conn, PostgresConnection)


def acquire_tx_lock(conn: Any, namespace: str, key: str = "") -> None:
    """Acquire a transaction-scoped advisory lock on PostgreSQL (no-op on SQLite BEGIN IMMEDIATE)."""
    if not is_postgres_connection(conn):
        return
    import hashlib
    import struct

    digest = hashlib.blake2b(f"{namespace}:{key}".encode("utf-8"), digest_size=8).digest()
    lock_id = struct.unpack(">q", digest)[0]
    conn.execute("SELECT pg_advisory_xact_lock(?)", (lock_id,))


def commit_if_needed(conn: Any) -> None:
    """Commit only when the connection currently holds an active transaction."""
    if getattr(conn, "in_transaction", False):
        conn.commit()


def rollback_if_needed(conn: Any) -> None:
    """Rollback only when the connection currently holds an active transaction."""
    if getattr(conn, "in_transaction", False):
        conn.rollback()


def is_postgres_url(target: str | None) -> bool:
    raw = str(target or "").strip().lower()
    return raw.startswith("postgresql://") or raw.startswith("postgres://")


def normalize_postgres_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if cleaned.lower().startswith("postgres://"):
        return "postgresql://" + cleaned[len("postgres://") :]
    return cleaned


def mask_postgres_url(url: str) -> str:
    """Redact credentials in a PostgreSQL DSN before logging or returning to callers."""
    norm = normalize_postgres_url(url)
    try:
        parsed = urlsplit(norm)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port_part = f":{parsed.port}" if parsed.port else ""
        if parsed.username is not None or parsed.password is not None:
            auth_part = f"{parsed.username or '***'}:***@"
        else:
            auth_part = ""
        netloc = f"{auth_part}{host}{port_part}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ""))
    except ValueError:
        return "postgresql://***"


def is_integrity_error(exc: BaseException) -> bool:
    if isinstance(exc, (sqlite3.IntegrityError, DbIntegrityError)):
        return True
    cls = type(exc)
    return cls.__module__.startswith("psycopg") and "Integrity" in cls.__name__


class DbRow:
    """Lightweight row implementing the subset of sqlite3.Row used across Nova Studio."""

    __slots__ = ("_columns", "_values", "_index")

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        cols = tuple(str(col) for col in columns)
        self._columns = cols
        self._values = tuple(values)
        self._index: dict[str, int] = {}
        for idx, col in enumerate(cols):
            self._index.setdefault(col, idx)
            self._index.setdefault(col.lower(), idx)

    def keys(self) -> list[str]:
        return list(self._columns)

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __getitem__(self, key: int | slice | str) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        idx = self._index.get(key)
        if idx is None:
            idx = self._index.get(str(key).lower())
        if idx is None:
            raise KeyError(f"Column {key!r} not in row {self._columns!r}")
        return self._values[idx]

    def __repr__(self) -> str:
        pairs = ", ".join(f"{k}={v!r}" for k, v in zip(self._columns, self._values))
        return f"DbRow({pairs})"


def _scan_sql_tokens(sql: str) -> Iterator[tuple[str, str]]:
    """Yield (kind, text) where kind is 'code', 'squote', 'dquote', 'dollar', or 'comment'."""
    i = 0
    n = len(sql)
    code_start = 0

    while i < n:
        ch = sql[i]
        # Line comment
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            if i > code_start:
                yield ("code", sql[code_start:i])
            end = sql.find("\n", i + 2)
            j = n if end == -1 else end + 1
            yield ("comment", sql[i:j])
            i = j
            code_start = i
            continue

        # Block comment
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            if i > code_start:
                yield ("code", sql[code_start:i])
            end = sql.find("*/", i + 2)
            j = n if end == -1 else end + 2
            yield ("comment", sql[i:j])
            i = j
            code_start = i
            continue

        # Single-quoted literal (supports '' escaping)
        if ch == "'":
            if i > code_start:
                yield ("code", sql[code_start:i])
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            yield ("squote", sql[i:j])
            i = j
            code_start = i
            continue

        # Double-quoted identifier
        if ch == '"':
            if i > code_start:
                yield ("code", sql[code_start:i])
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            yield ("dquote", sql[i:j])
            i = j
            code_start = i
            continue

        # PostgreSQL dollar-quoted string ($tag$...$tag$)
        if ch == "$":
            tag_match = re.match(r"^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if tag_match:
                tag = tag_match.group(0)
                if i > code_start:
                    yield ("code", sql[code_start:i])
                end = sql.find(tag, i + len(tag))
                j = n if end == -1 else end + len(tag)
                yield ("dollar", sql[i:j])
                i = j
                code_start = i
                continue

        # SQLite X'' hex blob literal stays paired cleanly with squote next; detect X'..' prefix in code
        i += 1

    if code_start < n:
        yield ("code", sql[code_start:n])


def split_sql_statements(script: str) -> list[str]:
    """Split a multi-statement SQL script cleanly without splitting inside quotes/comments/$$."""
    statements: list[str] = []
    current: list[str] = []
    for kind, text in _scan_sql_tokens(script):
        if kind != "code":
            current.append(text)
            continue
        start = 0
        for idx, ch in enumerate(text):
            if ch == ";":
                current.append(text[start:idx])
                stmt = "".join(current).strip()
                if stmt:
                    statements.append(stmt)
                current = []
                start = idx + 1
        if start < len(text):
            current.append(text[start:])

    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


def _rewrite_code_fragment(code: str, *, escape_percent: bool, translate_ddl: bool) -> str:
    if translate_ddl:
        code = re.sub(
            r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
            "BIGSERIAL PRIMARY KEY",
            code,
            flags=re.IGNORECASE,
        )
        code = re.sub(r"\bAUTOINCREMENT\b", "", code, flags=re.IGNORECASE)
        code = re.sub(r"\bBLOB\b", "BYTEA", code, flags=re.IGNORECASE)
        code = re.sub(r"\bREAL\b", "DOUBLE PRECISION", code, flags=re.IGNORECASE)
    else:
        code = re.sub(
            r"\bAS\s+REAL\b",
            "AS DOUBLE PRECISION",
            code,
            flags=re.IGNORECASE,
        )
    if escape_percent:
        code = code.replace("%", "%%")
    code = code.replace("?", "%s")
    return code


def translate_sqlite_sql_to_postgres(
    sql: str,
    *,
    escape_percent: bool = True,
) -> str:
    """Translate a single SQLite SQL statement into PostgreSQL syntax safely."""
    stripped = sql.strip()
    if not stripped:
        return ""

    if _PRAGMA_NOOP_RE.match(stripped):
        return ""

    pragma_ti = _PRAGMA_TABLE_INFO_RE.match(stripped)
    if pragma_ti:
        table_name = pragma_ti.group(1).lower()
        return (
            "SELECT ordinal_position - 1 AS cid, column_name AS name, data_type AS type, "
            'CASE WHEN is_nullable = \'NO\' THEN 1 ELSE 0 END AS "notnull", '
            "column_default AS dflt_value, 0 AS pk "
            "FROM information_schema.columns "
            f"WHERE table_schema = current_schema() AND table_name = '{table_name}' "
            "ORDER BY ordinal_position"
        )

    master_match = _SQLITE_MASTER_TABLE_RE.match(stripped)
    if master_match:
        select_expr, table_name = master_match.group(1).strip(), master_match.group(2).lower()
        return (
            f"SELECT {select_expr} FROM information_schema.tables "
            f"WHERE table_schema = current_schema() AND table_name = '{table_name}'"
        )

    if _BEGIN_VARIANT_RE.match(stripped):
        return "BEGIN"

    is_insert_or_ignore = bool(_INSERT_OR_IGNORE_HEAD_RE.match(stripped))
    upper_head = stripped[:64].upper().lstrip()
    translate_ddl = any(
        upper_head.startswith(prefix)
        for prefix in ("CREATE TABLE", "CREATE UNIQUE INDEX", "CREATE INDEX", "ALTER TABLE")
    )

    tokens = list(_scan_sql_tokens(stripped))
    rebuilt: list[str] = []
    for idx, (kind, text) in enumerate(tokens):
        if kind == "squote":
            lit = text.replace("%", "%%") if escape_percent else text
            # Convert previous SQLite X'' / X'deadbeef' hex prefix if preceding code ended with standalone X
            if (
                rebuilt
                and tokens[idx - 1][0] == "code"
                and re.search(r"(?:^|[^A-Za-z0-9_])X$", tokens[idx - 1][1], re.IGNORECASE)
            ):
                rebuilt[-1] = rebuilt[-1][:-1]
                inner = lit[1:-1]
                rebuilt.append(f"'\\x{inner}'::bytea")
            else:
                rebuilt.append(lit)
            continue

        if kind != "code":
            if kind in {"dquote", "dollar"} and escape_percent:
                rebuilt.append(text.replace("%", "%%"))
            else:
                rebuilt.append(text)
            continue

        chunk = _rewrite_code_fragment(
            text,
            escape_percent=escape_percent,
            translate_ddl=translate_ddl,
        )
        rebuilt.append(chunk)

    out = "".join(rebuilt)

    if is_insert_or_ignore:
        out = _INSERT_OR_IGNORE_HEAD_RE.sub("INSERT INTO", out, count=1)
        trailing_semi = ""
        if out.rstrip().endswith(";"):
            out = out.rstrip()[:-1].rstrip()
            trailing_semi = ";"
        if "ON CONFLICT" not in out.upper():
            out = f"{out} ON CONFLICT DO NOTHING{trailing_semi}"
        else:
            out = f"{out}{trailing_semi}"

    return out


class PostgresCursor:
    """sqlite3.Cursor-compatible wrapper returning DbRow rows."""

    def __init__(self, pg_cursor: Any) -> None:
        self._cursor = pg_cursor

    @property
    def rowcount(self) -> int:
        rc = getattr(self._cursor, "rowcount", -1)
        return int(rc) if rc is not None else -1

    @property
    def description(self) -> Any:
        return getattr(self._cursor, "description", None)

    def _columns(self) -> tuple[str, ...]:
        desc = self.description
        if not desc:
            return ()
        return tuple(getattr(col, "name", None) or col[0] for col in desc)

    def fetchone(self) -> DbRow | None:
        row = self._cursor.fetchone()
        if row is None:
            return None
        if isinstance(row, DbRow):
            return row
        return DbRow(self._columns(), row)

    def fetchall(self) -> list[DbRow]:
        rows = self._cursor.fetchall()
        if not rows:
            return []
        cols = self._columns()
        return [row if isinstance(row, DbRow) else DbRow(cols, row) for row in rows]

    def __iter__(self) -> Iterator[DbRow]:
        return iter(self.fetchall())


class _NoOpCursor:
    rowcount = 0
    description = None

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[DbRow]:
        return []

    def __iter__(self) -> Iterator[DbRow]:
        return iter(())


class PostgresConnection:
    """sqlite3.Connection-compatible wrapper backed by psycopg connection or pool."""

    def __init__(
        self,
        dsn: str,
        *,
        raw_conn: Any | None = None,
        pool: Any | None = None,
        use_ddl_advisory_lock: bool | None = None,
    ) -> None:
        self.dsn = normalize_postgres_url(dsn)
        self._pool = pool
        if raw_conn is not None:
            self._conn = raw_conn
        else:
            self._conn, self._pool = _acquire_pg_connection(self.dsn)
        self._supports_advisory_lock = (
            bool(use_ddl_advisory_lock)
            if use_ddl_advisory_lock is not None
            else (raw_conn is None or hasattr(self._conn, "pgconn"))
        )
        self._ddl_lock_depth = 0
        self._in_explicit_tx = False
        self._closed = False

    @contextmanager
    def _ddl_advisory_lock(self) -> Iterator[None]:
        if not self._supports_advisory_lock:
            yield
            return
        if self._ddl_lock_depth > 0:
            self._ddl_lock_depth += 1
            try:
                yield
            finally:
                self._ddl_lock_depth -= 1
            return
        if self.in_transaction:
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (_PG_DDL_ADVISORY_LOCK_KEY,),
            )
            self._ddl_lock_depth += 1
            try:
                yield
            finally:
                self._ddl_lock_depth -= 1
            return
        self._conn.execute(
            "SELECT pg_advisory_lock(%s)",
            (_PG_DDL_ADVISORY_LOCK_KEY,),
        )
        self._ddl_lock_depth += 1
        try:
            yield
        finally:
            self._ddl_lock_depth -= 1
            info = getattr(self._conn, "info", None)
            status = getattr(info, "transaction_status", None) if info is not None else None
            if status is not None and int(status) == 3:
                with suppress(Exception):
                    self._conn.execute("ROLLBACK")
                self._in_explicit_tx = False
            with suppress(Exception):
                self._conn.execute(
                    "SELECT pg_advisory_unlock(%s)",
                    (_PG_DDL_ADVISORY_LOCK_KEY,),
                )

    @property
    def in_transaction(self) -> bool:
        if self._in_explicit_tx:
            return True
        info = getattr(self._conn, "info", None)
        status = getattr(info, "transaction_status", None) if info is not None else None
        # psycopg TransactionStatus: INTRANS == 2, INERROR == 3
        if status is not None:
            return int(status) in {2, 3}
        return False

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None) -> Any:
        has_params = params is not None
        if isinstance(params, dict):
            # Rewrite SQLite :named placeholders into positional %s placeholders safely.
            ordered_vals: list[Any] = []
            named_re = re.compile(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)")
            rebuilt_tokens: list[str] = []
            raw_translated = translate_sqlite_sql_to_postgres(sql, escape_percent=True)
            for kind, text in _scan_sql_tokens(raw_translated):
                if kind == "code":
                    def _sub(m: re.Match[str]) -> str:
                        ordered_vals.append(params[m.group(1)])
                        return "%s"

                    rebuilt_tokens.append(named_re.sub(_sub, text))
                else:
                    rebuilt_tokens.append(text)
            translated = "".join(rebuilt_tokens)
            pg_params_tuple: tuple[Any, ...] | None = tuple(
                bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else v
                for v in ordered_vals
            )
        else:
            translated = translate_sqlite_sql_to_postgres(sql, escape_percent=has_params)
            pg_params_tuple = (
                tuple(
                    bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else v
                    for v in params
                )
                if has_params and params is not None
                else None
            )
        if not translated:
            return _NoOpCursor()

        upper = translated.lstrip().upper()
        if upper == "BEGIN":
            if not self._in_explicit_tx:
                cur = self._conn.execute("BEGIN")
                self._in_explicit_tx = True
                return PostgresCursor(cur)
            return _NoOpCursor()
        if upper.rstrip(";") == "COMMIT":
            self.commit()
            return _NoOpCursor()
        if upper.rstrip(";") == "ROLLBACK":
            self.rollback()
            return _NoOpCursor()

        try:
            need_ddl_lock = (
                self._supports_advisory_lock
                and self._ddl_lock_depth == 0
                and _is_pg_ddl_statement(translated)
            )
            if need_ddl_lock:
                with self._ddl_advisory_lock():
                    if pg_params_tuple is not None:
                        cur = self._conn.execute(translated, pg_params_tuple)
                    else:
                        cur = self._conn.execute(translated)
            elif pg_params_tuple is not None:
                cur = self._conn.execute(translated, pg_params_tuple)
            else:
                cur = self._conn.execute(translated)
            return PostgresCursor(cur)
        except Exception as exc:
            if is_integrity_error(exc):
                raise DbIntegrityError(str(exc)) from exc
            if is_operational_error(exc):
                raise DbOperationalError(str(exc)) from exc
            if is_db_error(exc):
                raise DbError(str(exc)) from exc
            raise

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> None:
        translated = translate_sqlite_sql_to_postgres(sql, escape_percent=True)
        if not translated:
            return
        rows = [
            tuple(bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else v for v in row)
            for row in seq_of_params
        ]
        try:
            with self._conn.cursor() as cur:
                cur.executemany(translated, rows)
        except Exception as exc:
            if is_integrity_error(exc):
                raise DbIntegrityError(str(exc)) from exc
            if is_operational_error(exc):
                raise DbOperationalError(str(exc)) from exc
            if is_db_error(exc):
                raise DbError(str(exc)) from exc
            raise

    def executescript(self, script: str) -> None:
        statements = split_sql_statements(script)
        if any(_is_pg_ddl_statement(stmt) for stmt in statements):
            with self._ddl_advisory_lock():
                for stmt in statements:
                    self.execute(stmt)
            return
        for stmt in statements:
            self.execute(stmt)

    def commit(self) -> None:
        was_explicit = self._in_explicit_tx
        self._in_explicit_tx = False
        if was_explicit:
            self._conn.execute("COMMIT")
        else:
            self._conn.commit()

    def rollback(self) -> None:
        was_explicit = self._in_explicit_tx
        self._in_explicit_tx = False
        if was_explicit:
            self._conn.execute("ROLLBACK")
        else:
            self._conn.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            if self.in_transaction:
                self.rollback()
        if self._pool is not None:
            self._pool.putconn(self._conn)
        else:
            self._conn.close()

    def __enter__(self) -> PostgresConnection:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


def ensure_postgres_compat_functions(connection: PostgresConnection, dsn: str) -> None:
    norm = normalize_postgres_url(dsn)
    with _PG_COMPAT_LOCK:
        if norm in _PG_COMPAT_INITIALIZED:
            return
        connection.executescript(POSTGRES_COMPAT_FUNCTIONS_SQL)
        connection.commit()
        _PG_COMPAT_INITIALIZED.add(norm)


def _import_psycopg():
    try:
        return importlib.import_module("psycopg")
    except ImportError as exc:
        raise RuntimeError(
            "使用 PostgreSQL 数据库需要先安装驱动: pip install 'psycopg[binary]>=3.2' (可选 'psycopg-pool>=3.2')"
        ) from exc


def _acquire_pg_connection(dsn: str) -> tuple[Any, Any | None]:
    psycopg = _import_psycopg()
    norm = normalize_postgres_url(dsn)
    try:
        psycopg_pool = importlib.import_module("psycopg_pool")
    except ImportError:
        psycopg_pool = None

    if psycopg_pool is not None:
        with _PG_POOL_LOCK:
            pool = _PG_POOLS.get(norm)
            if pool is None:
                min_size = max(1, int(os.environ.get("NOVA_STUDIO_PG_POOL_MIN", "1")))
                max_size = max(min_size, int(os.environ.get("NOVA_STUDIO_PG_POOL_MAX", "10")))
                pool = psycopg_pool.ConnectionPool(
                    conninfo=norm,
                    min_size=min_size,
                    max_size=max_size,
                    open=True,
                    kwargs={"autocommit": True},
                )
                _PG_POOLS[norm] = pool
        return pool.getconn(), pool

    conn = psycopg.connect(norm, autocommit=True)
    return conn, None


def open_postgres_connection(dsn: str) -> PostgresConnection:
    conn = PostgresConnection(dsn)
    ensure_postgres_compat_functions(conn, dsn)
    return conn


def close_postgres_pools() -> None:
    """Close cached psycopg_pool pools cleanly on process shutdown or tests."""
    with _PG_POOL_LOCK:
        pools = list(_PG_POOLS.values())
        _PG_POOLS.clear()
    for pool in pools:
        with suppress(Exception):
            pool.close()


def check_database_health(target: str | None) -> dict[str, Any]:
    """Probe PostgreSQL or SQLite database liveness and collect safe read-only pool metrics."""
    clean_target = str(target or "").strip()
    is_pg = is_postgres_url(clean_target)
    backend = "postgresql" if is_pg else "sqlite"
    started = time.monotonic()
    try:
        if is_pg:
            norm = normalize_postgres_url(clean_target)
            psycopg = _import_psycopg()
            raw_conn = psycopg.connect(norm, connect_timeout=2, autocommit=True)
            try:
                row = raw_conn.execute("SELECT 1").fetchone()
                ok = row is not None and int(row[0]) == 1
            finally:
                raw_conn.close()
            pool_stats: dict[str, Any] | None = None
            with _PG_POOL_LOCK:
                pool = _PG_POOLS.get(norm)
            if pool is not None and hasattr(pool, "get_stats"):
                with suppress(Exception):
                    pool_stats = dict(pool.get_stats())
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            payload: dict[str, Any] = {
                "ok": bool(ok),
                "backend": backend,
                "latency_ms": latency_ms,
            }
            if pool_stats is not None:
                payload["pool_stats"] = pool_stats
            return payload

        if not clean_target:
            raise ValueError("empty database path")
        conn = sqlite3.connect(clean_target, timeout=2.0)
        try:
            row = conn.execute("SELECT 1").fetchone()
            ok = row is not None and int(row[0]) == 1
        finally:
            conn.close()
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        return {
            "ok": bool(ok),
            "backend": backend,
            "latency_ms": latency_ms,
        }
    except Exception as exc:
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        return {
            "ok": False,
            "backend": backend,
            "latency_ms": latency_ms,
            "error": type(exc).__name__,
        }
