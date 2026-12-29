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
import difflib
import fnmatch
import gzip
import hashlib
import importlib
import inspect
import json
import math
import os
import posixpath
import re
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import uuid
import zipfile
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
DEFAULT_CODING_SUBDIR = "repo"
MAX_CODING_READ_BYTES = 5 * 1024 * 1024
MAX_CODING_WRITE_BYTES = 2 * 1024 * 1024
MAX_CODING_DIFF_PATCH_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_FILES = 5_000
MAX_ARCHIVE_SINGLE_FILE_BYTES = 10 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_STAGED_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_REPO_SNAPSHOT_FILES = 5_000
MAX_REPO_SNAPSHOT_RAW_BYTES = 50 * 1024 * 1024
MAX_REPO_SNAPSHOT_ARCHIVE_BYTES = 15 * 1024 * 1024
_REPO_SNAPSHOT_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        "target",
        ".nova-shadow-git",
    }
)
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_CODING_TOP_AREAS = frozenset({"repo", "notes", "drafts", "scripts", "outputs", "inputs"})
_CODING_SKIP_DIRS = frozenset(
    {
        ".git",
        ".nova-shadow-git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        "target",
    }
)
_SENTINEL_LAST_EXPR = "__nova_sb_last_expr__"
_LOCAL_FS_ROOTS = ("/work", "/tmp")


def _is_binary_bytes(data: bytes) -> bool:
    return b"\x00" in data[:8192]


class _BytesReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        if size is None or size < 0:
            out = self._data[self._pos :]
            self._pos = len(self._data)
            return out
        out = self._data[self._pos : self._pos + size]
        self._pos += len(out)
        return out


def _atomic_write_bytes(target: str, data: bytes) -> None:
    parent = os.path.dirname(target) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".nova_tmp_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def _resolve_coding_path(
    real_work: str,
    raw_path: str | None,
    *,
    default_subdir: str = DEFAULT_CODING_SUBDIR,
    for_write: bool = False,
) -> tuple[str, str]:
    text = str(raw_path if raw_path is not None else "").replace("\\", "/").strip()
    if "\x00" in text:
        raise ValueError("非法路径：包含空字节")

    if not text or text == ".":
        norm_rel = default_subdir
    elif text.startswith("/"):
        if text == "/work" or text == "/work/":
            norm_rel = ""
        elif text.startswith("/work/"):
            inner = text[len("/work/") :]
            parts = [p for p in inner.split("/") if p and p != "."]
            if any(p == ".." for p in parts):
                raise ValueError("非法路径：禁止目录穿越")
            norm_rel = "/".join(parts)
        else:
            raise ValueError(f"非法绝对路径：仅允许访问 /work 内的文件（收到: {raw_path}）")
    else:
        parts = [p for p in text.split("/") if p and p != "."]
        if any(p == ".." for p in parts):
            raise ValueError("非法路径：禁止目录穿越")
        if not parts:
            norm_rel = default_subdir
        elif parts[0] in _CODING_TOP_AREAS or not default_subdir:
            norm_rel = "/".join(parts)
        else:
            norm_rel = f"{default_subdir}/{'/'.join(parts)}"

    rel_parts = [p for p in norm_rel.split("/") if p]
    if for_write:
        if not rel_parts:
            raise ValueError("禁止直接覆写 /work 根目录")
        if rel_parts[0] == "inputs":
            raise ValueError("inputs/ 为只读输入目录，禁止修改")
        if ".git" in rel_parts or ".nova-shadow-git" in rel_parts:
            raise ValueError("禁止直接修改 .git 或影子仓库元数据目录")

    candidate = os.path.normpath(os.path.join(real_work, norm_rel)) if norm_rel else real_work
    if os.path.commonpath([real_work, candidate]) != real_work:
        raise ValueError("非法路径：越出 /work 目录边界")

    # Verify nearest existing ancestor does not escape /work via symlinks.
    probe = candidate
    while not os.path.lexists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    real_ancestor = os.path.realpath(probe)
    if os.path.commonpath([real_work, real_ancestor]) != real_work:
        raise ValueError("非法路径：父目录符号链接越出 /work 边界")

    if os.path.lexists(candidate):
        if os.path.islink(candidate):
            if for_write:
                raise ValueError("禁止向符号链接写入")
            real_target = os.path.realpath(candidate)
            if os.path.commonpath([real_work, real_target]) != real_work:
                raise ValueError("非法路径：符号链接指向 /work 之外")
        else:
            real_target = os.path.realpath(candidate)
            if os.path.commonpath([real_work, real_target]) != real_work:
                raise ValueError("非法路径：目标越出 /work 边界")

    rel_to_work = "" if candidate == real_work else os.path.relpath(candidate, real_work).replace(os.sep, "/")
    if rel_to_work == ".":
        rel_to_work = ""
    return candidate, rel_to_work


def _safe_archive_rel_parts(member_name: str) -> list[str] | None:
    raw = str(member_name or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        raise ValueError(f"归档包含非法路径: {member_name!r}")
    if raw.startswith("/"):
        raise ValueError(f"归档包含绝对路径，已拒绝解压: {member_name!r}")
    raw_parts = raw.split("/")
    first_non_empty = next((p for p in raw_parts if p), "")
    if ":" in first_non_empty:
        raise ValueError(f"归档包含非法驱动器前缀，已拒绝解压: {member_name!r}")
    parts: list[str] = []
    for p in raw_parts:
        if p in ("", "."):
            continue
        if p == "..":
            raise ValueError(f"归档包含目录穿越路径，已拒绝解压: {member_name!r}")
        if p == ".nova-shadow-git":
            raise ValueError("归档包含保留目录 .nova-shadow-git，已拒绝解压")
        parts.append(p)
    if not parts:
        return None
    if parts[0] == "__MACOSX":
        return None
    return parts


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
        self._staged_lock = threading.RLock()
        self._staged_uploads: dict[str, tuple[str, int]] = {}
        self._staged_downloads: dict[str, tuple[str, int]] = {}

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
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": work_dir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": os.environ.get("TZ", "Asia/Shanghai"),
        }
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
            val = os.environ.get(key)
            if val:
                env[key] = val
        return env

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

    def cleanup_staged_uploads(self) -> None:
        with self._staged_lock:
            items = list(self._staged_uploads.values()) + list(self._staged_downloads.values())
            self._staged_uploads.clear()
            self._staged_downloads.clear()
        for tmp_path, _ in items:
            with suppress(OSError):
                os.unlink(tmp_path)

    def coding_repo_snapshot(
        self,
        *,
        inline_limit_bytes: int = 3 * 1024 * 1024,
    ) -> dict[str, Any]:
        _work_dir, real_work = self._prepare_work_dir()
        repo_dir = os.path.join(real_work, DEFAULT_CODING_SUBDIR)
        if not os.path.isdir(repo_dir) or os.path.islink(repo_dir):
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "empty": True,
                "sha256": "",
                "size_bytes": 0,
                "file_count": 0,
                "bundle_b64": "",
            }
        real_repo = os.path.realpath(repo_dir)
        if os.path.commonpath([real_work, real_repo]) != real_work:
            return {"kind": "coding_fs_result", "ok": False, "error": "仓库路径越出 /work 边界"}

        entries: list[tuple[str, str, int]] = []
        total_raw = 0
        for dirpath, dirnames, filenames in os.walk(real_repo, followlinks=False):
            # Deliberately keep .git/ so snapshot restore preserves commit history & baseline diffs.
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if d not in _REPO_SNAPSHOT_SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d))
            ]
            for fname in sorted(filenames):
                fpath = os.path.join(dirpath, fname)
                if os.path.islink(fpath):
                    continue
                real_f = os.path.realpath(fpath)
                if os.path.commonpath([real_repo, real_f]) != real_repo or not os.path.isfile(real_f):
                    continue
                try:
                    size = os.path.getsize(real_f)
                except OSError:
                    continue
                if len(entries) >= MAX_REPO_SNAPSHOT_FILES:
                    return {
                        "kind": "coding_fs_result",
                        "ok": False,
                        "error": f"/work/repo 文件数量超过快照上限 ({MAX_REPO_SNAPSHOT_FILES})",
                    }
                total_raw += size
                if total_raw > MAX_REPO_SNAPSHOT_RAW_BYTES:
                    return {
                        "kind": "coding_fs_result",
                        "ok": False,
                        "error": f"/work/repo 原始体积超过快照上限 ({MAX_REPO_SNAPSHOT_RAW_BYTES} 字节)",
                    }
                rel = os.path.relpath(real_f, real_repo).replace(os.sep, "/")
                entries.append((rel, real_f, size))

        if not entries:
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "empty": True,
                "sha256": "",
                "size_bytes": 0,
                "file_count": 0,
                "bundle_b64": "",
            }

        fd, tmp_path = tempfile.mkstemp(prefix="nova_reposnap_", suffix=".tar.gz")
        os.close(fd)
        keep_tmp = False
        try:
            with open(tmp_path, "wb") as raw_fh:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh:
                    with tarfile.open(fileobj=gz_fh, mode="w|") as tf:
                        for rel, abs_path, _size in entries:
                            try:
                                with open(abs_path, "rb") as fh:
                                    data = fh.read()
                            except OSError:
                                continue
                            info = tarfile.TarInfo(name=rel)
                            info.size = len(data)
                            info.mtime = 0
                            info.uid = 0
                            info.gid = 0
                            info.uname = ""
                            info.gname = ""
                            info.mode = 0o755 if os.access(abs_path, os.X_OK) else 0o644
                            tf.addfile(info, _BytesReader(data))

            archive_size = os.path.getsize(tmp_path)
            if archive_size > MAX_REPO_SNAPSHOT_ARCHIVE_BYTES:
                return {
                    "kind": "coding_fs_result",
                    "ok": False,
                    "error": f"仓库快照压缩体积 ({archive_size} 字节) 超过上限 ({MAX_REPO_SNAPSHOT_ARCHIVE_BYTES} 字节)",
                }

            digest = hashlib.sha256()
            with open(tmp_path, "rb") as fh:
                while True:
                    buf = fh.read(65536)
                    if not buf:
                        break
                    digest.update(buf)
            sha = digest.hexdigest()

            if archive_size <= max(1024, int(inline_limit_bytes or 3 * 1024 * 1024)):
                with open(tmp_path, "rb") as fh:
                    bundle = fh.read()
                return {
                    "kind": "coding_fs_result",
                    "ok": True,
                    "empty": False,
                    "sha256": sha,
                    "size_bytes": archive_size,
                    "file_count": len(entries),
                    "bundle_b64": base64.b64encode(bundle).decode("ascii"),
                }

            download_id = f"dl_{uuid.uuid4().hex[:16]}"
            with self._staged_lock:
                self._staged_downloads[download_id] = (tmp_path, archive_size)
            keep_tmp = True
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "empty": False,
                "sha256": sha,
                "size_bytes": archive_size,
                "file_count": len(entries),
                "download_id": download_id,
            }
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"打包仓库快照失败: {exc}"}
        finally:
            if not keep_tmp:
                with suppress(OSError):
                    os.unlink(tmp_path)

    def coding_fetch_chunk(
        self,
        *,
        download_id: str,
        offset: int = 0,
        max_bytes: int = 2 * 1024 * 1024,
    ) -> dict[str, Any]:
        did = str(download_id or "").strip()
        if not _UPLOAD_ID_RE.fullmatch(did):
            return {"kind": "coding_fs_result", "ok": False, "error": "非法 download_id"}
        with self._staged_lock:
            entry = self._staged_downloads.get(did)
        if entry is None:
            return {"kind": "coding_fs_result", "ok": False, "error": f"未找到暂存快照: {did}"}
        tmp_path, total_size = entry
        req_offset = max(0, int(offset or 0))
        req_max = max(1, min(int(max_bytes or 2 * 1024 * 1024), 4 * 1024 * 1024))
        try:
            with open(tmp_path, "rb") as fh:
                fh.seek(req_offset)
                chunk = fh.read(req_max)
        except OSError as exc:
            with self._staged_lock:
                self._staged_downloads.pop(did, None)
            with suppress(OSError):
                os.unlink(tmp_path)
            return {"kind": "coding_fs_result", "ok": False, "error": f"读取快照分块失败: {exc}"}

        next_offset = req_offset + len(chunk)
        eof = next_offset >= total_size or not chunk
        if eof:
            with self._staged_lock:
                self._staged_downloads.pop(did, None)
            with suppress(OSError):
                os.unlink(tmp_path)
        return {
            "kind": "coding_fs_result",
            "ok": True,
            "download_id": did,
            "data_b64": base64.b64encode(chunk).decode("ascii"),
            "next_offset": next_offset,
            "total_bytes": total_size,
            "eof": eof,
        }

    # ------------------------------------------------------------------
    # Container-native Coding FS & Repository RPCs
    # ------------------------------------------------------------------
    def _git_env(self, work_dir: str) -> dict[str, str]:
        env = self._shell_env(work_dir)
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def coding_fs_list(
        self,
        *,
        path: str = "",
        glob: str | None = None,
        max_depth: int = 3,
        limit: int = 200,
        include_ignored: bool = False,
    ) -> dict[str, Any]:
        _work_dir, real_work = self._prepare_work_dir()
        raw_path = str(path or "").strip()
        is_default_repo = raw_path in {"", ".", "repo", "repo/", "/work/repo", "/work/repo/"}
        try:
            target, rel = _resolve_coding_path(real_work, raw_path, for_write=False)
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}

        if not os.path.exists(target):
            if is_default_repo:
                return {
                    "kind": "coding_fs_result",
                    "ok": True,
                    "exists": False,
                    "base": "repo",
                    "entries": [],
                    "truncated": False,
                    "total_seen": 0,
                    "hint": "当前 /work/repo 尚未初始化，可使用 sandbox_write 创建文件或 sandbox_diff(action='extract_archive', archive_file=...) 解压代码压缩包。",
                }
            return {"kind": "coding_fs_result", "ok": False, "error": f"路径不存在: {rel or raw_path}"}

        if os.path.isfile(target):
            try:
                size = os.path.getsize(target)
            except OSError:
                size = 0
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "exists": True,
                "base": rel,
                "entries": [
                    {
                        "path": rel,
                        "rel": os.path.basename(target),
                        "type": "file",
                        "size": size,
                    }
                ],
                "truncated": False,
                "total_seen": 1,
            }

        eff_depth = max(1, min(int(max_depth or 3), 8))
        eff_limit = max(1, min(int(limit or 200), 500))
        pattern = str(glob or "").strip()
        entries: list[dict[str, Any]] = []
        total_seen = 0
        truncated = False

        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            rel_from_base = os.path.relpath(dirpath, target).replace(os.sep, "/")
            if rel_from_base == ".":
                rel_from_base = ""
            cur_depth = 0 if not rel_from_base else rel_from_base.count("/") + 1

            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if not include_ignored and dname in _CODING_SKIP_DIRS:
                    continue
                dpath = os.path.join(dirpath, dname)
                if os.path.islink(dpath):
                    real_d = os.path.realpath(dpath)
                    if os.path.commonpath([real_work, real_d]) != real_work:
                        continue
                d_rel_base = f"{rel_from_base}/{dname}" if rel_from_base else dname
                d_rel_work = os.path.relpath(dpath, real_work).replace(os.sep, "/")
                if not pattern:
                    total_seen += 1
                    if len(entries) < eff_limit:
                        entries.append(
                            {
                                "path": d_rel_work,
                                "rel": f"{d_rel_base}/",
                                "type": "dir",
                                "size": 0,
                            }
                        )
                    else:
                        truncated = True
                if cur_depth + 1 < eff_depth:
                    kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if not include_ignored and fname.endswith(".pyc"):
                    continue
                fpath = os.path.join(dirpath, fname)
                if os.path.islink(fpath):
                    real_f = os.path.realpath(fpath)
                    if os.path.commonpath([real_work, real_f]) != real_work:
                        continue
                f_rel_base = f"{rel_from_base}/{fname}" if rel_from_base else fname
                if pattern and not (
                    fnmatch.fnmatch(fname, pattern)
                    or fnmatch.fnmatch(f_rel_base, pattern)
                ):
                    continue
                total_seen += 1
                if len(entries) >= eff_limit:
                    truncated = True
                    continue
                try:
                    size = os.path.getsize(fpath)
                except OSError:
                    size = 0
                f_rel_work = os.path.relpath(fpath, real_work).replace(os.sep, "/")
                entries.append(
                    {
                        "path": f_rel_work,
                        "rel": f_rel_base,
                        "type": "file",
                        "size": size,
                    }
                )

        return {
            "kind": "coding_fs_result",
            "ok": True,
            "exists": True,
            "base": rel,
            "entries": entries,
            "truncated": truncated,
            "total_seen": total_seen,
        }

    def coding_fs_read(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int = 300,
        max_chars: int = 24_000,
    ) -> dict[str, Any]:
        _work_dir, real_work = self._prepare_work_dir()
        if not str(path or "").strip():
            return {"kind": "coding_fs_result", "ok": False, "error": "文件路径不能为空"}
        try:
            target, rel = _resolve_coding_path(real_work, path, for_write=False)
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}
        if not os.path.exists(target) or not os.path.isfile(target):
            return {"kind": "coding_fs_result", "ok": False, "error": f"文件不存在: {rel}"}
        try:
            size = os.path.getsize(target)
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"无法读取文件信息: {exc}"}
        if size > MAX_CODING_READ_BYTES:
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"文件大小 ({size} 字节) 超过读取上限 ({MAX_CODING_READ_BYTES} 字节)",
            }
        try:
            with open(target, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"读取文件失败: {exc}"}
        if _is_binary_bytes(raw):
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": "文件为二进制内容，无法按文本读取",
            }
        sha = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "path": rel,
                "total_lines": 0,
                "start_line": 0,
                "end_line": 0,
                "truncated": False,
                "sha256": sha,
                "content": "",
            }
        s = max(1, int(start_line or 1))
        eff_max_lines = max(1, min(int(max_lines or 300), 1000))
        eff_max_chars = max(1000, min(int(max_chars or 24_000), 40_000))
        if s > total:
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "path": rel,
                "total_lines": total,
                "start_line": s,
                "end_line": total,
                "truncated": False,
                "sha256": sha,
                "content": "",
            }
        req_end = total if end_line is None else max(s, min(int(end_line), total))
        cap_end = min(req_end, s + eff_max_lines - 1)
        out_lines: list[str] = []
        used_chars = 0
        actual_end = s - 1
        truncated = cap_end < req_end or cap_end < total
        for lineno in range(s, cap_end + 1):
            formatted = f"{lineno:4d} | {lines[lineno - 1]}"
            add_len = len(formatted) + (1 if out_lines else 0)
            if out_lines and used_chars + add_len > eff_max_chars:
                truncated = True
                break
            out_lines.append(formatted)
            used_chars += add_len
            actual_end = lineno
        return {
            "kind": "coding_fs_result",
            "ok": True,
            "path": rel,
            "total_lines": total,
            "start_line": s,
            "end_line": max(s, actual_end),
            "truncated": truncated,
            "sha256": sha,
            "content": "\n".join(out_lines),
        }

    def coding_fs_write(
        self,
        path: str,
        content: str,
        *,
        create_dirs: bool = True,
        overwrite: bool = True,
    ) -> dict[str, Any]:
        _work_dir, real_work = self._prepare_work_dir()
        if not str(path or "").strip():
            return {"kind": "coding_fs_result", "ok": False, "error": "文件路径不能为空"}
        try:
            target, rel = _resolve_coding_path(real_work, path, for_write=True)
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}
        text = str(content if content is not None else "")
        data = text.encode("utf-8")
        if len(data) > MAX_CODING_WRITE_BYTES:
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"写入内容 ({len(data)} 字节) 超过上限 ({MAX_CODING_WRITE_BYTES} 字节)",
            }
        exists = os.path.exists(target)
        if exists and os.path.isdir(target):
            return {"kind": "coding_fs_result", "ok": False, "error": f"目标是目录而非文件: {rel}"}
        if exists and not overwrite:
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"文件已存在且 overwrite=False: {rel}",
            }
        parent = os.path.dirname(target)
        if not os.path.isdir(parent):
            if not create_dirs:
                return {"kind": "coding_fs_result", "ok": False, "error": f"父目录不存在: {os.path.dirname(rel)}"}
            os.makedirs(parent, exist_ok=True)
            real_parent = os.path.realpath(parent)
            if os.path.commonpath([real_work, real_parent]) != real_work:
                return {"kind": "coding_fs_result", "ok": False, "error": "父目录越出 /work 边界"}

        diff_text = ""
        if exists and os.path.isfile(target):
            try:
                old_size = os.path.getsize(target)
                if old_size <= MAX_CODING_WRITE_BYTES:
                    with open(target, "rb") as fh:
                        old_raw = fh.read()
                    if not _is_binary_bytes(old_raw):
                        old_lines = old_raw.decode("utf-8", errors="replace").splitlines(keepends=True)
                        new_lines = text.splitlines(keepends=True)
                        diff_lines = list(
                            difflib.unified_diff(
                                old_lines,
                                new_lines,
                                fromfile=f"a/{rel}",
                                tofile=f"b/{rel}",
                                n=3,
                            )
                        )
                        diff_text = "".join(diff_lines)
                        if len(diff_text) > 8000:
                            diff_text = diff_text[:8000] + "\n... [diff 已截断]"
            except OSError:
                diff_text = ""

        try:
            _atomic_write_bytes(target, data)
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"写入文件失败: {exc}"}

        return {
            "kind": "coding_fs_result",
            "ok": True,
            "path": rel,
            "created": not exists,
            "bytes_written": len(data),
            "lines": len(text.splitlines()),
            "sha256": hashlib.sha256(data).hexdigest(),
            "diff": diff_text,
        }

    def coding_fs_edit(
        self,
        path: str,
        old_text: str,
        new_text: str,
        *,
        replace_all: bool = False,
        expected_count: int | None = None,
    ) -> dict[str, Any]:
        _work_dir, real_work = self._prepare_work_dir()
        if not str(path or "").strip():
            return {"kind": "coding_fs_result", "ok": False, "error": "文件路径不能为空"}
        if not isinstance(old_text, str) or not old_text:
            return {"kind": "coding_fs_result", "ok": False, "error": "old_text 不能为空"}
        if old_text == new_text:
            return {"kind": "coding_fs_result", "ok": False, "error": "old_text 与 new_text 完全相同，无需修改"}
        try:
            target, rel = _resolve_coding_path(real_work, path, for_write=True)
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}
        if not os.path.exists(target) or not os.path.isfile(target):
            return {"kind": "coding_fs_result", "ok": False, "error": f"文件不存在: {rel}"}
        try:
            size = os.path.getsize(target)
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"无法读取文件信息: {exc}"}
        if size > MAX_CODING_READ_BYTES:
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"文件大小 ({size} 字节) 超过编辑上限 ({MAX_CODING_READ_BYTES} 字节)",
            }
        try:
            with open(target, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"读取文件失败: {exc}"}
        if _is_binary_bytes(raw):
            return {"kind": "coding_fs_result", "ok": False, "error": "文件为二进制内容，禁止文本编辑"}

        original = raw.decode("utf-8", errors="replace")
        count = original.count(old_text)
        if count == 0:
            hint = ""
            stripped_old = "\n".join(line.strip() for line in old_text.splitlines() if line.strip())
            if stripped_old:
                stripped_orig = "\n".join(line.strip() for line in original.splitlines())
                if stripped_old in stripped_orig:
                    hint = "（检测到忽略缩进/空白后内容存在，请核对缩进空格或换行符）"
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"在 {rel} 中未找到匹配的 old_text{hint}",
            }
        if expected_count is not None and count != int(expected_count):
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"old_text 实际匹配 {count} 处，与 expected_count={int(expected_count)} 不一致",
            }
        if not replace_all and count > 1:
            line_nums: list[int] = []
            pos = 0
            while len(line_nums) < 10:
                idx = original.find(old_text, pos)
                if idx < 0:
                    break
                line_nums.append(original.count("\n", 0, idx) + 1)
                pos = idx + max(1, len(old_text))
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"old_text 匹配了 {count} 处（不唯一，行号: {line_nums}）；请补充更多上下文行，或显式传 replace_all=true",
            }

        if replace_all:
            updated = original.replace(old_text, new_text)
            replaced_n = count
        else:
            updated = original.replace(old_text, new_text, 1)
            replaced_n = 1

        new_bytes = updated.encode("utf-8")
        if len(new_bytes) > MAX_CODING_WRITE_BYTES:
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"编辑后文件大小 ({len(new_bytes)} 字节) 超过写入上限 ({MAX_CODING_WRITE_BYTES} 字节)",
            }
        try:
            _atomic_write_bytes(target, new_bytes)
        except OSError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"写入修改失败: {exc}"}

        diff_lines = list(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=3,
            )
        )
        diff_text = "".join(diff_lines)
        diff_truncated = False
        if len(diff_text) > 12_000:
            diff_text = diff_text[:12_000] + "\n... [diff 已截断]"
            diff_truncated = True

        return {
            "kind": "coding_fs_result",
            "ok": True,
            "path": rel,
            "replacements": replaced_n,
            "total_lines": len(updated.splitlines()),
            "sha256": hashlib.sha256(new_bytes).hexdigest(),
            "diff": diff_text,
            "diff_truncated": diff_truncated,
        }

    def _run_git(self, git_bin: str, repo_dir: str, args: list[str], env: dict[str, str], timeout: float = 15.0) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [git_bin, "-c", "safe.directory=*", "-C", repo_dir, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=timeout,
            check=False,
        )

    def coding_fs_diff(
        self,
        *,
        path: str = "",
        action: str = "diff",
        stat_only: bool = False,
        max_chars: int = 24_000,
        include_untracked: bool = True,
    ) -> dict[str, Any]:
        work_dir, real_work = self._prepare_work_dir()
        eff_action = str(action or "diff").strip().lower() or "diff"
        if eff_action not in {"diff", "status", "export_patch"}:
            return {"kind": "coding_fs_result", "ok": False, "error": f"不支持的 diff action: {eff_action}"}
        try:
            target, rel = _resolve_coding_path(real_work, path, for_write=False)
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}

        if not os.path.exists(target):
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "action": eff_action,
                "is_git_repo": False,
                "files_changed": [],
                "diff": "",
                "note": "目标目录尚未初始化",
            }

        repo_probe = target if os.path.isdir(target) else os.path.dirname(target)
        git_bin = shutil.which("git")
        env = self._git_env(work_dir)
        toplevel = ""
        if git_bin:
            with suppress(Exception):
                proc = self._run_git(git_bin, repo_probe, ["rev-parse", "--show-toplevel"], env, timeout=10.0)
                if proc.returncode == 0:
                    cand = os.path.realpath(proc.stdout.decode("utf-8", errors="replace").strip())
                    if cand and os.path.commonpath([real_work, cand]) == real_work:
                        toplevel = cand

        if not git_bin or not toplevel:
            files_preview: list[str] = []
            if os.path.isdir(target):
                for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                    dirnames[:] = [d for d in sorted(dirnames) if d not in _CODING_SKIP_DIRS]
                    for fname in sorted(filenames):
                        if len(files_preview) >= 100:
                            break
                        files_preview.append(
                            os.path.relpath(os.path.join(dirpath, fname), target).replace(os.sep, "/")
                        )
                    if len(files_preview) >= 100:
                        break
            else:
                files_preview.append(os.path.basename(target))
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "action": eff_action,
                "is_git_repo": False,
                "files": files_preview,
                "files_changed": [],
                "diff": "",
                "note": "当前目录未初始化 Git 仓库；可使用 extract_archive 自动建立基线或在 sandbox_shell 中执行 git init。",
            }

        pathspec: list[str] = []
        if os.path.realpath(target) != toplevel:
            sub = os.path.relpath(os.path.realpath(target), toplevel).replace(os.sep, "/")
            if sub and sub != ".":
                pathspec = ["--", sub]

        status_proc = self._run_git(git_bin, toplevel, ["status", "--porcelain=v1", "-uall", *pathspec], env)
        staged: list[str] = []
        modified: list[str] = []
        untracked: list[str] = []
        deleted: list[str] = []
        if status_proc.returncode == 0:
            for raw_line in status_proc.stdout.decode("utf-8", errors="replace").splitlines():
                if len(raw_line) < 4:
                    continue
                xy = raw_line[:2]
                entry_path = raw_line[3:].strip()
                if " -> " in entry_path:
                    entry_path = entry_path.split(" -> ", 1)[1].strip()
                if xy == "??":
                    untracked.append(entry_path)
                    continue
                if "D" in xy:
                    deleted.append(entry_path)
                if xy[0] not in (" ", "?"):
                    staged.append(entry_path)
                if xy[1] not in (" ", "?") and "D" not in xy[1]:
                    modified.append(entry_path)

        files_changed = list(dict.fromkeys([*staged, *modified, *deleted, *untracked]))
        head_proc = self._run_git(git_bin, toplevel, ["rev-parse", "--verify", "HEAD"], env)
        has_head = head_proc.returncode == 0
        head_short = ""
        branch = ""
        if eff_action == "status":
            if has_head:
                head_short = head_proc.stdout.decode("utf-8", errors="replace").strip()[:12]
            br_proc = self._run_git(git_bin, toplevel, ["rev-parse", "--abbrev-ref", "HEAD"], env)
            if br_proc.returncode == 0:
                branch = br_proc.stdout.decode("utf-8", errors="replace").strip()
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "action": "status",
                "is_git_repo": True,
                "branch": branch,
                "head_short": head_short,
                "clean": len(files_changed) == 0,
                "staged": staged,
                "modified": modified,
                "untracked": untracked,
                "deleted": deleted,
                "files_changed": files_changed,
            }

        diff_base = ["HEAD"] if has_head else []
        stat_proc = self._run_git(git_bin, toplevel, ["diff", "--stat", *diff_base, *pathspec], env)
        stats_text = stat_proc.stdout.decode("utf-8", errors="replace").strip() if stat_proc.returncode == 0 else ""

        if stat_only and eff_action == "diff":
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "action": "diff",
                "is_git_repo": True,
                "files_changed": files_changed,
                "stats": stats_text,
                "diff": "",
                "truncated": False,
            }

        diff_proc = self._run_git(git_bin, toplevel, ["diff", *diff_base, *pathspec], env, timeout=20.0)
        parts: list[str] = []
        tracked_diff = diff_proc.stdout.decode("utf-8", errors="replace") if diff_proc.returncode == 0 else ""
        if tracked_diff:
            parts.append(tracked_diff.rstrip("\n"))

        if include_untracked and untracked:
            for u_rel in untracked[:30]:
                if ".." in u_rel.replace("\\", "/").split("/"):
                    continue
                u_abs = os.path.join(toplevel, u_rel)
                if os.path.islink(u_abs) or not os.path.isfile(u_abs):
                    continue
                real_u = os.path.realpath(u_abs)
                if os.path.commonpath([toplevel, real_u]) != toplevel:
                    continue
                try:
                    if os.path.getsize(real_u) > 256 * 1024:
                        continue
                    with open(real_u, "rb") as fh:
                        u_raw = fh.read()
                except OSError:
                    continue
                if _is_binary_bytes(u_raw):
                    continue
                u_lines = u_raw.decode("utf-8", errors="replace").splitlines()
                u_diff = "\n".join(
                    difflib.unified_diff(
                        [],
                        u_lines,
                        fromfile="/dev/null",
                        tofile=f"b/{u_rel}",
                        lineterm="",
                    )
                )
                if u_diff:
                    parts.append(u_diff)

        full_diff = "\n".join(parts)
        cap = (
            MAX_CODING_DIFF_PATCH_BYTES
            if eff_action == "export_patch"
            else max(1000, min(int(max_chars or 24_000), 40_000))
        )
        truncated = False
        if len(full_diff) > cap:
            full_diff = full_diff[:cap]
            truncated = True
        out: dict[str, Any] = {
            "kind": "coding_fs_result",
            "ok": True,
            "action": eff_action,
            "is_git_repo": True,
            "files_changed": files_changed,
            "stats": stats_text,
            "diff": full_diff,
            "truncated": truncated,
        }
        if eff_action == "export_patch":
            out["patch_text"] = full_diff
        return out

    def coding_stage_chunk(
        self,
        *,
        upload_id: str,
        chunk_index: int = 0,
        data_b64: str = "",
        eof: bool = False,
    ) -> dict[str, Any]:
        uid = str(upload_id or "").strip()
        if not _UPLOAD_ID_RE.fullmatch(uid):
            return {"kind": "coding_fs_result", "ok": False, "error": "非法 upload_id"}
        try:
            chunk = base64.b64decode(str(data_b64 or "").encode("ascii"), validate=True) if data_b64 else b""
        except Exception as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"分块 Base64 解码失败: {exc}"}

        with self._staged_lock:
            existing = self._staged_uploads.get(uid)
            if existing is None:
                if int(chunk_index or 0) != 0:
                    return {"kind": "coding_fs_result", "ok": False, "error": "上传分块起始索引错误"}
                fd, tmp_path = tempfile.mkstemp(prefix=f"nova_up_{uid}_", suffix=".bin")
                os.close(fd)
                cur_total = 0
            else:
                tmp_path, cur_total = existing
            new_total = cur_total + len(chunk)
            if new_total > MAX_STAGED_UPLOAD_BYTES:
                self._staged_uploads.pop(uid, None)
                with suppress(OSError):
                    os.unlink(tmp_path)
                return {
                    "kind": "coding_fs_result",
                    "ok": False,
                    "error": f"归档总大小超过上限 ({MAX_STAGED_UPLOAD_BYTES} 字节)",
                }
            with open(tmp_path, "ab") as fh:
                if chunk:
                    fh.write(chunk)
            self._staged_uploads[uid] = (tmp_path, new_total)
        return {
            "kind": "coding_fs_result",
            "ok": True,
            "upload_id": uid,
            "received_bytes": new_total,
            "eof": bool(eof),
        }

    def coding_repo_extract(
        self,
        *,
        archive_name: str,
        archive_b64: str = "",
        staged_upload_id: str = "",
        target_subdir: str = DEFAULT_CODING_SUBDIR,
        clean_target: bool = False,
        strip_single_root: bool = True,
        init_git_baseline: bool = True,
    ) -> dict[str, Any]:
        work_dir, real_work = self._prepare_work_dir()
        safe_name = os.path.basename(str(archive_name or "").replace("\\", "/")).strip().lower()
        if safe_name.endswith(".zip"):
            kind = "zip"
        elif safe_name.endswith((".tar.gz", ".tgz")):
            kind = "tar.gz"
        elif safe_name.endswith(".tar"):
            kind = "tar"
        else:
            return {
                "kind": "coding_fs_result",
                "ok": False,
                "error": f"不支持的归档格式: {archive_name}（仅支持 .zip / .tar.gz / .tgz / .tar）",
            }

        try:
            target_dir, rel_target = _resolve_coding_path(
                real_work,
                target_subdir or DEFAULT_CODING_SUBDIR,
                default_subdir=DEFAULT_CODING_SUBDIR,
                for_write=True,
            )
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}

        if os.path.commonpath([real_work, target_dir]) != real_work or target_dir == real_work:
            return {"kind": "coding_fs_result", "ok": False, "error": "解压目标目录非法"}

        tmp_archive_path = ""
        owns_tmp = False
        if staged_upload_id:
            uid = str(staged_upload_id).strip()
            with self._staged_lock:
                staged = self._staged_uploads.pop(uid, None)
            if staged is None:
                return {"kind": "coding_fs_result", "ok": False, "error": f"未找到已上传归档: {uid}"}
            tmp_archive_path = staged[0]
            owns_tmp = True
        else:
            try:
                raw_bytes = base64.b64decode(str(archive_b64 or "").encode("ascii"), validate=True)
            except Exception as exc:
                return {"kind": "coding_fs_result", "ok": False, "error": f"归档 Base64 解码失败: {exc}"}
            if not raw_bytes:
                return {"kind": "coding_fs_result", "ok": False, "error": "归档内容为空"}
            if len(raw_bytes) > MAX_STAGED_UPLOAD_BYTES:
                return {"kind": "coding_fs_result", "ok": False, "error": "归档文件过大"}
            fd, tmp_archive_path = tempfile.mkstemp(prefix="nova_arc_", suffix=".bin")
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
            owns_tmp = True

        try:
            # Pre-scan and validate all members before touching target_dir.
            file_entries: list[tuple[list[str], Any, int]] = []
            total_uncompressed = 0
            if kind == "zip":
                with zipfile.ZipFile(tmp_archive_path, "r") as zf:
                    infos = zf.infolist()
                    for info in infos:
                        if info.is_dir():
                            continue
                        mode = (info.external_attr >> 16) & 0o170000
                        if mode == 0o120000:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": f"归档包含符号链接，已拒绝解压: {info.filename}",
                            }
                        parts = _safe_archive_rel_parts(info.filename)
                        if not parts:
                            continue
                        if len(file_entries) >= MAX_ARCHIVE_FILES:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": f"归档文件数量超过上限 ({MAX_ARCHIVE_FILES})",
                            }
                        if info.file_size > MAX_ARCHIVE_SINGLE_FILE_BYTES:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": f"归档内单文件过大: {info.filename}",
                            }
                        total_uncompressed += info.file_size
                        if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": "归档解压后总大小超过 100 MiB 上限",
                            }
                        file_entries.append((parts, info, int(info.file_size)))

                    common_root = ""
                    if strip_single_root and file_entries and all(len(p) >= 2 for p, _, _ in file_entries):
                        roots = {p[0] for p, _, _ in file_entries}
                        if len(roots) == 1:
                            common_root = next(iter(roots))

                    if clean_target and os.path.isdir(target_dir):
                        for item in os.listdir(target_dir):
                            item_path = os.path.join(target_dir, item)
                            if os.path.islink(item_path) or os.path.isfile(item_path):
                                os.unlink(item_path)
                            elif os.path.isdir(item_path):
                                shutil.rmtree(item_path)
                    os.makedirs(target_dir, exist_ok=True)
                    real_target = os.path.realpath(target_dir)

                    extracted_count = 0
                    extracted_bytes = 0
                    for parts, info, _declared_sz in file_entries:
                        out_parts = parts[1:] if common_root else parts
                        if not out_parts:
                            continue
                        dest = os.path.normpath(os.path.join(real_target, *out_parts))
                        if os.path.commonpath([real_target, dest]) != real_target:
                            return {"kind": "coding_fs_result", "ok": False, "error": "解压路径越界"}
                        parent = os.path.dirname(dest)
                        os.makedirs(parent, exist_ok=True)
                        if os.path.commonpath([real_target, os.path.realpath(parent)]) != real_target:
                            return {"kind": "coding_fs_result", "ok": False, "error": "解压父目录越界"}
                        if os.path.islink(dest):
                            return {"kind": "coding_fs_result", "ok": False, "error": f"目标为符号链接: {'/'.join(out_parts)}"}
                        with zf.open(info, "r") as src, open(dest, "wb") as dst:
                            written = 0
                            while True:
                                buf = src.read(65536)
                                if not buf:
                                    break
                                written += len(buf)
                                if written > MAX_ARCHIVE_SINGLE_FILE_BYTES or (extracted_bytes + written) > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                                    return {"kind": "coding_fs_result", "ok": False, "error": "解压字节数超出安全上限"}
                                dst.write(buf)
                        extracted_bytes += written
                        extracted_count += 1
            else:
                mode = "r:gz" if kind == "tar.gz" else "r:"
                with tarfile.open(tmp_archive_path, mode) as tf:
                    members = tf.getmembers()
                    for member in members:
                        if member.isdir():
                            continue
                        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo() or not member.isreg():
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": f"归档包含符号链接或特殊文件，已拒绝解压: {member.name}",
                            }
                        parts = _safe_archive_rel_parts(member.name)
                        if not parts:
                            continue
                        if len(file_entries) >= MAX_ARCHIVE_FILES:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": f"归档文件数量超过上限 ({MAX_ARCHIVE_FILES})",
                            }
                        if member.size > MAX_ARCHIVE_SINGLE_FILE_BYTES:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": f"归档内单文件过大: {member.name}",
                            }
                        total_uncompressed += member.size
                        if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                            return {
                                "kind": "coding_fs_result",
                                "ok": False,
                                "error": "归档解压后总大小超过 100 MiB 上限",
                            }
                        file_entries.append((parts, member, int(member.size)))

                    common_root = ""
                    if strip_single_root and file_entries and all(len(p) >= 2 for p, _, _ in file_entries):
                        roots = {p[0] for p, _, _ in file_entries}
                        if len(roots) == 1:
                            common_root = next(iter(roots))

                    if clean_target and os.path.isdir(target_dir):
                        for item in os.listdir(target_dir):
                            item_path = os.path.join(target_dir, item)
                            if os.path.islink(item_path) or os.path.isfile(item_path):
                                os.unlink(item_path)
                            elif os.path.isdir(item_path):
                                shutil.rmtree(item_path)
                    os.makedirs(target_dir, exist_ok=True)
                    real_target = os.path.realpath(target_dir)

                    extracted_count = 0
                    extracted_bytes = 0
                    for parts, member, _declared_sz in file_entries:
                        out_parts = parts[1:] if common_root else parts
                        if not out_parts:
                            continue
                        dest = os.path.normpath(os.path.join(real_target, *out_parts))
                        if os.path.commonpath([real_target, dest]) != real_target:
                            return {"kind": "coding_fs_result", "ok": False, "error": "解压路径越界"}
                        parent = os.path.dirname(dest)
                        os.makedirs(parent, exist_ok=True)
                        if os.path.commonpath([real_target, os.path.realpath(parent)]) != real_target:
                            return {"kind": "coding_fs_result", "ok": False, "error": "解压父目录越界"}
                        if os.path.islink(dest):
                            return {"kind": "coding_fs_result", "ok": False, "error": f"目标为符号链接: {'/'.join(out_parts)}"}
                        src_fh = tf.extractfile(member)
                        if src_fh is None:
                            continue
                        with src_fh, open(dest, "wb") as dst:
                            written = 0
                            while True:
                                buf = src_fh.read(65536)
                                if not buf:
                                    break
                                written += len(buf)
                                if written > MAX_ARCHIVE_SINGLE_FILE_BYTES or (extracted_bytes + written) > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                                    return {"kind": "coding_fs_result", "ok": False, "error": "解压字节数超出安全上限"}
                                dst.write(buf)
                        extracted_bytes += written
                        extracted_count += 1

            git_baseline_initialized = False
            git_bin = shutil.which("git")
            if (
                init_git_baseline
                and git_bin
                and extracted_count > 0
                and not os.path.exists(os.path.join(real_target, ".git"))
            ):
                env = self._git_env(work_dir)
                with suppress(Exception):
                    p_init = self._run_git(git_bin, real_target, ["init", "-q"], env, timeout=10.0)
                    if p_init.returncode == 0:
                        self._run_git(git_bin, real_target, ["add", "-A"], env, timeout=20.0)
                        p_commit = self._run_git(
                            git_bin,
                            real_target,
                            [
                                "-c",
                                "user.name=Nova Sandbox",
                                "-c",
                                "user.email=sandbox@local",
                                "commit",
                                "-q",
                                "-m",
                                "baseline: extracted archive",
                            ],
                            env,
                            timeout=20.0,
                        )
                        git_baseline_initialized = p_commit.returncode == 0

            top_entries = sorted(os.listdir(real_target))[:30]
            return {
                "kind": "coding_fs_result",
                "ok": True,
                "target": rel_target,
                "extracted_files_count": extracted_count,
                "total_bytes": extracted_bytes,
                "stripped_root": common_root,
                "top_entries": top_entries,
                "git_baseline_initialized": git_baseline_initialized,
            }
        except ValueError as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": str(exc)}
        except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
            return {"kind": "coding_fs_result", "ok": False, "error": f"解压失败: {exc}"}
        finally:
            if owns_tmp and tmp_archive_path:
                with suppress(OSError):
                    os.unlink(tmp_archive_path)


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
            if kind == "coding_fs_list":
                channel.send(
                    session.coding_fs_list(
                        path=str(message.get("path") or ""),
                        glob=message.get("glob"),
                        max_depth=int(message.get("max_depth") or 3),
                        limit=int(message.get("limit") or 200),
                        include_ignored=bool(message.get("include_ignored")),
                    )
                )
                continue
            if kind == "coding_fs_read":
                channel.send(
                    session.coding_fs_read(
                        str(message.get("path") or ""),
                        start_line=int(message.get("start_line") or 1),
                        end_line=int(message["end_line"]) if message.get("end_line") is not None else None,
                        max_lines=int(message.get("max_lines") or 300),
                        max_chars=int(message.get("max_chars") or 24_000),
                    )
                )
                continue
            if kind == "coding_fs_write":
                channel.send(
                    session.coding_fs_write(
                        str(message.get("path") or ""),
                        str(message.get("content") if message.get("content") is not None else ""),
                        create_dirs=bool(message.get("create_dirs", True)),
                        overwrite=bool(message.get("overwrite", True)),
                    )
                )
                continue
            if kind == "coding_fs_edit":
                channel.send(
                    session.coding_fs_edit(
                        str(message.get("path") or ""),
                        str(message.get("old_text") if message.get("old_text") is not None else ""),
                        str(message.get("new_text") if message.get("new_text") is not None else ""),
                        replace_all=bool(message.get("replace_all")),
                        expected_count=int(message["expected_count"]) if message.get("expected_count") is not None else None,
                    )
                )
                continue
            if kind == "coding_fs_diff":
                channel.send(
                    session.coding_fs_diff(
                        path=str(message.get("path") or ""),
                        action=str(message.get("action") or "diff"),
                        stat_only=bool(message.get("stat_only")),
                        max_chars=int(message.get("max_chars") or 24_000),
                        include_untracked=bool(message.get("include_untracked", True)),
                    )
                )
                continue
            if kind == "coding_stage_chunk":
                channel.send(
                    session.coding_stage_chunk(
                        upload_id=str(message.get("upload_id") or ""),
                        chunk_index=int(message.get("chunk_index") or 0),
                        data_b64=str(message.get("data_b64") or ""),
                        eof=bool(message.get("eof")),
                    )
                )
                continue
            if kind == "coding_repo_extract":
                channel.send(
                    session.coding_repo_extract(
                        archive_name=str(message.get("archive_name") or ""),
                        archive_b64=str(message.get("archive_b64") or ""),
                        staged_upload_id=str(message.get("staged_upload_id") or ""),
                        target_subdir=str(message.get("target_subdir") or DEFAULT_CODING_SUBDIR),
                        clean_target=bool(message.get("clean_target")),
                        strip_single_root=bool(message.get("strip_single_root", True)),
                        init_git_baseline=bool(message.get("init_git_baseline", True)),
                    )
                )
                continue
            if kind == "coding_repo_snapshot":
                channel.send(
                    session.coding_repo_snapshot(
                        inline_limit_bytes=int(message.get("inline_limit_bytes") or 3 * 1024 * 1024),
                    )
                )
                continue
            if kind == "coding_fetch_chunk":
                channel.send(
                    session.coding_fetch_chunk(
                        download_id=str(message.get("download_id") or ""),
                        offset=int(message.get("offset") or 0),
                        max_bytes=int(message.get("max_bytes") or 2 * 1024 * 1024),
                    )
                )
                continue
            channel.send({"kind": "error", "error": f"未知沙箱协议指令: {kind}"})
    except EOFError:
        return
    finally:
        with suppress(Exception):
            session.close_all_bg_shells()
        with suppress(Exception):
            session.cleanup_staged_uploads()
        with suppress(Exception):
            in_stream.close()
        with suppress(Exception):
            out_stream.close()


if __name__ == "__main__":
    main()
