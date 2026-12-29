"""Remote browser gateway client, consistent-hash sharding, and BrowserSessionManager proxy."""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import httpx2

from core.agent.sandbox.container_runtime import BrowserContainerConfig, load_browser_container_config
from core.agent.sandbox.gateway_registry import (
    SandboxGatewayRegistryStore,
    is_auto_gateway_url,
    is_gateway_registry_enabled,
)
from core.agent.sandbox.protocol import SandboxUnavailableError, load_sandbox_config
from core.namespace import get_env
from core.runtime_context import (
    mark_untrusted_web_tainted,
    runtime_auth_scope,
    runtime_user_id,
)
from .policy import (
    BrowserAccessError,
    BrowserPolicy,
    validate_browser_url,
)
from .quarantine import QuarantineStore
from .session import DEFAULT_BROWSER_IDLE_TTL_SECONDS, _resolve_idle_ttl_seconds

logger = logging.getLogger("tim.agent.browser.remote")

_SHARDED_SESSION_ID_RE = re.compile(r"^bsess_([0-9a-f]{8})_[0-9a-f]+$")
_DISABLED_BROWSER_REMOTE_VALUES = frozenset({"local", "off", "false", "0", "disabled"})


def _normalize_browser_base_url(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme == "ws":
        scheme = "http"
    elif scheme == "wss":
        scheme = "https"
    if scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    path = parsed.path.rstrip("/")
    for suffix in ("/v1/sandbox/sessions", "/v1/browser"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path.rstrip("/"), "", ""))


def parse_remote_browser_urls(raw: str | None) -> tuple[str, ...]:
    """Parse comma-separated remote browser gateway URLs into normalized http(s) base URLs."""
    text = str(raw or "").strip()
    if is_auto_gateway_url(text) or text.lower() in _DISABLED_BROWSER_REMOTE_VALUES:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for part in text.split(","):
        if is_auto_gateway_url(part) or part.strip().lower() in _DISABLED_BROWSER_REMOTE_VALUES:
            continue
        norm = _normalize_browser_base_url(part)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        result.append(norm)
    return tuple(result)


def browser_gateway_shard_tag(base_url: str) -> str:
    """Return stable 8-hex shard tag embedded into gateway-issued browser session IDs."""
    return hashlib.sha256(str(base_url or "").strip().encode("utf-8")).hexdigest()[:8]


def select_browser_gateway_urls(
    raw: str | None,
    *,
    scope_key: str,
) -> list[str]:
    """Order browser gateway URLs deterministically by HRW hashing on scope_key."""
    urls = list(parse_remote_browser_urls(raw))
    if len(urls) <= 1:
        return urls
    clean_scope = str(scope_key or "").strip()
    if not clean_scope:
        return urls
    return sorted(
        urls,
        key=lambda url: hashlib.sha256(f"{clean_scope}\0{url}".encode("utf-8")).digest(),
        reverse=True,
    )


def select_browser_gateway_for_session(
    raw: str | None,
    session_id: str,
    *,
    scope_key: str = "",
) -> list[str]:
    """Route directly to the owning gateway by session_id shard tag, falling back to HRW order."""
    ordered = select_browser_gateway_urls(raw, scope_key=scope_key)
    if len(ordered) <= 1:
        return ordered
    match = _SHARDED_SESSION_ID_RE.match(str(session_id or "").strip())
    if not match:
        return ordered
    tag = match.group(1)
    primary = [url for url in ordered if browser_gateway_shard_tag(url) == tag]
    if not primary:
        return ordered
    rest = [url for url in ordered if browser_gateway_shard_tag(url) != tag]
    return [*primary, *rest]


def browser_scope_key(issuer: str, tenant_id: str, owner_subject: str, bot_id: str) -> str:
    return "\0".join((str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)))


@dataclass(frozen=True)
class RemoteBrowserConfig:
    remote_url: str = ""
    remote_token: str = ""


def load_remote_browser_config() -> RemoteBrowserConfig:
    url = (get_env("NOVA_STUDIO_BROWSER_REMOTE_URL", default="") or "").strip()
    token = (
        get_env("NOVA_STUDIO_BROWSER_REMOTE_TOKEN", default="")
        or get_env("NOVA_STUDIO_SANDBOX_REMOTE_TOKEN", default="")
        or ""
    ).strip()
    return RemoteBrowserConfig(remote_url=url, remote_token=token)


def is_remote_browser_enabled(*, registry_store: SandboxGatewayRegistryStore | None = None) -> bool:
    raw = str(load_remote_browser_config().remote_url or "").strip()
    if raw.lower() in _DISABLED_BROWSER_REMOTE_VALUES:
        return False
    if parse_remote_browser_urls(raw):
        return True
    if is_auto_gateway_url(raw):
        return True
    if not raw:
        try:
            sb_cfg = load_sandbox_config()
        except SandboxUnavailableError:
            return False
        if sb_cfg.backend == "remote" and (registry_store is not None or is_gateway_registry_enabled()):
            store = registry_store if registry_store is not None else SandboxGatewayRegistryStore()
            with suppress(Exception):
                return bool(store.list_live_nodes(kind="browser", include_draining=True))
    return False


def _raise_for_gateway_error(resp: httpx2.Response) -> None:
    if resp.status_code < 400:
        return
    error_type = ""
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            error_type = str(body.get("error_type") or "")
            detail = str(body.get("detail") or "")
    except ValueError:
        detail = (resp.text or "")[:300]
    if error_type == "BrowserAccessError":
        raise BrowserAccessError(detail or "远程浏览器访问被拒绝")
    if error_type == "SandboxUnavailableError":
        raise SandboxUnavailableError(detail or "远程浏览器沙箱不可用")
    raise RuntimeError(f"远程浏览器网关错误 ({resp.status_code}): {detail or resp.reason_phrase}")


class RemoteBrowserGatewayClient:
    """HTTP/WebSocket client communicating with one or more sharded browser gateways."""

    def __init__(
        self,
        config: RemoteBrowserConfig | None = None,
        *,
        timeout_seconds: float = 35.0,
        http_client_factory: Callable[[str], httpx2.Client] | None = None,
        registry_store: SandboxGatewayRegistryStore | None = None,
    ) -> None:
        self.config = config if config is not None else load_remote_browser_config()
        self.timeout_seconds = float(timeout_seconds)
        self._http_client_factory = http_client_factory
        self._registry_store = registry_store

    def _effective_registry(self) -> SandboxGatewayRegistryStore | None:
        if parse_remote_browser_urls(self.config.remote_url):
            return None
        if self._registry_store is not None:
            return self._registry_store
        if is_auto_gateway_url(self.config.remote_url) or is_gateway_registry_enabled():
            return SandboxGatewayRegistryStore()
        return None

    def _headers(self) -> dict[str, str]:
        token = (self.config.remote_token or "").strip()
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _open_client(self, base_url: str) -> httpx2.Client:
        if self._http_client_factory is not None:
            return self._http_client_factory(base_url)
        return httpx2.Client(
            base_url=base_url,
            timeout=self.timeout_seconds,
            trust_env=False,
            follow_redirects=False,
        )

    def _request_json(
        self,
        base_url: str,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> dict[str, Any] | None:
        with self._open_client(base_url) as client:
            target = path if self._http_client_factory is not None else f"{base_url}{path}"
            resp = client.request(
                method,
                target,
                params=params,
                json=json_body,
                headers=self._headers(),
            )
        if allow_404 and resp.status_code == 404:
            return None
        _raise_for_gateway_error(resp)
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def _scope_urls(self, issuer: str, tenant_id: str, owner_subject: str, bot_id: str) -> list[str]:
        scope = browser_scope_key(issuer, tenant_id, owner_subject, bot_id)
        reg = self._effective_registry()
        if reg is not None:
            return [c["base_url"] for c in reg.resolve_browser_candidates(scope_key=scope)]
        return select_browser_gateway_urls(
            self.config.remote_url,
            scope_key=scope,
        )

    def _session_urls(
        self,
        session_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        bot_id: str = "",
    ) -> list[str]:
        scope = browser_scope_key(issuer, tenant_id, owner_subject, bot_id) if bot_id else ""
        reg = self._effective_registry()
        if reg is not None:
            return [c["base_url"] for c in reg.resolve_browser_candidates(scope_key=scope, session_id=session_id)]
        return select_browser_gateway_for_session(
            self.config.remote_url,
            session_id,
            scope_key=scope,
        )

    def _all_live_urls(self) -> list[str]:
        reg = self._effective_registry()
        if reg is not None:
            return [node["base_url"] for node in reg.list_live_nodes(kind="browser", include_draining=True)]
        return list(parse_remote_browser_urls(self.config.remote_url))

    def acquire_session(
        self,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
        policy: BrowserPolicy,
        container_config: BrowserContainerConfig | None = None,
        idle_ttl_seconds: float | None = None,
        allow_proxy_fake_ip: bool = False,
        start_live_desktop: bool = False,
        initial_url: str = "",
        takeover: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        candidates = self._scope_urls(issuer, tenant_id, owner_subject, bot_id)
        if not candidates:
            raise SandboxUnavailableError(
                "未配置有效的远程浏览器网关地址（NOVA_STUDIO_BROWSER_REMOTE_URL）且数据库注册表中无可用浏览器网关。"
            )
        reg = self._effective_registry()
        scope = browser_scope_key(issuer, tenant_id, owner_subject, bot_id)
        eff_ttl = float(
            idle_ttl_seconds
            if idle_ttl_seconds and idle_ttl_seconds > 0
            else max(policy.max_session_seconds, DEFAULT_BROWSER_IDLE_TTL_SECONDS)
        )
        overrides: dict[str, Any] = {}
        if container_config is not None:
            overrides = {
                "enable_live_desktop": bool(container_config.enable_live_desktop),
                "timezone": container_config.timezone,
                "warm_pool_size": int(container_config.warm_pool_size),
            }
        errors: list[tuple[str, Exception]] = []
        for base_url in candidates:
            body = {
                "bot_id": bot_id,
                "owner_subject": owner_subject,
                "issuer": issuer,
                "tenant_id": tenant_id,
                "policy": policy.model_dump(mode="json"),
                "container_overrides": overrides,
                "idle_ttl_seconds": idle_ttl_seconds,
                "allow_proxy_fake_ip": bool(allow_proxy_fake_ip),
                "start_live_desktop": bool(start_live_desktop),
                "initial_url": initial_url,
                "takeover": bool(takeover),
                "shard_tag": browser_gateway_shard_tag(base_url),
            }
            try:
                res = self._request_json(base_url, "POST", "/v1/browser/sessions/acquire", json_body=body)
                data = res or {}
                if reg is not None:
                    with suppress(Exception):
                        reg.bind_route(
                            "browser",
                            scope,
                            base_url=base_url,
                            session_id=str(data.get("session_id") or ""),
                            ttl_seconds=eff_ttl,
                        )
                return base_url, data
            except (BrowserAccessError, SandboxUnavailableError):
                raise
            except (httpx2.HTTPError, OSError, TimeoutError, RuntimeError) as exc:
                errors.append((base_url, exc))
                if len(candidates) > 1:
                    logger.warning("Remote browser gateway %s acquire failed, trying next: %s", base_url, exc)
        tried = ", ".join(url for url, _ in errors)
        last_exc = errors[-1][1]
        raise SandboxUnavailableError(f"无法连接远程浏览器网关 ({tried}): {last_exc}") from last_exc

    def rpc(
        self,
        session_id: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
        gateway_url: str | None = None,
    ) -> dict[str, Any]:
        candidates = (
            [gateway_url]
            if gateway_url
            else self._session_urls(
                session_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                bot_id=bot_id,
            )
        )
        if not candidates:
            raise SandboxUnavailableError("未配置远程浏览器网关地址。")
        body = {
            "bot_id": bot_id,
            "owner_subject": owner_subject,
            "issuer": issuer,
            "tenant_id": tenant_id,
            "action": action,
            "params": params or {},
        }
        path = f"/v1/browser/sessions/{urllib.parse.quote(session_id, safe='')}/rpc"
        res = self._request_json(candidates[0], "POST", path, json_body=body)
        return res or {}

    def get_status(
        self,
        bot_id: str,
        *,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> dict[str, Any]:
        candidates = list(self._scope_urls(issuer, tenant_id, owner_subject, bot_id))
        reg = self._effective_registry()
        if reg is not None:
            seen = set(candidates)
            for url in self._all_live_urls():
                if url not in seen:
                    seen.add(url)
                    candidates.append(url)
        for base_url in candidates:
            try:
                res = self._request_json(
                    base_url,
                    "GET",
                    "/v1/browser/sessions/status",
                    params={
                        "bot_id": bot_id,
                        "owner_subject": owner_subject,
                        "issuer": issuer,
                        "tenant_id": tenant_id,
                    },
                )
                if res and res.get("active"):
                    return res
            except Exception as exc:
                logger.debug("Remote browser status check failed on %s: %s", base_url, exc)
        return {
            "active": False,
            "session_id": "",
            "takeover_active": False,
            "url": "",
            "title": "",
            "idle_remaining_seconds": None,
        }

    def issue_ticket(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        path = f"/v1/browser/sessions/{urllib.parse.quote(session_id, safe='')}/ticket"
        body = {
            "bot_id": bot_id,
            "owner_subject": owner_subject,
            "issuer": issuer,
            "tenant_id": tenant_id,
        }
        for base_url in self._session_urls(
            session_id, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject, bot_id=bot_id
        ):
            res = self._request_json(base_url, "POST", path, json_body=body, allow_404=True)
            if res is not None:
                return res
        return None

    def set_takeover(
        self,
        session_id: str,
        active: bool,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        path = f"/v1/browser/sessions/{urllib.parse.quote(session_id, safe='')}/takeover"
        body = {
            "bot_id": bot_id,
            "owner_subject": owner_subject,
            "issuer": issuer,
            "tenant_id": tenant_id,
            "active": bool(active),
        }
        for base_url in self._session_urls(
            session_id, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject, bot_id=bot_id
        ):
            res = self._request_json(base_url, "POST", path, json_body=body, allow_404=True)
            if res is not None:
                return res
        return None

    def restart_window(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        path = f"/v1/browser/sessions/{urllib.parse.quote(session_id, safe='')}/restart"
        body = {
            "bot_id": bot_id,
            "owner_subject": owner_subject,
            "issuer": issuer,
            "tenant_id": tenant_id,
        }
        for base_url in self._session_urls(
            session_id, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject, bot_id=bot_id
        ):
            res = self._request_json(base_url, "POST", path, json_body=body, allow_404=True)
            if res is not None:
                return res
        return None

    def close_session(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> bool:
        path = f"/v1/browser/sessions/{urllib.parse.quote(session_id, safe='')}"
        params = {
            "bot_id": bot_id,
            "owner_subject": owner_subject,
            "issuer": issuer,
            "tenant_id": tenant_id,
        }
        closed_any = False
        for base_url in self._session_urls(
            session_id, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject, bot_id=bot_id
        ):
            try:
                res = self._request_json(base_url, "DELETE", path, params=params, allow_404=True)
                if res and res.get("closed"):
                    closed_any = True
            except Exception as exc:
                logger.debug("Remote browser close_session failed on %s: %s", base_url, exc)
        reg = self._effective_registry()
        if reg is not None:
            with suppress(Exception):
                reg.delete_route_by_session_id("browser", session_id)
        return closed_any

    def close_for_bot(
        self,
        bot_id: str,
        *,
        owner_subject: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        params: dict[str, str] = {"bot_id": bot_id}
        if owner_subject is not None:
            params["owner_subject"] = owner_subject
        if issuer is not None:
            params["issuer"] = issuer
        if tenant_id is not None:
            params["tenant_id"] = tenant_id
        total = 0
        for base_url in self._all_live_urls():
            try:
                res = self._request_json(base_url, "DELETE", "/v1/browser/sessions", params=params)
                total += int((res or {}).get("closed_count") or 0)
            except Exception as exc:
                logger.debug("Remote browser close_for_bot failed on %s: %s", base_url, exc)
        reg = self._effective_registry()
        if reg is not None and owner_subject is not None and issuer is not None and tenant_id is not None:
            with suppress(Exception):
                reg.delete_route("browser", browser_scope_key(issuer, tenant_id, owner_subject, bot_id))
        return total

    def close_all(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        params: dict[str, str] = {}
        if issuer is not None:
            params["issuer"] = issuer
        if tenant_id is not None:
            params["tenant_id"] = tenant_id
        total = 0
        for base_url in self._all_live_urls():
            try:
                res = self._request_json(base_url, "DELETE", "/v1/browser/sessions", params=params)
                total += int((res or {}).get("closed_count") or 0)
            except Exception as exc:
                logger.debug("Remote browser close_all failed on %s: %s", base_url, exc)
        return total

    def fetch_novnc_asset(
        self,
        session_id: str,
        asset_path: str,
        *,
        bot_id: str,
        ticket: str | None = None,
    ) -> tuple[int, str, bytes]:
        encoded_sid = urllib.parse.quote(session_id, safe="")
        encoded_asset = "/".join(urllib.parse.quote(seg, safe="") for seg in asset_path.split("/"))
        path = f"/v1/browser/sessions/{encoded_sid}/novnc/{encoded_asset}"
        params: dict[str, str] = {"bot_id": bot_id}
        if ticket:
            params["ticket"] = ticket
        last_status = 404
        last_content_type = "text/plain; charset=utf-8"
        for base_url in self._session_urls(session_id, bot_id=bot_id):
            with self._open_client(base_url) as client:
                target = path if self._http_client_factory is not None else f"{base_url}{path}"
                resp = client.get(target, params=params, headers=self._headers())
            if resp.status_code == 404:
                last_status = 404
                continue
            if resp.status_code == 401:
                last_status = 401
                continue
            return (
                int(resp.status_code),
                str(resp.headers.get("content-type") or "application/octet-stream"),
                bytes(resp.content),
            )
        return last_status, last_content_type, b""

    def build_websockify_ws_url(
        self,
        session_id: str,
        *,
        bot_id: str,
        ticket: str,
    ) -> tuple[str, dict[str, str]]:
        candidates = self._session_urls(session_id, bot_id=bot_id)
        if not candidates:
            raise SandboxUnavailableError("未配置远程浏览器网关地址。")
        parsed = urllib.parse.urlsplit(candidates[0])
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        encoded_sid = urllib.parse.quote(session_id, safe="")
        qs = urllib.parse.urlencode({"bot_id": bot_id, "ticket": ticket})
        base_path = parsed.path.rstrip("/")
        url = urllib.parse.urlunsplit(
            (ws_scheme, parsed.netloc, f"{base_path}/v1/browser/sessions/{encoded_sid}/websockify", qs, "")
        )
        return url, self._headers()

    def probe_health(self) -> dict[str, Any]:
        reg = self._effective_registry()
        discovery_mode = "registry" if reg is not None else "static"
        node_meta: dict[str, dict[str, Any]] = {}
        if reg is not None:
            live_nodes = reg.list_live_nodes(kind="browser", include_draining=True)
            urls = [node["base_url"] for node in live_nodes]
            node_meta = {node["base_url"]: node for node in live_nodes}
        else:
            urls = list(parse_remote_browser_urls(self.config.remote_url))
        gateways: list[dict[str, Any]] = []
        total_active = 0
        first_error: str | None = (
            "数据库注册表中暂无可用浏览器网关，请确认 nova_sandbox_gateway.py 已启动并上报心跳。"
            if (reg is not None and not urls)
            else None
        )
        for base_url in urls:
            meta = node_meta.get(base_url, {})
            health_url = f"{base_url}/v1/browser/healthz"
            try:
                res = self._request_json(base_url, "GET", "/v1/browser/healthz")
                if isinstance(res, dict) and res.get("status") == "ok":
                    active = int(res.get("active_sessions", 0) or 0)
                    total_active += active
                    gateways.append(
                        {
                            "url": base_url,
                            "health_url": health_url,
                            "gateway_id": str(meta.get("gateway_id") or ""),
                            "gateway_status": str(meta.get("status") or "active"),
                            "reachable": True,
                            "status": "healthy",
                            "active_sessions": active,
                            "error": None,
                        }
                    )
                else:
                    err = "远程浏览器网关 /v1/browser/healthz 返回异常状态。"
                    if first_error is None:
                        first_error = err
                    gateways.append(
                        {
                            "url": base_url,
                            "health_url": health_url,
                            "gateway_id": str(meta.get("gateway_id") or ""),
                            "gateway_status": str(meta.get("status") or ""),
                            "reachable": False,
                            "status": "unavailable",
                            "active_sessions": 0,
                            "error": err,
                        }
                    )
            except Exception as exc:
                err = f"无法连接远程浏览器网关 ({health_url}): {exc}"
                if first_error is None:
                    first_error = err
                gateways.append(
                    {
                        "url": base_url,
                        "health_url": health_url,
                        "gateway_id": str(meta.get("gateway_id") or ""),
                        "gateway_status": str(meta.get("status") or ""),
                        "reachable": False,
                        "status": "unavailable",
                        "active_sessions": 0,
                        "error": err,
                    }
                )
        healthy_count = sum(1 for g in gateways if g["reachable"])
        if gateways and healthy_count == len(gateways):
            status = "healthy"
            error = None
        elif healthy_count > 0:
            status = "degraded"
            error = first_error
        else:
            status = "unavailable"
            error = first_error
        return {
            "status": status,
            "discovery_mode": discovery_mode,
            "remote_urls": urls,
            "gateway_reachable": healthy_count > 0,
            "gateway_count": len(gateways),
            "healthy_gateway_count": healthy_count,
            "gateways": gateways,
            "active_sessions": total_active,
            "error": error,
        }


class RemoteBrowserSessionProxy:
    """Drop-in BrowserSessionManager proxy backed by a sharded remote browser gateway."""

    def __init__(
        self,
        policy: BrowserPolicy,
        *,
        quarantine_dir: str,
        container_config: BrowserContainerConfig | None = None,
        generated_files: Any | None = None,
        scanner: Callable[[bytes, str], dict[str, Any]] | None = None,
        audit_sink: Callable[[list[dict[str, Any]]], None] | None = None,
        allow_proxy_fake_ip: bool = False,
        bot_id: str = "",
        run_id: str = "",
        owner_subject: str = "",
        issuer: str = "",
        tenant_id: str = "",
        persist_across_turns: bool = True,
        idle_ttl_seconds: float | None = None,
        client: RemoteBrowserGatewayClient | None = None,
    ) -> None:
        self.policy = policy
        self.container_config = container_config or load_browser_container_config()
        self.generated_files = generated_files
        self.allow_proxy_fake_ip = bool(allow_proxy_fake_ip)
        scope = runtime_auth_scope.get()
        self.bot_id = str(bot_id or "")
        self.run_id = str(run_id or "")
        self.owner_subject = str(owner_subject or runtime_user_id.get() or scope.subject or "local")
        self.issuer = str(issuer if issuer else scope.issuer)
        self.tenant_id = str(tenant_id if tenant_id else scope.tenant_id)
        self.persist_across_turns = bool(persist_across_turns)
        self.idle_ttl_seconds = float(
            idle_ttl_seconds if idle_ttl_seconds is not None else _resolve_idle_ttl_seconds()
        )
        self.session_id = ""
        self.live_desktop_ready = False
        self._gateway_url = ""
        self._audit_sink = audit_sink
        self._audit_entries: list[dict[str, Any]] = []
        self._client = client if client is not None else RemoteBrowserGatewayClient()
        self._closed = False
        self._lock = threading.RLock()
        self.quarantine = QuarantineStore(
            quarantine_dir,
            max_bytes=policy.max_download_bytes,
            scanner=scanner,
        )

    def _record_audit_delta(self, delta: list[dict[str, Any]] | None) -> None:
        if not delta:
            return
        with self._lock:
            self._audit_entries.extend(delta)
        sink = self._audit_sink
        if callable(sink):
            with suppress(Exception):
                sink(delta)

    def ensure_session(self) -> str:
        with self._lock:
            if self._closed:
                raise BrowserAccessError("浏览器会话已关闭")
            if self.session_id:
                return self.session_id
            gateway_url, res = self._client.acquire_session(
                bot_id=self.bot_id,
                owner_subject=self.owner_subject,
                issuer=self.issuer,
                tenant_id=self.tenant_id,
                policy=self.policy,
                container_config=self.container_config,
                idle_ttl_seconds=(
                    self.idle_ttl_seconds
                    if self.persist_across_turns
                    else float(max(self.policy.max_session_seconds, DEFAULT_BROWSER_IDLE_TTL_SECONDS))
                ),
                allow_proxy_fake_ip=self.allow_proxy_fake_ip,
            )
            self._gateway_url = gateway_url
            self.session_id = str(res.get("session_id") or "")
            self.live_desktop_ready = bool(res.get("live_desktop_ready"))
            self._record_audit_delta(res.get("audit_delta"))
            return self.session_id

    def _rpc(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        sid = self.ensure_session()
        res = self._client.rpc(
            sid,
            action,
            params or {},
            bot_id=self.bot_id,
            owner_subject=self.owner_subject,
            issuer=self.issuer,
            tenant_id=self.tenant_id,
            gateway_url=self._gateway_url or None,
        )
        self.live_desktop_ready = bool(res.get("live_desktop_ready", self.live_desktop_ready))
        self._record_audit_delta(res.get("audit_delta"))
        data = res.get("data")
        return dict(data) if isinstance(data, dict) else {}

    def start_live_desktop(self, *, initial_url: str = "") -> dict[str, Any]:
        gateway_url, res = self._client.acquire_session(
            bot_id=self.bot_id,
            owner_subject=self.owner_subject,
            issuer=self.issuer,
            tenant_id=self.tenant_id,
            policy=self.policy,
            container_config=self.container_config,
            idle_ttl_seconds=self.idle_ttl_seconds,
            allow_proxy_fake_ip=self.allow_proxy_fake_ip,
            start_live_desktop=True,
            initial_url=initial_url,
        )
        self._gateway_url = gateway_url
        self.session_id = str(res.get("session_id") or "")
        self.live_desktop_ready = bool(res.get("live_desktop_ready"))
        self._record_audit_delta(res.get("audit_delta"))
        return res

    def open_url(self, url: str) -> dict[str, Any]:
        normalized, _host, _port = validate_browser_url(url, self.policy, is_navigation=True)
        data = self._rpc("open_url", {"url": normalized})
        final_url = str(data.get("url") or normalized)
        validate_browser_url(final_url, self.policy, is_navigation=True)
        mark_untrusted_web_tainted()
        return data

    def snapshot(self, *, max_chars: int = 12000) -> dict[str, Any]:
        data = self._rpc("snapshot", {"max_chars": max_chars})
        mark_untrusted_web_tainted()
        return data

    def inspect_element(self, ref: str) -> dict[str, Any]:
        return self._rpc("inspect_element", {"ref": str(ref or "").strip()})

    def screenshot(
        self,
        *,
        full_page: bool = False,
        highlight_ref: str | None = None,
        internal_preview: bool = False,
    ) -> dict[str, Any]:
        data = self._rpc(
            "screenshot_raw",
            {"full_page": bool(full_page), "highlight_ref": highlight_ref},
        )
        raw_b64 = str(data.get("content_b64") or "")
        png_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
        filename = f"browser_shot_{uuid.uuid4().hex[:8]}.png"
        saved_meta: dict[str, Any] = {}
        if png_bytes and self.generated_files is not None:
            if internal_preview and callable(getattr(type(self.generated_files), "save_internal_preview", None)):
                saved_meta = dict(self.generated_files.save_internal_preview(filename, png_bytes) or {})
            elif hasattr(self.generated_files, "save_file"):
                saved_meta = dict(self.generated_files.save_file(filename, png_bytes, publish=True) or {})
        out: dict[str, Any] = {
            "url": str(data.get("url") or ""),
            "title": str(data.get("title") or ""),
            "filename": str(saved_meta.get("name") or saved_meta.get("filename") or filename),
            "saved_name": str(saved_meta.get("saved_name") or ""),
            "size": len(png_bytes),
            "artifact": saved_meta or None,
        }
        if data.get("live_session_id"):
            out["live_session_id"] = str(data["live_session_id"])
        return out

    def click(self, ref: str) -> dict[str, Any]:
        data = self._rpc("click", {"ref": str(ref or "").strip()})
        mark_untrusted_web_tainted()
        return data

    def type_text(self, ref: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        data = self._rpc("type_text", {"ref": str(ref or "").strip(), "text": str(text or ""), "submit": bool(submit)})
        mark_untrusted_web_tainted()
        return data

    def press_key(self, key: str, *, ref: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"key": str(key or "").strip()}
        if ref and str(ref).strip():
            params["ref"] = str(ref).strip()
        data = self._rpc("press_key", params)
        mark_untrusted_web_tainted()
        return data

    def scroll(
        self,
        *,
        direction: str = "down",
        amount: int = 600,
        ref: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "direction": str(direction or "down").strip().lower(),
            "amount": max(50, min(5000, int(amount if amount is not None else 600))),
        }
        if ref and str(ref).strip():
            params["ref"] = str(ref).strip()
        data = self._rpc("scroll", params)
        mark_untrusted_web_tainted()
        return data

    def hover(self, ref: str) -> dict[str, Any]:
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            raise BrowserAccessError("元素引用 ID 不能为空")
        data = self._rpc("hover", {"ref": clean_ref})
        mark_untrusted_web_tainted()
        return data

    def select_option(self, ref: str, values: list[str] | str) -> dict[str, Any]:
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            raise BrowserAccessError("元素引用 ID 不能为空")
        norm_values = [values] if isinstance(values, str) else [str(v) for v in (values or ())]
        if not norm_values:
            raise BrowserAccessError("请至少提供一个下拉选项值或标签")
        data = self._rpc("select", {"ref": clean_ref, "values": norm_values})
        mark_untrusted_web_tainted()
        return data

    def navigate_history(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in {"back", "forward", "reload"}:
            raise BrowserAccessError(f"不支持的导航动作: {act}（仅允许 back / forward / reload）")
        data = self._rpc("navigate_history", {"action": act})
        final_url = str(data.get("url") or "")
        if final_url and not final_url.startswith("about:"):
            validate_browser_url(final_url, self.policy, is_navigation=True)
        mark_untrusted_web_tainted()
        return data

    def manage_tabs(
        self,
        action: str,
        *,
        scope: str = "all",
        tab_id: int | None = None,
        url: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act in {"borrow", "return"}:
            raise BrowserAccessError("云端隔离浏览器沙箱仅管理自身标签页，不支持借用或归还本机浏览器标签页")
        params: dict[str, Any] = {"action": act, "scope": str(scope or "task")}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        if act == "create" and str(url or "").strip():
            normalized, _host, _port = validate_browser_url(str(url).strip(), self.policy, is_navigation=True)
            params["url"] = normalized
        if reason:
            params["reason"] = str(reason)[:300]
        data = self._rpc("tabs", params)
        if act in {"list", "create", "select"}:
            mark_untrusted_web_tainted()
        return data

    def download(self, ref: str) -> dict[str, Any]:
        data = self._rpc("download_raw", {"ref": str(ref or "").strip()})
        raw_b64 = str(data.get("content_b64") or "")
        file_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
        return self.quarantine.stage_download(
            str(data.get("filename") or "download.bin"),
            file_bytes,
            source_url=str(data.get("source_url") or ""),
        )

    def get_console_logs(self, *, level: str = "all", limit: int = 50, clear: bool = False) -> dict[str, Any]:
        data = self._rpc("console_logs", {"level": level, "limit": limit, "clear": bool(clear)})
        mark_untrusted_web_tainted()
        return data

    def get_network_logs(
        self,
        *,
        status: str = "all",
        url_contains: str = "",
        resource_type: str = "",
        limit: int = 50,
        clear: bool = False,
    ) -> dict[str, Any]:
        data = self._rpc(
            "network_logs",
            {
                "status": status,
                "url_contains": url_contains,
                "resource_type": resource_type,
                "limit": limit,
                "clear": bool(clear),
            },
        )
        mark_untrusted_web_tainted()
        return data

    def set_waiting_for_help(self, waiting: bool) -> None:
        if not self.session_id:
            return
        with suppress(Exception):
            self._rpc("set_waiting_for_help", {"waiting": bool(waiting)})

    def release_takeover_if_active(self) -> None:
        if not self.session_id:
            return
        with suppress(Exception):
            self._rpc("release_takeover")

    def touch(self) -> None:
        if not self.session_id:
            return
        with suppress(Exception):
            self._rpc("touch")

    def detach_turn(self) -> None:
        if self.session_id:
            with suppress(Exception):
                self._rpc("detach_turn")
        with self._lock:
            self.generated_files = None

    def audit_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._audit_entries)

    def is_alive(self) -> bool:
        return not self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        sid = self.session_id
        if sid:
            with suppress(Exception):
                self._client.close_session(
                    sid,
                    bot_id=self.bot_id,
                    owner_subject=self.owner_subject,
                    issuer=self.issuer,
                    tenant_id=self.tenant_id,
                )
        with self._lock:
            self.generated_files = None


def close_browser_sessions_for_bot(
    bot_id: str,
    *,
    owner_subject: str | None = None,
    issuer: str | None = None,
    tenant_id: str | None = None,
) -> int:
    """Close local browser sessions and (when configured) fan out deletion to all remote gateways."""
    from .session import persistent_browser_sessions

    closed = int(
        persistent_browser_sessions.close_for_bot(
            bot_id,
            owner_subject=owner_subject,
            issuer=issuer,
            tenant_id=tenant_id,
        )
    )
    if is_remote_browser_enabled():
        with suppress(Exception):
            closed += int(
                RemoteBrowserGatewayClient().close_for_bot(
                    bot_id,
                    owner_subject=owner_subject,
                    issuer=issuer,
                    tenant_id=tenant_id,
                )
            )
    return closed


def close_all_browser_sessions(
    *,
    issuer: str | None = None,
    tenant_id: str | None = None,
) -> int:
    """Close all local browser sessions and (when configured) fan out close-all to remote gateways."""
    from .session import persistent_browser_sessions

    closed = int(persistent_browser_sessions.close_all(issuer=issuer, tenant_id=tenant_id))
    if is_remote_browser_enabled():
        with suppress(Exception):
            closed += int(RemoteBrowserGatewayClient().close_all(issuer=issuer, tenant_id=tenant_id))
    return closed


__all__ = [
    "RemoteBrowserConfig",
    "RemoteBrowserGatewayClient",
    "RemoteBrowserSessionProxy",
    "browser_gateway_shard_tag",
    "browser_scope_key",
    "close_all_browser_sessions",
    "close_browser_sessions_for_bot",
    "is_remote_browser_enabled",
    "load_remote_browser_config",
    "parse_remote_browser_urls",
    "select_browser_gateway_for_session",
    "select_browser_gateway_urls",
]
