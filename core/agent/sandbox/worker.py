"""Container-side native CPython worker for Nova Studio's unified sandbox.

Runs inside an isolated container (no network, read-only rootfs, non-root uid,
capped CPU/memory/PIDs, zero host mounts, zero host secrets). Because isolation
is enforced at the OS/container boundary, user code runs native CPython with
full stdlib and data-science libraries — no AST crippling or import allowlists.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import builtins
import importlib
import inspect
import json
import math
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
from contextlib import suppress
from types import ModuleType
from typing import Any

# Support both package import (`core.agent.sandbox.worker`) on the host and
# standalone execution (`/opt/nova_sandbox/worker.py`) inside the container.
try:
    from ..executor_transport import decode_message, encode_message
    from ..file_capabilities import FILE_OPERATION, RemoteFile
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from executor_transport import decode_message, encode_message  # noqa: E402
    from file_capabilities import FILE_OPERATION, RemoteFile  # noqa: E402

MAX_IPC_BYTES = 8 * 1024 * 1024
MAX_STATE_BYTES = 512 * 1024
MAX_SKILL_RESULT_BYTES = 128 * 1024
DEFAULT_MAX_LEN_OUTPUT = 50_000
MAX_BG_OUTPUT_BYTES = 256 * 1024
MAX_CONCURRENT_BG_JOBS = 4
MAX_RETAINED_BG_JOBS = 16
MAX_SYNC_SINGLE_BYTES = 10 * 1024 * 1024
MAX_SYNC_TOTAL_BYTES = 25 * 1024 * 1024
_SENTINEL_LAST_EXPR = "__nova_sb_last_expr__"
_LOCAL_FS_ROOTS = ("/work", "/tmp")


class _FinalAnswerSignal(BaseException):
    def __init__(self, value: Any) -> None:
        self.value = value


def _truncate_content(text: str, max_length: int) -> str:
    if max_length <= 0 or len(text) <= max_length:
        return text
    return (
        text[: max_length // 2]
        + f"\n..._This content has been truncated to stay below {max_length} characters_...\n"
        + text[-max_length // 2 :]
    )


def _safe_skill_value(value: Any) -> Any:
    """JSON-facing skill result encoder preserving bytes as explicit base64 objects."""
    if isinstance(value, (bytes, bytearray)):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_safe_skill_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _safe_skill_value(item) for key, item in value.items()}
    return str(value)


def _wire_value(value: Any, *, depth: int = 0, budget: list[int] | None = None) -> Any:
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
            result[str(key)] = _wire_value(item, depth=depth + 1, budget=budget)
        return result
    if isinstance(value, (list, tuple, set)):
        result_list: list[Any] = []
        for index, item in enumerate(value):
            if index >= 1000 or budget[0] <= 0:
                break
            result_list.append(_wire_value(item, depth=depth + 1, budget=budget))
        return result_list
    text = str(value)
    budget[0] -= len(text.encode("utf-8"))
    return text if budget[0] >= 0 else "<value truncated>"


def _state_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    budget = [MAX_STATE_BYTES]
    for key, value in state.items():
        name = str(key)
        if name.startswith("_") or callable(value) or isinstance(value, ModuleType) or budget[0] <= 0:
            continue
        snapshot[name] = _wire_value(value, budget=budget)
    return snapshot


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("sandbox protocol peer closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class _ProtocolChannel:
    """Length-prefixed JSON binary framing over dedicated stdin/stdout fds."""

    def __init__(self, in_stream: Any, out_stream: Any) -> None:
        self._in = in_stream
        self._out = out_stream
        self._write_lock = threading.Lock()

    def send(self, message: dict[str, Any]) -> None:
        payload = encode_message(message, MAX_IPC_BYTES)
        frame = struct.pack("!I", len(payload)) + payload
        with self._write_lock:
            self._out.write(frame)
            self._out.flush()

    def recv(self) -> dict[str, Any]:
        header = _read_exact(self._in, 4)
        size = struct.unpack("!I", header)[0]
        if size > MAX_IPC_BYTES:
            raise RuntimeError("sandbox IPC message exceeds limit")
        return decode_message(_read_exact(self._in, size), MAX_IPC_BYTES)

    def call(self, kind: str, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        self.send({"kind": kind, "name": name, "args": args, "kwargs": kwargs})
        while True:
            message = self.recv()
            if message.get("kind") != "response":
                continue
            if message.get("ok"):
                return message.get("value")
            raise RuntimeError(str(message.get("error") or "parent capability call failed"))


class _StreamingLogWriter:
    """Thread-safe stdout/stderr capture streaming live chunks back to the host."""

    encoding = "utf-8"

    def __init__(self, channel: _ProtocolChannel, max_chars: int = DEFAULT_MAX_LEN_OUTPUT) -> None:
        self._channel = channel
        self._max_chars = max_chars
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._length = 0
        self._streamed = 0

    def write(self, data: Any) -> int:
        text = str(data or "")
        if not text:
            return 0
        emit = ""
        with self._lock:
            self._chunks.append(text)
            self._length += len(text)
            if self._streamed < 16_000:
                emit = text[: 16_000 - self._streamed]
                self._streamed += len(emit)
        if emit:
            with suppress(Exception):
                self._channel.send({"kind": "stdout_chunk", "text": emit})
        return len(text)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False

    def getvalue(self) -> str:
        with self._lock:
            return _truncate_content("".join(self._chunks), self._max_chars)


class _FdCapturePump:
    """Background reader capturing native C-level & subprocess output from fd 1/2."""

    def __init__(self, read_fd: int) -> None:
        self._read_fd = read_fd
        self._lock = threading.Lock()
        self._writer: _StreamingLogWriter | None = None
        self._drain_marker: bytes | None = None
        self._drain_event = threading.Event()
        self._buf = bytearray()
        self._thread = threading.Thread(target=self._run, daemon=True, name="FdCapturePump")
        self._thread.start()

    def attach(self, writer: _StreamingLogWriter) -> None:
        with self._lock:
            self._writer = writer

    def drain_and_detach(self) -> None:
        marker = f"\x00__NOVA_FD_DRAIN_{os.urandom(8).hex()}__\x00".encode("ascii")
        with self._lock:
            if self._writer is None:
                return
            self._drain_marker = marker
            self._drain_event.clear()
        wrote = False
        with suppress(OSError):
            os.write(1, marker)
            wrote = True
        if wrote:
            self._drain_event.wait(timeout=1.0)
        with self._lock:
            if self._writer is not None and self._buf:
                leftover = bytes(self._buf)
                self._buf.clear()
                if marker in leftover:
                    leftover = leftover.replace(marker, b"")
                if leftover:
                    self._writer.write(leftover.decode("utf-8", errors="replace"))
            self._drain_marker = None
            self._writer = None

    def _run(self) -> None:
        try:
            while True:
                try:
                    chunk = os.read(self._read_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                to_emit: bytes | None = None
                notify = False
                writer: _StreamingLogWriter | None = None
                with self._lock:
                    if self._writer is None:
                        continue
                    writer = self._writer
                    self._buf.extend(chunk)
                    marker = self._drain_marker
                    if marker is not None:
                        idx = self._buf.find(marker)
                        if idx != -1:
                            to_emit = bytes(self._buf[:idx])
                            del self._buf[: idx + len(marker)]
                            self._drain_marker = None
                            notify = True
                        else:
                            # Keep trailing bytes that could be a partial marker prefix.
                            keep = len(marker) - 1
                            if len(self._buf) > keep:
                                cut = len(self._buf) - keep
                                to_emit = bytes(self._buf[:cut])
                                del self._buf[:cut]
                    else:
                        to_emit = bytes(self._buf)
                        self._buf.clear()
                if to_emit and writer is not None:
                    writer.write(to_emit.decode("utf-8", errors="replace"))
                if notify:
                    self._drain_event.set()
        finally:
            self._drain_event.set()
            with suppress(OSError):
                os.close(self._read_fd)


class RpcToolProxy:
    def __init__(self, channel: _ProtocolChannel, name: str) -> None:
        self._channel = channel
        self.name = name
        self.description = "Host-owned capability"
        self.inputs: dict[str, Any] = {}
        self.output_type = "object"

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_") and name != "__class__":
            raise AttributeError(name)
        return object.__getattribute__(self, name)

    def forward(self, *args: Any, **kwargs: Any) -> Any:
        channel = object.__getattribute__(self, "_channel")
        name = object.__getattribute__(self, "name")
        return channel.call("tool_call", name, args, kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.forward(*args, **kwargs)


class _SkillTimClientProxy:
    """Credential-free RPC proxy shim for legacy script skills expecting tim_client."""

    def __init__(self, cloud_call: Any) -> None:
        self._cloud_call = cloud_call

    def __call__(self, api_path: str = "", payload: dict | None = None, timeout: int = 15) -> Any:
        del timeout
        return self._cloud_call(api_path, payload or {}, "im")

    def invoke(self, service_name: str, command: str, payload: dict, timeout: int = 15) -> Any:
        del timeout
        return self._cloud_call(f"{service_name}/{command}", payload or {}, "im")


_SkillTimClientProxy.__name__ = "TimClient"


class _SkillCloudClientProxy:
    """Credential-free RPC proxy shim for legacy script skills expecting cloud_client."""

    def __init__(self, cloud_call: Any) -> None:
        self._cloud_call = cloud_call

    def invoke_api(self, action_or_path: str, payload: dict | None = None, service: str | None = None) -> Any:
        return self._cloud_call(action_or_path, payload or {}, service)

    @property
    def tim_client(self) -> _SkillTimClientProxy:
        return _SkillTimClientProxy(self._cloud_call)


_SkillCloudClientProxy.__name__ = "UniversalCloudClient"


class RpcFunctionProxy:
    def __init__(self, channel: _ProtocolChannel, name: str) -> None:
        self._channel = channel
        self.__name__ = name

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_") and name != "__class__":
            raise AttributeError(name)
        return object.__getattribute__(self, name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        channel = object.__getattribute__(self, "_channel")
        name = object.__getattribute__(self, "__name__")
        result = channel.call("function_call", name, args, kwargs)
        if name == "open":
            def file_operation(*values: Any) -> Any:
                return channel.call("function_call", FILE_OPERATION, values, {})

            return RemoteFile(file_operation, result)
        return result


def _is_local_sandbox_path(path: Any) -> bool:
    if not isinstance(path, (str, os.PathLike)):
        return False
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw:
        return False
    if not os.path.isabs(raw):
        return False
    real = os.path.realpath(raw)
    return any(real == root or real.startswith(root + os.sep) for root in _LOCAL_FS_ROOTS)


def _make_hybrid_open(channel: _ProtocolChannel):
    """Use native open() for container /work & /tmp paths, RPC proxy for host workspace files."""
    remote_open = RpcFunctionProxy(channel, "open")

    def _hybrid_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_local_sandbox_path(file):
            return builtins.open(file, *args, **kwargs)
        return remote_open(file, *args, **kwargs)

    return _hybrid_open


def _compile_with_last_expr(code: str):
    tree = ast.parse(code, filename="<sandbox>", mode="exec")
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last_expr = tree.body[-1]
        tree.body[-1] = ast.Assign(
            targets=[ast.Name(id=_SENTINEL_LAST_EXPR, ctx=ast.Store())],
            value=last_expr.value,
        )
        ast.fix_missing_locations(tree)
    return compile(tree, "<sandbox>", "exec")


def _strict_json_bytes(value: Any, limit: int) -> bytes:
    """Iterative bounded lossless JSON validator/encoder matching validation_runner."""
    stack: list[tuple[Any, bool]] = [(value, False)]
    active: set[int] = set()
    nodes = 0
    while stack:
        item, leaving = stack.pop()
        if leaving:
            active.remove(id(item))
            continue
        nodes += 1
        if nodes > limit:
            raise ValueError("result too large")
        kind = type(item)
        if kind is str and len(item) > limit:
            raise ValueError("result too large")
        if item is None or kind in (bool, int, str):
            continue
        if kind is float:
            if not math.isfinite(item):
                raise ValueError("non-finite float")
        elif kind in (list, dict):
            if id(item) in active:
                raise ValueError("cyclic value")
            if len(item) > limit:
                raise ValueError("result too large")
            active.add(id(item))
            stack.append((item, True))
            if kind is dict:
                if any(type(key) is not str or len(key) > limit for key in item):
                    raise ValueError("non-string key")
                stack.extend((child, False) for child in item.values())
            else:
                stack.extend((child, False) for child in item)
        else:
            raise ValueError(f"unsupported type {kind.__name__}")
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    for part in encoder.iterencode(value):
        output.extend(part.encode("utf-8"))
        if len(output) > limit:
            raise ValueError("result too large")
    return bytes(output)


class _BackgroundShellJob:
    def __init__(
        self,
        job_id: str,
        command: str,
        proc: subprocess.Popen[bytes],
    ) -> None:
        self.job_id = job_id
        self.command = command
        self.proc = proc
        self.started_at = time.monotonic()
        self.finished_at: float | None = None
        self.status = "running"
        self.exit_code: int | None = None
        self.killed = False
        self._cond = threading.Condition()
        self.done_event = threading.Event()
        self._buf = bytearray()
        self.total_bytes = 0
        self.dropped_bytes = 0
        self._reader_thread = threading.Thread(
            target=self._pump_stdout,
            daemon=True,
            name=f"SandboxBg-{job_id}",
        )
        self._reader_thread.start()

    def _pump_stdout(self) -> None:
        try:
            stream = self.proc.stdout
            if stream is not None:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    self.append_output(chunk)
        except Exception:
            pass
        finally:
            code = self.proc.wait()
            self.mark_finished(int(code))

    def append_output(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._cond:
            self._buf.extend(chunk)
            self.total_bytes += len(chunk)
            overflow = len(self._buf) - MAX_BG_OUTPUT_BYTES
            if overflow > 0:
                del self._buf[:overflow]
                self.dropped_bytes += overflow
            self._cond.notify_all()

    def mark_finished(self, exit_code: int) -> None:
        with self._cond:
            if self.finished_at is None:
                self.finished_at = time.monotonic()
            self.exit_code = int(exit_code)
            if self.killed:
                self.status = "killed"
            elif exit_code == 0:
                self.status = "completed"
            else:
                self.status = "failed"
            self.done_event.set()
            self._cond.notify_all()

    def read_output(self, offset: int = 0) -> tuple[str, int, bool]:
        req_offset = max(0, int(offset or 0))
        with self._cond:
            truncated = req_offset < self.dropped_bytes
            start_abs = max(req_offset, self.dropped_bytes)
            rel_start = start_abs - self.dropped_bytes
            raw = bytes(self._buf[rel_start:]) if rel_start < len(self._buf) else b""
            return raw.decode("utf-8", errors="replace"), self.total_bytes, truncated

    def wait_for_change(self, offset: int, wait_seconds: float) -> None:
        req_offset = max(0, int(offset or 0))
        timeout = max(0.0, min(float(wait_seconds or 0.0), 30.0))
        if timeout <= 0:
            return
        deadline = time.monotonic() + timeout
        with self._cond:
            while self.total_bytes <= req_offset and not self.done_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=min(0.25, remaining))

    def terminate_group(self, grace_seconds: float = 1.5) -> None:
        with self._cond:
            self.killed = True
        if self.proc.poll() is None:
            with suppress(OSError, ProcessLookupError):
                pgid = os.getpgid(self.proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            deadline = time.monotonic() + max(0.1, float(grace_seconds))
            while self.proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if self.proc.poll() is None:
                with suppress(OSError, ProcessLookupError):
                    pgid = os.getpgid(self.proc.pid)
                    os.killpg(pgid, signal.SIGKILL)
                with suppress(OSError, ProcessLookupError):
                    self.proc.kill()
        with suppress(Exception):
            self.proc.wait(timeout=1.0)
        self._reader_thread.join(timeout=1.0)
        if not self.done_event.is_set():
            code = self.proc.poll()
            self.mark_finished(-signal.SIGKILL if code is None else int(code))

    def duration_ms(self) -> int:
        with self._cond:
            end = self.finished_at if self.finished_at is not None else time.monotonic()
            return max(0, int((end - self.started_at) * 1000))

    def summary(self) -> dict[str, Any]:
        with self._cond:
            end = self.finished_at if self.finished_at is not None else time.monotonic()
            return {
                "job_id": self.job_id,
                "command": self.command[:240],
                "status": self.status,
                "exit_code": self.exit_code,
                "duration_ms": max(0, int((end - self.started_at) * 1000)),
                "output_bytes": self.total_bytes,
                "pid": self.proc.pid,
            }


class _SandboxSession:
    def __init__(self, channel: _ProtocolChannel, *, fd_pump: _FdCapturePump | None = None) -> None:
        self._channel = channel
        self._fd_pump = fd_pump
        self.state: dict[str, Any] = {}
        self.tools: dict[str, Any] = {}
        self.functions: dict[str, Any] = {}
        self.max_logs = DEFAULT_MAX_LEN_OUTPUT
        self._work_dir = os.environ.get("NOVA_STUDIO_SANDBOX_WORK_DIR") or "/work"
        self._bg_lock = threading.RLock()
        self._bg_jobs: dict[str, _BackgroundShellJob] = {}

    def configure(self, message: dict[str, Any]) -> None:
        tool_names = [str(name) for name in message.get("tool_names", [])]
        function_names = [str(name) for name in message.get("function_names", [])]
        self.tools = {name: RpcToolProxy(self._channel, name) for name in tool_names}
        self.functions = {}
        for name in function_names:
            if name == "open":
                self.functions[name] = _make_hybrid_open(self._channel)
            else:
                self.functions[name] = RpcFunctionProxy(self._channel, name)
        self.max_logs = int(message.get("max_print_outputs_length") or DEFAULT_MAX_LEN_OUTPUT)
        incoming_state = message.get("state")
        if isinstance(incoming_state, dict):
            self.state.update(incoming_state)

    def _build_globals(self) -> tuple[dict[str, Any], set[str]]:
        exec_globals: dict[str, Any] = {"__name__": "__main__"}
        exec_globals.update(self.state)
        injected_keys: set[str] = set()
        for name, proxy in self.functions.items():
            exec_globals[name] = proxy
            injected_keys.add(name)
        for name, tool in self.tools.items():
            if name == "final_answer":
                raw_tool = tool

                def _final_answer(*args: Any, _tool: Any = raw_tool, **kwargs: Any) -> Any:
                    try:
                        val = _tool(*args, **kwargs)
                    except Exception:
                        val = args[0] if len(args) == 1 and not kwargs else (kwargs or args)
                    raise _FinalAnswerSignal(val)

                exec_globals[name] = _final_answer
            else:
                exec_globals[name] = tool
            injected_keys.add(name)
        if "final_answer" not in exec_globals:
            def _default_final_answer(answer: Any = None) -> Any:
                raise _FinalAnswerSignal(answer)

            exec_globals["final_answer"] = _default_final_answer
            injected_keys.add("final_answer")
        return exec_globals, injected_keys

    def run_code(self, code: str) -> dict[str, Any]:
        writer = _StreamingLogWriter(self._channel, self.max_logs)
        try:
            compiled = _compile_with_last_expr(code)
        except SyntaxError as exc:
            return {
                "kind": "error",
                "error_type": "InterpreterError",
                "error": f"Code parsing failed on line {exc.lineno} due to: {type(exc).__name__}: {exc}",
                "logs": "",
                "state": _state_snapshot(self.state),
            }

        exec_globals, injected_keys = self._build_globals()
        prior_user_keys = {k for k in self.state if not k.startswith("_") and k not in injected_keys}
        prev_out, prev_err = sys.stdout, sys.stderr
        sys.stdout = writer  # type: ignore[assignment]
        sys.stderr = writer  # type: ignore[assignment]
        if self._fd_pump is not None:
            self._fd_pump.attach(writer)
        output: Any = None
        is_final = False
        error_text: str | None = None
        try:
            exec(compiled, exec_globals, exec_globals)  # noqa: S102 - isolated container worker
            output = exec_globals.pop(_SENTINEL_LAST_EXPR, None)
        except _FinalAnswerSignal as sig:
            output = sig.value
            is_final = True
        except BaseException as exc:
            tb = traceback.format_exc()
            error_text = f"{type(exc).__name__}: {exc}\n{tb.rstrip()}" if isinstance(exc, Exception) else f"{type(exc).__name__}: {exc}"
        finally:
            sys.stdout = prev_out
            sys.stderr = prev_err
            if self._fd_pump is not None:
                self._fd_pump.drain_and_detach()
            for key in prior_user_keys:
                if key not in exec_globals:
                    self.state.pop(key, None)
            for key, val in exec_globals.items():
                if key == _SENTINEL_LAST_EXPR or key == "__builtins__" or key == "__name__":
                    continue
                if key in injected_keys and val is not None:
                    if key in self.functions and val is self.functions[key]:
                        continue
                    if key in self.tools and val is self.tools[key]:
                        continue
                    if key == "final_answer" and callable(val) and getattr(val, "__name__", "") in {"_final_answer", "_default_final_answer"}:
                        continue
                self.state[key] = val

        logs = writer.getvalue()
        snap = _state_snapshot(self.state)
        if error_text is not None:
            return {
                "kind": "error",
                "error_type": "InterpreterError",
                "error": error_text,
                "logs": logs,
                "state": snap,
            }
        return {
            "kind": "result",
            "output": _wire_value(output),
            "logs": logs,
            "is_final_answer": is_final,
            "state": snap,
        }

    def run_skill(self, code: str, args: dict[str, Any], *, strict_json_result: bool) -> dict[str, Any]:
        writer = _StreamingLogWriter(self._channel, self.max_logs)
        namespace: dict[str, Any] = {
            "__name__": "__main__",
            "args": dict(args or {}),
            "kwargs": dict(args or {}),
            "result": None,
        }
        namespace.update(self.state)
        for name, proxy in self.functions.items():
            namespace[name] = proxy
        for name, tool in self.tools.items():
            namespace[name] = tool
        injectable_names = set(self.functions) | set(self.tools) | set(self.state)
        if "cloud_call" in self.functions:
            cloud_proxy = self.functions["cloud_call"]
            namespace["tim_client"] = _SkillTimClientProxy(cloud_proxy)
            namespace["cloud_client"] = _SkillCloudClientProxy(cloud_proxy)
            injectable_names.update({"tim_client", "cloud_client"})

        prev_out, prev_err = sys.stdout, sys.stderr
        sys.stdout = writer  # type: ignore[assignment]
        sys.stderr = writer  # type: ignore[assignment]
        if self._fd_pump is not None:
            self._fd_pump.attach(writer)
        try:
            compiled = compile(code, "<skill>", "exec")
            exec(compiled, namespace, namespace)  # noqa: S102 - isolated container worker
            execute = namespace.get("execute")
            if callable(execute):
                sig = inspect.signature(execute)
                params = list(sig.parameters.values())
                positional: list[Any] = []
                keyword: dict[str, Any] = dict(args or {})
                accepts_var_kw = False
                for p in params:
                    if p.kind == inspect.Parameter.VAR_KEYWORD:
                        accepts_var_kw = True
                        continue
                    if p.kind == inspect.Parameter.VAR_POSITIONAL:
                        continue
                    if p.name in keyword:
                        val = keyword.pop(p.name)
                    elif p.name == "client" and "cloud_client" in injectable_names:
                        val = namespace["cloud_client"]
                    elif p.name in namespace and not p.name.startswith("_") and p.name in injectable_names:
                        val = namespace[p.name]
                    elif p.default is not inspect.Parameter.empty:
                        continue
                    else:
                        continue
                    if p.kind == inspect.Parameter.POSITIONAL_ONLY:
                        positional.append(val)
                    else:
                        keyword[p.name] = val
                if accepts_var_kw:
                    for k, v in (args or {}).items():
                        keyword.setdefault(k, v)
                try:
                    sig.bind(*positional, **keyword)
                except TypeError as exc:
                    return {
                        "kind": "skill_result",
                        "ok": False,
                        "error_code": "invalid_arguments",
                        "error": str(exc),
                        "logs": writer.getvalue(),
                    }
                value = execute(*positional, **keyword)
                if inspect.isawaitable(value):
                    value = asyncio.run(value)
            else:
                value = namespace.get("result")

            if strict_json_result:
                try:
                    payload = _strict_json_bytes(value, MAX_SKILL_RESULT_BYTES)
                except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError, MemoryError) as exc:
                    return {
                        "kind": "skill_result",
                        "ok": False,
                        "error_code": "unsupported_result",
                        "error": str(exc),
                        "logs": writer.getvalue(),
                    }
                return {
                    "kind": "skill_result",
                    "ok": True,
                    "value_json": payload.decode("utf-8"),
                    "logs": writer.getvalue(),
                }

            return {
                "kind": "skill_result",
                "ok": True,
                "value": _safe_skill_value(value),
                "logs": writer.getvalue(),
            }
        except BaseException as exc:
            if self._fd_pump is not None:
                self._fd_pump.drain_and_detach()
            return {
                "kind": "skill_result",
                "ok": False,
                "error_code": "runtime_error",
                "error": f"{type(exc).__name__}: {exc}",
                "logs": writer.getvalue(),
            }
        finally:
            sys.stdout = prev_out
            sys.stderr = prev_err
            if self._fd_pump is not None:
                self._fd_pump.drain_and_detach()


    def _prepare_work_dir(self) -> tuple[str, str]:
        work_dir = str(getattr(self, "_work_dir", "/work") or "/work")
        os.makedirs(work_dir, exist_ok=True)
        return work_dir, os.path.realpath(work_dir)

    def _shell_env(self, work_dir: str) -> dict[str, str]:
        return {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": work_dir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": os.environ.get("TZ", "Asia/Shanghai"),
        }

    def _sync_files_into_inputs(
        self,
        sync_files: list[dict[str, str]] | None,
        real_work: str,
    ) -> tuple[str | None, str | None]:
        inputs_dir = os.path.join(real_work, "inputs")
        if not sync_files:
            return None, None
        os.makedirs(inputs_dir, exist_ok=True)
        real_inputs = os.path.realpath(inputs_dir)
        total_bytes = 0
        for item in sync_files:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name") or "").strip()
            if (
                not raw_name
                or raw_name in {".", ".."}
                or "/" in raw_name
                or "\\" in raw_name
                or "\x00" in raw_name
                or os.path.basename(raw_name) != raw_name
            ):
                return None, f"非法同步文件名: {raw_name}"
            raw_b64 = str(item.get("content_b64") or "")
            try:
                data = base64.b64decode(raw_b64.encode("ascii"), validate=True)
            except Exception as exc:
                return None, f"同步文件 {raw_name} Base64 解码失败: {exc}"
            if len(data) > MAX_SYNC_SINGLE_BYTES:
                return None, f"同步文件 {raw_name} 超过 10 MiB 限制"
            total_bytes += len(data)
            if total_bytes > MAX_SYNC_TOTAL_BYTES:
                return None, "单次同步文件总大小超过 25 MiB 限制"
            dest = os.path.realpath(os.path.join(real_inputs, raw_name))
            if os.path.commonpath([real_inputs, dest]) != real_inputs:
                return None, f"非法同步目标路径: {raw_name}"
            with open(dest, "wb") as fh:
                fh.write(data)
        return real_inputs, None

    def _export_files_from_work(
        self,
        export_files: list[str] | None,
        real_work: str,
    ) -> list[dict[str, Any]]:
        if not export_files:
            return []
        exported_files: list[dict[str, Any]] = []
        exp_total = 0
        for raw_rel in export_files[:20]:
            rel = str(raw_rel or "").strip().lstrip("/")
            if not rel or "\x00" in rel or ".." in rel.replace("\\", "/").split("/"):
                continue
            candidate = os.path.realpath(os.path.join(real_work, rel))
            if os.path.commonpath([real_work, candidate]) != real_work or not os.path.isfile(candidate):
                continue
            size = os.path.getsize(candidate)
            if size <= 0 or size > MAX_SYNC_SINGLE_BYTES:
                continue
            exp_total += size
            if exp_total > MAX_SYNC_TOTAL_BYTES:
                break
            with open(candidate, "rb") as fh:
                content = fh.read()
            exported_files.append(
                {
                    "name": os.path.basename(candidate),
                    "rel_path": os.path.relpath(candidate, real_work),
                    "content_b64": base64.b64encode(content).decode("ascii"),
                    "size": size,
                }
            )
        return exported_files

    def run_shell(
        self,
        command: str,
        *,
        timeout_seconds: float = 15.0,
        sync_files: list[dict[str, str]] | None = None,
        export_files: list[str] | None = None,
    ) -> dict[str, Any]:
        cmd = str(command or "").strip()
        if not cmd:
            return {
                "kind": "shell_result",
                "ok": False,
                "exit_code": 2,
                "output": "",
                "error": "Shell 命令不能为空",
                "duration_ms": 0,
                "cwd": getattr(self, "_work_dir", "/work"),
                "work_files": [],
            }

        work_dir, real_work = self._prepare_work_dir()
        _inputs_dir, sync_err = self._sync_files_into_inputs(sync_files, real_work)
        if sync_err:
            return {
                "kind": "shell_result",
                "ok": False,
                "exit_code": 1,
                "output": "",
                "error": sync_err,
                "duration_ms": 0,
                "cwd": work_dir,
                "work_files": [],
            }

        safe_timeout = max(1.0, min(float(timeout_seconds or 15.0), 60.0))
        env = self._shell_env(work_dir)
        started = time.monotonic()
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", cmd],
                cwd=real_work,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=safe_timeout,
                env=env,
                check=False,
            )
            duration_ms = int((time.monotonic() - started) * 1000)
            raw_out = (proc.stdout or b"").decode("utf-8", errors="replace")
            output = _truncate_content(raw_out, min(self.max_logs, DEFAULT_MAX_LEN_OUTPUT))
            work_files = _list_shallow_work_files(real_work, limit=50)
            exported_files = self._export_files_from_work(export_files, real_work)
            reply_out: dict[str, Any] = {
                "kind": "shell_result",
                "ok": proc.returncode == 0,
                "exit_code": int(proc.returncode),
                "output": output,
                "duration_ms": duration_ms,
                "cwd": work_dir,
                "work_files": work_files,
            }
            if exported_files:
                reply_out["exported_files"] = exported_files
            return reply_out
        except subprocess.TimeoutExpired as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            partial = exc.stdout or b""
            if isinstance(partial, str):
                partial_text = partial
            else:
                partial_text = partial.decode("utf-8", errors="replace")
            return {
                "kind": "shell_result",
                "ok": False,
                "exit_code": -1,
                "output": _truncate_content(partial_text, min(self.max_logs, DEFAULT_MAX_LEN_OUTPUT)),
                "error": f"Shell 命令执行超时（>{safe_timeout:.1f}s）",
                "duration_ms": duration_ms,
                "cwd": work_dir,
                "work_files": _list_shallow_work_files(real_work, limit=50),
            }
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            return {
                "kind": "shell_result",
                "ok": False,
                "exit_code": -1,
                "output": "",
                "error": f"{type(exc).__name__}: {exc}",
                "duration_ms": duration_ms,
                "cwd": work_dir,
                "work_files": _list_shallow_work_files(real_work, limit=50),
            }

    def start_bg_shell(
        self,
        command: str,
        *,
        sync_files: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        cmd = str(command or "").strip()
        work_dir, real_work = self._prepare_work_dir()
        if not cmd:
            return {
                "kind": "shell_bg_result",
                "ok": False,
                "action": "start_bg",
                "error": "后台 Shell 命令不能为空",
                "cwd": work_dir,
            }
        with self._bg_lock:
            running_count = sum(1 for j in self._bg_jobs.values() if j.status == "running")
            if running_count >= MAX_CONCURRENT_BG_JOBS:
                return {
                    "kind": "shell_bg_result",
                    "ok": False,
                    "action": "start_bg",
                    "error": f"当前会话并发后台 Shell 任务已达上限（{MAX_CONCURRENT_BG_JOBS} 个），请先停止或等待已有任务完成",
                    "cwd": work_dir,
                }
            # Evict oldest finished jobs if retained count is full.
            if len(self._bg_jobs) >= MAX_RETAINED_BG_JOBS:
                finished_keys = [
                    k for k, j in self._bg_jobs.items() if j.status != "running"
                ]
                while len(self._bg_jobs) >= MAX_RETAINED_BG_JOBS and finished_keys:
                    self._bg_jobs.pop(finished_keys.pop(0), None)

        _inputs_dir, sync_err = self._sync_files_into_inputs(sync_files, real_work)
        if sync_err:
            return {
                "kind": "shell_bg_result",
                "ok": False,
                "action": "start_bg",
                "error": sync_err,
                "cwd": work_dir,
            }
        try:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", cmd],
                cwd=real_work,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=self._shell_env(work_dir),
            )
        except Exception as exc:
            return {
                "kind": "shell_bg_result",
                "ok": False,
                "action": "start_bg",
                "error": f"启动后台 Shell 失败: {type(exc).__name__}: {exc}",
                "cwd": work_dir,
            }
        job_id = f"bg_{uuid.uuid4().hex[:12]}"
        job = _BackgroundShellJob(job_id, cmd, proc)
        with self._bg_lock:
            self._bg_jobs[job_id] = job
            running_bg_jobs = sum(1 for j in self._bg_jobs.values() if j.status == "running")
        return {
            "kind": "shell_bg_result",
            "ok": True,
            "action": "start_bg",
            "job_id": job_id,
            "status": "running",
            "running_bg_jobs": running_bg_jobs,
            "pid": proc.pid,
            "cwd": work_dir,
            "work_files": _list_shallow_work_files(real_work, limit=50),
        }

    def poll_bg_shell(
        self,
        job_id: str,
        *,
        offset: int = 0,
        wait_seconds: float = 0.0,
        export_files: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_id = str(job_id or "").strip()
        work_dir, real_work = self._prepare_work_dir()
        with self._bg_lock:
            job = self._bg_jobs.get(clean_id)
        if job is None:
            return {
                "kind": "shell_bg_result",
                "ok": False,
                "action": "poll_bg",
                "job_id": clean_id,
                "error": f"未找到后台 Shell 任务: {clean_id}",
                "cwd": work_dir,
            }
        if wait_seconds and wait_seconds > 0:
            job.wait_for_change(offset, wait_seconds)
        output, next_offset, truncated = job.read_output(offset)
        summary = job.summary()
        with self._bg_lock:
            running_bg_jobs = sum(
                1 for j in self._bg_jobs.values() if j.summary()["status"] == "running"
            )
        reply: dict[str, Any] = {
            "kind": "shell_bg_result",
            "ok": True,
            "action": "poll_bg",
            "job_id": clean_id,
            "status": summary["status"],
            "running_bg_jobs": running_bg_jobs,
            "exit_code": summary["exit_code"],
            "duration_ms": summary["duration_ms"],
            "output": output,
            "next_offset": next_offset,
            "truncated": truncated,
            "cwd": work_dir,
            "work_files": _list_shallow_work_files(real_work, limit=50),
        }
        exported_files = self._export_files_from_work(export_files, real_work)
        if exported_files:
            reply["exported_files"] = exported_files
        return reply

    def stop_bg_shell(self, job_id: str) -> dict[str, Any]:
        clean_id = str(job_id or "").strip()
        work_dir, real_work = self._prepare_work_dir()
        with self._bg_lock:
            job = self._bg_jobs.get(clean_id)
        if job is None:
            return {
                "kind": "shell_bg_result",
                "ok": False,
                "action": "stop_bg",
                "job_id": clean_id,
                "error": f"未找到后台 Shell 任务: {clean_id}",
                "cwd": work_dir,
            }
        job.terminate_group()
        output, next_offset, truncated = job.read_output(max(0, job.total_bytes - 4096))
        summary = job.summary()
        with self._bg_lock:
            running_bg_jobs = sum(
                1 for j in self._bg_jobs.values() if j.summary()["status"] == "running"
            )
        return {
            "kind": "shell_bg_result",
            "ok": True,
            "action": "stop_bg",
            "job_id": clean_id,
            "status": summary["status"],
            "running_bg_jobs": running_bg_jobs,
            "exit_code": summary["exit_code"],
            "duration_ms": summary["duration_ms"],
            "output": output,
            "next_offset": next_offset,
            "truncated": truncated,
            "cwd": work_dir,
            "work_files": _list_shallow_work_files(real_work, limit=50),
        }

    def list_bg_shells(self) -> dict[str, Any]:
        with self._bg_lock:
            jobs = [j.summary() for j in self._bg_jobs.values()]
        running_bg_jobs = sum(1 for j in jobs if j["status"] == "running")
        return {
            "kind": "shell_bg_result",
            "ok": True,
            "action": "list_bg",
            "running_bg_jobs": running_bg_jobs,
            "jobs": jobs,
        }

    def close_all_bg_shells(self) -> None:
        with self._bg_lock:
            jobs = list(self._bg_jobs.values())
        for job in jobs:
            if job.status == "running":
                with suppress(Exception):
                    job.terminate_group(grace_seconds=0.8)


def _list_shallow_work_files(work_dir: str, *, limit: int = 50) -> list[str]:
    entries: list[str] = []
    try:
        for name in sorted(os.listdir(work_dir)):
            if len(entries) >= limit:
                break
            full = os.path.join(work_dir, name)
            if os.path.isdir(full):
                entries.append(f"{name}/")
                try:
                    for sub in sorted(os.listdir(full)):
                        if len(entries) >= limit:
                            break
                        entries.append(f"{name}/{sub}")
                except OSError:
                    continue
            else:
                entries.append(name)
    except OSError:
        return entries
    return entries


_PREIMPORT_NAME_RE = re.compile(r"^[A-Za-z0-9_.]+$")


def _preimport_configured_modules() -> None:
    raw = os.environ.get("NOVA_STUDIO_SANDBOX_PREIMPORT", "")
    if not raw:
        return
    for part in raw.split(","):
        mod = part.strip()
        if not mod or not _PREIMPORT_NAME_RE.fullmatch(mod):
            continue
        with suppress(Exception):
            importlib.import_module(mod)


def main() -> None:
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    os.set_inheritable(proto_in_fd, False)
    os.set_inheritable(proto_out_fd, False)

    cap_read_fd, cap_write_fd = os.pipe()
    os.set_inheritable(cap_read_fd, False)
    devnull_fd = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull_fd, 0)
        os.dup2(cap_write_fd, 1)
        os.dup2(cap_write_fd, 2)
    finally:
        os.close(devnull_fd)
        os.close(cap_write_fd)

    fd_pump = _FdCapturePump(cap_read_fd)
    in_stream = os.fdopen(proto_in_fd, "rb", buffering=0)
    out_stream = os.fdopen(proto_out_fd, "wb", buffering=0)
    channel = _ProtocolChannel(in_stream, out_stream)
    session = _SandboxSession(channel, fd_pump=fd_pump)
    try:
        _preimport_configured_modules()
        channel.send({"kind": "ready"})
        while True:
            message = channel.recv()
            kind = message.get("kind")
            if kind == "close":
                return
            if kind == "init":
                session.configure(message)
                channel.send({"kind": "initialized"})
                continue
            if kind == "variables":
                variables = message.get("variables")
                if isinstance(variables, dict):
                    session.state.update(variables)
                continue
            if kind == "execute":
                reply = session.run_code(str(message.get("code") or ""))
                channel.send(reply)
                continue
            if kind == "execute_skill":
                raw_args_json = message.get("args_json")
                if isinstance(raw_args_json, str):
                    parsed_args = json.loads(raw_args_json)
                    if not isinstance(parsed_args, dict):
                        raise ValueError("args_json must decode to an object")
                else:
                    parsed_args = dict(message.get("args") or {})
                reply = session.run_skill(
                    str(message.get("code") or ""),
                    parsed_args,
                    strict_json_result=bool(message.get("strict_json_result")),
                )
                channel.send(reply)
                continue
            if kind == "execute_shell":
                reply = session.run_shell(
                    str(message.get("command") or ""),
                    timeout_seconds=float(message.get("timeout_seconds") or 15.0),
                    sync_files=list(message.get("sync_files") or []) or None,
                    export_files=list(message.get("export_files") or []) or None,
                )
                channel.send(reply)
                continue
            if kind == "shell_bg_start":
                reply = session.start_bg_shell(
                    str(message.get("command") or ""),
                    sync_files=list(message.get("sync_files") or []) or None,
                )
                channel.send(reply)
                continue
            if kind == "shell_bg_poll":
                reply = session.poll_bg_shell(
                    str(message.get("job_id") or ""),
                    offset=int(message.get("offset") or 0),
                    wait_seconds=float(message.get("wait_seconds") or 0.0),
                    export_files=list(message.get("export_files") or []) or None,
                )
                channel.send(reply)
                continue
            if kind == "shell_bg_stop":
                reply = session.stop_bg_shell(str(message.get("job_id") or ""))
                channel.send(reply)
                continue
            if kind == "shell_bg_list":
                channel.send(session.list_bg_shells())
                continue
    except EOFError:
        return
    finally:
        with suppress(Exception):
            session.close_all_bg_shells()
        with suppress(Exception):
            in_stream.close()
        with suppress(Exception):
            out_stream.close()


if __name__ == "__main__":
    main()
