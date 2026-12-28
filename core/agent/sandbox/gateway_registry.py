"""PostgreSQL/SQLite-backed sandbox gateway auto-registration, session routing, and capacity scheduling."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.parse
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.namespace import get_env
from core.persistence import database_path, open_database

AUTO_REGISTRY_SENTINELS = frozenset({"auto", "db", "registry"})
DEFAULT_GATEWAY_HEARTBEAT_INTERVAL_SECONDS = 5.0
DEFAULT_GATEWAY_HEARTBEAT_TTL_SECONDS = 30.0
DEFAULT_SESSION_ROUTE_TTL_SECONDS = 900.0
VALID_NODE_STATUSES = frozenset({"active", "draining"})
VALID_GATEWAY_CAPABILITIES = frozenset({"code", "browser"})

GATEWAY_REGISTRY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sandbox_gateway_nodes (
    gateway_id TEXT PRIMARY KEY,
    base_url TEXT NOT NULL,
    ws_url TEXT NOT NULL,
    capabilities_json TEXT NOT NULL DEFAULT '["code","browser"]',
    status TEXT NOT NULL DEFAULT 'active',
    code_active INTEGER NOT NULL DEFAULT 0,
    code_max INTEGER NOT NULL DEFAULT 16,
    browser_active INTEGER NOT NULL DEFAULT 0,
    browser_max INTEGER NOT NULL DEFAULT 8,
    image TEXT NOT NULL DEFAULT '',
    runtime TEXT NOT NULL DEFAULT '',
    warm_pool_size INTEGER NOT NULL DEFAULT 0,
    warm_pool_ready INTEGER NOT NULL DEFAULT 0,
    last_heartbeat_at DOUBLE PRECISION NOT NULL,
    registered_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sandbox_gw_nodes_heartbeat
    ON sandbox_gateway_nodes(status, last_heartbeat_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_session_routes (
    kind TEXT NOT NULL,
    session_key TEXT NOT NULL,
    gateway_id TEXT NOT NULL,
    base_url TEXT NOT NULL,
    ws_url TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (kind, session_key)
);

CREATE INDEX IF NOT EXISTS idx_sandbox_routes_session_id
    ON sandbox_session_routes(kind, session_id);

CREATE INDEX IF NOT EXISTS idx_sandbox_routes_expires
    ON sandbox_session_routes(expires_at);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_gateway_registry_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_registry_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _INITIALIZED_SCHEMAS:
                connection.executescript(GATEWAY_REGISTRY_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def is_auto_gateway_url(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in AUTO_REGISTRY_SENTINELS


def normalize_gateway_urls(raw_url: str) -> tuple[str, str]:
    """Normalize http(s)/ws(s) gateway URL into canonical ``(base_url, ws_url)``."""
    text = str(raw_url or "").strip()
    if not text:
        raise ValueError("网关地址不能为空")
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https", "ws", "wss"} or not parsed.netloc:
        raise ValueError(f"无效的网关地址 ({raw_url})，需为 http/https/ws/wss URL")
    http_scheme = "https" if scheme in {"https", "wss"} else "http"
    ws_scheme = "wss" if http_scheme == "https" else "ws"
    path = parsed.path.rstrip("/")
    for suffix in ("/v1/sandbox/sessions", "/v1/browser"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    base_path = path.rstrip("/")
    base_url = urllib.parse.urlunsplit((http_scheme, parsed.netloc, base_path, "", ""))
    ws_url = urllib.parse.urlunsplit((ws_scheme, parsed.netloc, f"{base_path}/v1/sandbox/sessions", "", ""))
    return base_url, ws_url


def resolve_heartbeat_ttl_seconds(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(1.0, float(explicit))
    raw = (get_env("SANDBOX_GATEWAY_HEARTBEAT_TTL_SECONDS", default="") or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_GATEWAY_HEARTBEAT_TTL_SECONDS
    except ValueError:
        val = DEFAULT_GATEWAY_HEARTBEAT_TTL_SECONDS
    return max(1.0, min(600.0, val))


def is_gateway_registry_enabled(db_path: str | None = None) -> bool:
    """Enable DB-backed gateway discovery explicitly, on auto URL sentinel, or on PostgreSQL."""
    raw_flag = (get_env("SANDBOX_GATEWAY_REGISTRY", default="") or "").strip().lower()
    if raw_flag in {"1", "true", "yes", "on"}:
        return True
    if raw_flag in {"0", "false", "no", "off"}:
        return False
    if is_auto_gateway_url(get_env("SANDBOX_REMOTE_URL", default="")):
        return True
    if is_auto_gateway_url(get_env("BROWSER_REMOTE_URL", default="")):
        return True
    target = database_path(db_path)
    return is_postgres_url(target)


def derive_gateway_id(advertise_url: str, explicit_id: str | None = None) -> str:
    clean = str(explicit_id or "").strip()
    if clean:
        return clean[:128]
    digest = hashlib.sha256(str(advertise_url or "").strip().encode("utf-8")).hexdigest()[:10]
    return f"gw-{digest}"


def _normalize_capabilities(capabilities: tuple[str, ...] | list[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in capabilities or ("code", "browser"):
        item = str(raw or "").strip().lower()
        if item in VALID_GATEWAY_CAPABILITIES and item not in seen:
            seen.add(item)
            result.append(item)
    return result or ["code", "browser"]


def _escape_like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_route_key(session_key: str) -> str:
    clean = str(session_key or "").strip()
    if not clean:
        return ""
    if "\x00" in clean:
        return f"sha256:{hashlib.sha256(clean.encode('utf-8')).hexdigest()}"
    return clean


def _decode_node(row: Any, *, kind: str | None = None) -> dict[str, Any]:
    raw_caps = str(row["capabilities_json"] or '["code","browser"]')
    try:
        caps_obj = json.loads(raw_caps)
    except ValueError:
        caps_obj = ["code", "browser"]
    caps = [str(c).strip().lower() for c in caps_obj if str(c).strip().lower() in VALID_GATEWAY_CAPABILITIES]
    if not caps:
        caps = ["code", "browser"]
    code_active = max(0, int(row["code_active"] or 0))
    code_max = max(1, int(row["code_max"] or 16))
    browser_active = max(0, int(row["browser_active"] or 0))
    browser_max = max(1, int(row["browser_max"] or 8))
    if kind == "browser":
        free_slots = max(0, browser_max - browser_active)
        load_ratio = browser_active / float(browser_max)
    else:
        free_slots = max(0, code_max - code_active)
        load_ratio = code_active / float(code_max)
    return {
        "gateway_id": str(row["gateway_id"]),
        "base_url": str(row["base_url"]),
        "ws_url": str(row["ws_url"]),
        "capabilities": caps,
        "status": str(row["status"] or "active"),
        "code_active": code_active,
        "code_max": code_max,
        "browser_active": browser_active,
        "browser_max": browser_max,
        "image": str(row["image"] or ""),
        "runtime": str(row["runtime"] or ""),
        "warm_pool_size": max(0, int(row["warm_pool_size"] or 0)),
        "warm_pool_ready": max(0, int(row["warm_pool_ready"] or 0)),
        "last_heartbeat_at": float(row["last_heartbeat_at"] or 0.0),
        "registered_at": float(row["registered_at"] or 0.0),
        "free_slots": free_slots,
        "load_ratio": load_ratio,
    }


def _decode_route(row: Any) -> dict[str, Any]:
    return {
        "kind": str(row["kind"]),
        "session_key": str(row["session_key"]),
        "gateway_id": str(row["gateway_id"]),
        "base_url": str(row["base_url"]),
        "ws_url": str(row["ws_url"]),
        "session_id": str(row["session_id"] or ""),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
        "expires_at": float(row["expires_at"] or 0.0),
    }


class SandboxGatewayRegistryStore:
    """SQLite/PostgreSQL registry storing live sandbox gateways and sticky session routes."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def heartbeat_node(
        self,
        *,
        gateway_id: str,
        advertise_url: str,
        capabilities: tuple[str, ...] = ("code", "browser"),
        status: str = "active",
        code_active: int = 0,
        code_max: int = 16,
        browser_active: int = 0,
        browser_max: int = 8,
        image: str = "",
        runtime: str = "",
        warm_pool_size: int = 0,
        warm_pool_ready: int = 0,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_id = str(gateway_id or "").strip()
        if not clean_id:
            raise ValueError("gateway_id 不能为空")
        clean_status = str(status or "active").strip().lower()
        if clean_status not in VALID_NODE_STATUSES:
            raise ValueError(f"无效的网关状态: {status}")
        base_url, ws_url = normalize_gateway_urls(advertise_url)
        caps_json = json.dumps(_normalize_capabilities(capabilities), ensure_ascii=False)
        eff_now = float(time.time() if now is None else now)

        conn = _ensure_registry_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO sandbox_gateway_nodes (
                    gateway_id, base_url, ws_url, capabilities_json, status,
                    code_active, code_max, browser_active, browser_max,
                    image, runtime, warm_pool_size, warm_pool_ready,
                    last_heartbeat_at, registered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(gateway_id) DO UPDATE SET
                    base_url = excluded.base_url,
                    ws_url = excluded.ws_url,
                    capabilities_json = excluded.capabilities_json,
                    status = excluded.status,
                    code_active = excluded.code_active,
                    code_max = excluded.code_max,
                    browser_active = excluded.browser_active,
                    browser_max = excluded.browser_max,
                    image = excluded.image,
                    runtime = excluded.runtime,
                    warm_pool_size = excluded.warm_pool_size,
                    warm_pool_ready = excluded.warm_pool_ready,
                    last_heartbeat_at = excluded.last_heartbeat_at
                """,
                (
                    clean_id,
                    base_url,
                    ws_url,
                    caps_json,
                    clean_status,
                    max(0, int(code_active or 0)),
                    max(1, int(code_max or 16)),
                    max(0, int(browser_active or 0)),
                    max(1, int(browser_max or 8)),
                    str(image or ""),
                    str(runtime or ""),
                    max(0, int(warm_pool_size or 0)),
                    max(0, int(warm_pool_ready or 0)),
                    eff_now,
                    eff_now,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                "SELECT * FROM sandbox_gateway_nodes WHERE gateway_id = ?",
                (clean_id,),
            ).fetchone()
            return _decode_node(row)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def set_node_status(self, gateway_id: str, status: str, *, now: float | None = None) -> bool:
        clean_id = str(gateway_id or "").strip()
        clean_status = str(status or "").strip().lower()
        if clean_status not in VALID_NODE_STATUSES:
            raise ValueError(f"无效的网关状态: {status}")
        eff_now = float(time.time() if now is None else now)
        conn = _ensure_registry_schema(self.db_path)
        try:
            cursor = conn.execute(
                "UPDATE sandbox_gateway_nodes SET status = ?, last_heartbeat_at = ? WHERE gateway_id = ?",
                (clean_status, eff_now, clean_id),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def deregister_node(self, gateway_id: str) -> bool:
        clean_id = str(gateway_id or "").strip()
        if not clean_id:
            return False
        conn = _ensure_registry_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM sandbox_gateway_nodes WHERE gateway_id = ?",
                (clean_id,),
            )
            conn.execute(
                "DELETE FROM sandbox_session_routes WHERE gateway_id = ?",
                (clean_id,),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_live_nodes(
        self,
        *,
        kind: str | None = None,
        include_draining: bool = False,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        eff_now = float(time.time() if now is None else now)
        eff_ttl = resolve_heartbeat_ttl_seconds(ttl_seconds)
        cutoff = eff_now - eff_ttl
        clean_kind = str(kind or "").strip().lower() or None

        conn = _ensure_registry_schema(self.db_path)
        try:
            if include_draining:
                rows = conn.execute(
                    "SELECT * FROM sandbox_gateway_nodes WHERE last_heartbeat_at >= ?",
                    (cutoff,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sandbox_gateway_nodes WHERE status = 'active' AND last_heartbeat_at >= ?",
                    (cutoff,),
                ).fetchall()
        finally:
            conn.close()

        nodes = [_decode_node(row, kind=clean_kind) for row in rows]
        if clean_kind:
            nodes = [n for n in nodes if clean_kind in n["capabilities"]]
        nodes.sort(key=lambda n: (n["free_slots"] <= 0, n["load_ratio"], -n["free_slots"], n["gateway_id"]))
        return nodes

    def _get_live_node_for_route(
        self,
        conn: Any,
        route_row: Any,
        *,
        cutoff: float,
        kind: str,
    ) -> dict[str, Any] | None:
        if route_row is None:
            return None
        route = _decode_route(route_row)
        node_row = conn.execute(
            "SELECT * FROM sandbox_gateway_nodes WHERE gateway_id = ? AND last_heartbeat_at >= ? LIMIT 1",
            (route["gateway_id"], cutoff),
        ).fetchone()
        if node_row is None:
            return None
        node = _decode_node(node_row, kind=kind)
        return {**route, "node_status": node["status"], "free_slots": node["free_slots"], "load_ratio": node["load_ratio"]}

    def get_route(
        self,
        kind: str,
        session_key: str,
        *,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean_kind = str(kind or "").strip().lower()
        clean_key = _normalize_route_key(session_key)
        if not clean_kind or not clean_key:
            return None
        eff_now = float(time.time() if now is None else now)
        cutoff = eff_now - resolve_heartbeat_ttl_seconds(ttl_seconds)
        conn = _ensure_registry_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM sandbox_session_routes
                WHERE kind = ? AND session_key = ? AND expires_at > ?
                LIMIT 1
                """,
                (clean_kind, clean_key, eff_now),
            ).fetchone()
            return self._get_live_node_for_route(conn, row, cutoff=cutoff, kind=clean_kind)
        finally:
            conn.close()

    def get_route_by_session_id(
        self,
        kind: str,
        session_id: str,
        *,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean_kind = str(kind or "").strip().lower()
        clean_sid = str(session_id or "").strip()
        if not clean_kind or not clean_sid:
            return None
        eff_now = float(time.time() if now is None else now)
        cutoff = eff_now - resolve_heartbeat_ttl_seconds(ttl_seconds)
        conn = _ensure_registry_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM sandbox_session_routes
                WHERE kind = ? AND session_id = ? AND expires_at > ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_kind, clean_sid, eff_now),
            ).fetchone()
            return self._get_live_node_for_route(conn, row, cutoff=cutoff, kind=clean_kind)
        finally:
            conn.close()

    def bind_route(
        self,
        kind: str,
        session_key: str,
        *,
        gateway_id: str = "",
        base_url: str = "",
        ws_url: str = "",
        session_id: str = "",
        ttl_seconds: float = DEFAULT_SESSION_ROUTE_TTL_SECONDS,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_kind = str(kind or "").strip().lower()
        clean_key = _normalize_route_key(session_key)
        if not clean_kind or not clean_key:
            raise ValueError("kind 与 session_key 不能为空")
        raw_url = str(base_url or ws_url or "").strip()
        norm_base, norm_ws = normalize_gateway_urls(raw_url)
        eff_now = float(time.time() if now is None else now)
        expires_at = eff_now + max(10.0, float(ttl_seconds or DEFAULT_SESSION_ROUTE_TTL_SECONDS))
        clean_gw_id = str(gateway_id or "").strip()

        conn = _ensure_registry_schema(self.db_path)
        try:
            if not clean_gw_id:
                node_row = conn.execute(
                    """
                    SELECT gateway_id FROM sandbox_gateway_nodes
                    WHERE base_url = ? OR ws_url = ?
                    ORDER BY last_heartbeat_at DESC
                    LIMIT 1
                    """,
                    (norm_base, norm_ws),
                ).fetchone()
                if node_row is not None:
                    clean_gw_id = str(node_row["gateway_id"])
                else:
                    clean_gw_id = derive_gateway_id(norm_base)

            conn.execute(
                """
                INSERT INTO sandbox_session_routes (
                    kind, session_key, gateway_id, base_url, ws_url,
                    session_id, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, session_key) DO UPDATE SET
                    gateway_id = excluded.gateway_id,
                    base_url = excluded.base_url,
                    ws_url = excluded.ws_url,
                    session_id = excluded.session_id,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (
                    clean_kind,
                    clean_key,
                    clean_gw_id,
                    norm_base,
                    norm_ws,
                    str(session_id or ""),
                    eff_now,
                    eff_now,
                    expires_at,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                "SELECT * FROM sandbox_session_routes WHERE kind = ? AND session_key = ?",
                (clean_kind, clean_key),
            ).fetchone()
            return _decode_route(row)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def delete_route(self, kind: str, session_key: str) -> bool:
        clean_kind = str(kind or "").strip().lower()
        clean_key = _normalize_route_key(session_key)
        if not clean_kind or not clean_key:
            return False
        conn = _ensure_registry_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM sandbox_session_routes WHERE kind = ? AND session_key = ?",
                (clean_kind, clean_key),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def delete_route_by_session_id(self, kind: str, session_id: str) -> bool:
        clean_kind = str(kind or "").strip().lower()
        clean_sid = str(session_id or "").strip()
        if not clean_kind or not clean_sid:
            return False
        conn = _ensure_registry_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM sandbox_session_routes WHERE kind = ? AND session_id = ?",
                (clean_kind, clean_sid),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def delete_routes_by_prefix(self, kind: str, prefix: str) -> int:
        clean_kind = str(kind or "").strip().lower()
        clean_prefix = str(prefix or "").strip()
        if not clean_kind or not clean_prefix:
            return 0
        pattern = f"{_escape_like(clean_prefix)}%"
        conn = _ensure_registry_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM sandbox_session_routes WHERE kind = ? AND session_key LIKE ? ESCAPE '\\'",
                (clean_kind, pattern),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def prune_expired_routes(self, *, now: float | None = None) -> int:
        eff_now = float(time.time() if now is None else now)
        conn = _ensure_registry_schema(self.db_path)
        try:
            cursor = conn.execute(
                "DELETE FROM sandbox_session_routes WHERE expires_at <= ?",
                (eff_now,),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def resolve_code_candidates(
        self,
        session_key: str | None = None,
        *,
        ttl_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        seen_ws: set[str] = set()
        clean_key = str(session_key or "").strip()
        if clean_key:
            routed = self.get_route("code", clean_key, ttl_seconds=ttl_seconds)
            if routed is not None:
                candidates.append(
                    {
                        "gateway_id": routed["gateway_id"],
                        "base_url": routed["base_url"],
                        "ws_url": routed["ws_url"],
                        "status": routed.get("node_status", "active"),
                        "from_route": True,
                    }
                )
                seen_ws.add(routed["ws_url"])
        for node in self.list_live_nodes(kind="code", include_draining=False, ttl_seconds=ttl_seconds):
            if node["ws_url"] in seen_ws:
                continue
            seen_ws.add(node["ws_url"])
            candidates.append(
                {
                    "gateway_id": node["gateway_id"],
                    "base_url": node["base_url"],
                    "ws_url": node["ws_url"],
                    "status": node["status"],
                    "from_route": False,
                }
            )
        return candidates

    def resolve_browser_candidates(
        self,
        scope_key: str = "",
        *,
        session_id: str = "",
        ttl_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        seen_base: set[str] = set()
        routed = None
        if session_id:
            routed = self.get_route_by_session_id("browser", session_id, ttl_seconds=ttl_seconds)
        if routed is None and scope_key:
            routed = self.get_route("browser", scope_key, ttl_seconds=ttl_seconds)
        if routed is not None:
            candidates.append(
                {
                    "gateway_id": routed["gateway_id"],
                    "base_url": routed["base_url"],
                    "ws_url": routed["ws_url"],
                    "status": routed.get("node_status", "active"),
                    "from_route": True,
                }
            )
            seen_base.add(routed["base_url"])
        for node in self.list_live_nodes(kind="browser", include_draining=False, ttl_seconds=ttl_seconds):
            if node["base_url"] in seen_base:
                continue
            seen_base.add(node["base_url"])
            candidates.append(
                {
                    "gateway_id": node["gateway_id"],
                    "base_url": node["base_url"],
                    "ws_url": node["ws_url"],
                    "status": node["status"],
                    "from_route": False,
                }
            )
        return candidates


__all__ = [
    "AUTO_REGISTRY_SENTINELS",
    "DEFAULT_GATEWAY_HEARTBEAT_INTERVAL_SECONDS",
    "DEFAULT_GATEWAY_HEARTBEAT_TTL_SECONDS",
    "DEFAULT_SESSION_ROUTE_TTL_SECONDS",
    "GATEWAY_REGISTRY_SCHEMA_SQL",
    "SandboxGatewayRegistryStore",
    "VALID_GATEWAY_CAPABILITIES",
    "VALID_NODE_STATUSES",
    "derive_gateway_id",
    "is_auto_gateway_url",
    "is_gateway_registry_enabled",
    "normalize_gateway_urls",
    "reset_gateway_registry_schema_cache",
    "resolve_heartbeat_ttl_seconds",
]
