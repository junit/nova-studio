"""Unified Agent Workspace service (local cache + cloud SSoT sync).

Standard layout per ``(issuer, tenant_id, owner_subject, bot_id)``:
- ``inputs/``   : read-only user input files (protected from agent edits)
- ``notes/``    : persistent research notes, decisions, and intermediate memos
- ``drafts/``   : working Markdown/text/JSON drafts across turns
- ``scripts/``  : reusable analysis scripts (protected under untrusted web taint)
- ``outputs/``  : final deliverables synced alongside formal artifacts
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import posixpath
import threading
import time
import uuid
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from .workspace_storage import (
    WorkspaceStorageBackend,
    build_workspace_storage,
)

WORKSPACE_AREAS = ("inputs", "notes", "drafts", "scripts", "outputs")
WRITABLE_WORKSPACE_AREAS = ("notes", "drafts", "scripts", "outputs")
MAX_WORKSPACE_FILE_BYTES = 20 * 1024 * 1024
MAX_WORKSPACE_FILES = 500
MAX_WORKSPACE_TOTAL_BYTES = 256 * 1024 * 1024

WORKSPACE_MANIFEST_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_workspace_files (
    scope_key TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    area TEXT NOT NULL DEFAULT 'notes',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT '',
    storage_backend TEXT NOT NULL DEFAULT 'local',
    cloud_key TEXT NOT NULL DEFAULT '',
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (scope_key, rel_path)
);

CREATE INDEX IF NOT EXISTS idx_agent_ws_files_bot
    ON agent_workspace_files(issuer, tenant_id, owner_subject, bot_id, updated_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_workspace_manifest_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_manifest_schema(db_path: str) -> Any:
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
                connection.executescript(WORKSPACE_MANIFEST_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _workspace_scope_key(issuer: str, tenant_id: str, owner_subject: str, bot_id: str) -> str:
    raw = "\0".join((str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{bot_id}/{digest}"


def normalize_workspace_rel_path(
    raw_path: str,
    *,
    default_area: str | None = None,
) -> tuple[str, str]:
    """Validate and normalize a workspace relative path into ``(area, rel_path)``."""
    text = str(raw_path or "").strip()
    if text.lower().startswith("workspace://"):
        text = text[len("workspace://"):]
    text = text.replace("\\", "/").strip()
    if not text or "\x00" in text:
        raise ValueError("工作区路径不能为空或包含非法字符")
    if text.startswith("/"):
        raise ValueError("工作区路径必须是相对路径")
    parts = [p for p in text.split("/") if p]
    if not parts:
        raise ValueError("工作区路径不能为空")
    for part in parts:
        if part in {".", ".."} or part.startswith(".shadow-git") or part == ".history.lock":
            raise ValueError(f"工作区路径包含非法目录段: {part}")
    if parts[0].startswith("."):
        raise ValueError("不允许访问工作区隐藏目录或点文件")

    norm = posixpath.normpath("/".join(parts))
    norm_parts = norm.split("/")
    if any(p in {"", ".", ".."} for p in norm_parts):
        raise ValueError("非法工作区路径")

    if norm_parts[0] in WORKSPACE_AREAS:
        area = norm_parts[0]
        if len(norm_parts) < 2:
            raise ValueError(f"请在分区 '{area}/' 下指定文件名")
        return area, norm

    if default_area is not None:
        clean_area = str(default_area).strip().lower()
        if clean_area not in WORKSPACE_AREAS:
            raise ValueError(f"未知工作区分区 '{default_area}'，可选：{', '.join(WORKSPACE_AREAS)}")
        return clean_area, f"{clean_area}/{norm}"

    return "drafts", f"drafts/{norm}"


def _guess_content_type(rel_path: str) -> str:
    ctype, _ = mimetypes.guess_type(rel_path)
    if ctype:
        return ctype
    if rel_path.lower().endswith((".md", ".markdown")):
        return "text/markdown; charset=utf-8"
    if rel_path.lower().endswith((".py", ".sql", ".yaml", ".yml", ".toml", ".log")):
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


def _is_text_like(data: bytes, content_type: str) -> bool:
    if b"\x00" in data[:4096]:
        return False
    if content_type.startswith("text/") or "json" in content_type or "xml" in content_type:
        return True
    try:
        data[:4096].decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


class AgentWorkspaceService:
    """Unified workspace file manager with optional cloud SSoT write-through & lazy hydrate."""

    def __init__(
        self,
        work_dir: str,
        *,
        db_path: str | None = None,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        storage: WorkspaceStorageBackend | None = None,
    ) -> None:
        self.work_dir = os.path.abspath(str(work_dir))
        self.db_path = database_path(db_path) if db_path else None
        self.bot_id = str(bot_id)
        self.issuer = str(issuer or "")
        self.tenant_id = str(tenant_id or "")
        self.owner_subject = str(owner_subject or "local")
        self.scope_key = _workspace_scope_key(self.issuer, self.tenant_id, self.owner_subject, self.bot_id)
        self.storage = storage if storage is not None else build_workspace_storage(self.db_path)

    def ensure_layout(self) -> None:
        os.makedirs(self.work_dir, exist_ok=True)
        for area in WORKSPACE_AREAS:
            os.makedirs(os.path.join(self.work_dir, area), exist_ok=True)

    def _abs_path(self, rel_path: str) -> str:
        candidate = os.path.realpath(os.path.join(self.work_dir, rel_path))
        root = os.path.realpath(self.work_dir)
        if candidate == root or not candidate.startswith(root + os.sep):
            raise ValueError("工作区路径越界")
        return candidate

    def _write_local_atomic(self, rel_path: str, data: bytes) -> str:
        target = self._abs_path(rel_path)
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{target}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
        try:
            with open(tmp_path, "wb") as fh:
                os.chmod(tmp_path, 0o600)
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            return target
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _upsert_manifest(
        self,
        *,
        rel_path: str,
        area: str,
        size_bytes: int,
        sha256: str,
        content_type: str,
        cloud_key: str,
        updated_at: float,
    ) -> None:
        if not self.db_path:
            return
        conn = _ensure_manifest_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_workspace_files (
                    scope_key, rel_path, bot_id, issuer, tenant_id, owner_subject,
                    area, size_bytes, sha256, content_type, storage_backend, cloud_key, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, rel_path) DO UPDATE SET
                    area = excluded.area,
                    size_bytes = excluded.size_bytes,
                    sha256 = excluded.sha256,
                    content_type = excluded.content_type,
                    storage_backend = excluded.storage_backend,
                    cloud_key = excluded.cloud_key,
                    updated_at = excluded.updated_at
                """,
                (
                    self.scope_key,
                    rel_path,
                    self.bot_id,
                    self.issuer,
                    self.tenant_id,
                    self.owner_subject,
                    area,
                    int(size_bytes),
                    sha256,
                    content_type,
                    self.storage.backend_name,
                    cloud_key,
                    float(updated_at),
                ),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def _delete_manifest(self, rel_path: str) -> dict[str, Any] | None:
        if not self.db_path:
            return None
        conn = _ensure_manifest_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM agent_workspace_files WHERE scope_key = ? AND rel_path = ? LIMIT 1",
                (self.scope_key, rel_path),
            ).fetchone()
            conn.execute(
                "DELETE FROM agent_workspace_files WHERE scope_key = ? AND rel_path = ?",
                (self.scope_key, rel_path),
            )
            commit_if_needed(conn)
            return dict(row) if row is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def _get_manifest_row(self, rel_path: str) -> dict[str, Any] | None:
        if not self.db_path:
            return None
        conn = _ensure_manifest_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM agent_workspace_files WHERE scope_key = ? AND rel_path = ? LIMIT 1",
                (self.scope_key, rel_path),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def _list_manifest_rows(self) -> dict[str, dict[str, Any]]:
        if not self.db_path:
            return {}
        conn = _ensure_manifest_schema(self.db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM agent_workspace_files WHERE scope_key = ? ORDER BY updated_at DESC",
                (self.scope_key,),
            ).fetchall()
            return {str(r["rel_path"]): dict(r) for r in rows}
        finally:
            conn.close()

    def _check_quotas(self, rel_path: str, new_size: int) -> None:
        if new_size > MAX_WORKSPACE_FILE_BYTES:
            raise ValueError(f"单个工作区文件不能超过 {MAX_WORKSPACE_FILE_BYTES // (1024 * 1024)} MiB")
        existing = self.list_files()
        count = len(existing)
        total = sum(int(f["size_bytes"]) for f in existing if f["path"] != rel_path)
        is_new = not any(f["path"] == rel_path for f in existing)
        if is_new and count + 1 > MAX_WORKSPACE_FILES:
            raise ValueError(f"工作区文件数量已达上限（{MAX_WORKSPACE_FILES}）")
        if total + new_size > MAX_WORKSPACE_TOTAL_BYTES:
            raise ValueError(f"工作区总容量已达上限（{MAX_WORKSPACE_TOTAL_BYTES // (1024 * 1024)} MiB）")

    def write_file(
        self,
        raw_path: str,
        content: str | bytes,
        *,
        default_area: str = "notes",
        allow_inputs: bool = False,
    ) -> dict[str, Any]:
        area, rel_path = normalize_workspace_rel_path(raw_path, default_area=default_area)
        if area == "inputs" and not allow_inputs:
            raise PermissionError("inputs/ 分区为只读原始资料，禁止写入或覆盖。")
        payload = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        self._check_quotas(rel_path, len(payload))
        digest = hashlib.sha256(payload).hexdigest()
        ctype = _guess_content_type(rel_path)
        now = time.time()
        prev_manifest = self._get_manifest_row(rel_path)
        prev_ts = float(prev_manifest.get("updated_at") or 0.0) if prev_manifest else 0.0
        eff_now = max(now, prev_ts + 0.001) if prev_manifest else now

        self.ensure_layout()
        written_path = self._write_local_atomic(rel_path, payload)
        try:
            os.utime(written_path, (eff_now, eff_now))
        except OSError:
            pass

        cloud_key = ""
        if self.storage.is_cloud:
            cloud_key = self.storage.object_key(self.scope_key, rel_path)
            self.storage.put_bytes(cloud_key, payload, content_type=ctype, sha256=digest)

        self._upsert_manifest(
            rel_path=rel_path,
            area=area,
            size_bytes=len(payload),
            sha256=digest,
            content_type=ctype,
            cloud_key=cloud_key,
            updated_at=eff_now,
        )
        return {
            "path": rel_path,
            "uri": f"workspace://{rel_path}",
            "area": area,
            "size_bytes": len(payload),
            "sha256": digest,
            "content_type": ctype,
            "storage_backend": self.storage.backend_name,
            "cloud_synced": bool(cloud_key),
            "updated_at": eff_now,
        }

    def _hydrate_if_needed(self, rel_path: str) -> dict[str, Any] | None:
        target = self._abs_path(rel_path)
        manifest = self._get_manifest_row(rel_path)
        if not self.storage.is_cloud:
            return manifest
        row_ts = float((manifest or {}).get("updated_at") or 0.0)
        if os.path.isfile(target):
            if manifest is None:
                return None
            cloud_key = str(manifest.get("cloud_key") or "").strip()
            expected_sha = str(manifest.get("sha256") or "").strip().lower()
            if not cloud_key or not expected_sha:
                return manifest
            with open(target, "rb") as fh:
                local_sha = hashlib.sha256(fh.read()).hexdigest().lower()
            if local_sha == expected_sha:
                return manifest
            blob = self.storage.get_bytes(cloud_key)
            if blob is None:
                return manifest
            actual_sha = hashlib.sha256(blob).hexdigest().lower()
            if actual_sha != expected_sha:
                raise ValueError(f"云端工作区文件校验失败 (sha256 mismatch): {rel_path}")
            self._write_local_atomic(rel_path, blob)
            if row_ts > 0:
                try:
                    os.utime(target, (row_ts, row_ts))
                except OSError:
                    pass
            return manifest
        cloud_key = str((manifest or {}).get("cloud_key") or self.storage.object_key(self.scope_key, rel_path))
        blob = self.storage.get_bytes(cloud_key)
        if blob is None:
            return None
        expected_sha = str((manifest or {}).get("sha256") or "").strip().lower()
        actual_sha = hashlib.sha256(blob).hexdigest().lower()
        if expected_sha and actual_sha != expected_sha:
            raise ValueError(f"云端工作区文件校验失败 (sha256 mismatch): {rel_path}")
        self._write_local_atomic(rel_path, blob)
        if row_ts > 0:
            try:
                os.utime(target, (row_ts, row_ts))
            except OSError:
                pass
        return manifest

    def read_file(
        self,
        raw_path: str,
        *,
        max_chars: int = 8000,
        offset: int = 0,
    ) -> dict[str, Any]:
        area, rel_path = normalize_workspace_rel_path(raw_path, default_area=None)
        target = self._abs_path(rel_path)
        manifest = self._hydrate_if_needed(rel_path)
        if not os.path.isfile(target):
            raise FileNotFoundError(f"工作区文件不存在: {rel_path}")

        with open(target, "rb") as fh:
            data = fh.read()
        digest = hashlib.sha256(data).hexdigest()
        ctype = _guess_content_type(rel_path)
        st = os.stat(target)
        if not _is_text_like(data, ctype):
            return {
                "path": rel_path,
                "uri": f"workspace://{rel_path}",
                "area": area,
                "is_text": False,
                "content": f"[二进制文件，大小 {len(data)} 字节，类型 {ctype}]",
                "size_bytes": len(data),
                "sha256": digest,
                "content_type": ctype,
                "total_chars": 0,
                "offset": 0,
                "truncated": False,
                "cloud_synced": bool(manifest and manifest.get("cloud_key")),
                "updated_at": float(st.st_mtime),
            }
        text = data.decode("utf-8", errors="replace")
        start = max(0, int(offset or 0))
        limit = max(1, min(100_000, int(max_chars or 8000)))
        snippet = text[start : start + limit]
        return {
            "path": rel_path,
            "uri": f"workspace://{rel_path}",
            "area": area,
            "is_text": True,
            "content": snippet,
            "size_bytes": len(data),
            "sha256": digest,
            "content_type": ctype,
            "total_chars": len(text),
            "offset": start,
            "truncated": (start + limit) < len(text),
            "cloud_synced": bool(manifest and manifest.get("cloud_key")),
            "updated_at": float(st.st_mtime),
        }

    def edit_file(
        self,
        raw_path: str,
        old_text: str,
        new_text: str,
        *,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        area, rel_path = normalize_workspace_rel_path(raw_path, default_area=None)
        if area == "inputs":
            raise PermissionError("inputs/ 分区为只读原始资料，禁止编辑。")
        if not old_text:
            raise ValueError("old_text 不能为空")
        cur = self.read_file(rel_path, max_chars=100_000, offset=0)
        if not cur.get("is_text"):
            raise ValueError("不能对二进制工作区文件执行文本编辑")
        full_text = self._read_full_text(rel_path)
        count = full_text.count(old_text)
        if count == 0:
            raise ValueError(f"在 {rel_path} 中未找到要替换的目标片段")
        if count > 1 and not replace_all:
            raise ValueError(f"目标片段在 {rel_path} 中出现 {count} 次，请补充上下文使其唯一或设置 replace_all=true")
        updated = full_text.replace(old_text, new_text) if replace_all else full_text.replace(old_text, new_text, 1)
        result = self.write_file(rel_path, updated, default_area=area)
        result["replacements"] = count if replace_all else 1
        return result

    def _read_full_text(self, rel_path: str) -> str:
        target = self._abs_path(rel_path)
        with open(target, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace")

    def delete_file(self, raw_path: str, *, allow_inputs: bool = False) -> bool:
        area, rel_path = normalize_workspace_rel_path(raw_path, default_area=None)
        if area == "inputs" and not allow_inputs:
            raise PermissionError("inputs/ 分区为只读原始资料，禁止删除。")
        target = self._abs_path(rel_path)
        existed_local = os.path.isfile(target)
        if existed_local:
            os.remove(target)
        manifest = self._delete_manifest(rel_path)
        existed_remote = False
        if self.storage.is_cloud:
            cloud_key = str((manifest or {}).get("cloud_key") or "")
            if cloud_key:
                try:
                    self.storage.delete_object(cloud_key)
                    existed_remote = True
                except Exception:
                    pass
        return bool(existed_local or manifest or existed_remote)

    def list_files(self, *, area: str | None = None) -> list[dict[str, Any]]:
        clean_area = str(area or "").strip().lower() if area else ""
        manifest_map = self._list_manifest_rows()
        merged: dict[str, dict[str, Any]] = {}

        if os.path.isdir(self.work_dir):
            for dirpath, dirnames, filenames in os.walk(self.work_dir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]
                for fn in filenames:
                    if fn.startswith(".") or fn.endswith(".tmp"):
                        continue
                    full = os.path.join(dirpath, fn)
                    rel = os.path.relpath(full, self.work_dir).replace(os.sep, "/")
                    top = rel.split("/", 1)[0]
                    if top not in WORKSPACE_AREAS:
                        continue
                    if clean_area and top != clean_area:
                        continue
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    row = manifest_map.get(rel)
                    merged[rel] = {
                        "path": rel,
                        "uri": f"workspace://{rel}",
                        "area": top,
                        "size_bytes": int(st.st_size),
                        "sha256": str(row["sha256"]) if row else "",
                        "content_type": _guess_content_type(rel),
                        "storage_backend": str(row["storage_backend"]) if row else self.storage.backend_name,
                        "cloud_synced": bool(row and row.get("cloud_key")),
                        "hydrated": True,
                        "updated_at": float(st.st_mtime),
                    }

        for rel, row in manifest_map.items():
            if rel in merged:
                continue
            row_area = str(row.get("area") or rel.split("/", 1)[0])
            if clean_area and row_area != clean_area:
                continue
            merged[rel] = {
                "path": rel,
                "uri": f"workspace://{rel}",
                "area": row_area,
                "size_bytes": int(row.get("size_bytes") or 0),
                "sha256": str(row.get("sha256") or ""),
                "content_type": str(row.get("content_type") or _guess_content_type(rel)),
                "storage_backend": str(row.get("storage_backend") or self.storage.backend_name),
                "cloud_synced": bool(row.get("cloud_key")),
                "hydrated": False,
                "updated_at": float(row.get("updated_at") or 0.0),
            }

        items = list(merged.values())
        items.sort(key=lambda x: (-float(x["updated_at"]), x["path"]))
        return items

    def sync_with_cloud(self) -> dict[str, Any]:
        """Bidirectionally reconcile local cache with configured cloud storage backend."""
        if not self.storage.is_cloud:
            return {"backend": self.storage.backend_name, "is_cloud": False, "pushed": 0, "pulled": 0, "skipped": 0}
        manifest_map = self._list_manifest_rows()
        local_items = {f["path"]: f for f in self.list_files() if f["hydrated"]}
        pushed = 0
        pulled = 0
        skipped = 0

        for rel, item in local_items.items():
            row = manifest_map.get(rel)
            if row and row.get("cloud_key") and float(item["updated_at"]) <= float(row.get("updated_at") or 0.0):
                skipped += 1
                continue
            target = self._abs_path(rel)
            with open(target, "rb") as fh:
                data = fh.read()
            digest = hashlib.sha256(data).hexdigest()
            ctype = _guess_content_type(rel)
            cloud_key = self.storage.object_key(self.scope_key, rel)
            self.storage.put_bytes(cloud_key, data, content_type=ctype, sha256=digest)
            self._upsert_manifest(
                rel_path=rel,
                area=item["area"],
                size_bytes=len(data),
                sha256=digest,
                content_type=ctype,
                cloud_key=cloud_key,
                updated_at=float(item["updated_at"]),
            )
            pushed += 1

        for rel in manifest_map:
            if rel in local_items:
                continue
            hydrated = self._hydrate_if_needed(rel)
            if hydrated is not None or os.path.isfile(self._abs_path(rel)):
                pulled += 1

        return {
            "backend": self.storage.backend_name,
            "is_cloud": True,
            "pushed": pushed,
            "pulled": pulled,
            "skipped": skipped,
        }

    def hydrate_from_cloud(self) -> dict[str, int]:
        """Pull missing or newer cloud-backed workspace files onto local disk."""
        if not self.storage.is_cloud:
            return {"pulled": 0, "skipped": 0}
        manifest_map = self._list_manifest_rows()
        pulled = 0
        skipped = 0
        for rel, row in manifest_map.items():
            try:
                target = self._abs_path(rel)
            except ValueError:
                skipped += 1
                continue
            row_ts = float(row.get("updated_at") or 0.0)
            if not os.path.isfile(target):
                hydrated = self._hydrate_if_needed(rel)
                if hydrated is not None or os.path.isfile(target):
                    if row_ts > 0 and os.path.isfile(target):
                        try:
                            os.utime(target, (row_ts, row_ts))
                        except OSError:
                            pass
                    pulled += 1
                else:
                    skipped += 1
                continue
            expected_sha = str(row.get("sha256") or "").strip().lower()
            cloud_key = str(row.get("cloud_key") or "").strip()
            if not expected_sha or not cloud_key:
                skipped += 1
                continue
            with open(target, "rb") as fh:
                local_sha = hashlib.sha256(fh.read()).hexdigest().lower()
            if local_sha == expected_sha:
                skipped += 1
                continue
            blob = self.storage.get_bytes(cloud_key)
            if blob is None:
                skipped += 1
                continue
            actual_sha = hashlib.sha256(blob).hexdigest().lower()
            if actual_sha != expected_sha:
                raise ValueError(f"云端工作区文件校验失败 (sha256 mismatch): {rel}")
            self._write_local_atomic(rel, blob)
            if row_ts > 0:
                try:
                    os.utime(target, (row_ts, row_ts))
                except OSError:
                    pass
            pulled += 1
        return {"pulled": pulled, "skipped": skipped}

    def publish_local_state_to_cloud(self, *, writable_only: bool = True) -> dict[str, int]:
        """Reconcile local workspace directory state back to cloud storage (push updates + prune deletes)."""
        if not self.storage.is_cloud:
            return {"pushed": 0, "deleted": 0}
        target_areas = set(WRITABLE_WORKSPACE_AREAS if writable_only else WORKSPACE_AREAS)
        manifest_map = self._list_manifest_rows()
        local_rels: set[str] = set()
        pushed = 0
        deleted = 0
        now = time.time()

        if os.path.isdir(self.work_dir):
            for dirpath, dirnames, filenames in os.walk(self.work_dir):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]
                for fn in filenames:
                    if fn.startswith(".") or fn.endswith(".tmp"):
                        continue
                    full = os.path.join(dirpath, fn)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    rel = os.path.relpath(full, self.work_dir).replace(os.sep, "/")
                    top = rel.split("/", 1)[0]
                    if top not in target_areas:
                        continue
                    local_rels.add(rel)
                    with open(full, "rb") as fh:
                        data = fh.read()
                    digest = hashlib.sha256(data).hexdigest().lower()
                    row = manifest_map.get(rel)
                    if (
                        row is not None
                        and str(row.get("sha256") or "").strip().lower() == digest
                        and str(row.get("cloud_key") or "").strip()
                    ):
                        continue
                    ctype = _guess_content_type(rel)
                    cloud_key = self.storage.object_key(self.scope_key, rel)
                    self.storage.put_bytes(cloud_key, data, content_type=ctype, sha256=digest)
                    prev_ts = float(row.get("updated_at") or 0.0) if row else 0.0
                    eff_ts = max(now, prev_ts + 0.001)
                    self._upsert_manifest(
                        rel_path=rel,
                        area=top,
                        size_bytes=len(data),
                        sha256=digest,
                        content_type=ctype,
                        cloud_key=cloud_key,
                        updated_at=eff_ts,
                    )
                    try:
                        os.utime(full, (eff_ts, eff_ts))
                    except OSError:
                        pass
                    pushed += 1

        for rel, row in list(manifest_map.items()):
            row_area = str(row.get("area") or rel.split("/", 1)[0])
            if row_area not in target_areas or rel in local_rels:
                continue
            cloud_key = str(row.get("cloud_key") or "").strip()
            if cloud_key:
                try:
                    self.storage.delete_object(cloud_key)
                except Exception:
                    pass
            self._delete_manifest(rel)
            deleted += 1

        return {"pushed": pushed, "deleted": deleted}

    def resolve_local_path(
        self,
        raw_path: str,
        *,
        default_area: str | None = None,
        hydrate: bool = True,
    ) -> tuple[str, str]:
        """Resolve a workspace path to a verified non-symlink local file path."""
        _area, rel_path = normalize_workspace_rel_path(raw_path, default_area=default_area)
        target = self._abs_path(rel_path)
        if hydrate:
            self._hydrate_if_needed(rel_path)
        if os.path.islink(target) or not os.path.isfile(target):
            raise FileNotFoundError(f"工作区文件不存在: {rel_path}")
        return rel_path, target

    def mirror_input_file(
        self,
        original_name: str,
        data: bytes,
        *,
        file_id: str = "",
    ) -> dict[str, Any] | None:
        """Best-effort mirror of a user upload into read-only ``inputs/``."""
        if len(data) > MAX_WORKSPACE_FILE_BYTES:
            return None
        safe_name = os.path.basename(str(original_name or "").replace("\\", "/").strip())
        if not safe_name or safe_name in {".", ".."} or safe_name.startswith("."):
            return None
        digest = hashlib.sha256(data).hexdigest()
        rel = f"inputs/{safe_name}"
        manifest = self._get_manifest_row(rel)
        target = self._abs_path(rel)
        existing_sha = ""
        if manifest and manifest.get("sha256"):
            existing_sha = str(manifest["sha256"]).strip().lower()
        elif os.path.isfile(target) and not os.path.islink(target):
            with open(target, "rb") as fh:
                existing_sha = hashlib.sha256(fh.read()).hexdigest().lower()
        if existing_sha:
            if existing_sha == digest.lower():
                st_mtime = float(os.stat(target).st_mtime) if os.path.isfile(target) else float((manifest or {}).get("updated_at") or time.time())
                cloud_key = str((manifest or {}).get("cloud_key") or "")
                return {
                    "path": rel,
                    "uri": f"workspace://{rel}",
                    "area": "inputs",
                    "size_bytes": len(data),
                    "sha256": digest,
                    "content_type": str((manifest or {}).get("content_type") or _guess_content_type(rel)),
                    "storage_backend": str((manifest or {}).get("storage_backend") or self.storage.backend_name),
                    "cloud_synced": bool(cloud_key),
                    "updated_at": st_mtime,
                }
            stem, ext = os.path.splitext(safe_name)
            suffix = file_id[-6:] if len(file_id) >= 6 else digest[:6]
            rel = f"inputs/{stem}_{suffix}{ext}"
        return self.write_file(rel, data, default_area="inputs", allow_inputs=True)

    def mirror_output_file(
        self,
        filename: str,
        data: bytes,
    ) -> dict[str, Any] | None:
        """Best-effort mirror of a published deliverable into ``outputs/``."""
        if len(data) > MAX_WORKSPACE_FILE_BYTES:
            return None
        safe_name = os.path.basename(str(filename or "").replace("\\", "/").strip())
        if not safe_name or safe_name in {".", ".."} or safe_name.startswith("."):
            return None
        return self.write_file(f"outputs/{safe_name}", data, default_area="outputs")

    def remove_mirrored_input_by_sha256(
        self,
        original_name: str,
        sha256: str,
    ) -> bool:
        """Remove a mirrored ``inputs/`` file matching the deleted upload's sha256."""
        sha_target = str(sha256 or "").strip().lower()
        if not sha_target:
            return False
        target_base = os.path.basename(str(original_name or "").replace("\\", "/").strip())
        for entry in self.list_files(area="inputs"):
            entry_sha = str(entry.get("sha256") or "").strip().lower()
            rel_path = str(entry.get("path") or "")
            if entry_sha and entry_sha == sha_target:
                return self.delete_file(rel_path, allow_inputs=True)
            if not entry_sha and target_base and os.path.basename(rel_path) == target_base:
                abs_path = self._abs_path(rel_path)
                if os.path.isfile(abs_path) and not os.path.islink(abs_path):
                    with open(abs_path, "rb") as fh:
                        actual_sha = hashlib.sha256(fh.read()).hexdigest().lower()
                    if actual_sha == sha_target:
                        return self.delete_file(rel_path, allow_inputs=True)
        return False

    def storage_status(self) -> dict[str, Any]:
        files = self.list_files()
        area_counts = {area: 0 for area in WORKSPACE_AREAS}
        for f in files:
            if f["area"] in area_counts:
                area_counts[f["area"]] += 1
        return {
            **self.storage.public_summary(),
            "file_count": len(files),
            "total_bytes": sum(int(f["size_bytes"]) for f in files),
            "areas": area_counts,
        }


__all__ = [
    "AgentWorkspaceService",
    "MAX_WORKSPACE_FILES",
    "MAX_WORKSPACE_FILE_BYTES",
    "MAX_WORKSPACE_TOTAL_BYTES",
    "WORKSPACE_AREAS",
    "WRITABLE_WORKSPACE_AREAS",
    "normalize_workspace_rel_path",
    "reset_workspace_manifest_schema_cache",
]
