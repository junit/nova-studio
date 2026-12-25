"""Read-only SQL analysis tool (`query_table`) over uploaded/generated tabular files.

Uses DuckDB in-memory when installed, and seamlessly falls back to stdlib
SQLite in-memory so structured Excel/CSV/JSON analysis works out of the box.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from typing import Any

from .tool_base import BaseTool as Tool
from .tool_runtime import _get_tool_dep, _register_tool_deps

MAX_TABLE_FILE_BYTES = 50 * 1024 * 1024
MAX_TABLE_ROWS_PER_SHEET = 200_000
DEFAULT_QUERY_LIMIT = 50
MAX_QUERY_LIMIT = 200
QUERY_TIMEOUT_SECONDS = 10.0
SUPPORTED_TABLE_EXTENSIONS = frozenset({"csv", "tsv", "xlsx", "xls", "json", "jsonl", "parquet"})

_ALLOWED_START_KEYWORDS = frozenset({"select", "with", "explain", "describe", "show", "pragma"})
_FORBIDDEN_SQL_KEYWORDS = frozenset(
    {
        "insert",
        "update",
        "delete",
        "drop",
        "alter",
        "create",
        "attach",
        "detach",
        "copy",
        "export",
        "import",
        "load",
        "install",
        "call",
        "replace",
        "vacuum",
        "truncate",
        "grant",
        "revoke",
    }
)
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_json_auto",
        "read_ndjson",
        "read_ndjson_auto",
        "read_text",
        "read_blob",
        "parquet_scan",
        "csv_scan",
        "glob",
        "httpfs",
        "sqlite_attach",
        "postgres_attach",
    }
)


def _strip_sql_strings_and_comments(sql: str) -> str:
    """Replace string literals with spaces and drop SQL comments for safe lexical checks."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            while i < n and sql[i] != "\n":
                i += 1
            out.append("\n")
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" '' ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def validate_readonly_table_sql(sql: str) -> str:
    """Validate that SQL is a single read-only query without external file access."""
    raw = str(sql or "").strip()
    if not raw:
        raise ValueError("SQL 语句不能为空")
    if len(raw) > 16_000:
        raise ValueError("SQL 语句超过长度上限（16,000 字符）")

    stripped_trailing = raw.rstrip(";").rstrip()
    scrubbed = _strip_sql_strings_and_comments(stripped_trailing)
    if ";" in scrubbed:
        raise ValueError("仅支持单条只读 SQL 语句，禁止使用分号拼接多条语句")

    tokens = re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", scrubbed)
    if not tokens:
        raise ValueError("SQL 语句不包含有效关键字")
    lower_tokens = [tok.lower() for tok in tokens]
    first = lower_tokens[0]
    if first not in _ALLOWED_START_KEYWORDS:
        raise ValueError(f"仅支持只读查询（SELECT / WITH / EXPLAIN / DESCRIBE / SHOW / PRAGMA），当前起始关键字为 {first.upper()}")

    if first == "pragma":
        if len(lower_tokens) < 2 or lower_tokens[1] not in {"table_info", "table_xinfo"}:
            raise ValueError("PRAGMA 仅允许 table_info / table_xinfo 查询表结构")

    forbidden_hit = sorted(set(lower_tokens) & _FORBIDDEN_SQL_KEYWORDS)
    if forbidden_hit:
        raise ValueError(f"检测到禁止的写操作或管理关键字: {', '.join(k.upper() for k in forbidden_hit)}")

    func_hit = sorted(set(lower_tokens) & _FORBIDDEN_FUNCTIONS)
    if func_hit:
        raise ValueError(f"检测到禁止的外部文件/网络读取函数: {', '.join(func_hit)}")

    return stripped_trailing


def sanitize_identifier(name: str, fallback: str) -> str:
    """Convert an arbitrary sheet/file name into a clean SQL identifier."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(name or "").strip()).strip("_").lower()
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        cleaned = f"t_{cleaned}"
    return cleaned[:48]


def _read_csv_with_fallback(path: str, *, sep: str):
    import pandas as pd

    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return pd.read_csv(path, sep=sep, nrows=MAX_TABLE_ROWS_PER_SHEET, encoding=enc)
        except UnicodeDecodeError:
            continue
    return pd.read_csv(path, sep=sep, nrows=MAX_TABLE_ROWS_PER_SHEET, encoding="utf-8", errors="replace")


def _json_safe_cell(val: Any) -> Any:
    if isinstance(val, (dict, list, tuple)):
        return json.dumps(val, ensure_ascii=False, default=str)
    return val


def load_tabular_file(path: str) -> list[tuple[str, str, Any]]:
    """Load CSV/TSV/Excel/JSON/JSONL/Parquet into ``[(table_name, label, DataFrame), ...]``."""
    import pandas as pd

    if not os.path.isfile(path):
        raise FileNotFoundError("目标表格文件不存在")
    size = os.path.getsize(path)
    if size > MAX_TABLE_FILE_BYTES:
        raise ValueError(f"表格文件超过 {MAX_TABLE_FILE_BYTES // (1024 * 1024)} MiB 分析上限")

    ext = path.rsplit(".", 1)[-1].lower() if "." in os.path.basename(path) else ""
    if ext not in SUPPORTED_TABLE_EXTENSIONS:
        raise ValueError(
            f"不支持的文件格式 `.{ext or 'unknown'}`；支持：{', '.join(sorted(SUPPORTED_TABLE_EXTENSIONS))}"
        )

    if ext == "csv":
        return [("data", os.path.basename(path), _read_csv_with_fallback(path, sep=","))]
    if ext == "tsv":
        return [("data", os.path.basename(path), _read_csv_with_fallback(path, sep="\t"))]
    if ext in {"xlsx", "xls"}:
        sheets = pd.read_excel(path, sheet_name=None, nrows=MAX_TABLE_ROWS_PER_SHEET)
        if not sheets:
            raise ValueError("Excel 文件中不包含任何工作表")
        used_names: set[str] = {"data"}
        tables: list[tuple[str, str, Any]] = []
        for idx, (sheet_label, df) in enumerate(sheets.items(), start=1):
            base = sanitize_identifier(str(sheet_label), f"sheet_{idx}")
            name = base
            suffix = 2
            while name in used_names:
                name = f"{base}_{suffix}"
                suffix += 1
            used_names.add(name)
            tables.append((name, str(sheet_label), df))
        return tables
    if ext == "jsonl":
        records: list[dict[str, Any]] = []
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped)
                records.append(obj if isinstance(obj, dict) else {"value": obj})
                if len(records) >= MAX_TABLE_ROWS_PER_SHEET:
                    break
        return [("data", os.path.basename(path), pd.DataFrame(records))]
    if ext == "json":
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            payload = json.load(fh)
        if isinstance(payload, list):
            records = [item if isinstance(item, dict) else {"value": item} for item in payload[:MAX_TABLE_ROWS_PER_SHEET]]
            return [("data", os.path.basename(path), pd.DataFrame(records))]
        if isinstance(payload, dict):
            # Prefer a top-level list of dicts if present (common API response dump shape).
            for k, v in payload.items():
                if isinstance(v, list) and v and all(isinstance(item, dict) for item in v[:5]):
                    return [(sanitize_identifier(k, "data"), k, pd.DataFrame(v[:MAX_TABLE_ROWS_PER_SHEET]))]
            return [("data", os.path.basename(path), pd.DataFrame([payload]))]
        raise ValueError("JSON 文件顶层必须是对象或数组")
    if ext == "parquet":
        try:
            df = pd.read_parquet(path)
            if len(df) > MAX_TABLE_ROWS_PER_SHEET:
                df = df.iloc[:MAX_TABLE_ROWS_PER_SHEET]
            return [("data", os.path.basename(path), df)]
        except Exception:
            try:
                import duckdb  # type: ignore[import-not-found]
            except ImportError as exc:
                raise ValueError("当前环境未安装 pyarrow 或 duckdb，暂不支持直接解析 Parquet 文件") from exc
            conn = duckdb.connect(":memory:")
            try:
                df = conn.execute(
                    f"SELECT * FROM read_parquet(?) LIMIT {int(MAX_TABLE_ROWS_PER_SHEET)}",
                    [path],
                ).df()
                return [("data", os.path.basename(path), df)]
            finally:
                conn.close()
    raise ValueError("无法读取表格文件")


def _select_primary_table(
    tables: list[tuple[str, str, Any]],
    sheet_name: str | None = None,
) -> tuple[str, str, Any]:
    if sheet_name:
        target = str(sheet_name).strip().lower()
        for entry in tables:
            if entry[0].lower() == target or entry[1].lower() == target:
                return entry
    return tables[0]


def _format_markdown_table(columns: list[str], rows: list[tuple[Any, ...]]) -> str:
    if not columns:
        return "(无列)"
    def _cell(val: Any) -> str:
        if val is None:
            return ""
        text = str(val).replace("\n", " ").replace("|", "\\|")
        return text[:120] + ("…" if len(text) > 120 else "")

    header = "| " + " | ".join(_cell(c) for c in columns) + " |"
    sep = "| " + " | ".join("---" for _ in columns) + " |"
    body = ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return "\n".join([header, sep, *body]) if body else "\n".join([header, sep, "(0 行)"])


def run_table_schema(path: str, sheet_name: str | None = None) -> str:
    """Return column names, types, row counts, and sample values for all tables in a file."""
    tables = load_tabular_file(path)
    primary_name, primary_label, _ = _select_primary_table(tables, sheet_name)
    lines = [
        f"📊 表格结构概览：`{os.path.basename(path)}`（共 {len(tables)} 张表，默认绑定别名 `data` → `{primary_label}`）",
    ]
    for tbl_name, label, df in tables:
        alias_hint = f"（亦可用 `data` 访问）" if tbl_name == primary_name else ""
        lines.append(f"\n### 表 `{tbl_name}` — 来源: {label}（{len(df)} 行 × {len(df.columns)} 列）{alias_hint}")
        col_rows = []
        for col in df.columns:
            series = df[col]
            non_null = int(series.notna().sum())
            sample_vals = [str(v)[:32] for v in series.dropna().head(3).tolist()]
            col_rows.append((str(col), str(series.dtype), non_null, ", ".join(sample_vals)))
        lines.append(_format_markdown_table(["列名", "类型", "非空数", "样例值"], col_rows))
    lines.append("\n提示：使用 `query_table(file_path=..., action='query', sql='SELECT ... FROM data LIMIT 20')` 执行只读 SQL 分析。")
    return "\n".join(lines)


def _normalize_df_for_sqlite(df: Any):
    copied = df.copy()
    copied.columns = [str(c) for c in copied.columns]
    for col in copied.columns:
        if copied[col].dtype == object:
            copied[col] = copied[col].map(_json_safe_cell)
    return copied


def run_table_sql(
    path: str,
    sql: str,
    *,
    sheet_name: str | None = None,
    limit: int = DEFAULT_QUERY_LIMIT,
) -> str:
    """Execute a validated read-only SQL query over a tabular file (DuckDB first, SQLite fallback)."""
    safe_sql = validate_readonly_table_sql(sql)
    eff_limit = max(1, min(MAX_QUERY_LIMIT, int(limit or DEFAULT_QUERY_LIMIT)))
    tables = load_tabular_file(path)
    primary_name, primary_label, primary_df = _select_primary_table(tables, sheet_name)
    t0 = time.monotonic()

    engine_name = "sqlite"
    columns: list[str] = []
    rows: list[tuple[Any, ...]] = []
    truncated = False

    try:
        import duckdb  # type: ignore[import-not-found]
    except ImportError:
        duckdb = None

    if duckdb is not None:
        engine_name = "duckdb"
        conn = duckdb.connect(":memory:")
        timer: threading.Timer | None = None
        try:
            conn.register("data", primary_df)
            for tbl_name, _label, df in tables:
                if tbl_name != "data":
                    conn.register(tbl_name, df)
            try:
                conn.execute("SET enable_external_access = false")
            except Exception:
                pass
            timer = threading.Timer(QUERY_TIMEOUT_SECONDS, conn.interrupt)
            timer.start()
            cursor = conn.execute(safe_sql)
            columns = [desc[0] for desc in (cursor.description or [])]
            fetched = cursor.fetchmany(eff_limit + 1)
            if len(fetched) > eff_limit:
                truncated = True
                rows = fetched[:eff_limit]
            else:
                rows = fetched
        finally:
            if timer is not None:
                timer.cancel()
            conn.close()
    else:
        conn = sqlite3.connect(":memory:")
        deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS

        def _check_timeout() -> int:
            return 1 if time.monotonic() > deadline else 0

        try:
            _normalize_df_for_sqlite(primary_df).to_sql("data", conn, index=False, if_exists="replace")
            for tbl_name, _label, df in tables:
                if tbl_name != "data":
                    _normalize_df_for_sqlite(df).to_sql(tbl_name, conn, index=False, if_exists="replace")
            conn.set_progress_handler(_check_timeout, 10_000)
            cursor = conn.execute(safe_sql)
            columns = [desc[0] for desc in (cursor.description or [])]
            fetched = cursor.fetchmany(eff_limit + 1)
            if len(fetched) > eff_limit:
                truncated = True
                rows = fetched[:eff_limit]
            else:
                rows = fetched
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                raise TimeoutError(f"SQL 查询超过 {QUERY_TIMEOUT_SECONDS:g} 秒上限，已自动中止") from exc
            raise
        finally:
            conn.close()

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    avail = ", ".join(["data"] + [t[0] for t in tables if t[0] != "data"])
    header = (
        f"📊 SQL 查询结果（引擎: `{engine_name}` | 文件: `{os.path.basename(path)}` | "
        f"默认表 `data`={primary_label} | 可用表: {avail} | 返回 {len(rows)} 行 | {elapsed_ms}ms）"
    )
    table_md = _format_markdown_table(columns, rows)
    if truncated:
        return f"{header}\n\n{table_md}\n\n> ℹ️ 结果已按上限截断为前 {eff_limit} 行，请在 SQL 中添加聚合（GROUP BY）或更精确的 WHERE 条件。"
    return f"{header}\n\n{table_md}"


class QueryTableTool(Tool):
    """Read-only SQL analytics tool over uploaded/generated CSV, Excel, JSON, and Parquet files."""

    name = "query_table"
    concurrent_safe = True
    description = (
        "对当前作用域内已上传或已生成的结构化表格文件（CSV/TSV/Excel XLSX/XLS/JSON/JSONL/Parquet）"
        "执行表结构探查（schema）与只读 SQL 聚合分析（自动优先使用 DuckDB，缺省降级内存 SQLite）。"
        "分析大表格、多 Sheet 关联或统计汇总时优先使用本工具，比手写 pandas 更快更准确。"
    )
    inputs = {
        "file_path": {
            "type": "string",
            "description": "当前智能体作用域内的表格文件名或安全路径",
        },
        "action": {
            "type": "string",
            "description": "操作类型：'schema'（查看表与字段结构）或 'query'（执行只读 SQL）",
            "nullable": True,
        },
        "sql": {
            "type": "string",
            "description": "只读 SQL 语句（默认主表名为 data；Excel 多 Sheet 同时注册为各自清洗后的表名）",
            "nullable": True,
        },
        "sheet_name": {
            "type": "string",
            "description": "可选：Excel 文件中绑定为默认表 data 的工作表名",
            "nullable": True,
        },
        "limit": {
            "type": "integer",
            "description": "可选：最多返回行数（默认 50，上限 200）",
            "nullable": True,
        },
    }
    output_type = "string"

    def __init__(self, bot_id: str | None = None, bot_manager: Any | None = None):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def _resolve_path(self, file_path: str) -> str | None:
        from .tools import ReadFileTool

        proxy = ReadFileTool(
            bot_id=_get_tool_dep(self, "bot_id"),
            bot_manager=_get_tool_dep(self, "bot_manager"),
        )
        generated_files = _get_tool_dep(self, "generated_files", None)
        if generated_files is not None:
            _register_tool_deps(proxy, generated_files=generated_files)
        return proxy._resolve_readable_path(file_path)

    def forward(
        self,
        file_path: str,
        action: str | None = None,
        sql: str | None = None,
        sheet_name: str | None = None,
        limit: int | None = None,
    ) -> str:
        resolved = self._resolve_path(file_path)
        if not resolved:
            return (
                f"文件 '{file_path}' 不存在或无权访问。"
                "请先调用 list_files() 获取当前作用域内的有效文件名。"
            )
        eff_action = str(action or "").strip().lower()
        if not eff_action:
            eff_action = "query" if (sql and str(sql).strip()) else "schema"
        try:
            if eff_action == "schema":
                return run_table_schema(resolved, sheet_name=sheet_name)
            if eff_action == "query":
                if not sql or not str(sql).strip():
                    return run_table_schema(resolved, sheet_name=sheet_name)
                return run_table_sql(
                    resolved,
                    str(sql),
                    sheet_name=sheet_name,
                    limit=limit or DEFAULT_QUERY_LIMIT,
                )
            return f"不支持的操作类型 '{action}'，仅支持 'schema' 或 'query'。"
        except (ValueError, FileNotFoundError, TimeoutError, sqlite3.Error) as exc:
            return f"表格 SQL 分析失败: {exc}"
        except Exception as exc:
            return f"表格 SQL 分析异常 ({type(exc).__name__}): {exc}"


__all__ = [
    "DEFAULT_QUERY_LIMIT",
    "MAX_QUERY_LIMIT",
    "MAX_TABLE_FILE_BYTES",
    "MAX_TABLE_ROWS_PER_SHEET",
    "QueryTableTool",
    "SUPPORTED_TABLE_EXTENSIONS",
    "load_tabular_file",
    "run_table_schema",
    "run_table_sql",
    "sanitize_identifier",
    "validate_readonly_table_sql",
]
