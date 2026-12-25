"""Download quarantine store with size caps, executable magic-byte blocking, and pluggable scanner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import struct
import threading
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Callable

DANGEROUS_EXTENSIONS = frozenset(
    {
        ".exe",
        ".dll",
        ".bat",
        ".cmd",
        ".sh",
        ".ps1",
        ".msi",
        ".dmg",
        ".pkg",
        ".app",
        ".scr",
        ".vbs",
        ".jar",
        ".com",
        ".elf",
        ".so",
        ".dylib",
    }
)

_BLOCKED_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\x7fELF", "ELF 可执行文件头"),
    (b"MZ", "Windows PE/MZ 可执行文件头"),
    (b"\xcf\xfa\xed\xfe", "Mach-O 64位可执行文件头"),
    (b"\xfe\xed\xfa\xcf", "Mach-O 64位可执行文件头"),
    (b"\xce\xfa\xed\xfe", "Mach-O 32位可执行文件头"),
    (b"\xca\xfe\xba\xbe", "Mach-O/Java Fat Binary 文件头"),
    (b"#!", "Shebang 脚本文件头"),
)

_SAFE_NAME_RE = re.compile(r"[^\w.\-\u4e00-\u9fff]+")
_QID_RE = re.compile(r"^qdl_[0-9a-f]{12}$")
_INDEX_FILENAME = "quarantine_index.json"
_CLAMAV_CHUNK_SIZE = 65536


class QuarantineError(ValueError):
    """Raised when a browser download violates quarantine safety rules."""


def build_clamav_scanner(
    addr: str | None = None,
) -> Callable[[bytes, str], dict[str, Any]] | None:
    """Build an optional ClamAV INSTREAM scanner from NOVA_STUDIO_CLAMAV_ADDR.

    Supports Unix domain socket paths (``/path/to/clamd.ctl`` or
    ``unix:///path/to/clamd.ctl``) and TCP ``host:port``. Returns ``None`` when
    unconfigured. When configured, connection or protocol failures fail closed
    by raising ``QuarantineError``.
    """
    raw = (
        addr if addr is not None else os.environ.get("NOVA_STUDIO_CLAMAV_ADDR", "")
    ).strip()
    if not raw:
        return None

    unix_path: str | None = None
    tcp_target: tuple[str, int] | None = None
    if raw.startswith("unix://"):
        unix_path = raw[len("unix://"):].strip()
    elif raw.startswith("/"):
        unix_path = raw
    else:
        if ":" not in raw:
            raise QuarantineError(f"ClamAV 地址格式无效（需 host:port 或 Unix socket 路径）: {raw}")
        host, port_str = raw.rsplit(":", 1)
        host = host.strip()
        try:
            port = int(port_str.strip())
        except ValueError as exc:
            raise QuarantineError(f"ClamAV 端口无效: {port_str}") from exc
        if not host or not (1 <= port <= 65535):
            raise QuarantineError(f"ClamAV 地址无效: {raw}")
        tcp_target = (host, port)

    def _scan(payload: bytes, _filename: str) -> dict[str, Any]:
        sock: socket.socket | None = None
        try:
            if unix_path is not None:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(10.0)
                sock.connect(unix_path)
            else:
                assert tcp_target is not None
                sock = socket.create_connection(tcp_target, timeout=10.0)
                sock.settimeout(10.0)

            sock.sendall(b"zINSTREAM\x00")
            view = memoryview(payload)
            offset = 0
            total = len(view)
            while offset < total:
                chunk = view[offset : offset + _CLAMAV_CHUNK_SIZE]
                sock.sendall(struct.pack("!I", len(chunk)))
                sock.sendall(chunk)
                offset += len(chunk)
            sock.sendall(struct.pack("!I", 0))

            chunks: list[bytes] = []
            received = 0
            while received < 4096:
                part = sock.recv(min(4096 - received, 1024))
                if not part:
                    break
                chunks.append(part)
                received += len(part)
                if b"\x00" in part or b"\n" in part:
                    break
            reply = b"".join(chunks).replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
        except OSError as exc:
            raise QuarantineError(f"ClamAV 病毒扫描服务不可用，按安全策略拒绝落盘: {exc}") from exc
        finally:
            if sock is not None:
                with suppress(OSError):
                    sock.close()

        if "FOUND" in reply:
            return {"status": "infected", "engine": "clamav", "detail": reply}
        if "OK" in reply:
            return {"status": "clean", "engine": "clamav"}
        raise QuarantineError(f"ClamAV 返回异常扫描结果: {reply or 'empty response'}")

    return _scan


def public_record(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a quarantine entry safe for API responses (without host path)."""
    return {k: v for k, v in entry.items() if k != "quarantined_path"}


def _sanitize_filename(raw_name: str) -> str:
    raw = str(raw_name or "").strip()
    if not raw or "\x00" in raw:
        raise QuarantineError("下载文件名无效")
    if "/" in raw or "\\" in raw or raw in {".", ".."}:
        raise QuarantineError(f"下载文件名包含非法路径字符: {raw_name}")
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("._")
    if not cleaned:
        raise QuarantineError("下载文件名清洗后为空")
    return cleaned[:160]


class QuarantineStore:
    """Isolated landing zone for browser downloads (never auto-executed, 0o600 permissions)."""

    def __init__(
        self,
        quarantine_dir: str,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        scanner: Callable[[bytes, str], dict[str, Any]] | None = None,
    ) -> None:
        self.quarantine_dir = quarantine_dir
        self.max_bytes = max(1, int(max_bytes))
        self._scanner = scanner
        self._lock = threading.Lock()

    def _index_path(self) -> str:
        return os.path.join(self.quarantine_dir, _INDEX_FILENAME)

    def _load_index_unlocked(self) -> dict[str, dict[str, Any]]:
        path = self._index_path()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): v
            for k, v in raw.items()
            if isinstance(v, dict) and _QID_RE.fullmatch(str(k))
        }

    def _save_index_unlocked(self, index: dict[str, dict[str, Any]]) -> None:
        os.makedirs(self.quarantine_dir, exist_ok=True)
        index_path = self._index_path()
        tmp_path = f"{index_path}.{uuid.uuid4().hex[:6]}.tmp"
        data = json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, index_path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_path)
            raise

    def _resolve_confined_file(self, stored_name: str) -> str | None:
        clean_stored = str(stored_name or "")
        if not clean_stored or "/" in clean_stored or "\\" in clean_stored:
            return None
        real_dir = os.path.realpath(self.quarantine_dir)
        candidate = os.path.realpath(os.path.join(real_dir, clean_stored))
        if os.path.commonpath([real_dir, candidate]) != real_dir:
            return None
        return candidate

    def _validate_payload(self, safe_name: str, payload: bytes) -> None:
        _, ext = os.path.splitext(safe_name.lower())
        if ext in DANGEROUS_EXTENSIONS:
            raise QuarantineError(f"禁止下载可执行或脚本类文件 ({ext})")
        size = len(payload)
        if size == 0:
            raise QuarantineError("下载文件为空")
        if size > self.max_bytes:
            raise QuarantineError(f"下载文件大小（{size} 字节）超出隔离区上限（{self.max_bytes} 字节）")
        for prefix, label in _BLOCKED_MAGIC_PREFIXES:
            if payload.startswith(prefix):
                raise QuarantineError(f"检测到伪装的可执行内容（{label}），已拒绝落盘")

    def stage_download(
        self,
        filename: str,
        data: bytes,
        *,
        source_url: str = "",
        content_type: str = "",
    ) -> dict[str, Any]:
        safe_name = _sanitize_filename(filename)
        if not isinstance(data, (bytes, bytearray)):
            raise QuarantineError("下载内容格式无效")
        payload = bytes(data)
        self._validate_payload(safe_name, payload)
        size = len(payload)

        scan_result: dict[str, Any] = {"status": "not_scanned", "engine": "none"}
        if callable(self._scanner):
            res = self._scanner(payload, safe_name) or {}
            status = str(res.get("status") or "not_scanned").lower()
            scan_result = {
                "status": status,
                "engine": str(res.get("engine") or "custom"),
                **({"detail": str(res["detail"])} if res.get("detail") else {}),
            }
            if status == "infected":
                raise QuarantineError(
                    f"病毒扫描拦截该下载文件: {res.get('detail') or safe_name}"
                )

        sha256 = hashlib.sha256(payload).hexdigest()
        qid = f"qdl_{uuid.uuid4().hex[:12]}"
        stored_name = f"{qid}_{safe_name}"
        created_at = datetime.now(timezone.utc).isoformat()

        os.makedirs(self.quarantine_dir, exist_ok=True)
        real_dir = os.path.realpath(self.quarantine_dir)
        dest = os.path.realpath(os.path.join(real_dir, stored_name))
        if os.path.commonpath([real_dir, dest]) != real_dir:
            raise QuarantineError("隔离区写入路径校验失败")

        tmp_path = f"{dest}.{uuid.uuid4().hex[:6]}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dest)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_path)
            raise

        record = {
            "quarantine_id": qid,
            "filename": safe_name,
            "stored_name": stored_name,
            "size": size,
            "sha256": sha256,
            "content_type": str(content_type or "application/octet-stream"),
            "source_url": str(source_url or ""),
            "scan": scan_result,
            "created_at": created_at,
        }
        with self._lock:
            index = self._load_index_unlocked()
            index[qid] = record
            self._save_index_unlocked(index)

        return {
            **record,
            "quarantined_path": dest,
        }

    def list_entries(self) -> list[dict[str, Any]]:
        """List quarantined files newest-first, pruning stale index entries."""
        with self._lock:
            if not os.path.isdir(self.quarantine_dir):
                return []
            index = self._load_index_unlocked()
            valid: dict[str, dict[str, Any]] = {}
            dirty = False
            for qid, entry in index.items():
                resolved = self._resolve_confined_file(str(entry.get("stored_name") or ""))
                if resolved and os.path.isfile(resolved):
                    valid[qid] = entry
                else:
                    dirty = True
            if dirty:
                self._save_index_unlocked(valid)
        items = [public_record(entry) for entry in valid.values()]
        items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return items

    def get_entry(self, quarantine_id: str) -> dict[str, Any] | None:
        qid = str(quarantine_id or "").strip()
        if not _QID_RE.fullmatch(qid):
            return None
        with self._lock:
            index = self._load_index_unlocked()
            entry = index.get(qid)
            if not entry:
                return None
            resolved = self._resolve_confined_file(str(entry.get("stored_name") or ""))
            if not resolved or not os.path.isfile(resolved):
                return None
            return {**entry, "quarantined_path": resolved}

    def delete_entry(self, quarantine_id: str) -> bool:
        qid = str(quarantine_id or "").strip()
        if not _QID_RE.fullmatch(qid):
            return False
        with self._lock:
            index = self._load_index_unlocked()
            entry = index.pop(qid, None)
            if entry is None:
                return False
            resolved = self._resolve_confined_file(str(entry.get("stored_name") or ""))
            if resolved and os.path.isfile(resolved):
                with suppress(OSError):
                    os.unlink(resolved)
            self._save_index_unlocked(index)
            return True

    def promote_to_workspace(
        self,
        quarantine_id: str,
        *,
        bot_id: str,
        bot_manager: Any,
        user_id: str,
        max_files: int = 1000,
    ) -> dict[str, Any]:
        """Explicitly verify and move a quarantined download into a bot's workspace."""
        entry = self.get_entry(quarantine_id)
        if not entry:
            raise QuarantineError("隔离区文件不存在")

        scan_status = str((entry.get("scan") or {}).get("status") or "").lower()
        if scan_status == "infected":
            raise QuarantineError("已被病毒扫描标记为受感染的文件禁止移入工作区")

        safe_name = _sanitize_filename(str(entry.get("filename") or "download.bin"))
        src_path = str(entry.get("quarantined_path") or "")
        try:
            with open(src_path, "rb") as fh:
                payload = fh.read(self.max_bytes + 1)
        except OSError as exc:
            raise QuarantineError("隔离区文件不存在或无法读取") from exc

        self._validate_payload(safe_name, payload)
        sha256 = hashlib.sha256(payload).hexdigest()
        content_type = str(entry.get("content_type") or "application/octet-stream")

        bot = bot_manager.get_bot(bot_id)
        if not bot:
            raise QuarantineError("目标智能体不存在")

        uploads_dir = bot_manager._uploads_dir(bot_id)
        os.makedirs(uploads_dir, exist_ok=True)
        file_id = f"f_{int(time.time() * 1000)}_{uuid.uuid4().hex[:12]}"
        saved_name = f"{file_id}_{safe_name}"
        real_uploads = os.path.realpath(uploads_dir)
        dest_path = os.path.realpath(os.path.join(real_uploads, saved_name))
        if os.path.commonpath([real_uploads, dest_path]) != real_uploads:
            raise QuarantineError("工作区写入路径校验失败")

        metadata_store = getattr(bot_manager, "metadata_store", None)
        bot_scope = (
            bot_manager._metadata_scope(bot_id, user_id=user_id, bot=bot)
            if metadata_store is not None and hasattr(bot_manager, "_metadata_scope")
            else None
        )
        reserved = False
        if metadata_store is not None and bot_scope is not None:
            reserved = bool(
                metadata_store.reserve_file_slot(
                    reservation_id=file_id,
                    bot_id=bot_id,
                    max_files=max_files,
                    **bot_scope,
                )
            )
            if not reserved:
                raise QuarantineError("该智能体文件数量已达到上限，请先清理旧文件")

        tmp_path = f"{dest_path}.{uuid.uuid4().hex[:6]}.tmp"
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dest_path)

            bot_manager.register_bot_file(
                bot_id,
                file_id=file_id,
                original_name=safe_name,
                stored_name=saved_name,
                content_type=content_type,
                size_bytes=len(payload),
                sha256=sha256,
                user_id=user_id,
            )
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_path)
            with suppress(OSError):
                os.unlink(dest_path)
            if reserved and metadata_store is not None and bot_scope is not None:
                with suppress(Exception):
                    metadata_store.release_file_slot(file_id, **bot_scope)
            raise

        self.delete_entry(quarantine_id)
        return {
            "file_id": file_id,
            "original_name": safe_name,
            "saved_name": saved_name,
            "size": len(payload),
            "sha256": sha256,
            "content_type": content_type,
            "url": f"/api/agent/bots/{bot_id}/files/{saved_name}",
        }


__all__ = [
    "DANGEROUS_EXTENSIONS",
    "QuarantineError",
    "QuarantineStore",
    "build_clamav_scanner",
    "public_record",
]
