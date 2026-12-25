"""Remote WebSocket sandbox backend connecting to nova_sandbox_gateway."""

from __future__ import annotations

from contextlib import ExitStack, suppress
from typing import Any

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


class RemoteSandboxExecutor(BaseRpcSandboxExecutor):
    """Execute Python code in a remote container sandbox via WebSocket RPC."""

    def __init__(
        self,
        *,
        config: SandboxConfig | None = None,
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=timeout_seconds,
        )
        self.config = config or load_sandbox_config()
        self._ws: Any | None = None
        self._ws_stack: ExitStack | None = None

    def _start_backend(self) -> None:
        url = (self.config.remote_url or "").strip()
        if not url:
            raise SandboxUnavailableError(
                "已选择 remote 沙箱后端，但未配置 NOVA_STUDIO_SANDBOX_REMOTE_URL。"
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
                f"无法连接远程沙箱网关 ({url}): {exc}"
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


__all__ = ["RemoteSandboxExecutor"]
