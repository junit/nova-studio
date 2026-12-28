"""Unified DB-backed multi-node API rate limiter (SQLite & PostgreSQL)."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.db_backend import acquire_tx_lock
from core.namespace import get_env
from core.persistence import SqliteAppSettingsStore, database_path, open_database

API_RATE_LIMIT_SETTINGS_KEY = "api_rate_limit_policy"

_DEFAULT_USER_RPM = 120
_DEFAULT_WRITE_RPM = 60
_DEFAULT_TENANT_RPM = 600
_POLICY_CACHE_TTL_SECONDS = 5.0
_PRUNE_EVERY_N_CALLS = 64

_policy_cache_lock = threading.Lock()
_policy_cache: dict[tuple[str, str, str], tuple[float, "ApiRateLimitPolicy"]] = {}


@dataclass(frozen=True)
class ApiRateLimitPolicy:
    enabled: bool = False
    user_rpm: int = _DEFAULT_USER_RPM
    write_rpm: int = _DEFAULT_WRITE_RPM
    tenant_rpm: int = _DEFAULT_TENANT_RPM


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    reset_at: int
    retry_after: int = 0
    exceeded_bucket: str = ""


def _parse_bool(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    if not text:
        return None
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return None


def _parse_int_bound(raw: Any, *, default: int, low: int, high: int) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _validate_int_strict(raw: Any, *, field_name: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} 必须是整数")
    if not (low <= raw <= high):
        raise ValueError(f"{field_name} 必须在 {low} 到 {high} 之间")
    return raw


def load_env_rate_limit_defaults() -> ApiRateLimitPolicy:
    explicit = _parse_bool(get_env("API_RATE_LIMIT_ENABLED"))
    if explicit is not None:
        enabled = explicit
    else:
        auth_enabled = _parse_bool(get_env("AUTH_ENABLED")) is True
        app_env = str(get_env("APP_ENV") or "").strip().lower()
        enabled = auth_enabled or app_env in {"prod", "production"}

    return ApiRateLimitPolicy(
        enabled=enabled,
        user_rpm=_parse_int_bound(
            get_env("API_RATE_LIMIT_USER_RPM"),
            default=_DEFAULT_USER_RPM,
            low=1,
            high=60_000,
        ),
        write_rpm=_parse_int_bound(
            get_env("API_RATE_LIMIT_WRITE_RPM"),
            default=_DEFAULT_WRITE_RPM,
            low=1,
            high=60_000,
        ),
        tenant_rpm=_parse_int_bound(
            get_env("API_RATE_LIMIT_TENANT_RPM"),
            default=_DEFAULT_TENANT_RPM,
            low=1,
            high=300_000,
        ),
    )


def clear_rate_limit_policy_cache() -> None:
    with _policy_cache_lock:
        _policy_cache.clear()


def load_effective_rate_limit_policy(
    issuer: str = "",
    tenant_id: str = "",
    path: str | None = None,
) -> ApiRateLimitPolicy:
    db_path = database_path(path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    cache_key = (db_path, iss, tid)
    now = time.monotonic()
    with _policy_cache_lock:
        cached = _policy_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < _POLICY_CACHE_TTL_SECONDS:
            return cached[1]

    defaults = load_env_rate_limit_defaults()
    row = SqliteAppSettingsStore(db_path).get(
        API_RATE_LIMIT_SETTINGS_KEY,
        issuer=iss,
        tenant_id=tid,
    )
    if row and isinstance(row.get("value"), dict):
        data = row["value"]
        enabled_override = _parse_bool(data.get("enabled"))
        policy = ApiRateLimitPolicy(
            enabled=defaults.enabled if enabled_override is None else enabled_override,
            user_rpm=_parse_int_bound(
                data.get("user_rpm"),
                default=defaults.user_rpm,
                low=1,
                high=60_000,
            ),
            write_rpm=_parse_int_bound(
                data.get("write_rpm"),
                default=defaults.write_rpm,
                low=1,
                high=60_000,
            ),
            tenant_rpm=_parse_int_bound(
                data.get("tenant_rpm"),
                default=defaults.tenant_rpm,
                low=1,
                high=300_000,
            ),
        )
    else:
        policy = defaults

    with _policy_cache_lock:
        _policy_cache[cache_key] = (now, policy)
    return policy


def save_rate_limit_policy(
    policy_dict: Mapping[str, Any],
    *,
    actor_subject: str,
    issuer: str = "",
    tenant_id: str = "",
    path: str | None = None,
) -> ApiRateLimitPolicy:
    enabled = policy_dict.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    user_rpm = _validate_int_strict(
        policy_dict.get("user_rpm"),
        field_name="user_rpm",
        low=1,
        high=60_000,
    )
    write_rpm = _validate_int_strict(
        policy_dict.get("write_rpm"),
        field_name="write_rpm",
        low=1,
        high=60_000,
    )
    tenant_rpm = _validate_int_strict(
        policy_dict.get("tenant_rpm"),
        field_name="tenant_rpm",
        low=1,
        high=300_000,
    )
    policy = ApiRateLimitPolicy(
        enabled=enabled,
        user_rpm=user_rpm,
        write_rpm=write_rpm,
        tenant_rpm=tenant_rpm,
    )
    db_path = database_path(path)
    iss = str(issuer or "")
    tid = str(tenant_id or "")
    SqliteAppSettingsStore(db_path).set(
        API_RATE_LIMIT_SETTINGS_KEY,
        {
            "enabled": policy.enabled,
            "user_rpm": policy.user_rpm,
            "write_rpm": policy.write_rpm,
            "tenant_rpm": policy.tenant_rpm,
        },
        issuer=iss,
        tenant_id=tid,
        updated_by=str(actor_subject or ""),
    )
    with _policy_cache_lock:
        _policy_cache.pop((db_path, iss, tid), None)
    return policy


class ApiRateLimiter:
    """Fixed-window per-minute DB limiter shared safely across multi-node instances."""

    def __init__(self, path: str | None = None) -> None:
        self.path = database_path(path)
        self._prune_counter = 0
        self._prune_lock = threading.Lock()

    def _should_prune(self) -> bool:
        with self._prune_lock:
            self._prune_counter += 1
            if self._prune_counter >= _PRUNE_EVERY_N_CALLS:
                self._prune_counter = 0
                return True
            return False

    def check_request(
        self,
        *,
        method: str,
        issuer: str,
        tenant_id: str,
        subject: str,
        api_key_id: str = "",
        api_key_rate_limit_rpm: int = 0,
        policy: ApiRateLimitPolicy | None = None,
        now: float | None = None,
    ) -> RateLimitDecision | None:
        effective_policy = (
            policy
            if policy is not None
            else load_effective_rate_limit_policy(
                issuer=issuer,
                tenant_id=tenant_id,
                path=self.path,
            )
        )
        if not effective_policy.enabled and api_key_rate_limit_rpm <= 0:
            return None

        buckets: list[tuple[str, str, int]] = []
        if api_key_id and api_key_rate_limit_rpm > 0:
            buckets.append(("api_key", f"key:{api_key_id}", int(api_key_rate_limit_rpm)))
        if effective_policy.enabled:
            buckets.append(("user", f"u:{issuer}:{tenant_id}:{subject}", effective_policy.user_rpm))
            if (method or "GET").upper() not in {"GET", "HEAD", "OPTIONS"}:
                buckets.append(("write", f"w:{issuer}:{tenant_id}:{subject}", effective_policy.write_rpm))
            if issuer or tenant_id:
                buckets.append(("tenant", f"t:{issuer}:{tenant_id}", effective_policy.tenant_rpm))
        if not buckets:
            return None

        ts = time.time() if now is None else float(now)
        window_start = int(ts // 60) * 60
        reset_at = window_start + 60
        should_prune = self._should_prune()

        connection = open_database(self.path)
        try:
            connection.execute("PRAGMA busy_timeout = 2000")
            connection.execute("BEGIN IMMEDIATE")
            acquire_tx_lock(connection, "api_rate_limit", f"{issuer}:{tenant_id}:{subject}:{api_key_id}")
            current_counts: list[int] = []
            for bucket_name, bucket_key, limit in buckets:
                row = connection.execute(
                    """
                    SELECT request_count
                    FROM api_rate_limits
                    WHERE bucket_key = ? AND window_start = ?
                    """,
                    (bucket_key, window_start),
                ).fetchone()
                prev = int(row[0]) if row is not None else 0
                if prev >= limit:
                    connection.rollback()
                    return RateLimitDecision(
                        allowed=False,
                        limit=limit,
                        remaining=0,
                        reset_at=reset_at,
                        retry_after=max(1, reset_at - int(ts)),
                        exceeded_bucket=bucket_name,
                    )
                current_counts.append(prev)

            for _, bucket_key, _ in buckets:
                connection.execute(
                    """
                    INSERT INTO api_rate_limits (bucket_key, window_start, request_count)
                    VALUES (?, ?, 1)
                    ON CONFLICT(bucket_key, window_start)
                    DO UPDATE SET request_count = api_rate_limits.request_count + 1
                    """,
                    (bucket_key, window_start),
                )
            if should_prune:
                connection.execute(
                    "DELETE FROM api_rate_limits WHERE window_start < ?",
                    (window_start - 120,),
                )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

        tight_remaining = None
        tight_limit = buckets[0][2]
        for (_, _, limit), prev in zip(buckets, current_counts):
            rem = max(0, limit - (prev + 1))
            if tight_remaining is None or rem < tight_remaining:
                tight_remaining = rem
                tight_limit = limit
        return RateLimitDecision(
            allowed=True,
            limit=tight_limit,
            remaining=0 if tight_remaining is None else tight_remaining,
            reset_at=reset_at,
        )


__all__ = [
    "API_RATE_LIMIT_SETTINGS_KEY",
    "ApiRateLimitPolicy",
    "ApiRateLimiter",
    "RateLimitDecision",
    "clear_rate_limit_policy_cache",
    "load_effective_rate_limit_policy",
    "load_env_rate_limit_defaults",
    "save_rate_limit_policy",
]
