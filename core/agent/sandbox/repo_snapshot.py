"""Container /work/repo snapshot storage (SQLite/PG + local/DB/S3) and non-blocking diff inspector."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import uuid
from contextlib import suppress
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database
from ..workspace_storage import build_workspace_storage

logger = logging.getLogger("tim.agent.sandbox.repo_snapshot")

SANDBOX_REPO_SNAPSHOT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sandbox_repo_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    step_number INTEGER NOT NULL DEFAULT 0,
    branch_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'auto',
    label TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL,
    blob_key TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    file_count INTEGER NOT NULL DEFAULT 0,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sandbox_repo_snaps_scope
    ON sandbox_repo_snapshots(issuer, tenant_id, owner_subject, bot_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_repo_pending_restores (
    scope_key TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_repo_snapshot_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_schema(db_path: str) -> Any:
    conn = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _INITIALIZED_SCHEMAS:
                conn.executescript(SANDBOX_REPO_SNAPSHOT_SCHEMA_SQL)
                commit_if_needed(conn)
                _INITIALIZED_SCHEMAS.add(stamp)
        return conn
    except BaseException:
        conn.close()
        raise


def _scope_key(issuer: str, tenant_id: str, owner_subject: str, bot_id: str) -> str:
    return "\x1f".join(
        [
            str(issuer or ""),
            str(tenant_id or ""),
            str(owner_subject or "local"),
            str(bot_id or ""),
        ]
    )


def _decode_row(row: Any) -> dict[str, Any]:
    return {
        "snapshot_id": str(row["snapshot_id"]),
        "bot_id": str(row["bot_id"]),
        "run_id": str(row["run_id"] or ""),
        "step_number": int(row["step_number"] or 0),
        "branch_id": str(row["branch_id"] or ""),
        "kind": str(row["kind"] or "auto"),
        "label": str(row["label"] or ""),
        "sha256": str(row["sha256"]),
        "blob_key": str(row["blob_key"]),
        "size_bytes": int(row["size_bytes"] or 0),
        "file_count": int(row["file_count"] or 0),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "created_at": float(row["created_at"] or 0.0),
    }


_CONTAINER_CODING_DIFF_SCRIPT = r"""
import difflib, json, os, shutil, subprocess, sys

payload = json.loads(sys.stdin.read() or "{}")
action = str(payload.get("action") or "diff").strip().lower() or "diff"
raw_path = str(payload.get("path") or "").replace("\\", "/").strip()
stat_only = bool(payload.get("stat_only"))
include_untracked = bool(payload.get("include_untracked", True))
max_chars = int(payload.get("max_chars") or 40000)

if action not in ("diff", "status", "export_patch"):
    sys.stdout.write(json.dumps({"ok": False, "error": f"不支持的 action: {action}"}, ensure_ascii=False))
    raise SystemExit(0)

real_work = os.path.realpath("/work")
repo_root = os.path.join(real_work, "repo")
if raw_path:
    if "\x00" in raw_path or raw_path.startswith("/") or ".." in raw_path.split("/"):
        sys.stdout.write(json.dumps({"ok": False, "error": "非法路径"}, ensure_ascii=False))
        raise SystemExit(0)
    parts = [p for p in raw_path.split("/") if p and p != "."]
    target = os.path.normpath(os.path.join(real_work, *parts)) if (parts and parts[0] in ("repo", "notes", "drafts", "scripts", "outputs", "inputs")) else os.path.normpath(os.path.join(repo_root, *parts))
    if os.path.commonpath([real_work, target]) != real_work:
        sys.stdout.write(json.dumps({"ok": False, "error": "路径越界"}, ensure_ascii=False))
        raise SystemExit(0)
else:
    target = repo_root

if not os.path.exists(target):
    sys.stdout.write(json.dumps({
        "ok": True,
        "action": action,
        "is_git_repo": False,
        "branch": "",
        "head_short": "",
        "clean": True,
        "staged": [],
        "modified": [],
        "untracked": [],
        "deleted": [],
        "files_changed": [],
        "stats": "",
        "diff": "",
        "truncated": False,
        "note": "/work/repo 尚未初始化",
    }, ensure_ascii=False))
    raise SystemExit(0)

git_bin = shutil.which("git")
probe_dir = target if os.path.isdir(target) else os.path.dirname(target)
env = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": real_work,
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "GIT_TERMINAL_PROMPT": "0",
}

def _run_git(cwd, args, timeout=15.0):
    return subprocess.run(
        [git_bin, "-c", "safe.directory=*", "-C", cwd, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=timeout,
        check=False,
    )

toplevel = ""
if git_bin:
    try:
        pr = _run_git(probe_dir, ["rev-parse", "--show-toplevel"], timeout=10.0)
        if pr.returncode == 0:
            cand = os.path.realpath(pr.stdout.decode("utf-8", errors="replace").strip())
            if cand and os.path.commonpath([real_work, cand]) == real_work:
                toplevel = cand
    except Exception:
        toplevel = ""

if not git_bin or not toplevel:
    sys.stdout.write(json.dumps({
        "ok": True,
        "action": action,
        "is_git_repo": False,
        "branch": "",
        "head_short": "",
        "clean": True,
        "staged": [],
        "modified": [],
        "untracked": [],
        "deleted": [],
        "files_changed": [],
        "stats": "",
        "diff": "",
        "truncated": False,
        "note": "当前 /work/repo 未初始化 Git 仓库",
    }, ensure_ascii=False))
    raise SystemExit(0)

pathspec = []
if os.path.realpath(target) != toplevel:
    sub = os.path.relpath(os.path.realpath(target), toplevel).replace(os.sep, "/")
    if sub and sub != ".":
        pathspec = ["--", sub]

st_proc = _run_git(toplevel, ["status", "--porcelain=v1", "-uall", *pathspec])
staged, modified, untracked, deleted = [], [], [], []
if st_proc.returncode == 0:
    for raw_line in st_proc.stdout.decode("utf-8", errors="replace").splitlines():
        if len(raw_line) < 4:
            continue
        xy = raw_line[:2]
        ep = raw_line[3:].strip()
        if " -> " in ep:
            ep = ep.split(" -> ", 1)[1].strip()
        if xy == "??":
            untracked.append(ep)
            continue
        if "D" in xy:
            deleted.append(ep)
        if xy[0] not in (" ", "?"):
            staged.append(ep)
        if xy[1] not in (" ", "?") and "D" not in xy[1]:
            modified.append(ep)

files_changed = list(dict.fromkeys([*staged, *modified, *deleted, *untracked]))
head_proc = _run_git(toplevel, ["rev-parse", "--verify", "HEAD"])
has_head = head_proc.returncode == 0
head_short = head_proc.stdout.decode("utf-8", errors="replace").strip()[:12] if has_head else ""
br_proc = _run_git(toplevel, ["rev-parse", "--abbrev-ref", "HEAD"])
branch = br_proc.stdout.decode("utf-8", errors="replace").strip() if br_proc.returncode == 0 else ""

diff_base = ["HEAD"] if has_head else []
stat_proc = _run_git(toplevel, ["diff", "--stat", *diff_base, *pathspec])
stats_text = stat_proc.stdout.decode("utf-8", errors="replace").strip() if stat_proc.returncode == 0 else ""

if action == "status" or (stat_only and action == "diff"):
    sys.stdout.write(json.dumps({
        "ok": True,
        "action": action,
        "is_git_repo": True,
        "branch": branch,
        "head_short": head_short,
        "clean": len(files_changed) == 0,
        "staged": staged,
        "modified": modified,
        "untracked": untracked,
        "deleted": deleted,
        "files_changed": files_changed,
        "stats": stats_text,
        "diff": "",
        "truncated": False,
    }, ensure_ascii=False))
    raise SystemExit(0)

parts = []
diff_proc = _run_git(toplevel, ["diff", *diff_base, *pathspec], timeout=20.0)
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
        if b"\x00" in u_raw[:8192]:
            continue
        u_lines = u_raw.decode("utf-8", errors="replace").splitlines()
        u_diff = "\n".join(difflib.unified_diff([], u_lines, fromfile="/dev/null", tofile=f"b/{u_rel}", lineterm=""))
        if u_diff:
            parts.append(u_diff)

full_diff = "\n".join(parts)
cap = 2 * 1024 * 1024 if action == "export_patch" else max(1000, min(max_chars, 200000))
truncated = False
if len(full_diff) > cap:
    full_diff = full_diff[:cap]
    truncated = True

out = {
    "ok": True,
    "action": action,
    "is_git_repo": True,
    "branch": branch,
    "head_short": head_short,
    "clean": len(files_changed) == 0,
    "staged": staged,
    "modified": modified,
    "untracked": untracked,
    "deleted": deleted,
    "files_changed": files_changed,
    "stats": stats_text,
    "diff": full_diff,
    "truncated": truncated,
}
if action == "export_patch":
    out["patch_text"] = full_diff
sys.stdout.write(json.dumps(out, ensure_ascii=False))
"""


def inspect_container_coding_diff(
    docker_bin: str,
    container_name: str,
    *,
    env: dict[str, str] | None = None,
    action: str = "diff",
    path: str = "",
    stat_only: bool = False,
    include_untracked: bool = True,
    max_chars: int = 40_000,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Inspect /work/repo git status and diff via docker exec without blocking agent RPC lock."""
    cmd = [docker_bin, "exec", "-i", container_name, "python3", "-I", "-c", _CONTAINER_CODING_DIFF_SCRIPT]
    payload = {
        "action": str(action or "diff"),
        "path": str(path or ""),
        "stat_only": bool(stat_only),
        "include_untracked": bool(include_untracked),
        "max_chars": int(max_chars or 40_000),
    }
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=max(1.0, float(timeout)),
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[:400]
        raise RuntimeError(f"容器代码 Diff 检查失败 (rc={proc.returncode}): {err or 'unknown error'}")
    raw_out = proc.stdout.decode("utf-8", errors="replace").strip()
    data = json.loads(raw_out or "{}")
    if not isinstance(data, dict):
        raise RuntimeError("容器代码 Diff 返回无效响应")
    return data


class CodingRepoSnapshotStore:
    """Persistent /work/repo tarball snapshot index and pending restore queue."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        local_dir: str | None = None,
        storage: Any | None = None,
    ) -> None:
        self.db_path = db_path or database_path()
        self._storage = storage if storage is not None else build_workspace_storage(self.db_path)
        if local_dir is not None:
            self._local_dir = os.path.abspath(local_dir)
        elif is_postgres_url(self.db_path):
            self._local_dir = os.path.abspath(os.path.join(os.path.dirname(database_path()), ".coding_repo_snapshots"))
        else:
            self._local_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(self.db_path)), ".coding_repo_snapshots"))

    def _blob_key(
        self,
        *,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        bot_id: str,
        sha256: str,
    ) -> str:
        safe_issuer = (issuer or "local").replace("/", "_").replace("..", "_")
        safe_tenant = (tenant_id or "default").replace("/", "_").replace("..", "_")
        safe_owner = (owner_subject or "local").replace("/", "_").replace("..", "_")
        safe_bot = (bot_id or "bot").replace("/", "_").replace("..", "_")
        return f"coding-repo-snapshots/{safe_issuer}/{safe_tenant}/{safe_owner}/{safe_bot}/{sha256}.tar.gz"

    def _write_blob(self, blob_key: str, data: bytes, sha256: str) -> None:
        if getattr(self._storage, "is_cloud", False):
            self._storage.put_bytes(blob_key, data, content_type="application/gzip", sha256=sha256)
            return
        os.makedirs(self._local_dir, exist_ok=True)
        dest = os.path.join(self._local_dir, f"{sha256}.tar.gz")
        if not os.path.isfile(dest):
            tmp_path = f"{dest}.{uuid.uuid4().hex[:8]}.tmp"
            with open(tmp_path, "wb") as fh:
                fh.write(data)
            os.replace(tmp_path, dest)

    def _read_blob(self, blob_key: str, sha256: str) -> bytes | None:
        if getattr(self._storage, "is_cloud", False):
            return self._storage.get_bytes(blob_key)
        dest = os.path.join(self._local_dir, f"{sha256}.tar.gz")
        if not os.path.isfile(dest):
            return None
        with open(dest, "rb") as fh:
            return fh.read()

    def save_bundle(
        self,
        bundle_bytes: bytes,
        *,
        sha256: str,
        file_count: int = 0,
        bot_id: str,
        run_id: str = "",
        step_number: int = 0,
        branch_id: str = "",
        kind: str = "auto",
        label: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        deduplicate: bool = True,
    ) -> dict[str, Any] | None:
        raw = bytes(bundle_bytes or b"")
        if not raw or not sha256:
            return None
        if deduplicate:
            latest = self.list_snapshots(
                bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                limit=1,
            )
            if latest and latest[0]["sha256"] == sha256 and not branch_id:
                return None

        blob_key = self._blob_key(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
            sha256=sha256,
        )
        self._write_blob(blob_key, raw, sha256)

        snap_id = f"rsnap_{uuid.uuid4().hex[:16]}"
        now = time.time()
        conn = _ensure_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO sandbox_repo_snapshots (
                    snapshot_id, bot_id, run_id, step_number, branch_id, kind, label,
                    sha256, blob_key, size_bytes, file_count, issuer, tenant_id, owner_subject, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap_id,
                    str(bot_id),
                    str(run_id or ""),
                    int(step_number or 0),
                    str(branch_id or ""),
                    str(kind or "auto"),
                    str(label or "")[:200],
                    str(sha256),
                    blob_key,
                    len(raw),
                    int(file_count or 0),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    now,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                "SELECT * FROM sandbox_repo_snapshots WHERE snapshot_id = ?",
                (snap_id,),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def attach_branch(
        self,
        snapshot_id: str,
        branch_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> None:
        if not snapshot_id or not branch_id:
            return
        conn = _ensure_schema(self.db_path)
        try:
            conn.execute(
                """
                UPDATE sandbox_repo_snapshots
                SET branch_id = ?
                WHERE snapshot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (str(branch_id), str(snapshot_id), str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local")),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_snapshots(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = _ensure_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM sandbox_repo_snapshots
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(bot_id),
                    max(1, min(int(limit or 50), 200)),
                ),
            ).fetchall()
            return [_decode_row(r) for r in rows]
        finally:
            conn.close()

    def get_snapshot(
        self,
        snapshot_id: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        conn = _ensure_schema(self.db_path)
        try:
            if bot_id is not None:
                row = conn.execute(
                    """
                    SELECT * FROM sandbox_repo_snapshots
                    WHERE snapshot_id = ? AND bot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                    """,
                    (str(snapshot_id), str(bot_id), str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local")),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM sandbox_repo_snapshots
                    WHERE snapshot_id = ? AND issuer = ? AND tenant_id = ? AND owner_subject = ?
                    """,
                    (str(snapshot_id), str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local")),
                ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def find_latest_before(
        self,
        bot_id: str,
        cutoff_ts: float,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM sandbox_repo_snapshots
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ? AND created_at <= ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(bot_id),
                    float(cutoff_ts),
                ),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def find_latest_for_branch(
        self,
        bot_id: str,
        branch_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        if not branch_id:
            return None
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM sandbox_repo_snapshots
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ? AND branch_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    str(bot_id),
                    str(branch_id),
                ),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def load_bundle_bytes(self, snapshot: dict[str, Any]) -> bytes | None:
        return self._read_blob(str(snapshot.get("blob_key") or ""), str(snapshot.get("sha256") or ""))

    def set_pending_restore(
        self,
        bot_id: str,
        snapshot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> None:
        skey = _scope_key(issuer, tenant_id, owner_subject, bot_id)
        now = time.time()
        conn = _ensure_schema(self.db_path)
        try:
            conn.execute(
                "DELETE FROM sandbox_repo_pending_restores WHERE scope_key = ?",
                (skey,),
            )
            conn.execute(
                """
                INSERT INTO sandbox_repo_pending_restores (scope_key, snapshot_id, updated_at)
                VALUES (?, ?, ?)
                """,
                (skey, str(snapshot_id), now),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def peek_pending_restore(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> str | None:
        skey = _scope_key(issuer, tenant_id, owner_subject, bot_id)
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT snapshot_id FROM sandbox_repo_pending_restores WHERE scope_key = ?",
                (skey,),
            ).fetchone()
            return str(row["snapshot_id"]) if row is not None else None
        finally:
            conn.close()

    def consume_pending_restore(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> tuple[dict[str, Any], bytes] | None:
        skey = _scope_key(issuer, tenant_id, owner_subject, bot_id)
        conn = _ensure_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT snapshot_id FROM sandbox_repo_pending_restores WHERE scope_key = ?",
                (skey,),
            ).fetchone()
            if row is None:
                return None
            snap_id = str(row["snapshot_id"])
            conn.execute(
                "DELETE FROM sandbox_repo_pending_restores WHERE scope_key = ?",
                (skey,),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        snap = self.get_snapshot(
            snap_id,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if snap is None:
            return None
        bundle = self.load_bundle_bytes(snap)
        if not bundle:
            return None
        return snap, bundle

    def capture_from_executor(
        self,
        executor: Any,
        *,
        bot_id: str,
        run_id: str = "",
        step_number: int = 0,
        branch_id: str = "",
        kind: str = "auto",
        label: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        deduplicate: bool = True,
    ) -> dict[str, Any] | None:
        if executor is None or not hasattr(executor, "coding_repo_snapshot"):
            return None
        res = executor.coding_repo_snapshot()
        if not isinstance(res, dict) or not res.get("ok") or res.get("empty"):
            return None
        bundle = res.get("bundle_bytes")
        sha = str(res.get("sha256") or "")
        if not bundle or not sha:
            return None
        return self.save_bundle(
            bundle,
            sha256=sha,
            file_count=int(res.get("file_count") or 0),
            bot_id=bot_id,
            run_id=run_id,
            step_number=step_number,
            branch_id=branch_id,
            kind=kind,
            label=label,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            deduplicate=deduplicate,
        )

    def restore_pending_to_executor(
        self,
        executor: Any,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any] | None:
        if executor is None or not hasattr(executor, "coding_repo_restore"):
            return None
        pending = self.consume_pending_restore(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if pending is None:
            return None
        snap, bundle = pending
        with suppress(Exception):
            res = executor.coding_repo_restore(bundle)
            if isinstance(res, dict) and res.get("ok"):
                return {"snapshot_id": snap["snapshot_id"], **res}
        logger.warning("Pending /work/repo snapshot restore failed for bot=%s snap=%s", bot_id, snap.get("snapshot_id"))
        return None


__all__ = [
    "CodingRepoSnapshotStore",
    "SANDBOX_REPO_SNAPSHOT_SCHEMA_SQL",
    "inspect_container_coding_diff",
    "reset_repo_snapshot_schema_cache",
]
