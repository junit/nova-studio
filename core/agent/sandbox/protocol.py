"""Unified RPC protocol, configuration, and base executor for container/remote sandboxes."""

from __future__ import annotations

import base64
import logging
import math
import os
import re
import struct
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from ..executor_transport import decode_message, encode_message
from ..file_capabilities import FILE_OPERATION, FileCapabilityBroker
from ..native_events import HITLSuspendException
from ...namespace import get_env
from ...runtime_context import capability_cancellation

logger = logging.getLogger("tim.agent.sandbox")

MAX_IPC_BYTES = 8 * 1024 * 1024
_INLINE_ARCHIVE_LIMIT_BYTES = 3 * 1024 * 1024
_ARCHIVE_CHUNK_BYTES = 2 * 1024 * 1024
MAX_STATE_BYTES = 512 * 1024
DEFAULT_MAX_LEN_OUTPUT = 50_000
DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS = 30.0
DEFAULT_SANDBOX_IMAGE = "nova-studio-sandbox:latest"
SANDBOX_PREINSTALLED_PACKAGES: tuple[str, ...] = (
    "pandas",
    "numpy",
    "openpyxl",
    "pillow",
    "pypdf",
    "reportlab",
    "python-docx",
    "matplotlib",
)
REMOVED_LEGACY_MODES = frozenset({"fork", "spawn", "nsjail", "local", "inprocess"})


class InterpreterError(Exception):
    """Raised when code executed inside the sandbox raises an error."""


class ExecutionTimeoutError(InterpreterError):
    """Raised when sandbox execution exceeds its wall-clock deadline."""


class SandboxUnavailableError(RuntimeError):
    """Raised when no valid container/remote sandbox backend is configured or reachable."""


class FinalAnswerException(BaseException):
    """Control-flow signal raised by final_answer() inside the sandbox."""

    def __init__(self, value: Any) -> None:
        self.value = value


@dataclass
class CodeOutput:
    output: Any
    logs: str
    is_final_answer: bool


def wire_value(value: Any, *, depth: int = 0, budget: list[int] | None = None) -> Any:
    """Convert arbitrary Python values to bounded JSON-safe snapshots."""
    if budget is None:
        budget = [MAX_STATE_BYTES]
    if budget[0] <= 0 or depth > 8:
        return "<value truncated>"
    if value is None or isinstance(value, (str, bool, int)):
        size = len(value.encode("utf-8")) if isinstance(value, str) else 8
        budget[0] -= size
        return value if budget[0] >= 0 else "<value truncated>"
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        budget[0] -= 8
        return value if budget[0] >= 0 else "<value truncated>"
    if isinstance(value, (bytes, bytearray)):
        budget[0] -= min(len(value), 256)
        return f"<bytes:{len(value)}>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 1000 or budget[0] <= 0:
                break
            result[str(key)] = wire_value(item, depth=depth + 1, budget=budget)
        return result
    if isinstance(value, (list, tuple, set)):
        result_list: list[Any] = []
        for index, item in enumerate(value):
            if index >= 1000 or budget[0] <= 0:
                break
            result_list.append(wire_value(item, depth=depth + 1, budget=budget))
        return result_list
    text = str(value)
    budget[0] -= len(text.encode("utf-8"))
    return text if budget[0] >= 0 else "<value truncated>"


def state_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    """Build a bounded JSON-safe snapshot of user variables for host observation."""
    snapshot: dict[str, Any] = {}
    budget = [MAX_STATE_BYTES]
    for key, value in state.items():
        name = str(key)
        if name.startswith("_") or callable(value) or isinstance(value, ModuleType) or budget[0] <= 0:
            continue
        snapshot[name] = wire_value(value, budget=budget)
    return snapshot


def pack_frame(message: dict[str, Any]) -> bytes:
    """Encode a message dict into a 4-byte length-prefixed binary frame."""
    payload = encode_message(message, MAX_IPC_BYTES)
    return struct.pack("!I", len(payload)) + payload


def unpack_payload(payload: bytes) -> dict[str, Any]:
    """Decode a raw binary payload into a validated message dict."""
    return decode_message(payload, MAX_IPC_BYTES)


def _positive_int(raw: str | None, default: int) -> int:
    try:
        value = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _non_negative_int(raw: str | None, default: int) -> int:
    try:
        value = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def _positive_float(raw: str | None, default: float) -> float:
    try:
        value = float(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


_MODULE_NAME_RE = re.compile(r"^[A-Za-z0-9_.]+$")
_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_/+:-]{1,64}$")
DEFAULT_SANDBOX_TIMEZONE = "Asia/Shanghai"


def _parse_timezone(raw: str | None, default: str = DEFAULT_SANDBOX_TIMEZONE) -> str:
    value = str(raw or "").strip()
    if value and _TIMEZONE_RE.fullmatch(value):
        return value
    return default


def _parse_module_list(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        name = part.strip()
        if not name or not _MODULE_NAME_RE.fullmatch(name) or name in seen:
            continue
        seen.add(name)
        result.append(name)
    return tuple(result)


@dataclass(frozen=True)
class SandboxConfig:
    backend: str = "docker"
    image: str = DEFAULT_SANDBOX_IMAGE
    docker_runtime: str = ""
    memory_limit: str = "512m"
    cpus: str = "1"
    pids_limit: int = 64
    tmpfs_size: str = "64m"
    remote_url: str = ""
    remote_token: str = ""
    allow_runc_in_production: bool = False
    warm_pool_size: int = 0
    warm_pool_ttl_seconds: float = 600.0
    preimport_modules: tuple[str, ...] = ()
    timezone: str = DEFAULT_SANDBOX_TIMEZONE
    template: str = "analytics"
    nofile_limit: int = 256
    allow_exec_in_work: bool = False
    work_tmpfs_size: str = ""
    work_volume: str = ""
    egress_allowed_domains: tuple[str, ...] = ()
    egress_denied_domains: tuple[str, ...] = ()
    egress_max_mb: int = 512
    egress_proxy_bind_host: str = "127.0.0.1"
    egress_proxy_advertised_host: str = "host.docker.internal"
    egress_docker_network: str = ""
    egress_require_internal_network: bool = False
    egress_allow_bridge_in_production: bool = False
    egress_external_proxy_url: str = ""


def load_sandbox_config() -> SandboxConfig:
    """Load sandbox backend configuration strictly failing closed on legacy modes."""
    raw_backend = (
        get_env("SANDBOX_BACKEND", default="")
        or get_env("CODE_EXECUTOR_MODE", default="")
        or "docker"
    ).strip().lower()
    if raw_backend in REMOVED_LEGACY_MODES:
        raise SandboxUnavailableError(
            f"沙箱模式 '{raw_backend}' 已移除；宿主机进程/AST/nsjail 沙箱不再受支持。"
            "请使用 NOVA_STUDIO_SANDBOX_BACKEND=docker（本地/自建容器）或 remote（远程沙箱网关）。"
        )
    if raw_backend not in {"docker", "remote"}:
        raise SandboxUnavailableError(
            f"不支持的沙箱后端 '{raw_backend}'；仅支持 docker 或 remote。"
        )
    return SandboxConfig(
        backend=raw_backend,
        image=(get_env("SANDBOX_IMAGE", default=DEFAULT_SANDBOX_IMAGE) or DEFAULT_SANDBOX_IMAGE).strip(),
        docker_runtime=(get_env("SANDBOX_DOCKER_RUNTIME", default="") or "").strip(),
        memory_limit=(get_env("SANDBOX_MEMORY", default="512m") or "512m").strip(),
        cpus=(get_env("SANDBOX_CPUS", default="1") or "1").strip(),
        pids_limit=_positive_int(get_env("SANDBOX_PIDS_LIMIT", default="64"), 64),
        tmpfs_size=(get_env("SANDBOX_TMPFS_SIZE", default="64m") or "64m").strip(),
        remote_url=(get_env("SANDBOX_REMOTE_URL", default="") or "").strip(),
        remote_token=(get_env("SANDBOX_REMOTE_TOKEN", default="") or "").strip(),
        allow_runc_in_production=_parse_bool(get_env("SANDBOX_ALLOW_RUNC_IN_PRODUCTION", default="false")),
        warm_pool_size=_non_negative_int(get_env("SANDBOX_WARM_POOL_SIZE", default="0"), 0),
        warm_pool_ttl_seconds=_positive_float(get_env("SANDBOX_WARM_POOL_TTL_SECONDS", default="600"), 600.0),
        preimport_modules=_parse_module_list(get_env("SANDBOX_PREIMPORT", default="")),
        timezone=_parse_timezone(get_env("SANDBOX_TZ", default=DEFAULT_SANDBOX_TIMEZONE)),
    )


def _is_cancelled(executor: BaseRpcSandboxExecutor) -> bool:
    return bool(executor._closed)


class PythonExecutor(ABC):
    """Unified interface for Nova Studio code and script-skill execution backends."""

    state: dict[str, Any]
    additional_functions: dict[str, Any]

    @abstractmethod
    def send_variables(self, variables: dict[str, Any]) -> None: ...

    @abstractmethod
    def send_tools(self, tools: dict[str, Any]) -> None: ...

    @abstractmethod
    def __call__(self, code_action: str) -> CodeOutput: ...

    @abstractmethod
    def execute_skill(
        self,
        code: str,
        args: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
        strict_json_result: bool = False,
        execution_guard: Callable[[], None] | None = None,
        args_json: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def close(self) -> None: ...

    def terminate(self) -> None:
        self.close()

    @contextmanager
    def stream_stdout(self, callback: Callable[[str], Any] | None):
        del callback
        yield

    def approval_requester(self, callback: Any | None) -> Any | None:
        return callback

    def orchestration_recorder(self, callback: Any | None) -> Any | None:
        return callback


class BaseRpcSandboxExecutor(PythonExecutor):
    """Shared RPC session, cancellation, deadline, and file-proxy orchestration."""

    def __init__(
        self,
        *,
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    ) -> None:
        self.max_print_outputs_length = (
            DEFAULT_MAX_LEN_OUTPUT
            if max_print_outputs_length is None
            else int(max_print_outputs_length)
        )
        self.timeout_seconds = timeout_seconds
        self.state: dict[str, Any] = {}
        self.tools: dict[str, Any] = {}
        self.additional_functions: dict[str, Any] = {}
        self._lifecycle_lock = threading.RLock()
        self._closed = False
        self._initialized = False
        self._file_broker = FileCapabilityBroker()
        self._stdout_callback: Callable[[str], Any] | None = None
        self._approval_callback: Any | None = None
        self._approval_wait_callback: Callable[[bool], Any] | None = None
        self._orchestration_callback: Any | None = None
        self._in_worker = False
        self._in_rpc_dispatch = False
        self._on_first_ready_callbacks: list[Callable[[Any], None]] = []
        self._active_bg_jobs: int = 0
        self._bg_job_pinned_since: float = 0.0

    def _update_active_bg_jobs(self, count: int) -> None:
        val = max(0, int(count or 0))
        with self._lifecycle_lock:
            self._active_bg_jobs = val
            if val > 0:
                if self._bg_job_pinned_since <= 0:
                    self._bg_job_pinned_since = time.monotonic()
            else:
                self._bg_job_pinned_since = 0.0

    def _sync_bg_jobs_from_reply(self, reply: Any, *, action: str) -> None:
        if not isinstance(reply, dict):
            return
        if "running_bg_jobs" in reply and reply.get("running_bg_jobs") is not None:
            try:
                self._update_active_bg_jobs(int(reply["running_bg_jobs"]))
                return
            except (TypeError, ValueError):
                pass
        jobs = reply.get("jobs")
        if isinstance(jobs, list):
            running = sum(1 for j in jobs if isinstance(j, dict) and j.get("status") == "running")
            self._update_active_bg_jobs(running)
            return
        if not reply.get("ok"):
            return
        status = str(reply.get("status") or "").strip().lower()
        if action == "start_bg" and status == "running":
            with self._lifecycle_lock:
                self._update_active_bg_jobs(self._active_bg_jobs + 1)
        elif action == "stop_bg" or (action == "poll_bg" and status in {"completed", "failed", "stopped", "exited"}):
            with self._lifecycle_lock:
                self._update_active_bg_jobs(max(0, self._active_bg_jobs - 1))

    def has_active_bg_jobs(self, *, max_pin_seconds: float = 3600.0) -> bool:
        with self._lifecycle_lock:
            if self._closed or self._active_bg_jobs <= 0:
                return False
            if self._bg_job_pinned_since > 0 and (time.monotonic() - self._bg_job_pinned_since) >= max_pin_seconds:
                self._active_bg_jobs = 0
                self._bg_job_pinned_since = 0.0
                return False
            return True

    def set_on_first_ready(self, callback: Callable[[Any], None] | None) -> None:
        """Register a one-shot callback invoked right after a fresh backend starts."""
        with self._lifecycle_lock:
            self._on_first_ready_callbacks = [callback] if callable(callback) else []

    # ------------------------------------------------------------------
    # Backend transport hooks (implemented by Docker / Remote backends)
    # ------------------------------------------------------------------
    @abstractmethod
    def _start_backend(self) -> None: ...

    @abstractmethod
    def _is_backend_alive(self) -> bool: ...

    @abstractmethod
    def _send_message(self, message: dict[str, Any]) -> None: ...

    @abstractmethod
    def _recv_message(self, timeout: float) -> dict[str, Any] | None: ...

    @abstractmethod
    def _terminate_backend(self) -> None: ...

    @contextmanager
    def stream_stdout(self, callback: Callable[[str], Any] | None):
        previous = self._stdout_callback
        self._stdout_callback = callback
        try:
            yield
        finally:
            self._stdout_callback = previous

    def approval_requester(self, callback: Any | None) -> Any | None:
        self._approval_callback = callback
        return callback

    def orchestration_recorder(self, callback: Any | None) -> Any | None:
        self._orchestration_callback = callback
        return callback

    def _ensure_ready(self) -> None:
        with self._lifecycle_lock:
            if _is_cancelled(self):
                raise RuntimeError("Python 沙箱已关闭或任务已取消")
            if self._is_backend_alive() and self._initialized:
                return
            started_fresh = False
            if not self._is_backend_alive():
                started_fresh = True
                self._initialized = False
                self._start_backend()
                ready_deadline = time.monotonic() + 15.0
                while True:
                    if _is_cancelled(self):
                        self._terminate_backend()
                        raise RuntimeError("Python 沙箱已关闭或任务已取消")
                    remaining = ready_deadline - time.monotonic()
                    if remaining <= 0:
                        self._terminate_backend()
                        raise SandboxUnavailableError("沙箱 worker 启动就绪超时")
                    msg = self._recv_message(min(0.2, remaining))
                    if msg is None:
                        if not self._is_backend_alive():
                            raise SandboxUnavailableError("沙箱 worker 启动后意外退出")
                        continue
                    if msg.get("kind") == "ready":
                        break
            self._send_init_locked()
            if started_fresh and self._on_first_ready_callbacks:
                callbacks = list(self._on_first_ready_callbacks)
                self._on_first_ready_callbacks.clear()
                for cb in callbacks:
                    with suppress(Exception):
                        cb(self)

    def _send_init_locked(self) -> None:
        self._send_message(
            {
                "kind": "init",
                "tool_names": list(self.tools.keys()),
                "function_names": list(self.additional_functions.keys()),
                "state": state_snapshot(self.state),
                "max_print_outputs_length": self.max_print_outputs_length,
            }
        )
        init_deadline = time.monotonic() + 10.0
        while True:
            if _is_cancelled(self):
                self._terminate_backend()
                raise RuntimeError("Python 沙箱已关闭或任务已取消")
            remaining = init_deadline - time.monotonic()
            if remaining <= 0:
                self._terminate_backend()
                raise SandboxUnavailableError("沙箱 worker 初始化超时")
            msg = self._recv_message(min(0.2, remaining))
            if msg is None:
                if not self._is_backend_alive():
                    raise SandboxUnavailableError("沙箱 worker 初始化期间退出")
                continue
            if msg.get("kind") == "initialized":
                self._initialized = True
                return

    def send_variables(self, variables: dict[str, Any]) -> None:
        if not isinstance(variables, dict):
            return
        self.state.update(variables)
        with self._lifecycle_lock:
            if self._is_backend_alive() and self._initialized:
                with suppress(Exception):
                    self._send_message(
                        {
                            "kind": "variables",
                            "variables": state_snapshot(variables),
                        }
                    )

    def send_tools(self, tools: dict[str, Any]) -> None:
        with self._lifecycle_lock:
            self.tools = dict(tools or {})
            self._initialized = False
            if self._is_backend_alive():
                self._send_init_locked()
            else:
                self._ensure_ready()

    def _emit_stdout(self, text: str) -> None:
        cb = self._stdout_callback
        if cb and text:
            with suppress(Exception):
                cb(text)

    def _dispatch_capability(self, message: dict[str, Any]) -> Any:
        if self._closed:
            raise RuntimeError("任务已取消或沙箱已关闭")
        kind = message.get("kind")
        name = str(message.get("name") or "")
        args = tuple(message.get("args") or ())
        kwargs = dict(message.get("kwargs") or {})
        prev_rpc_dispatch = self._in_rpc_dispatch
        self._in_rpc_dispatch = True
        try:
            with capability_cancellation(lambda: self._closed):
                if kind == "tool_call":
                    tool = self.tools.get(name)
                    if tool is None:
                        raise PermissionError(f"工具 '{name}' 未授权或不存在")
                    if hasattr(tool, "forward"):
                        return tool.forward(*args, **kwargs)
                    return tool(*args, **kwargs)
                if kind == "function_call":
                    if name == FILE_OPERATION:
                        if not args:
                            raise ValueError("缺少文件操作句柄")
                        return self._file_broker.call(str(args[0]), str(args[1]), *args[2:])
                    fn = self.additional_functions.get(name)
                    if fn is None:
                        raise PermissionError(f"宿主函数 '{name}' 未授权或不存在")
                    result = fn(*args, **kwargs)
                    if name == "open":
                        return self._file_broker.register(result)
                    return result
            raise ValueError(f"不支持的 RPC 调用类型: {kind}")
        finally:
            self._in_rpc_dispatch = prev_rpc_dispatch

    def _apply_state(self, snapshot: Any, *, replace: bool = False) -> None:
        if not isinstance(snapshot, dict):
            return
        if replace:
            # Remove variables deleted inside the sandbox via `del x` while
            # keeping host-side private/internal keys untouched.
            for key in list(self.state.keys()):
                if not key.startswith("_") and key not in snapshot:
                    self.state.pop(key, None)
        self.state.update(snapshot)

    def _run_rpc_loop(
        self,
        *,
        timeout_seconds: float | None,
        expect_kind: str,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        deadline = (
            None if timeout_seconds is None else time.monotonic() + float(timeout_seconds)
        )
        while True:
            if _is_cancelled(self):
                self._terminate_backend()
                raise RuntimeError("Python 沙箱已关闭或任务已取消")
            if execution_guard is not None:
                try:
                    execution_guard()
                except BaseException:
                    self._terminate_backend()
                    raise
            if deadline is None:
                wait = 0.2
            else:
                wait = min(0.2, deadline - time.monotonic())
                if wait <= 0:
                    self._terminate_backend()
                    raise ExecutionTimeoutError(
                        f"Code execution exceeded the maximum execution time of {timeout_seconds} seconds"
                    )
            try:
                message = self._recv_message(wait)
            except (EOFError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                self._terminate_backend()
                if isinstance(exc, TimeoutError):
                    raise ExecutionTimeoutError(
                        f"Code execution exceeded the maximum execution time of {timeout_seconds} seconds"
                    ) from exc
                raise RuntimeError(f"沙箱通信异常或容器意外退出: {exc}") from exc

            if message is None:
                if not self._is_backend_alive():
                    self._terminate_backend()
                    raise RuntimeError("沙箱容器意外退出（可能触发内存上限 OOM 或系统终止）")
                continue

            kind = message.get("kind")
            if kind == "stdout_chunk":
                self._emit_stdout(str(message.get("text") or ""))
                continue
            if kind in {"tool_call", "function_call"}:
                tool_started = time.monotonic()
                wait_cb = self._approval_wait_callback
                if wait_cb is not None:
                    with suppress(Exception):
                        wait_cb(True)
                try:
                    value = self._dispatch_capability(message)
                    response: dict[str, Any] = {
                        "kind": "response",
                        "ok": True,
                        "value": value,
                    }
                except HITLSuspendException:
                    self._terminate_backend()
                    raise
                except Exception as exc:
                    response = {
                        "kind": "response",
                        "ok": False,
                        "error": str(exc),
                    }
                finally:
                    if wait_cb is not None:
                        with suppress(Exception):
                            wait_cb(False)
                    if deadline is not None:
                        deadline += max(0.0, time.monotonic() - tool_started)
                try:
                    try:
                        self._send_message(response)
                    except ValueError as exc:
                        self._send_message(
                            {"kind": "response", "ok": False, "error": str(exc)}
                        )
                except (OSError, ValueError) as exc:
                    self._terminate_backend()
                    name = str(message.get("name") or "")
                    raise RuntimeError(
                        f"代码沙箱在能力调用「{name}」返回结果前已退出，"
                        "下一步会自动重启；该调用可能已经执行，"
                        "不要直接重试写操作，请先查询确认结果。"
                    ) from exc
                continue
            if kind == expect_kind or kind in {"result", "error", "skill_result", "shell_result", "shell_bg_result", "coding_fs_result"}:
                return message

    def __call__(self, code_action: str) -> CodeOutput:
        with self._lifecycle_lock:
            self._ensure_ready()
            self._send_message({"kind": "execute", "code": str(code_action or "")})
            reply = self._run_rpc_loop(
                timeout_seconds=self.timeout_seconds,
                expect_kind="result",
            )
            self._apply_state(reply.get("state"), replace=True)
            if reply.get("kind") == "error":
                raise InterpreterError(str(reply.get("error") or "Python 执行失败"))
            return CodeOutput(
                output=reply.get("output"),
                logs=str(reply.get("logs") or ""),
                is_final_answer=bool(reply.get("is_final_answer")),
            )

    def execute_skill(
        self,
        code: str,
        args: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
        strict_json_result: bool = False,
        execution_guard: Callable[[], None] | None = None,
        args_json: str | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            payload: dict[str, Any] = {
                "kind": "execute_skill",
                "code": str(code or ""),
                "strict_json_result": bool(strict_json_result),
            }
            if args_json is not None:
                payload["args_json"] = str(args_json)
            else:
                payload["args"] = dict(args or {})
            self._send_message(payload)
            eff_timeout = (
                self.timeout_seconds if timeout_seconds is None else timeout_seconds
            )
            return self._run_rpc_loop(
                timeout_seconds=eff_timeout,
                expect_kind="skill_result",
                execution_guard=execution_guard,
            )

    def execute_shell(
        self,
        command: str,
        *,
        timeout_seconds: float | None = None,
        sync_files: list[dict[str, str]] | None = None,
        export_files: list[str] | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            eff_timeout = max(
                1.0,
                min(
                    float(timeout_seconds if timeout_seconds is not None else 15.0),
                    45.0,
                ),
            )
            payload: dict[str, Any] = {
                "kind": "execute_shell",
                "command": str(command or ""),
                "timeout_seconds": eff_timeout,
            }
            if sync_files:
                payload["sync_files"] = list(sync_files)
            if export_files:
                payload["export_files"] = list(export_files)
            self._send_message(payload)
            return self._run_rpc_loop(
                timeout_seconds=eff_timeout + 5.0,
                expect_kind="shell_result",
                execution_guard=execution_guard,
            )

    def start_shell_background(
        self,
        command: str,
        *,
        sync_files: list[dict[str, str]] | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            payload: dict[str, Any] = {
                "kind": "shell_bg_start",
                "command": str(command or ""),
            }
            if sync_files:
                payload["sync_files"] = list(sync_files)
            self._send_message(payload)
            reply = self._run_rpc_loop(
                timeout_seconds=30.0,
                expect_kind="shell_bg_result",
                execution_guard=execution_guard,
            )
            self._sync_bg_jobs_from_reply(reply, action="start_bg")
            return reply

    def poll_shell_background(
        self,
        job_id: str,
        *,
        offset: int = 0,
        wait_seconds: float = 0.0,
        export_files: list[str] | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            eff_wait = max(0.0, min(float(wait_seconds or 0.0), 30.0))
            payload: dict[str, Any] = {
                "kind": "shell_bg_poll",
                "job_id": str(job_id or ""),
                "offset": max(0, int(offset or 0)),
                "wait_seconds": eff_wait,
            }
            if export_files:
                payload["export_files"] = list(export_files)
            self._send_message(payload)
            reply = self._run_rpc_loop(
                timeout_seconds=eff_wait + 10.0,
                expect_kind="shell_bg_result",
                execution_guard=execution_guard,
            )
            self._sync_bg_jobs_from_reply(reply, action="poll_bg")
            return reply

    def stop_shell_background(
        self,
        job_id: str,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            self._send_message(
                {
                    "kind": "shell_bg_stop",
                    "job_id": str(job_id or ""),
                }
            )
            reply = self._run_rpc_loop(
                timeout_seconds=15.0,
                expect_kind="shell_bg_result",
                execution_guard=execution_guard,
            )
            self._sync_bg_jobs_from_reply(reply, action="stop_bg")
            return reply

    def list_shell_background(
        self,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            self._send_message({"kind": "shell_bg_list"})
            reply = self._run_rpc_loop(
                timeout_seconds=15.0,
                expect_kind="shell_bg_result",
                execution_guard=execution_guard,
            )
            self._sync_bg_jobs_from_reply(reply, action="list_bg")
            return reply

    def _coding_fs_call(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: float = 20.0,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._ensure_ready()
            self._send_message(payload)
            reply = self._run_rpc_loop(
                timeout_seconds=timeout_seconds,
                expect_kind="coding_fs_result",
                execution_guard=execution_guard,
            )
            if reply.get("kind") == "error":
                return {
                    "ok": False,
                    "error": str(
                        reply.get("error")
                        or "沙箱代码文件操作失败（请确认沙箱镜像已更新至最新版本）"
                    ),
                }
            return reply

    def coding_fs_list(
        self,
        *,
        path: str = "",
        glob: str | None = None,
        max_depth: int = 3,
        limit: int = 200,
        include_ignored: bool = False,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        return self._coding_fs_call(
            {
                "kind": "coding_fs_list",
                "path": str(path or ""),
                "glob": glob,
                "max_depth": int(max_depth or 3),
                "limit": int(limit or 200),
                "include_ignored": bool(include_ignored),
            },
            timeout_seconds=20.0,
            execution_guard=execution_guard,
        )

    def coding_fs_read(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int = 300,
        max_chars: int = 24_000,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": "coding_fs_read",
            "path": str(path or ""),
            "start_line": max(1, int(start_line or 1)),
            "max_lines": int(max_lines or 300),
            "max_chars": int(max_chars or 24_000),
        }
        if end_line is not None:
            payload["end_line"] = int(end_line)
        return self._coding_fs_call(
            payload,
            timeout_seconds=20.0,
            execution_guard=execution_guard,
        )

    def coding_fs_write(
        self,
        path: str,
        content: str,
        *,
        create_dirs: bool = True,
        overwrite: bool = True,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        return self._coding_fs_call(
            {
                "kind": "coding_fs_write",
                "path": str(path or ""),
                "content": str(content if content is not None else ""),
                "create_dirs": bool(create_dirs),
                "overwrite": bool(overwrite),
            },
            timeout_seconds=20.0,
            execution_guard=execution_guard,
        )

    def coding_fs_edit(
        self,
        path: str,
        old_text: str,
        new_text: str,
        *,
        replace_all: bool = False,
        expected_count: int | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": "coding_fs_edit",
            "path": str(path or ""),
            "old_text": str(old_text if old_text is not None else ""),
            "new_text": str(new_text if new_text is not None else ""),
            "replace_all": bool(replace_all),
        }
        if expected_count is not None:
            payload["expected_count"] = int(expected_count)
        return self._coding_fs_call(
            payload,
            timeout_seconds=20.0,
            execution_guard=execution_guard,
        )

    def coding_fs_diff(
        self,
        *,
        path: str = "",
        action: str = "diff",
        stat_only: bool = False,
        max_chars: int = 24_000,
        include_untracked: bool = True,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        return self._coding_fs_call(
            {
                "kind": "coding_fs_diff",
                "path": str(path or ""),
                "action": str(action or "diff"),
                "stat_only": bool(stat_only),
                "max_chars": int(max_chars or 24_000),
                "include_untracked": bool(include_untracked),
            },
            timeout_seconds=30.0,
            execution_guard=execution_guard,
        )

    def coding_repo_extract(
        self,
        *,
        archive_name: str,
        archive_bytes: bytes,
        target_subdir: str = "repo",
        clean_target: bool = False,
        strip_single_root: bool = True,
        init_git_baseline: bool = True,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        raw = bytes(archive_bytes or b"")
        if len(raw) <= _INLINE_ARCHIVE_LIMIT_BYTES:
            return self._coding_fs_call(
                {
                    "kind": "coding_repo_extract",
                    "archive_name": str(archive_name or ""),
                    "archive_b64": base64.b64encode(raw).decode("ascii"),
                    "target_subdir": str(target_subdir or "repo"),
                    "clean_target": bool(clean_target),
                    "strip_single_root": bool(strip_single_root),
                    "init_git_baseline": bool(init_git_baseline),
                },
                timeout_seconds=60.0,
                execution_guard=execution_guard,
            )
        upload_id = f"up_{os.urandom(8).hex()}"
        chunk_size = _ARCHIVE_CHUNK_BYTES
        total = len(raw)
        with self._lifecycle_lock:
            self._ensure_ready()
            for idx, start in enumerate(range(0, total, chunk_size)):
                end = min(total, start + chunk_size)
                reply = self._coding_fs_call(
                    {
                        "kind": "coding_stage_chunk",
                        "upload_id": upload_id,
                        "chunk_index": idx,
                        "data_b64": base64.b64encode(raw[start:end]).decode("ascii"),
                        "eof": end >= total,
                    },
                    timeout_seconds=30.0,
                    execution_guard=execution_guard,
                )
                if not reply.get("ok"):
                    return reply
            return self._coding_fs_call(
                {
                    "kind": "coding_repo_extract",
                    "archive_name": str(archive_name or ""),
                    "staged_upload_id": upload_id,
                    "target_subdir": str(target_subdir or "repo"),
                    "clean_target": bool(clean_target),
                    "strip_single_root": bool(strip_single_root),
                    "init_git_baseline": bool(init_git_baseline),
                },
                timeout_seconds=90.0,
                execution_guard=execution_guard,
            )

    def coding_repo_snapshot(
        self,
        *,
        inline_limit_bytes: int | None = None,
        chunk_bytes: int | None = None,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        eff_inline = int(inline_limit_bytes if inline_limit_bytes is not None else _INLINE_ARCHIVE_LIMIT_BYTES)
        eff_chunk = int(chunk_bytes if chunk_bytes is not None else _ARCHIVE_CHUNK_BYTES)
        with self._lifecycle_lock:
            reply = self._coding_fs_call(
                {
                    "kind": "coding_repo_snapshot",
                    "inline_limit_bytes": max(1024, eff_inline),
                },
                timeout_seconds=60.0,
                execution_guard=execution_guard,
            )
            if not reply.get("ok") or reply.get("empty"):
                return reply
            raw_b64 = str(reply.get("bundle_b64") or "")
            download_id = str(reply.get("download_id") or "")
            if raw_b64:
                bundle_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
            elif download_id:
                chunks: list[bytes] = []
                offset = 0
                while True:
                    chunk_reply = self._coding_fs_call(
                        {
                            "kind": "coding_fetch_chunk",
                            "download_id": download_id,
                            "offset": offset,
                            "max_bytes": max(1024, eff_chunk),
                        },
                        timeout_seconds=30.0,
                        execution_guard=execution_guard,
                    )
                    if not chunk_reply.get("ok"):
                        return chunk_reply
                    data_b64 = str(chunk_reply.get("data_b64") or "")
                    if data_b64:
                        chunks.append(base64.b64decode(data_b64.encode("ascii"), validate=True))
                    offset = int(chunk_reply.get("next_offset") or offset)
                    if chunk_reply.get("eof"):
                        break
                bundle_bytes = b"".join(chunks)
            else:
                return {"ok": False, "error": "仓库快照响应缺少 bundle 数据"}
            return {
                "ok": True,
                "empty": False,
                "sha256": str(reply.get("sha256") or ""),
                "size_bytes": len(bundle_bytes),
                "file_count": int(reply.get("file_count") or 0),
                "bundle_bytes": bundle_bytes,
            }

    def coding_repo_restore(
        self,
        bundle_bytes: bytes,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        return self.coding_repo_extract(
            archive_name="repo_snapshot.tar.gz",
            archive_bytes=bytes(bundle_bytes or b""),
            target_subdir="repo",
            clean_target=True,
            strip_single_root=False,
            init_git_baseline=False,
            execution_guard=execution_guard,
        )

    def is_reusable(self) -> bool:
        with self._lifecycle_lock:
            return not self._closed and self._is_backend_alive()

    def detach_for_pool(self) -> None:
        """Detach per-run host callbacks/tools while keeping the container session alive."""
        with self._lifecycle_lock:
            with suppress(Exception):
                self._file_broker.close_all()
            self._stdout_callback = None
            self._approval_callback = None
            self._approval_wait_callback = None
            self._orchestration_callback = None
            self.tools = {}
            self.additional_functions = {}
            self._initialized = False

    def reconfigure_for_run(
        self,
        *,
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        with self._lifecycle_lock:
            if max_print_outputs_length is not None:
                self.max_print_outputs_length = int(max_print_outputs_length)
            if timeout_seconds is not None:
                self.timeout_seconds = timeout_seconds

    def terminate(self) -> None:
        self._closed = True
        with suppress(Exception):
            self._file_broker.close_all()
        with suppress(Exception):
            self._terminate_backend()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            if self._is_backend_alive():
                self._send_message({"kind": "close"})
        with suppress(Exception):
            self._file_broker.close_all()
        with suppress(Exception):
            self._terminate_backend()


__all__ = [
    "BaseRpcSandboxExecutor",
    "CodeOutput",
    "DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS",
    "DEFAULT_MAX_LEN_OUTPUT",
    "DEFAULT_SANDBOX_IMAGE",
    "ExecutionTimeoutError",
    "FinalAnswerException",
    "InterpreterError",
    "MAX_IPC_BYTES",
    "MAX_STATE_BYTES",
    "PythonExecutor",
    "REMOVED_LEGACY_MODES",
    "SANDBOX_PREINSTALLED_PACKAGES",
    "SandboxConfig",
    "SandboxUnavailableError",
    "load_sandbox_config",
    "pack_frame",
    "state_snapshot",
    "unpack_payload",
    "wire_value",
]
