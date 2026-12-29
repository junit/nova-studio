"""Remote WebSocket sandbox backend connecting to nova_sandbox_gateway."""

from __future__ import annotations

from contextlib import ExitStack, suppress
import hashlib
import logging
import random
from typing import Any
import urllib.parse

import httpx2
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

from ..executor_transport import decode_message, encode_message
from .gateway_registry import (
    SandboxGatewayRegistryStore,
    is_auto_gateway_url,
    is_gateway_registry_enabled,
)
from .protocol import (
    DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    MAX_IPC_BYTES,
    BaseRpcSandboxExecutor,
    SandboxConfig,
    SandboxUnavailableError,
    load_sandbox_config,
)

logger = logging.getLogger("tim.agent.sandbox.remote")


def _build_remote_ws_url(
    base_url: str,
    *,
    session_key: str | None = None,
    persistent_session: bool = False,
    template: str | None = None,
) -> str:
    raw = str(base_url or "").strip()
    clean_template = str(template or "").strip().lower()
    want_template = bool(clean_template and clean_template != "analytics")
    if not ((persistent_session and session_key) or want_template):
        return raw
    parts = urllib.parse.urlsplit(raw)
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    drop_keys = {"template"} if want_template else set()
    if persistent_session and session_key:
        drop_keys |= {"session_key", "persistent"}
    filtered = [(k, v) for k, v in query_pairs if k not in drop_keys]
    if persistent_session and session_key:
        filtered.append(("session_key", str(session_key).strip()))
        filtered.append(("persistent", "1"))
    if want_template:
        filtered.append(("template", clean_template))
    new_query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def parse_remote_sandbox_urls(raw: str | None) -> tuple[str, ...]:
    """Parse comma-separated remote sandbox gateway URLs, deduplicating while preserving order."""
    if is_auto_gateway_url(raw):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for part in str(raw or "").split(","):
        url = part.strip()
        if not url or is_auto_gateway_url(url) or url in seen:
            continue
        seen.add(url)
        result.append(url)
    return tuple(result)


def _resolve_code_candidates(
    config: SandboxConfig,
    session_key: str | None = None,
    *,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> tuple[list[dict[str, Any]], SandboxGatewayRegistryStore | None]:
    static_urls = select_remote_gateway_urls(config.remote_url, session_key=session_key)
    if static_urls:
        return (
            [
                {
                    "gateway_id": "",
                    "base_url": _derive_remote_http_base(url) or "",
                    "ws_url": url,
                    "status": "active",
                    "from_route": False,
                }
                for url in static_urls
            ],
            None,
        )
    if (
        registry_store is not None
        or is_auto_gateway_url(config.remote_url)
        or is_gateway_registry_enabled()
    ):
        store = registry_store if registry_store is not None else SandboxGatewayRegistryStore()
        return store.resolve_code_candidates(session_key=session_key), store
    return [], None


def select_remote_gateway_urls(
    raw: str | None,
    *,
    session_key: str | None = None,
) -> list[str]:
    """Order gateway URLs deterministically by HRW hashing on session_key, or randomly for ephemeral runs."""
    urls = list(parse_remote_sandbox_urls(raw))
    if len(urls) <= 1:
        return urls
    clean_key = str(session_key or "").strip()
    if clean_key:
        return sorted(
            urls,
            key=lambda url: hashlib.sha256(f"{clean_key}\0{url}".encode("utf-8")).digest(),
            reverse=True,
        )
    return random.sample(urls, len(urls))


def _derive_remote_http_base(remote_url: str) -> str | None:
    raw = str(remote_url or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
        return None
    http_scheme = "https" if parsed.scheme == "wss" else "http"
    path = parsed.path.rstrip("/")
    suffix = "/v1/sandbox/sessions"
    if path.endswith(suffix):
        path = path[: -len(suffix)]
    return urllib.parse.urlunsplit((http_scheme, parsed.netloc, path.rstrip("/"), "", ""))


def close_remote_sandbox_session(
    config: SandboxConfig,
    session_key: str,
    *,
    timeout: float = 5.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> bool:
    """Best-effort delete a persistent session across configured or DB-registered sandbox gateways."""
    clean_key = str(session_key or "").strip()
    if not clean_key or config.backend != "remote":
        return False
    static_urls = select_remote_gateway_urls(config.remote_url, session_key=clean_key)
    store: SandboxGatewayRegistryStore | None = None
    candidates: list[str] = []
    if static_urls:
        candidates = static_urls
    elif registry_store is not None or is_auto_gateway_url(config.remote_url) or is_gateway_registry_enabled():
        store = registry_store if registry_store is not None else SandboxGatewayRegistryStore()
        seen: set[str] = set()
        routed = store.get_route("code", clean_key)
        if routed is not None and routed["ws_url"]:
            candidates.append(routed["ws_url"])
            seen.add(routed["ws_url"])
        for node in store.list_live_nodes(kind="code", include_draining=True):
            if node["ws_url"] not in seen:
                seen.add(node["ws_url"])
                candidates.append(node["ws_url"])
    headers: dict[str, str] = {}
    token = (config.remote_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    deleted_any = False
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for remote_url in candidates:
            base = _derive_remote_http_base(remote_url)
            if not base:
                continue
            url = f"{base}/v1/sandbox/sessions/{urllib.parse.quote(clean_key, safe='')}"
            try:
                resp = client.delete(url, headers=headers)
                payload = resp.json() if resp.content else {}
                if isinstance(payload, dict) and payload.get("deleted"):
                    deleted_any = True
            except Exception as exc:
                logger.debug("Failed to close remote sandbox session %s on %s: %s", clean_key, remote_url, exc)
    if store is not None:
        with suppress(Exception):
            store.delete_route("code", clean_key)
    return deleted_any


def close_remote_sandbox_prefix(
    config: SandboxConfig,
    prefix: str,
    *,
    timeout: float = 5.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> int:
    """Best-effort delete all persistent sessions matching ``prefix`` across all gateways."""
    clean_prefix = str(prefix or "").strip()
    if not clean_prefix or config.backend != "remote":
        return 0
    static_urls = list(parse_remote_sandbox_urls(config.remote_url))
    store: SandboxGatewayRegistryStore | None = None
    urls: list[str] = []
    if static_urls:
        urls = static_urls
    elif registry_store is not None or is_auto_gateway_url(config.remote_url) or is_gateway_registry_enabled():
        store = registry_store if registry_store is not None else SandboxGatewayRegistryStore()
        urls = [node["ws_url"] for node in store.list_live_nodes(kind="code", include_draining=True)]
    headers: dict[str, str] = {}
    token = (config.remote_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    total_deleted = 0
    query = urllib.parse.urlencode({"prefix": clean_prefix})
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for remote_url in urls:
            base = _derive_remote_http_base(remote_url)
            if not base:
                continue
            url = f"{base}/v1/sandbox/sessions?{query}"
            try:
                resp = client.delete(url, headers=headers)
                payload = resp.json() if resp.content else {}
                if isinstance(payload, dict):
                    total_deleted += int(payload.get("deleted_count") or 0)
            except Exception as exc:
                logger.debug("Failed to close remote sandbox prefix %s on %s: %s", clean_prefix, remote_url, exc)
    if store is not None:
        with suppress(Exception):
            store.delete_routes_by_prefix("code", clean_prefix)
    return total_deleted


class RemoteSandboxExecutor(BaseRpcSandboxExecutor):
    """Execute Python code in a remote container sandbox via WebSocket RPC."""

    def __init__(
        self,
        *,
        config: SandboxConfig | None = None,
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
        session_key: str | None = None,
        persistent_session: bool = False,
        registry_store: SandboxGatewayRegistryStore | None = None,
    ) -> None:
        super().__init__(
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=timeout_seconds,
        )
        self.config = config or load_sandbox_config()
        self._session_key = str(session_key or "").strip() or None
        self._persistent_session = bool(persistent_session and self._session_key)
        self._registry_store = registry_store
        self._ws: Any | None = None
        self._ws_stack: ExitStack | None = None
        self._connected_remote_url: str = ""
        self._connected_gateway_id: str = ""

    def _start_backend(self) -> None:
        candidates, store = _resolve_code_candidates(
            self.config,
            session_key=self._session_key,
            registry_store=self._registry_store,
        )
        if not candidates:
            raise SandboxUnavailableError(
                "已选择 remote 沙箱后端，但未配置 NOVA_STUDIO_SANDBOX_REMOTE_URL 且数据库注册表中无可用沙箱网关。"
            )
        headers: dict[str, str] = {}
        token = (self.config.remote_token or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        errors: list[tuple[str, Exception]] = []
        for entry in candidates:
            base_ws_url = str(entry["ws_url"])
            url = _build_remote_ws_url(
                base_ws_url,
                session_key=self._session_key,
                persistent_session=self._persistent_session,
                template=getattr(self.config, "template", "analytics"),
            )
            try:
                stack = ExitStack()
                self._ws = stack.enter_context(
                    ws_connect(
                        url,
                        additional_headers=headers or None,
                        open_timeout=10.0,
                        max_size=MAX_IPC_BYTES + 1024,
                    )
                )
                self._ws_stack = stack
                self._connected_remote_url = base_ws_url
                self._connected_gateway_id = str(entry.get("gateway_id") or "")
                if self._persistent_session and self._session_key and store is not None:
                    with suppress(Exception):
                        store.bind_route(
                            "code",
                            self._session_key,
                            gateway_id=self._connected_gateway_id,
                            base_url=str(entry.get("base_url") or ""),
                            ws_url=base_ws_url,
                        )
                return
            except Exception as exc:
                self._ws = None
                self._ws_stack = None
                self._connected_remote_url = ""
                self._connected_gateway_id = ""
                errors.append((base_ws_url, exc))
                if len(candidates) > 1:
                    logger.warning("Remote sandbox gateway %s failed, trying next candidate: %s", base_ws_url, exc)
        tried = ", ".join(url for url, _ in errors)
        last_exc = errors[-1][1]
        raise SandboxUnavailableError(
            f"无法连接远程沙箱网关 ({tried}): {last_exc}"
        ) from last_exc

    def _is_backend_alive(self) -> bool:
        return self._ws is not None

    def _send_message(self, message: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise EOFError("远程沙箱连接已关闭")
        payload = encode_message(message, MAX_IPC_BYTES)
        ws.send(payload)

    def _recv_message(self, timeout: float) -> dict[str, Any] | None:
        ws = self._ws
        if ws is None:
            raise EOFError("远程沙箱连接已关闭")
        try:
            data = ws.recv(timeout=max(0.01, float(timeout)))
        except TimeoutError:
            return None
        except ConnectionClosed as exc:
            self._ws = None
            raise EOFError(f"远程沙箱连接断开: {exc}") from exc
        if isinstance(data, str):
            data = data.encode("utf-8")
        return decode_message(data, MAX_IPC_BYTES)

    def detach_remote(self) -> bool:
        """Detach this backend node from a persistent gateway session so any node can reattach."""
        with self._lifecycle_lock:
            if not (self._persistent_session and self._ws is not None and not self._closed):
                self.close()
                return False
            with suppress(Exception):
                self._file_broker.close_all()
            self._stdout_callback = None
            self._approval_callback = None
            self._approval_wait_callback = None
            self._orchestration_callback = None
            self.tools = {}
            self.additional_functions = {}
            self._initialized = False
            sent_detach = False
            with suppress(Exception):
                self._send_message({"kind": "detach"})
                sent_detach = True
            self._closed = True
            self._terminate_backend()
            return sent_detach

    def _terminate_backend(self) -> None:
        stack = self._ws_stack
        ws = self._ws
        self._ws_stack = None
        self._ws = None
        self._connected_remote_url = ""
        self._connected_gateway_id = ""
        if stack is not None:
            with suppress(Exception):
                stack.close()
        elif ws is not None:
            with suppress(Exception):
                ws.close()


def _derive_terminal_ws_url(
    base_ws_url: str,
    session_key: str,
    *,
    rows: int = 24,
    cols: int = 80,
    read_only: bool = False,
    template: str | None = None,
) -> str:
    parsed = urllib.parse.urlsplit(str(base_ws_url or "").strip())
    path = parsed.path.rstrip("/")
    suffix = "/v1/sandbox/sessions"
    if path.endswith(suffix):
        path = path[: -len(suffix)]
    term_path = f"{path.rstrip('/')}/v1/sandbox/terminal"
    params: dict[str, str | int] = {
        "session_key": str(session_key).strip(),
        "rows": int(rows),
        "cols": int(cols),
    }
    if read_only:
        params["read_only"] = "1"
    clean_tpl = str(template or "").strip().lower()
    if clean_tpl and clean_tpl != "analytics":
        params["template"] = clean_tpl
    query = urllib.parse.urlencode(params)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, term_path, query, ""))


def _auth_headers(config: SandboxConfig) -> dict[str, str]:
    headers: dict[str, str] = {}
    token = (config.remote_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def ensure_remote_terminal_session(
    config: SandboxConfig,
    session_key: str,
    *,
    template: str | None = None,
    timeout: float = 20.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> dict[str, Any]:
    """Ensure a persistent container exists on a selected/routed remote gateway."""
    clean_key = str(session_key or "").strip()
    if not clean_key:
        raise ValueError("session_key 不能为空")
    candidates, store = _resolve_code_candidates(
        config,
        session_key=clean_key,
        registry_store=registry_store,
    )
    if not candidates:
        raise SandboxUnavailableError("未找到可用的远程沙箱网关")
    headers = _auth_headers(config)
    errors: list[tuple[str, Exception]] = []
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for entry in candidates:
            ws_url = str(entry["ws_url"])
            base_url = str(entry.get("base_url") or _derive_remote_http_base(ws_url) or "").rstrip("/")
            if not base_url:
                continue
            try:
                resp = client.post(
                    f"{base_url}/v1/sandbox/terminal/ensure",
                    json={
                        "session_key": clean_key,
                        "template": str(template or getattr(config, "template", "analytics") or "analytics"),
                    },
                    headers=headers,
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                data = resp.json() if resp.content else {}
                gw_id = str(entry.get("gateway_id") or "")
                if store is not None:
                    with suppress(Exception):
                        store.bind_route(
                            "code",
                            clean_key,
                            gateway_id=gw_id,
                            base_url=base_url,
                            ws_url=ws_url,
                        )
                return {
                    "base_url": base_url,
                    "ws_url": ws_url,
                    "ws_terminal_url": _derive_terminal_ws_url(
                        ws_url,
                        clean_key,
                        template=template or getattr(config, "template", None),
                    ),
                    "gateway_id": gw_id,
                    "container_name": str(data.get("container_name") or ""),
                    "created": bool(data.get("created")),
                    "pty_active": bool(data.get("pty_active")),
                }
            except Exception as exc:
                errors.append((base_url, exc))
    tried = ", ".join(u for u, _ in errors) or "none"
    last_exc = errors[-1][1] if errors else RuntimeError("unknown")
    raise SandboxUnavailableError(f"无法连接远程沙箱网关终端 ({tried}): {last_exc}") from last_exc


def resolve_remote_terminal_ws_url(
    config: SandboxConfig,
    session_key: str,
    *,
    rows: int = 24,
    cols: int = 80,
    read_only: bool = False,
    template: str | None = None,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> tuple[str, dict[str, str]]:
    """Resolve the sticky remote gateway PTY WebSocket URL and Bearer headers."""
    clean_key = str(session_key or "").strip()
    candidates, _store = _resolve_code_candidates(
        config,
        session_key=clean_key,
        registry_store=registry_store,
    )
    if not candidates:
        raise SandboxUnavailableError("未找到可用的远程沙箱网关")
    ws_url = str(candidates[0]["ws_url"])
    return (
        _derive_terminal_ws_url(
            ws_url,
            clean_key,
            rows=rows,
            cols=cols,
            read_only=read_only,
            template=template or getattr(config, "template", None),
        ),
        _auth_headers(config),
    )


def push_remote_sandbox_work(
    config: SandboxConfig,
    session_key: str,
    files: list[dict[str, str]],
    *,
    prune_writable_areas: bool = False,
    ensure: bool = True,
    ensure_standard_dirs: bool = False,
    timeout: float = 35.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> dict[str, Any]:
    """Push host workspace files to a remote gateway session container."""
    clean_key = str(session_key or "").strip()
    candidates, store = _resolve_code_candidates(
        config,
        session_key=clean_key,
        registry_store=registry_store,
    )
    if not candidates:
        raise SandboxUnavailableError("未找到可用的远程沙箱网关")
    headers = _auth_headers(config)
    encoded_key = urllib.parse.quote(clean_key, safe="")
    errors: list[tuple[str, Exception]] = []
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for entry in candidates:
            ws_url = str(entry["ws_url"])
            base_url = str(entry.get("base_url") or _derive_remote_http_base(ws_url) or "").rstrip("/")
            if not base_url:
                continue
            try:
                resp = client.post(
                    f"{base_url}/v1/sandbox/sessions/{encoded_key}/work/push",
                    json={
                        "files": list(files or []),
                        "prune_writable_areas": bool(prune_writable_areas),
                        "ensure": bool(ensure),
                        "ensure_standard_dirs": bool(ensure_standard_dirs),
                        "template": str(getattr(config, "template", "analytics") or "analytics"),
                    },
                    headers=headers,
                )
                if resp.status_code == 404 and not ensure:
                    raise FileNotFoundError("远程沙箱容器不存在")
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                if store is not None:
                    with suppress(Exception):
                        store.bind_route(
                            "code",
                            clean_key,
                            gateway_id=str(entry.get("gateway_id") or ""),
                            base_url=base_url,
                            ws_url=ws_url,
                        )
                return dict(resp.json() or {})
            except FileNotFoundError:
                raise
            except Exception as exc:
                errors.append((base_url, exc))
    tried = ", ".join(u for u, _ in errors) or "none"
    last_exc = errors[-1][1] if errors else RuntimeError("unknown")
    raise SandboxUnavailableError(f"无法向远程沙箱推送工作区 ({tried}): {last_exc}") from last_exc


def pull_remote_sandbox_work(
    config: SandboxConfig,
    session_key: str,
    *,
    only_paths: list[str] | None = None,
    timeout: float = 35.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> dict[str, Any]:
    """Pull eligible files from a remote gateway session container's /work directory."""
    if only_paths is not None and len(only_paths) == 0:
        return {"ok": True, "files": [], "skipped": []}
    clean_key = str(session_key or "").strip()
    candidates, _store = _resolve_code_candidates(
        config,
        session_key=clean_key,
        registry_store=registry_store,
    )
    if not candidates:
        raise SandboxUnavailableError("未找到可用的远程沙箱网关")
    headers = _auth_headers(config)
    encoded_key = urllib.parse.quote(clean_key, safe="")
    payload_body: dict[str, Any] = {}
    if only_paths is not None:
        payload_body["paths"] = list(only_paths)
    errors: list[tuple[str, Exception]] = []
    saw_404 = False
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for entry in candidates:
            ws_url = str(entry["ws_url"])
            base_url = str(entry.get("base_url") or _derive_remote_http_base(ws_url) or "").rstrip("/")
            if not base_url:
                continue
            try:
                resp = client.post(
                    f"{base_url}/v1/sandbox/sessions/{encoded_key}/work/pull",
                    json=payload_body,
                    headers=headers,
                )
                if resp.status_code == 404:
                    saw_404 = True
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                return dict(resp.json() or {})
            except Exception as exc:
                errors.append((base_url, exc))
    if saw_404 and not errors:
        raise FileNotFoundError("远程沙箱容器不存在或尚未启动")
    tried = ", ".join(u for u, _ in errors) or "none"
    last_exc = errors[-1][1] if errors else RuntimeError("unknown")
    raise SandboxUnavailableError(f"无法从远程沙箱拉取工作区 ({tried}): {last_exc}") from last_exc


def fetch_remote_sandbox_work_manifest(
    config: SandboxConfig,
    session_key: str,
    *,
    timeout: float = 15.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> dict[str, Any]:
    """Fetch metadata-only /work manifest from an active remote gateway session without spawning one."""
    clean_key = str(session_key or "").strip()
    candidates, _store = _resolve_code_candidates(
        config,
        session_key=clean_key,
        registry_store=registry_store,
    )
    if not candidates:
        raise FileNotFoundError("未找到可用的远程沙箱网关")
    headers = _auth_headers(config)
    encoded_key = urllib.parse.quote(clean_key, safe="")
    errors: list[tuple[str, Exception]] = []
    saw_404 = False
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for entry in candidates:
            ws_url = str(entry["ws_url"])
            base_url = str(entry.get("base_url") or _derive_remote_http_base(ws_url) or "").rstrip("/")
            if not base_url:
                continue
            try:
                resp = client.get(
                    f"{base_url}/v1/sandbox/sessions/{encoded_key}/work/manifest",
                    headers=headers,
                )
                if resp.status_code == 404:
                    saw_404 = True
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                return dict(resp.json() or {})
            except Exception as exc:
                errors.append((base_url, exc))
    if saw_404 and not errors:
        raise FileNotFoundError("远程沙箱容器不存在或尚未启动")
    tried = ", ".join(u for u, _ in errors) or "none"
    last_exc = errors[-1][1] if errors else RuntimeError("unknown")
    raise SandboxUnavailableError(f"无法读取远程沙箱工作区清单 ({tried}): {last_exc}") from last_exc


def fetch_remote_sandbox_coding_diff(
    config: SandboxConfig,
    session_key: str,
    *,
    action: str = "diff",
    path: str = "",
    stat_only: bool = False,
    include_untracked: bool = True,
    timeout: float = 20.0,
    registry_store: SandboxGatewayRegistryStore | None = None,
) -> dict[str, Any]:
    """Fetch /work/repo git status & unified diff from an active remote gateway session."""
    clean_key = str(session_key or "").strip()
    candidates, _store = _resolve_code_candidates(
        config,
        session_key=clean_key,
        registry_store=registry_store,
    )
    if not candidates:
        raise FileNotFoundError("未找到可用的远程沙箱网关")
    headers = _auth_headers(config)
    encoded_key = urllib.parse.quote(clean_key, safe="")
    params = {
        "action": str(action or "diff"),
        "path": str(path or ""),
        "stat_only": "true" if stat_only else "false",
        "include_untracked": "true" if include_untracked else "false",
    }
    errors: list[tuple[str, Exception]] = []
    saw_404 = False
    with httpx2.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for entry in candidates:
            ws_url = str(entry["ws_url"])
            base_url = str(entry.get("base_url") or _derive_remote_http_base(ws_url) or "").rstrip("/")
            if not base_url:
                continue
            try:
                resp = client.get(
                    f"{base_url}/v1/sandbox/sessions/{encoded_key}/coding/diff",
                    params=params,
                    headers=headers,
                )
                if resp.status_code == 404:
                    saw_404 = True
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                return dict(resp.json() or {})
            except Exception as exc:
                errors.append((base_url, exc))
    if saw_404 and not errors:
        raise FileNotFoundError("远程沙箱容器不存在或尚未启动")
    tried = ", ".join(u for u, _ in errors) or "none"
    last_exc = errors[-1][1] if errors else RuntimeError("unknown")
    raise SandboxUnavailableError(f"无法读取远程沙箱代码变更 ({tried}): {last_exc}") from last_exc


__all__ = [
    "RemoteSandboxExecutor",
    "_build_remote_ws_url",
    "_derive_remote_http_base",
    "_derive_terminal_ws_url",
    "close_remote_sandbox_prefix",
    "close_remote_sandbox_session",
    "ensure_remote_terminal_session",
    "fetch_remote_sandbox_coding_diff",
    "fetch_remote_sandbox_work_manifest",
    "parse_remote_sandbox_urls",
    "pull_remote_sandbox_work",
    "push_remote_sandbox_work",
    "resolve_remote_terminal_ws_url",
    "select_remote_gateway_urls",
]
