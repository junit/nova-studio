"""Shadow Git workspace snapshots, diff, and safe revert (inspired by opencode).

Stores an isolated bare Git directory outside the workspace (e.g.
``<runtime_dir>/.shadow-git``) so user/bot files remain clean without a
visible ``.git`` folder. Every index operation uses a unique temporary
``GIT_INDEX_FILE`` so concurrent callers never collide on ``index.lock``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from .agent_workspace import AgentWorkspaceService, _workspace_scope_key
from .loop_hooks import AgentLoopHook, LoopHookContext
from .workspace_storage import WorkspaceStorageBackend, build_workspace_storage

logger = logging.getLogger("tim.agent.workspace_snapshot")

_TREE_ID_RE = re.compile(r"^[0-9a-f]{40,64}$")
_EXCLUDE_LINES = (".shadow-git/", ".history.lock", "inputs/", "*.tmp", "*.pyc", "__pycache__/")
MAX_SNAPSHOT_FILE_BYTES = 5 * 1024 * 1024
MAX_SNAPSHOT_BUNDLE_BYTES = 20 * 1024 * 1024
WORKSPACE_MUTATING_TOOLS = frozenset(
    {
        "write_workspace_file",
        "edit_workspace_file",
        "delete_workspace_file",
        "run_python",
        "sandbox_shell",
        "sandbox_edit",
        "sandbox_write",
        "sandbox_diff",
    }
)

SHADOW_SNAPSHOT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_workspace_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    step_number INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'manual',
    tree_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '{}',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_ws_snapshots_scope
    ON agent_workspace_snapshots(issuer, tenant_id, owner_subject, bot_id, created_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_workspace_snapshot_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _validate_tree_id(tree_id: str) -> str:
    clean = str(tree_id or "").strip().lower()
    if not _TREE_ID_RE.match(clean):
        raise ValueError("无效的快照树哈希")
    return clean


def _ensure_snapshot_schema(db_path: str) -> Any:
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
                connection.executescript(SHADOW_SNAPSHOT_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_snapshot_row(row: Any) -> dict[str, Any]:
    raw_summary = str(row["summary_json"] or "{}")
    try:
        summary = json.loads(raw_summary)
    except ValueError:
        summary = {}
    if not isinstance(summary, dict):
        summary = {}
    return {
        "snapshot_id": str(row["snapshot_id"]),
        "bot_id": str(row["bot_id"]),
        "run_id": str(row["run_id"] or ""),
        "step_number": int(row["step_number"] or 0),
        "kind": str(row["kind"] or "manual"),
        "tree_id": str(row["tree_id"]),
        "label": str(row["label"] or ""),
        "summary": summary,
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "created_at": float(row["created_at"] or 0.0),
    }


def _git_env(env_extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"),
        "HOME": os.environ.get("HOME", ""),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "LC_ALL": "C",
    }
    if env_extra:
        env.update(env_extra)
    return env


class ShadowGitRepo:
    """Isolated bare shadow Git repository attached to an external worktree."""

    def __init__(self, work_tree: str, git_dir: str) -> None:
        self.work_tree = os.path.abspath(str(work_tree))
        self.git_dir = os.path.abspath(str(git_dir))

    @staticmethod
    def is_available() -> bool:
        return shutil.which("git") is not None

    def _run_git(
        self,
        args: list[str],
        *,
        env_extra: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["git", "--git-dir", self.git_dir, "--work-tree", self.work_tree, *args]
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env(env_extra),
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"git {' '.join(args[:2])} failed ({proc.returncode}): {err}")
        return proc

    def ensure_initialized(self) -> None:
        os.makedirs(self.work_tree, exist_ok=True)
        os.makedirs(os.path.dirname(self.git_dir), exist_ok=True)
        head_path = os.path.join(self.git_dir, "HEAD")
        if not os.path.exists(head_path):
            proc = subprocess.run(
                ["git", "init", "--bare", self.git_dir],
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_git_env(),
                timeout=15.0,
                check=False,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"git init --bare failed ({proc.returncode}): {err}")
            for key, value in (
                ("core.autocrlf", "false"),
                ("core.quotepath", "false"),
                ("gc.auto", "0"),
            ):
                self._run_git(["config", key, value])

        exclude_path = os.path.join(self.git_dir, "info", "exclude")
        os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
        existing = ""
        if os.path.exists(exclude_path):
            with open(exclude_path, encoding="utf-8", errors="replace") as fh:
                existing = fh.read()
        existing_lines = {line.strip() for line in existing.splitlines()}
        missing = [line for line in _EXCLUDE_LINES if line not in existing_lines]
        if missing:
            with open(exclude_path, "a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                for line in missing:
                    fh.write(f"{line}\n")

    def _temp_index_path(self) -> str:
        return os.path.join(self.git_dir, f"index.tmp.{uuid.uuid4().hex}")

    @staticmethod
    def _cleanup_index(path: str) -> None:
        for candidate in (path, f"{path}.lock"):
            try:
                if os.path.exists(candidate):
                    os.remove(candidate)
            except OSError:
                pass

    def _oversized_rel_paths(self) -> list[str]:
        oversized: list[str] = []
        if not os.path.isdir(self.work_tree):
            return oversized
        for dirpath, dirnames, filenames in os.walk(self.work_tree):
            dirnames[:] = [d for d in dirnames if d not in {".shadow-git", "inputs", "__pycache__"}]
            for fn in filenames:
                if fn.endswith((".tmp", ".pyc")) or fn == ".history.lock":
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    if os.path.getsize(full) > MAX_SNAPSHOT_FILE_BYTES:
                        rel = os.path.relpath(full, self.work_tree).replace(os.sep, "/")
                        oversized.append(rel)
                except OSError:
                    continue
        return oversized

    def has_tree(self, tree_id: str) -> bool:
        clean = _validate_tree_id(tree_id)
        if not os.path.exists(os.path.join(self.git_dir, "HEAD")):
            return False
        cmd = ["git", "--git-dir", self.git_dir, "cat-file", "-e", f"{clean}^{{tree}}"]
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env(),
            timeout=10.0,
            check=False,
        )
        return proc.returncode == 0

    def export_tree_bundle(self, tree_id: str) -> bytes:
        clean = _validate_tree_id(tree_id)
        self.ensure_initialized()
        if not self.has_tree(clean):
            raise FileNotFoundError(f"本地影子 Git 仓库缺少树对象: {clean}")
        commit_env = {
            "GIT_AUTHOR_NAME": "nova",
            "GIT_AUTHOR_EMAIL": "nova@local",
            "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
            "GIT_COMMITTER_NAME": "nova",
            "GIT_COMMITTER_EMAIL": "nova@local",
            "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
        }
        commit_proc = self._run_git(
            ["commit-tree", clean, "-m", "snapshot"],
            env_extra=commit_env,
        )
        commit_id = _validate_tree_id(commit_proc.stdout.strip())
        temp_ref = f"refs/nova-bundle/{uuid.uuid4().hex}"
        temp_path = os.path.join(self.git_dir, f"bundle.{uuid.uuid4().hex}.tmp")
        try:
            self._run_git(["update-ref", temp_ref, commit_id])
            self._run_git(["bundle", "create", temp_path, temp_ref], timeout=30.0)
            with open(temp_path, "rb") as fh:
                return fh.read()
        finally:
            try:
                subprocess.run(
                    ["git", "--git-dir", self.git_dir, "update-ref", "-d", temp_ref],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    env=_git_env(),
                    timeout=10.0,
                    check=False,
                )
            except Exception:
                pass
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    def import_tree_bundle(self, tree_id: str, bundle_bytes: bytes) -> bool:
        clean = _validate_tree_id(tree_id)
        if not bundle_bytes:
            return False
        self.ensure_initialized()
        temp_path = os.path.join(self.git_dir, f"bundle.{uuid.uuid4().hex}.tmp")
        try:
            with open(temp_path, "wb") as fh:
                fh.write(bundle_bytes)
                fh.flush()
            self._run_git(["bundle", "unbundle", temp_path], timeout=30.0)
            return self.has_tree(clean)
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    def capture_tree(self) -> str:
        self.ensure_initialized()
        tmp_index = self._temp_index_path()
        try:
            env = {"GIT_INDEX_FILE": tmp_index}
            oversized = self._oversized_rel_paths()
            if oversized:
                pathspecs = [".", *(f":(exclude){p}" for p in oversized)]
                self._run_git(["add", "-A", "--", *pathspecs], env_extra=env)
            else:
                self._run_git(["add", "-A"], env_extra=env)
            tree_proc = self._run_git(["write-tree"], env_extra=env)
            return _validate_tree_id(tree_proc.stdout.strip())
        finally:
            self._cleanup_index(tmp_index)

    def diff_trees(
        self,
        from_tree: str,
        to_tree: str | None = None,
        *,
        max_patch_chars: int = 32_000,
    ) -> dict[str, Any]:
        src = _validate_tree_id(from_tree)
        dst = _validate_tree_id(to_tree) if to_tree is not None else self.capture_tree()
        if src == dst:
            return {
                "from_tree": src,
                "to_tree": dst,
                "changed": False,
                "files": [],
                "patch": "",
                "truncated": False,
            }

        status_map: dict[str, str] = {}
        name_status_out = self._run_git(["diff", "--name-status", src, dst]).stdout
        for line in name_status_out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            code = parts[0].strip()
            path = parts[-1].strip()
            if path:
                status_map[path] = code

        files: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        numstat_out = self._run_git(["diff", "--numstat", src, dst]).stdout
        for line in numstat_out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            added_raw, deleted_raw, path = parts[0].strip(), parts[1].strip(), parts[-1].strip()
            added = int(added_raw) if added_raw.isdigit() else 0
            deleted = int(deleted_raw) if deleted_raw.isdigit() else 0
            seen_paths.add(path)
            files.append(
                {
                    "path": path,
                    "status": status_map.get(path, "M"),
                    "added": added,
                    "deleted": deleted,
                }
            )
        for path, code in status_map.items():
            if path not in seen_paths:
                files.append({"path": path, "status": code, "added": 0, "deleted": 0})

        raw_patch = self._run_git(["diff", "--no-color", src, dst]).stdout
        limit = max(0, int(max_patch_chars))
        truncated = limit > 0 and len(raw_patch) > limit
        patch = raw_patch[:limit] if truncated else raw_patch
        return {
            "from_tree": src,
            "to_tree": dst,
            "changed": bool(files),
            "files": files,
            "patch": patch,
            "truncated": truncated,
        }

    def restore_tree(self, tree_id: str) -> dict[str, Any]:
        target = _validate_tree_id(tree_id)
        self.ensure_initialized()
        backup_tree_id = self.capture_tree()
        if backup_tree_id == target:
            return {
                "restored_tree_id": target,
                "backup_tree_id": backup_tree_id,
                "diff": self.diff_trees(backup_tree_id, target),
            }

        tmp_index = self._temp_index_path()
        try:
            env = {"GIT_INDEX_FILE": tmp_index}
            self._run_git(["read-tree", "--reset", target], env_extra=env)
            self._run_git(["checkout-index", "-a", "-f"], env_extra=env)
            self._run_git(
                ["clean", "-fd", "-e", ".shadow-git", "-e", ".history.lock"],
                env_extra=env,
            )
        finally:
            self._cleanup_index(tmp_index)

        return {
            "restored_tree_id": target,
            "backup_tree_id": backup_tree_id,
            "diff": self.diff_trees(backup_tree_id, target),
        }


class WorkspaceSnapshotStore:
    """SQLite/PostgreSQL metadata store for shadow Git workspace snapshots."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        storage: WorkspaceStorageBackend | None = None,
    ) -> None:
        self.db_path = database_path(db_path)
        self._storage = storage if storage is not None else build_workspace_storage(self.db_path)

    def _bundle_key(
        self,
        *,
        bot_id: str,
        tree_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> str:
        scope_key = _workspace_scope_key(issuer, tenant_id, owner_subject, bot_id)
        clean_tree = _validate_tree_id(tree_id)
        return self._storage.object_key(scope_key, f".shadow-git/trees/{clean_tree}.bundle")

    def sync_tree_to_cloud(
        self,
        repo: ShadowGitRepo,
        tree_id: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> bool:
        if not self._storage.is_cloud:
            return False
        try:
            bundle = repo.export_tree_bundle(tree_id)
            if len(bundle) > MAX_SNAPSHOT_BUNDLE_BYTES:
                logger.warning(
                    "Snapshot bundle %s (%d bytes) exceeds %d byte cap; skipping cloud sync",
                    tree_id,
                    len(bundle),
                    MAX_SNAPSHOT_BUNDLE_BYTES,
                )
                return False
            digest = hashlib.sha256(bundle).hexdigest().lower()
            key = self._bundle_key(
                bot_id=bot_id,
                tree_id=tree_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            self._storage.put_bytes(
                key,
                bundle,
                content_type="application/x-git-bundle",
                sha256=digest,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to sync shadow Git tree %s to cloud: %s", tree_id, exc)
            return False

    def ensure_tree_local(
        self,
        repo: ShadowGitRepo,
        tree_id: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> bool:
        if repo.has_tree(tree_id):
            return True
        if not self._storage.is_cloud:
            return False
        key = self._bundle_key(
            bot_id=bot_id,
            tree_id=tree_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        data = self._storage.get_bytes(key)
        if not data:
            return False
        return repo.import_tree_bundle(tree_id, data)

    def _workspace_service(
        self,
        work_tree: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> AgentWorkspaceService:
        return AgentWorkspaceService(
            work_tree,
            db_path=self.db_path,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            storage=self._storage,
        )

    def _insert_snapshot_row(
        self,
        *,
        bot_id: str,
        tree_id: str,
        run_id: str = "",
        step_number: int = 0,
        label: str = "",
        kind: str = "manual",
        summary: dict[str, Any] | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        snapshot_id = f"snap_{uuid.uuid4().hex[:16]}"
        now = time.time()
        clean_tree = _validate_tree_id(tree_id)
        summary_json = json.dumps(summary or {}, ensure_ascii=False, default=str)

        conn = _ensure_snapshot_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_workspace_snapshots (
                    snapshot_id, bot_id, run_id, step_number, kind, tree_id,
                    label, summary_json, issuer, tenant_id, owner_subject, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    str(bot_id),
                    str(run_id or ""),
                    int(step_number or 0),
                    str(kind or "manual")[:40],
                    clean_tree,
                    str(label or "")[:160],
                    summary_json,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    now,
                ),
            )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_workspace_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            return _decode_snapshot_row(saved)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def capture_snapshot(
        self,
        work_tree: str,
        git_dir: str,
        *,
        bot_id: str,
        run_id: str = "",
        step_number: int = 0,
        label: str = "",
        kind: str = "manual",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        deduplicate_same_tree: bool = False,
    ) -> dict[str, Any] | None:
        repo = ShadowGitRepo(work_tree, git_dir)
        tree_id = repo.capture_tree()
        cloud_synced = self.sync_tree_to_cloud(
            repo,
            tree_id,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        latest_list = self.list_snapshots(
            bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            limit=1,
        )
        previous = latest_list[0] if latest_list else None
        if deduplicate_same_tree and previous is not None and previous["tree_id"] == tree_id:
            return None

        changed_files = 0
        if previous is not None:
            try:
                if self.ensure_tree_local(
                    repo,
                    previous["tree_id"],
                    bot_id=bot_id,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                ):
                    diff = repo.diff_trees(previous["tree_id"], tree_id, max_patch_chars=0)
                    changed_files = len(diff["files"])
            except Exception:
                changed_files = 0
        summary: dict[str, Any] = {"changed_files": changed_files}
        if self._storage.is_cloud:
            summary["cloud_synced"] = cloud_synced
        return self._insert_snapshot_row(
            bot_id=bot_id,
            tree_id=tree_id,
            run_id=run_id,
            step_number=step_number,
            label=label,
            kind=kind,
            summary=summary,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    def list_snapshots(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = _ensure_snapshot_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_workspace_snapshots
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
            return [_decode_snapshot_row(row) for row in rows]
        finally:
            conn.close()

    def get_snapshot(
        self,
        snapshot_id: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        conn = _ensure_snapshot_schema(self.db_path)
        try:
            clauses = ["snapshot_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(snapshot_id), str(issuer or ""), str(tenant_id or "")]
            if bot_id is not None:
                clauses.append("bot_id = ?")
                params.append(str(bot_id))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_workspace_snapshots WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_snapshot_row(row) if row is not None else None
        finally:
            conn.close()

    def diff_snapshot(
        self,
        snapshot_id: str,
        work_tree: str,
        git_dir: str,
        *,
        compare_to_snapshot_id: str | None = None,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any]:
        target = self.get_snapshot(
            snapshot_id,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if target is None:
            raise KeyError(f"未找到指定的快照: {snapshot_id}")

        to_tree: str | None = None
        if compare_to_snapshot_id:
            other = self.get_snapshot(
                compare_to_snapshot_id,
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            if other is None:
                raise KeyError(f"未找到对比快照: {compare_to_snapshot_id}")
            to_tree = other["tree_id"]

        repo = ShadowGitRepo(work_tree, git_dir)
        eff_bot_id = bot_id or target["bot_id"]
        eff_owner = owner_subject if owner_subject is not None else target["owner_subject"]
        if not self.ensure_tree_local(
            repo,
            target["tree_id"],
            bot_id=eff_bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=eff_owner,
        ):
            raise RuntimeError(f"无法获取快照对象 {target['tree_id']}（本地与云端均不存在）")
        if to_tree is not None:
            if not self.ensure_tree_local(
                repo,
                to_tree,
                bot_id=eff_bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=eff_owner,
            ):
                raise RuntimeError(f"无法获取对比快照对象 {to_tree}（本地与云端均不存在）")
        elif self._storage.is_cloud:
            self._workspace_service(
                work_tree,
                bot_id=eff_bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=eff_owner,
            ).hydrate_from_cloud()
        return repo.diff_trees(target["tree_id"], to_tree)

    def restore_tree_by_id(
        self,
        tree_id: str,
        work_tree: str,
        git_dir: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        backup_label: str = "",
        backup_kind: str = "pre_revert_backup",
    ) -> dict[str, Any]:
        clean_tree = _validate_tree_id(tree_id)
        ws_svc = (
            self._workspace_service(
                work_tree,
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            if self._storage.is_cloud
            else None
        )
        if ws_svc is not None:
            ws_svc.hydrate_from_cloud()
        repo = ShadowGitRepo(work_tree, git_dir)
        if not self.ensure_tree_local(
            repo,
            clean_tree,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        ):
            raise RuntimeError(f"无法获取快照对象 {clean_tree}（本地与云端均不存在）")
        restore_res = repo.restore_tree(clean_tree)
        backup_row: dict[str, Any] | None = None
        if restore_res["backup_tree_id"] != clean_tree:
            backup_synced = self.sync_tree_to_cloud(
                repo,
                restore_res["backup_tree_id"],
                bot_id=bot_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            backup_summary: dict[str, Any] = {"changed_files": len(restore_res["diff"]["files"])}
            if self._storage.is_cloud:
                backup_summary["cloud_synced"] = backup_synced
            backup_row = self._insert_snapshot_row(
                bot_id=bot_id,
                tree_id=restore_res["backup_tree_id"],
                label=backup_label or f"回退前备份（恢复至 {clean_tree[:12]}）",
                kind=backup_kind,
                summary=backup_summary,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
        if ws_svc is not None:
            ws_svc.publish_local_state_to_cloud(writable_only=True)
        return {
            "backup_snapshot": backup_row,
            "diff": restore_res["diff"],
        }

    def revert_to_snapshot(
        self,
        snapshot_id: str,
        work_tree: str,
        git_dir: str,
        *,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        target = self.get_snapshot(
            snapshot_id,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if target is None:
            raise KeyError(f"未找到指定的快照: {snapshot_id}")

        result = self.restore_tree_by_id(
            target["tree_id"],
            work_tree,
            git_dir,
            bot_id=bot_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            backup_label=f"回退前备份（恢复至 {target['snapshot_id']}）",
            backup_kind="pre_revert_backup",
        )
        return {
            "reverted_to": target,
            "backup_snapshot": result["backup_snapshot"],
            "diff": result["diff"],
        }

    def prune_old(self, max_age_seconds: float = 30 * 86400) -> int:
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_snapshot_schema(self.db_path)
        expired_tuples: list[tuple[str, str, str, str, str]] = []
        orphan_tuples: list[tuple[str, str, str, str, str]] = []
        try:
            if self._storage.is_cloud:
                rows = conn.execute(
                    """
                    SELECT DISTINCT issuer, tenant_id, owner_subject, bot_id, tree_id
                    FROM agent_workspace_snapshots
                    WHERE created_at < ?
                    """,
                    (cutoff,),
                ).fetchall()
                expired_tuples = [
                    (
                        str(r["issuer"] or ""),
                        str(r["tenant_id"] or ""),
                        str(r["owner_subject"] or "local"),
                        str(r["bot_id"]),
                        str(r["tree_id"]),
                    )
                    for r in rows
                ]
            cursor = conn.execute(
                "DELETE FROM agent_workspace_snapshots WHERE created_at < ?",
                (cutoff,),
            )
            deleted_count = int(getattr(cursor, "rowcount", 0) or 0)
            if self._storage.is_cloud and expired_tuples:
                for issuer, tenant_id, owner_subject, bot_id, tree_id in expired_tuples:
                    still_used = conn.execute(
                        """
                        SELECT 1 FROM agent_workspace_snapshots
                        WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                          AND bot_id = ? AND tree_id = ?
                        LIMIT 1
                        """,
                        (issuer, tenant_id, owner_subject, bot_id, tree_id),
                    ).fetchone()
                    if still_used is None:
                        orphan_tuples.append((issuer, tenant_id, owner_subject, bot_id, tree_id))
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        for issuer, tenant_id, owner_subject, bot_id, tree_id in orphan_tuples:
            try:
                key = self._bundle_key(
                    bot_id=bot_id,
                    tree_id=tree_id,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                )
                self._storage.delete_object(key)
            except Exception as exc:
                logger.debug("Failed to delete orphaned snapshot bundle %s: %s", tree_id, exc)
        return deleted_count


class WorkspaceSnapshotHook(AgentLoopHook):
    """Best-effort loop hook capturing shadow Git snapshots around mutating steps."""

    fail_closed: bool = False

    def __init__(
        self,
        store: WorkspaceSnapshotStore,
        *,
        work_tree: str,
        git_dir: str,
        run_id: str,
        bot_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        container_sync_fn: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._work_tree = work_tree
        self._git_dir = git_dir
        self._run_id = run_id
        self._bot_id = bot_id
        self._issuer = issuer
        self._tenant_id = tenant_id
        self._owner_subject = owner_subject
        self._container_sync_fn = container_sync_fn
        self._baseline_captured = False
        self._step_mutated = False
        self._sandbox_step_used = False

    def on_before_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        mutates_state: bool = False,
    ) -> None:
        del call_id
        if tool_name in {"run_python", "sandbox_shell", "sandbox_edit", "sandbox_write", "sandbox_diff"} and self._container_sync_fn is not None:
            # SandboxShellTool.is_mutating_call() returns False when publish_files is omitted
            # (including normal run and poll_bg completion), so always track sandbox steps here.
            self._sandbox_step_used = True
        elif not mutates_state or tool_name not in WORKSPACE_MUTATING_TOOLS:
            return
        else:
            self._step_mutated = True
        if self._baseline_captured or not os.path.isdir(self._work_tree):
            return
        try:
            if not ShadowGitRepo.is_available():
                return
            self._store.capture_snapshot(
                self._work_tree,
                self._git_dir,
                bot_id=self._bot_id,
                run_id=self._run_id,
                step_number=ctx.step_number,
                label=f"步骤 {ctx.step_number} 变更前基线 ({tool_name})",
                kind="pre_mutation",
                issuer=self._issuer,
                tenant_id=self._tenant_id,
                owner_subject=self._owner_subject,
                deduplicate_same_tree=True,
            )
            self._baseline_captured = True
        except Exception as exc:
            logger.debug("Pre-mutation snapshot skipped: %s", exc)

    def on_step_completed(self, ctx: LoopHookContext) -> None:
        mutated = self._step_mutated
        sandbox_used = self._sandbox_step_used
        if not mutated and not sandbox_used:
            return
        self._step_mutated = False
        self._sandbox_step_used = False
        synced_count = 0
        if sandbox_used and self._container_sync_fn is not None:
            with suppress(Exception):
                synced_count = int(self._container_sync_fn() or 0)
        if not mutated and synced_count <= 0:
            return
        if not os.path.isdir(self._work_tree):
            return
        try:
            if not ShadowGitRepo.is_available():
                return
            self._store.capture_snapshot(
                self._work_tree,
                self._git_dir,
                bot_id=self._bot_id,
                run_id=self._run_id,
                step_number=ctx.step_number,
                label=f"步骤 {ctx.step_number} 变更后快照",
                kind="post_step",
                issuer=self._issuer,
                tenant_id=self._tenant_id,
                owner_subject=self._owner_subject,
                deduplicate_same_tree=True,
            )
        except Exception as exc:
            logger.debug("Post-step snapshot skipped: %s", exc)


__all__ = [
    "MAX_SNAPSHOT_BUNDLE_BYTES",
    "MAX_SNAPSHOT_FILE_BYTES",
    "SHADOW_SNAPSHOT_SCHEMA_SQL",
    "ShadowGitRepo",
    "WORKSPACE_MUTATING_TOOLS",
    "WorkspaceSnapshotHook",
    "WorkspaceSnapshotStore",
    "reset_workspace_snapshot_schema_cache",
]
