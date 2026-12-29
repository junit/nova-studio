"""SQLite & PostgreSQL tenant hard quotas, token/cost/cache ledger, and persistent read-only locks."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePath
from typing import Any

from core.db_backend import acquire_tx_lock, commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import SqliteAppSettingsStore, database_path, open_database

TENANT_QUOTA_POLICY_KEY = "agent.tenant_quota.v1"

_CST_TZ = timezone(timedelta(hours=8))
_POLICY_CACHE_TTL_SECONDS = 5.0

_policy_cache_lock = threading.Lock()
_policy_cache: dict[tuple[str, str, str], tuple[float, "TenantQuotaPolicy"]] = {}

_schema_lock = threading.RLock()
_initialized_targets: set[tuple[str, int, int]] = set()

# Default approximate reference pricing (USD per 1M tokens).
# Admins can override per-model entries via TenantQuotaPolicy.model_pricing.
DEFAULT_MODEL_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "gpt-4o": {"input_per_1m": 2.5, "cached_input_per_1m": 1.25, "output_per_1m": 10.0},
    "gpt-4o-mini": {"input_per_1m": 0.15, "cached_input_per_1m": 0.075, "output_per_1m": 0.6},
    "gpt-4.1": {"input_per_1m": 2.0, "cached_input_per_1m": 0.5, "output_per_1m": 8.0},
    "gpt-4.1-mini": {"input_per_1m": 0.4, "cached_input_per_1m": 0.1, "output_per_1m": 1.6},
    "claude-sonnet": {"input_per_1m": 3.0, "cached_input_per_1m": 0.3, "output_per_1m": 15.0},
    "claude-opus": {"input_per_1m": 15.0, "cached_input_per_1m": 1.5, "output_per_1m": 75.0},
    "claude-haiku": {"input_per_1m": 0.8, "cached_input_per_1m": 0.08, "output_per_1m": 4.0},
    "gemini-2.5-pro": {"input_per_1m": 1.25, "cached_input_per_1m": 0.3125, "output_per_1m": 10.0},
    "gemini-2.5-flash": {"input_per_1m": 0.15, "cached_input_per_1m": 0.0375, "output_per_1m": 0.6},
    "deepseek-chat": {"input_per_1m": 0.27, "cached_input_per_1m": 0.07, "output_per_1m": 1.1},
    "deepseek-reasoner": {"input_per_1m": 0.55, "cached_input_per_1m": 0.14, "output_per_1m": 2.19},
    "glm-4": {"input_per_1m": 0.14, "cached_input_per_1m": 0.03, "output_per_1m": 0.56},
    "glm-5": {"input_per_1m": 0.2, "cached_input_per_1m": 0.04, "output_per_1m": 0.8},
    "qwen-max": {"input_per_1m": 0.8, "cached_input_per_1m": 0.16, "output_per_1m": 3.2},
    "qwen-plus": {"input_per_1m": 0.11, "cached_input_per_1m": 0.02, "output_per_1m": 0.28},
    "default": {"input_per_1m": 1.0, "cached_input_per_1m": 0.25, "output_per_1m": 4.0},
}

TENANT_GOVERNANCE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tenant_token_usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    bot_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'main',
    model_name TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    day_key TEXT NOT NULL,
    month_key TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    estimated_cache_savings_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tenant_usage_day
    ON tenant_token_usage_ledger(issuer, tenant_id, day_key);

CREATE INDEX IF NOT EXISTS idx_tenant_usage_month
    ON tenant_token_usage_ledger(issuer, tenant_id, month_key);

CREATE INDEX IF NOT EXISTS idx_tenant_usage_created
    ON tenant_token_usage_ledger(issuer, tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS tenant_sandbox_leases (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    session_key TEXT NOT NULL,
    bot_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    template TEXT NOT NULL DEFAULT 'analytics',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, session_key)
);

CREATE INDEX IF NOT EXISTS idx_tenant_sandbox_leases_exp
    ON tenant_sandbox_leases(issuer, tenant_id, expires_at);

CREATE TABLE IF NOT EXISTS session_read_only_locks (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    bot_id TEXT NOT NULL,
    owner_subject TEXT NOT NULL DEFAULT 'local',
    locked INTEGER NOT NULL DEFAULT 0,
    locked_by TEXT NOT NULL DEFAULT '',
    locked_by_admin INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, bot_id, owner_subject)
);
"""


def _safe_db_path(raw: Any) -> str | None:
    if isinstance(raw, (str, PurePath)):
        text = str(raw).strip()
        return text or None
    return None


def _resolve_safe_db_target(db_path: Any = None) -> str:
    clean = _safe_db_path(db_path)
    return database_path(clean)


def reset_tenant_governance_schema_cache() -> None:
    with _schema_lock:
        _initialized_targets.clear()


def clear_tenant_quota_policy_cache() -> None:
    with _policy_cache_lock:
        _policy_cache.clear()


def _ensure_schema(db_path: Any = None) -> tuple[Any, str]:
    target = _resolve_safe_db_target(db_path)
    conn = open_database(target)
    try:
        if is_postgres_url(target):
            stamp: tuple[str, int, int] = (f"pg::{target}", 0, 0)
        else:
            resolved = os.path.abspath(target)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _initialized_targets:
                conn.executescript(TENANT_GOVERNANCE_SCHEMA_SQL)
                commit_if_needed(conn)
                _initialized_targets.add(stamp)
        return conn, target
    except BaseException:
        conn.close()
        raise


def _day_month_keys(ts: float | None = None) -> tuple[str, str]:
    eff = time.time() if ts is None else float(ts)
    dt = datetime.fromtimestamp(eff, tz=_CST_TZ)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m")


def _validate_int_strict(raw: Any, *, field_name: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} 必须是整数")
    if not (low <= raw <= high):
        raise ValueError(f"{field_name} 必须在 {low} 到 {high} 之间")
    return raw


def _validate_float_strict(raw: Any, *, field_name: str, low: float, high: float) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} 必须是数字")
    val = float(raw)
    if not math.isfinite(val) or not (low <= val <= high):
        raise ValueError(f"{field_name} 必须在 {low} 到 {high} 之间")
    return round(val, 6)


def _normalize_model_pricing(raw: Any) -> dict[str, dict[str, float]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("model_pricing 必须是对象映射")
    out: dict[str, dict[str, float]] = {}
    for k, v in raw.items():
        model_key = str(k or "").strip().lower()
        if not model_key or len(model_key) > 120:
            raise ValueError("model_pricing 模型键名长度需在 1 到 120 之间")
        if not isinstance(v, Mapping):
            raise ValueError(f"model_pricing[{model_key}] 必须是对象")
        in_p = _validate_float_strict(
            v.get("input_per_1m", 0.0),
            field_name=f"model_pricing[{model_key}].input_per_1m",
            low=0.0,
            high=10_000.0,
        )
        cached_p = _validate_float_strict(
            v.get("cached_input_per_1m", in_p),
            field_name=f"model_pricing[{model_key}].cached_input_per_1m",
            low=0.0,
            high=10_000.0,
        )
        out_p = _validate_float_strict(
            v.get("output_per_1m", 0.0),
            field_name=f"model_pricing[{model_key}].output_per_1m",
            low=0.0,
            high=10_000.0,
        )
        out[model_key] = {
            "input_per_1m": in_p,
            "cached_input_per_1m": cached_p,
            "output_per_1m": out_p,
        }
    if len(out) > 128:
        raise ValueError("model_pricing 最多支持 128 项覆盖")
    return out


@dataclass(frozen=True)
class TenantQuotaPolicy:
    enabled: bool = False
    force_read_only: bool = False
    max_concurrent_runs: int = 0
    max_concurrent_sandboxes: int = 0
    daily_token_limit: int = 0
    monthly_token_limit: int = 0
    daily_cost_limit_usd: float = 0.0
    monthly_cost_limit_usd: float = 0.0
    model_pricing: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TenantQuotaExceededError(RuntimeError):
    """Raised when a tenant exceeds a configured hard quota or budget limit."""

    def __init__(
        self,
        detail: str,
        *,
        code: str,
        metric: str,
        current: int | float,
        limit: int | float,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.metric = metric
        self.current = current
        self.limit = limit

    def to_payload(self) -> dict[str, Any]:
        return {
            "detail": self.detail,
            "code": self.code,
            "metric": self.metric,
            "current": self.current,
            "limit": self.limit,
        }


def _policy_from_mapping(data: Mapping[str, Any] | None) -> TenantQuotaPolicy:
    if not isinstance(data, Mapping):
        return TenantQuotaPolicy()

    def _safe_int(val: Any, low: int, high: int) -> int:
        if isinstance(val, bool):
            return 0
        try:
            n = int(val)
        except (TypeError, ValueError):
            return 0
        return max(low, min(high, n))

    def _safe_float(val: Any, low: float, high: float) -> float:
        if isinstance(val, bool):
            return 0.0
        try:
            f = float(val)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(f):
            return 0.0
        return round(max(low, min(high, f)), 6)

    pricing: dict[str, dict[str, float]] = {}
    raw_pricing = data.get("model_pricing")
    if isinstance(raw_pricing, Mapping):
        try:
            pricing = _normalize_model_pricing(raw_pricing)
        except ValueError:
            pricing = {}

    return TenantQuotaPolicy(
        enabled=bool(data.get("enabled", False)),
        force_read_only=bool(data.get("force_read_only", False)),
        max_concurrent_runs=_safe_int(data.get("max_concurrent_runs", 0), 0, 500),
        max_concurrent_sandboxes=_safe_int(data.get("max_concurrent_sandboxes", 0), 0, 200),
        daily_token_limit=_safe_int(data.get("daily_token_limit", 0), 0, 10_000_000_000),
        monthly_token_limit=_safe_int(data.get("monthly_token_limit", 0), 0, 100_000_000_000),
        daily_cost_limit_usd=_safe_float(data.get("daily_cost_limit_usd", 0.0), 0.0, 1_000_000.0),
        monthly_cost_limit_usd=_safe_float(data.get("monthly_cost_limit_usd", 0.0), 0.0, 10_000_000.0),
        model_pricing=pricing,
    )


def validate_tenant_quota_payload(payload: Mapping[str, Any]) -> TenantQuotaPolicy:
    if not isinstance(payload, Mapping):
        raise ValueError("配额策略必须是 JSON 对象")
    enabled = payload.get("enabled", False)
    force_read_only = payload.get("force_read_only", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    if not isinstance(force_read_only, bool):
        raise ValueError("force_read_only 必须是布尔值")
    return TenantQuotaPolicy(
        enabled=enabled,
        force_read_only=force_read_only,
        max_concurrent_runs=_validate_int_strict(
            payload.get("max_concurrent_runs", 0),
            field_name="max_concurrent_runs",
            low=0,
            high=500,
        ),
        max_concurrent_sandboxes=_validate_int_strict(
            payload.get("max_concurrent_sandboxes", 0),
            field_name="max_concurrent_sandboxes",
            low=0,
            high=200,
        ),
        daily_token_limit=_validate_int_strict(
            payload.get("daily_token_limit", 0),
            field_name="daily_token_limit",
            low=0,
            high=10_000_000_000,
        ),
        monthly_token_limit=_validate_int_strict(
            payload.get("monthly_token_limit", 0),
            field_name="monthly_token_limit",
            low=0,
            high=100_000_000_000,
        ),
        daily_cost_limit_usd=_validate_float_strict(
            payload.get("daily_cost_limit_usd", 0.0),
            field_name="daily_cost_limit_usd",
            low=0.0,
            high=1_000_000.0,
        ),
        monthly_cost_limit_usd=_validate_float_strict(
            payload.get("monthly_cost_limit_usd", 0.0),
            field_name="monthly_cost_limit_usd",
            low=0.0,
            high=10_000_000.0,
        ),
        model_pricing=_normalize_model_pricing(payload.get("model_pricing")),
    )


def load_tenant_quota_policy(
    issuer: str = "",
    tenant_id: str = "",
    db_path: Any = None,
    *,
    use_cache: bool = True,
) -> TenantQuotaPolicy:
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    cache_key = (target, iss, tid)
    now = time.monotonic()
    if use_cache:
        with _policy_cache_lock:
            cached = _policy_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < _POLICY_CACHE_TTL_SECONDS:
                return cached[1]
    row = SqliteAppSettingsStore(target).get(TENANT_QUOTA_POLICY_KEY, issuer=iss, tenant_id=tid)
    policy = _policy_from_mapping(row["value"] if row and isinstance(row.get("value"), Mapping) else None)
    with _policy_cache_lock:
        _policy_cache[cache_key] = (now, policy)
    return policy


def save_tenant_quota_policy(
    payload: Mapping[str, Any],
    *,
    actor_subject: str = "local",
    issuer: str = "",
    tenant_id: str = "",
    db_path: Any = None,
) -> TenantQuotaPolicy:
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    policy = validate_tenant_quota_payload(payload)
    store = SqliteAppSettingsStore(target)
    store.set(
        TENANT_QUOTA_POLICY_KEY,
        policy.to_dict(),
        issuer=iss,
        tenant_id=tid,
        updated_by=str(actor_subject or "local"),
    )
    clear_tenant_quota_policy_cache()
    return policy


def _lookup_model_pricing(
    model_name: str,
    custom_pricing: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, float]:
    clean = str(model_name or "").strip().lower()
    if "/" in clean:
        short = clean.rsplit("/", 1)[-1]
    else:
        short = clean
    sources: list[Mapping[str, Mapping[str, float]]] = []
    if custom_pricing:
        sources.append(custom_pricing)
    sources.append(DEFAULT_MODEL_PRICING_USD_PER_1M)

    for src in sources:
        if clean in src:
            return dict(src[clean])
        if short in src:
            return dict(src[short])
    for src in sources:
        # Match longest prefix first so gpt-4o-mini beats gpt-4o.
        for key in sorted(src.keys(), key=len, reverse=True):
            if key == "default":
                continue
            if key and (clean.startswith(key) or short.startswith(key) or key in short):
                return dict(src[key])
    return dict(DEFAULT_MODEL_PRICING_USD_PER_1M["default"])


def estimate_token_cost(
    model_name: str,
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    custom_pricing: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[float, float]:
    """Return ``(estimated_cost_usd, estimated_cache_savings_usd)``."""
    in_tok = max(0, int(input_tokens or 0))
    cached_tok = max(0, min(in_tok, int(cached_input_tokens or 0)))
    uncached_tok = in_tok - cached_tok
    out_tok = max(0, int(output_tokens or 0))
    rates = _lookup_model_pricing(model_name, custom_pricing)
    in_rate = float(rates.get("input_per_1m", 1.0))
    cached_rate = float(rates.get("cached_input_per_1m", in_rate))
    out_rate = float(rates.get("output_per_1m", 4.0))
    cost = (
        (uncached_tok / 1_000_000.0) * in_rate
        + (cached_tok / 1_000_000.0) * cached_rate
        + (out_tok / 1_000_000.0) * out_rate
    )
    savings = (cached_tok / 1_000_000.0) * max(0.0, in_rate - cached_rate)
    return round(cost, 8), round(savings, 8)


def _count_active_runs_safe(
    target_db: str,
    *,
    issuer: str,
    tenant_id: str,
    excluding_run_id: str | None = None,
) -> int:
    try:
        from core.agent.run_state_store import AgentRunStateStore

        rows = AgentRunStateStore(target_db).list_active_run_rows(
            issuer=issuer,
            tenant_id=tenant_id,
        )
        if excluding_run_id:
            return sum(1 for r in rows if str(r.get("run_id") or "") != str(excluding_run_id))
        return len(rows)
    except Exception:
        return 0


def _sum_usage_period(
    conn: Any,
    *,
    issuer: str,
    tenant_id: str,
    column: str,
    key_value: str,
) -> dict[str, Any]:
    row = conn.execute(
        f"""
        SELECT
            COALESCE(COUNT(1), 0) AS calls,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(total_tokens), 0) AS total_tokens,
            COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
            COALESCE(SUM(estimated_cache_savings_usd), 0.0) AS estimated_cache_savings_usd
        FROM tenant_token_usage_ledger
        WHERE issuer = ? AND tenant_id = ? AND {column} = ?
        """,
        (issuer, tenant_id, key_value),
    ).fetchone()
    if row is None:
        return {
            "calls": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "estimated_cache_savings_usd": 0.0,
            "cache_hit_ratio": 0.0,
        }
    in_tok = int(row["input_tokens"] or 0)
    cached_tok = int(row["cached_input_tokens"] or 0)
    return {
        "calls": int(row["calls"] or 0),
        "input_tokens": in_tok,
        "cached_input_tokens": cached_tok,
        "output_tokens": int(row["output_tokens"] or 0),
        "total_tokens": int(row["total_tokens"] or 0),
        "estimated_cost_usd": round(float(row["estimated_cost_usd"] or 0.0), 6),
        "estimated_cache_savings_usd": round(float(row["estimated_cache_savings_usd"] or 0.0), 6),
        "cache_hit_ratio": round(min(1.0, cached_tok / in_tok), 4) if in_tok > 0 else 0.0,
    }


def _count_active_sandbox_leases(
    conn: Any,
    *,
    issuer: str,
    tenant_id: str,
    now: float,
) -> int:
    row = conn.execute(
        """
        SELECT COUNT(1) AS cnt
        FROM tenant_sandbox_leases
        WHERE issuer = ? AND tenant_id = ? AND expires_at > ?
        """,
        (issuer, tenant_id, now),
    ).fetchone()
    return int(row["cnt"] or 0) if row is not None else 0


def check_tenant_run_quota(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    active_runs_count: int | None = None,
    excluding_run_id: str | None = None,
) -> None:
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    policy = load_tenant_quota_policy(issuer=iss, tenant_id=tid, db_path=target)
    if not policy.enabled:
        return

    if policy.max_concurrent_runs > 0:
        db_active = _count_active_runs_safe(
            target,
            issuer=iss,
            tenant_id=tid,
            excluding_run_id=excluding_run_id,
        )
        eff_active = db_active if active_runs_count is None else max(db_active, int(active_runs_count))
        if eff_active >= policy.max_concurrent_runs:
            raise TenantQuotaExceededError(
                f"当前租户并发任务数已达上限（{eff_active}/{policy.max_concurrent_runs}），请等待已有任务完成后重试",
                code="run_concurrency_limit",
                metric="max_concurrent_runs",
                current=eff_active,
                limit=policy.max_concurrent_runs,
            )

    if (
        policy.daily_token_limit <= 0
        and policy.monthly_token_limit <= 0
        and policy.daily_cost_limit_usd <= 0.0
        and policy.monthly_cost_limit_usd <= 0.0
    ):
        return

    day_key, month_key = _day_month_keys()
    conn, _ = _ensure_schema(target)
    try:
        if policy.daily_token_limit > 0 or policy.daily_cost_limit_usd > 0.0:
            daily = _sum_usage_period(conn, issuer=iss, tenant_id=tid, column="day_key", key_value=day_key)
            if policy.daily_token_limit > 0 and daily["total_tokens"] >= policy.daily_token_limit:
                raise TenantQuotaExceededError(
                    f"今日 Token 用量已达租户配额上限（{daily['total_tokens']}/{policy.daily_token_limit}）",
                    code="daily_token_limit",
                    metric="daily_token_limit",
                    current=daily["total_tokens"],
                    limit=policy.daily_token_limit,
                )
            if (
                policy.daily_cost_limit_usd > 0.0
                and daily["estimated_cost_usd"] >= policy.daily_cost_limit_usd
            ):
                raise TenantQuotaExceededError(
                    f"今日估算模型成本已达租户预算上限（${daily['estimated_cost_usd']:.4f}/${policy.daily_cost_limit_usd:.2f}）",
                    code="daily_cost_limit_usd",
                    metric="daily_cost_limit_usd",
                    current=daily["estimated_cost_usd"],
                    limit=policy.daily_cost_limit_usd,
                )
        if policy.monthly_token_limit > 0 or policy.monthly_cost_limit_usd > 0.0:
            monthly = _sum_usage_period(conn, issuer=iss, tenant_id=tid, column="month_key", key_value=month_key)
            if policy.monthly_token_limit > 0 and monthly["total_tokens"] >= policy.monthly_token_limit:
                raise TenantQuotaExceededError(
                    f"本月 Token 用量已达租户配额上限（{monthly['total_tokens']}/{policy.monthly_token_limit}）",
                    code="monthly_token_limit",
                    metric="monthly_token_limit",
                    current=monthly["total_tokens"],
                    limit=policy.monthly_token_limit,
                )
            if (
                policy.monthly_cost_limit_usd > 0.0
                and monthly["estimated_cost_usd"] >= policy.monthly_cost_limit_usd
            ):
                raise TenantQuotaExceededError(
                    f"本月估算模型成本已达租户预算上限（${monthly['estimated_cost_usd']:.4f}/${policy.monthly_cost_limit_usd:.2f}）",
                    code="monthly_cost_limit_usd",
                    metric="monthly_cost_limit_usd",
                    current=monthly["estimated_cost_usd"],
                    limit=policy.monthly_cost_limit_usd,
                )
    finally:
        conn.close()


def check_and_reserve_sandbox_quota(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    session_key: str,
    bot_id: str = "",
    owner_subject: str = "local",
    template: str = "analytics",
    ttl_seconds: float = 660.0,
) -> dict[str, Any]:
    clean_key = str(session_key or "").strip()
    if not clean_key:
        return {"reserved": False}
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    policy = load_tenant_quota_policy(issuer=iss, tenant_id=tid, db_path=target)
    now = time.time()
    expires_at = now + max(30.0, min(3600.0, float(ttl_seconds or 660.0)))

    conn, _ = _ensure_schema(target)
    try:
        conn.execute("BEGIN IMMEDIATE")
        acquire_tx_lock(conn, "tenant_sandbox_quota", f"{iss}:{tid}")
        conn.execute(
            "DELETE FROM tenant_sandbox_leases WHERE issuer = ? AND tenant_id = ? AND expires_at <= ?",
            (iss, tid, now),
        )
        existing = conn.execute(
            """
            SELECT session_key FROM tenant_sandbox_leases
            WHERE issuer = ? AND tenant_id = ? AND session_key = ?
            """,
            (iss, tid, clean_key),
        ).fetchone()
        if existing is None and policy.enabled and policy.max_concurrent_sandboxes > 0:
            active_cnt = _count_active_sandbox_leases(conn, issuer=iss, tenant_id=tid, now=now)
            if active_cnt >= policy.max_concurrent_sandboxes:
                rollback_if_needed(conn)
                raise TenantQuotaExceededError(
                    f"当前租户并发沙箱数已达上限（{active_cnt}/{policy.max_concurrent_sandboxes}），请先重置空闲沙箱或等待回收",
                    code="sandbox_concurrency_limit",
                    metric="max_concurrent_sandboxes",
                    current=active_cnt,
                    limit=policy.max_concurrent_sandboxes,
                )
        conn.execute(
            """
            INSERT INTO tenant_sandbox_leases (
                issuer, tenant_id, session_key, bot_id, owner_subject, template,
                created_at, updated_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(issuer, tenant_id, session_key) DO UPDATE SET
                bot_id = excluded.bot_id,
                owner_subject = excluded.owner_subject,
                template = excluded.template,
                updated_at = excluded.updated_at,
                expires_at = excluded.expires_at
            """,
            (
                iss,
                tid,
                clean_key,
                str(bot_id or ""),
                str(owner_subject or "local"),
                str(template or "analytics"),
                now,
                now,
                expires_at,
            ),
        )
        commit_if_needed(conn)
        return {"reserved": True, "session_key": clean_key, "expires_at": expires_at}
    except TenantQuotaExceededError:
        raise
    except BaseException:
        rollback_if_needed(conn)
        raise
    finally:
        conn.close()


def release_sandbox_quota_lease(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    session_key: str,
) -> bool:
    clean_key = str(session_key or "").strip()
    if not clean_key:
        return False
    target = _resolve_safe_db_target(db_path)
    conn, _ = _ensure_schema(target)
    try:
        cur = conn.execute(
            "DELETE FROM tenant_sandbox_leases WHERE issuer = ? AND tenant_id = ? AND session_key = ?",
            (str(issuer or ""), str(tenant_id or ""), clean_key),
        )
        commit_if_needed(conn)
        return int(getattr(cur, "rowcount", 0) or 0) > 0
    except BaseException:
        rollback_if_needed(conn)
        raise
    finally:
        conn.close()


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def release_sandbox_quota_leases_by_prefix(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    prefix: str,
) -> int:
    clean_prefix = str(prefix or "").strip()
    if not clean_prefix:
        return 0
    target = _resolve_safe_db_target(db_path)
    pattern = f"{_escape_like(clean_prefix)}%"
    conn, _ = _ensure_schema(target)
    try:
        cur = conn.execute(
            """
            DELETE FROM tenant_sandbox_leases
            WHERE issuer = ? AND tenant_id = ? AND session_key LIKE ? ESCAPE '\\'
            """,
            (str(issuer or ""), str(tenant_id or ""), pattern),
        )
        commit_if_needed(conn)
        return int(getattr(cur, "rowcount", 0) or 0)
    except BaseException:
        rollback_if_needed(conn)
        raise
    finally:
        conn.close()


def record_tenant_token_usage(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    bot_id: str = "",
    run_id: str = "",
    model_name: str = "",
    provider: str = "",
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    kind: str = "main",
    ts: float | None = None,
) -> dict[str, Any] | None:
    in_tok = max(0, int(input_tokens or 0))
    cached_tok = max(0, min(in_tok, int(cached_input_tokens or 0)))
    out_tok = max(0, int(output_tokens or 0))
    total_tok = in_tok + out_tok
    if total_tok <= 0:
        return None
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    now = time.time() if ts is None else float(ts)
    day_key, month_key = _day_month_keys(now)
    policy = load_tenant_quota_policy(issuer=iss, tenant_id=tid, db_path=target)
    cost_usd, savings_usd = estimate_token_cost(
        model_name,
        input_tokens=in_tok,
        cached_input_tokens=cached_tok,
        output_tokens=out_tok,
        custom_pricing=policy.model_pricing,
    )
    clean_kind = "subagent" if str(kind or "").strip().lower() == "subagent" else "main"
    conn, _ = _ensure_schema(target)
    try:
        conn.execute(
            """
            INSERT INTO tenant_token_usage_ledger (
                issuer, tenant_id, owner_subject, bot_id, run_id, kind,
                model_name, provider, day_key, month_key,
                input_tokens, cached_input_tokens, output_tokens, total_tokens,
                estimated_cost_usd, estimated_cache_savings_usd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                iss,
                tid,
                str(owner_subject or "local"),
                str(bot_id or ""),
                str(run_id or ""),
                clean_kind,
                str(model_name or "")[:160],
                str(provider or "")[:80],
                day_key,
                month_key,
                in_tok,
                cached_tok,
                out_tok,
                total_tok,
                cost_usd,
                savings_usd,
                now,
            ),
        )
        commit_if_needed(conn)
        return {
            "day_key": day_key,
            "month_key": month_key,
            "input_tokens": in_tok,
            "cached_input_tokens": cached_tok,
            "output_tokens": out_tok,
            "total_tokens": total_tok,
            "estimated_cost_usd": cost_usd,
            "estimated_cache_savings_usd": savings_usd,
        }
    except BaseException:
        rollback_if_needed(conn)
        raise
    finally:
        conn.close()


def get_tenant_live_quota_usage(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
) -> dict[str, Any]:
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    now = time.time()
    day_key, month_key = _day_month_keys(now)
    conn, _ = _ensure_schema(target)
    try:
        daily = _sum_usage_period(conn, issuer=iss, tenant_id=tid, column="day_key", key_value=day_key)
        monthly = _sum_usage_period(conn, issuer=iss, tenant_id=tid, column="month_key", key_value=month_key)
        active_sandboxes = _count_active_sandbox_leases(conn, issuer=iss, tenant_id=tid, now=now)
    finally:
        conn.close()
    active_runs = _count_active_runs_safe(target, issuer=iss, tenant_id=tid)
    return {
        "day_key": day_key,
        "month_key": month_key,
        "active_runs": active_runs,
        "active_sandboxes": active_sandboxes,
        "daily": daily,
        "monthly": monthly,
    }


def _aggregate_breakdown(
    conn: Any,
    *,
    issuer: str,
    tenant_id: str,
    since_ts: float,
    column: str,
    limit: int = 15,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT
            {column} AS bucket_key,
            COALESCE(COUNT(1), 0) AS calls,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(total_tokens), 0) AS total_tokens,
            COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
            COALESCE(SUM(estimated_cache_savings_usd), 0.0) AS estimated_cache_savings_usd
        FROM tenant_token_usage_ledger
        WHERE issuer = ? AND tenant_id = ? AND created_at >= ?
        GROUP BY {column}
        ORDER BY total_tokens DESC
        LIMIT ?
        """,
        (issuer, tenant_id, since_ts, max(1, min(int(limit or 15), 50))),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        in_tok = int(row["input_tokens"] or 0)
        cached_tok = int(row["cached_input_tokens"] or 0)
        result.append(
            {
                "key": str(row["bucket_key"] or "unknown"),
                "calls": int(row["calls"] or 0),
                "input_tokens": in_tok,
                "cached_input_tokens": cached_tok,
                "output_tokens": int(row["output_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "cache_hit_ratio": round(min(1.0, cached_tok / in_tok), 4) if in_tok > 0 else 0.0,
                "estimated_cost_usd": round(float(row["estimated_cost_usd"] or 0.0), 6),
                "estimated_cache_savings_usd": round(float(row["estimated_cache_savings_usd"] or 0.0), 6),
            }
        )
    return result


def get_tenant_usage_analytics(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    days: int = 14,
) -> dict[str, Any]:
    eff_days = max(1, min(int(days or 14), 90))
    target = _resolve_safe_db_target(db_path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    now = time.time()
    now_dt = datetime.fromtimestamp(now, tz=_CST_TZ)
    day_keys = [
        (now_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(eff_days - 1, -1, -1)
    ]
    start_dt = (now_dt - timedelta(days=eff_days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    since_ts = start_dt.timestamp()
    today_key, month_key = _day_month_keys(now)

    conn, _ = _ensure_schema(target)
    try:
        daily_live = _sum_usage_period(conn, issuer=iss, tenant_id=tid, column="day_key", key_value=today_key)
        monthly_live = _sum_usage_period(conn, issuer=iss, tenant_id=tid, column="month_key", key_value=month_key)
        active_sandboxes = _count_active_sandbox_leases(conn, issuer=iss, tenant_id=tid, now=now)

        win_row = conn.execute(
            """
            SELECT
                COALESCE(COUNT(1), 0) AS calls,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
                COALESCE(SUM(estimated_cache_savings_usd), 0.0) AS estimated_cache_savings_usd
            FROM tenant_token_usage_ledger
            WHERE issuer = ? AND tenant_id = ? AND created_at >= ?
            """,
            (iss, tid, since_ts),
        ).fetchone()
        win_in = int(win_row["input_tokens"] or 0) if win_row else 0
        win_cached = int(win_row["cached_input_tokens"] or 0) if win_row else 0
        window_summary = {
            "calls": int(win_row["calls"] or 0) if win_row else 0,
            "input_tokens": win_in,
            "cached_input_tokens": win_cached,
            "output_tokens": int(win_row["output_tokens"] or 0) if win_row else 0,
            "total_tokens": int(win_row["total_tokens"] or 0) if win_row else 0,
            "cache_hit_ratio": round(min(1.0, win_cached / win_in), 4) if win_in > 0 else 0.0,
            "estimated_cost_usd": round(float(win_row["estimated_cost_usd"] or 0.0), 6) if win_row else 0.0,
            "estimated_cache_savings_usd": (
                round(float(win_row["estimated_cache_savings_usd"] or 0.0), 6) if win_row else 0.0
            ),
        }

        trend_rows = conn.execute(
            """
            SELECT
                day_key,
                COALESCE(COUNT(1), 0) AS calls,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
                COALESCE(SUM(estimated_cache_savings_usd), 0.0) AS estimated_cache_savings_usd
            FROM tenant_token_usage_ledger
            WHERE issuer = ? AND tenant_id = ? AND created_at >= ?
            GROUP BY day_key
            """,
            (iss, tid, since_ts),
        ).fetchall()
        by_day_map: dict[str, dict[str, Any]] = {}
        for row in trend_rows:
            in_tok = int(row["input_tokens"] or 0)
            cached_tok = int(row["cached_input_tokens"] or 0)
            by_day_map[str(row["day_key"])] = {
                "day": str(row["day_key"]),
                "calls": int(row["calls"] or 0),
                "input_tokens": in_tok,
                "cached_input_tokens": cached_tok,
                "output_tokens": int(row["output_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "cache_hit_ratio": round(min(1.0, cached_tok / in_tok), 4) if in_tok > 0 else 0.0,
                "estimated_cost_usd": round(float(row["estimated_cost_usd"] or 0.0), 6),
                "estimated_cache_savings_usd": round(float(row["estimated_cache_savings_usd"] or 0.0), 6),
            }

        daily_trend = [
            by_day_map.get(
                dk,
                {
                    "day": dk,
                    "calls": 0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "cache_hit_ratio": 0.0,
                    "estimated_cost_usd": 0.0,
                    "estimated_cache_savings_usd": 0.0,
                },
            )
            for dk in day_keys
        ]
        by_model = _aggregate_breakdown(conn, issuer=iss, tenant_id=tid, since_ts=since_ts, column="model_name")
        by_bot = _aggregate_breakdown(conn, issuer=iss, tenant_id=tid, since_ts=since_ts, column="bot_id")
        by_user = _aggregate_breakdown(conn, issuer=iss, tenant_id=tid, since_ts=since_ts, column="owner_subject")
    finally:
        conn.close()

    active_runs = _count_active_runs_safe(target, issuer=iss, tenant_id=tid)
    return {
        "days": eff_days,
        "summary": {
            **window_summary,
            "active_runs": active_runs,
            "active_sandboxes": active_sandboxes,
            "today": daily_live,
            "month": monthly_live,
        },
        "daily_trend": daily_trend,
        "by_model": by_model,
        "by_bot": by_bot,
        "by_user": by_user,
    }


def get_session_read_only_lock(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    bot_id: str,
    owner_subject: str = "local",
) -> dict[str, Any] | None:
    clean_bot = str(bot_id or "").strip()
    if not clean_bot:
        return None
    target = _resolve_safe_db_target(db_path)
    conn, _ = _ensure_schema(target)
    try:
        row = conn.execute(
            """
            SELECT locked, locked_by, locked_by_admin, reason, updated_at
            FROM session_read_only_locks
            WHERE issuer = ? AND tenant_id = ? AND bot_id = ? AND owner_subject = ?
            LIMIT 1
            """,
            (str(issuer or ""), str(tenant_id or ""), clean_bot, str(owner_subject or "local")),
        ).fetchone()
        if row is None:
            return None
        return {
            "locked": bool(int(row["locked"] or 0)),
            "locked_by": str(row["locked_by"] or ""),
            "locked_by_admin": bool(int(row["locked_by_admin"] or 0)),
            "reason": str(row["reason"] or ""),
            "updated_at": float(row["updated_at"] or 0.0),
        }
    finally:
        conn.close()


def set_session_read_only_lock(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    bot_id: str,
    owner_subject: str = "local",
    locked: bool,
    actor_subject: str = "local",
    actor_is_admin: bool = False,
    actor_is_operator: bool = True,
    reason: str = "",
    admin_lock: bool = False,
) -> dict[str, Any]:
    clean_bot = str(bot_id or "").strip()
    if not clean_bot:
        raise ValueError("bot_id 不能为空")
    if admin_lock and not actor_is_admin:
        raise PermissionError("仅管理员可设置管理员级只读硬锁")
    if not locked and not actor_is_operator:
        raise PermissionError("只读权限账号无法解除会话只读锁")

    iss = str(issuer or "")
    tid = str(tenant_id or "")
    owner = str(owner_subject or "local")
    clean_reason = str(reason or "").strip()[:240]
    now = time.time()

    target = _resolve_safe_db_target(db_path)
    conn, _ = _ensure_schema(target)
    try:
        conn.execute("BEGIN IMMEDIATE")
        acquire_tx_lock(conn, "session_ro_lock", f"{iss}:{tid}:{clean_bot}:{owner}")
        existing = conn.execute(
            """
            SELECT locked, locked_by_admin FROM session_read_only_locks
            WHERE issuer = ? AND tenant_id = ? AND bot_id = ? AND owner_subject = ?
            """,
            (iss, tid, clean_bot, owner),
        ).fetchone()
        if (
            not locked
            and existing is not None
            and bool(int(existing["locked"] or 0))
            and bool(int(existing["locked_by_admin"] or 0))
            and not actor_is_admin
        ):
            rollback_if_needed(conn)
            raise PermissionError("当前会话已由管理员锁定为只读模式，仅管理员可解锁")

        eff_admin_flag = 1 if (locked and admin_lock and actor_is_admin) else 0
        if locked and not eff_admin_flag and existing is not None and bool(int(existing["locked_by_admin"] or 0)):
            # Preserve existing admin lock flag if a non-admin updates/re-asserts lock.
            eff_admin_flag = 1
        conn.execute(
            """
            INSERT INTO session_read_only_locks (
                issuer, tenant_id, bot_id, owner_subject,
                locked, locked_by, locked_by_admin, reason, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(issuer, tenant_id, bot_id, owner_subject) DO UPDATE SET
                locked = excluded.locked,
                locked_by = excluded.locked_by,
                locked_by_admin = excluded.locked_by_admin,
                reason = excluded.reason,
                updated_at = excluded.updated_at
            """,
            (
                iss,
                tid,
                clean_bot,
                owner,
                1 if locked else 0,
                str(actor_subject or "local"),
                eff_admin_flag,
                clean_reason if locked else "",
                now,
            ),
        )
        commit_if_needed(conn)
    except (PermissionError, ValueError):
        raise
    except BaseException:
        rollback_if_needed(conn)
        raise
    finally:
        conn.close()

    return resolve_effective_read_only(
        db_path=target,
        issuer=iss,
        tenant_id=tid,
        bot_id=clean_bot,
        owner_subject=owner,
        is_operator=actor_is_operator,
        is_admin=actor_is_admin,
    )


def resolve_effective_read_only(
    *,
    db_path: Any = None,
    issuer: str = "",
    tenant_id: str = "",
    bot_id: str = "",
    owner_subject: str = "local",
    is_operator: bool = True,
    is_admin: bool = False,
) -> dict[str, Any]:
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    target = _resolve_safe_db_target(db_path)
    policy = load_tenant_quota_policy(issuer=iss, tenant_id=tid, db_path=target, use_cache=False)
    lock_row = (
        get_session_read_only_lock(
            db_path=target,
            issuer=iss,
            tenant_id=tid,
            bot_id=bot_id,
            owner_subject=owner_subject,
        )
        if str(bot_id or "").strip()
        else None
    )
    locked = bool(lock_row["locked"]) if lock_row else False
    locked_by = str(lock_row["locked_by"]) if lock_row else ""
    locked_by_admin = bool(lock_row["locked_by_admin"]) if lock_row else False
    reason = str(lock_row["reason"]) if lock_row else ""
    updated_at = float(lock_row["updated_at"]) if lock_row else 0.0

    if not is_operator:
        return {
            "effective_read_only": True,
            "source": "user_role",
            "locked": locked,
            "locked_by": locked_by,
            "locked_by_admin": locked_by_admin,
            "can_unlock": False,
            "reason": "当前账号仅具备只读权限",
            "updated_at": updated_at,
        }
    if policy.force_read_only:
        return {
            "effective_read_only": True,
            "source": "tenant_policy",
            "locked": locked,
            "locked_by": locked_by,
            "locked_by_admin": locked_by_admin,
            "can_unlock": False,
            "reason": "管理员已开启租户级全局只读安全锁",
            "updated_at": updated_at,
        }
    if locked and locked_by_admin:
        return {
            "effective_read_only": True,
            "source": "admin_lock",
            "locked": True,
            "locked_by": locked_by,
            "locked_by_admin": True,
            "can_unlock": bool(is_admin),
            "reason": reason or "管理员已将该会话锁定为只读安全模式",
            "updated_at": updated_at,
        }
    if locked:
        return {
            "effective_read_only": True,
            "source": "session_lock",
            "locked": True,
            "locked_by": locked_by,
            "locked_by_admin": False,
            "can_unlock": True,
            "reason": reason or "当前会话已开启持久化只读安全模式",
            "updated_at": updated_at,
        }
    return {
        "effective_read_only": False,
        "source": "none",
        "locked": False,
        "locked_by": "",
        "locked_by_admin": False,
        "can_unlock": True,
        "reason": "",
        "updated_at": updated_at,
    }


__all__ = [
    "DEFAULT_MODEL_PRICING_USD_PER_1M",
    "TENANT_QUOTA_POLICY_KEY",
    "TenantQuotaExceededError",
    "TenantQuotaPolicy",
    "check_and_reserve_sandbox_quota",
    "check_tenant_run_quota",
    "clear_tenant_quota_policy_cache",
    "estimate_token_cost",
    "get_session_read_only_lock",
    "get_tenant_live_quota_usage",
    "get_tenant_usage_analytics",
    "load_tenant_quota_policy",
    "record_tenant_token_usage",
    "release_sandbox_quota_lease",
    "release_sandbox_quota_leases_by_prefix",
    "reset_tenant_governance_schema_cache",
    "resolve_effective_read_only",
    "save_tenant_quota_policy",
    "set_session_read_only_lock",
    "validate_tenant_quota_payload",
]
