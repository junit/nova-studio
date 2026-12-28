"""Remote WebSocket sandbox backend connecting to nova_sandbox_gateway."""

from __future__ import annotations

from contextlib import ExitStack, suppress
import json
import logging
from typing import Any
import urllib.parse
import urllib.request

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

from ..executor_transport import decode_message, encode_message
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
) -> str:
    raw = str(base_url or "").strip()
    if not (persistent_session and session_key):
        return raw
    parts = urllib.parse.urlsplit(raw)
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    filtered = [(k, v) for k, v in query_pairs if k not in {"session_key", "persistent"}]
    filtered.append(("session_key", str(session_key).strip()))
    filtered.append(("persistent", "1"))
    new_query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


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
) -> bool:
    """Best-effort delete a persistent session on the remote sandbox gateway."""
    clean_key = str(session_key or "").strip()
    if not clean_key or config.backend != "remote":
        return False
    base = _derive_remote_http_base(config.remote_url)
    if not base:
        return False
    url = f"{base}/v1/sandbox/sessions/{urllib.parse.quote(clean_key, safe='')}"
    headers: dict[str, str] = {}
    token = (config.remote_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, method="DELETE", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            return bool(payload.get("deleted"))
    except Exception as exc:
        logger.debug("Failed to close remote sandbox session %s: %s", clean_key, exc)
        return False


def close_remote_sandbox_prefix(
    config: SandboxConfig,
    prefix: str,
    *,
    timeout: float = 5.0,
) -> int:
    """Best-effort delete all persistent sessions matching ``prefix`` on the gateway."""
    clean_prefix = str(prefix or "").strip()
    if not clean_prefix or config.backend != "remote":
        return 0
    base = _derive_remote_http_base(config.remote_url)
    if not base:
        return 0
    url = f"{base}/v1/sandbox/sessions?{urllib.parse.urlencode({'prefix': clean_prefix})}"
    headers: dict[str, str] = {}
    token = (config.remote_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, method="DELETE", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            return int(payload.get("deleted_count") or 0)
    except Exception as exc:
        logger.debug("Failed to close remote sandbox prefix %s: %s", clean_prefix, exc)
        return 0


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
    ) -> None:
        super().__init__(
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=timeout_seconds,
        )
        self.config = config or load_sandbox_config()
        self._session_key = str(session_key or "").strip() or None
        self._persistent_session = bool(persistent_session and self._session_key)
        self._ws: Any | None = None
        self._ws_stack: ExitStack | None = None

    def _start_backend(self) -> None:
        base_url = (self.config.remote_url or "").strip()
        if not base_url:
            raise SandboxUnavailableError(
                "已选择 remote 沙箱后端，但未配置 NOVA_STUDIO_SANDBOX_REMOTE_URL。"
            )
        url = _build_remote_ws_url(
            base_url,
            session_key=self._session_key,
            persistent_session=self._persistent_session,
        )
        headers: dict[str, str] = {}
        token = (self.config.remote_token or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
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
        except Exception as exc:
            self._ws = None
            self._ws_stack = None
            raise SandboxUnavailableError(
                f"无法连接远程沙箱网关 ({base_url}): {exc}"
            ) from exc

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
        if stack is not None:
            with suppress(Exception):
                stack.close()
        elif ws is not None:
            with suppress(Exception):
                ws.close()


__all__ = [
    "RemoteSandboxExecutor",
    "_build_remote_ws_url",
    "_derive_remote_http_base",
    "close_remote_sandbox_prefix",
    "close_remote_sandbox_session",
]
