"""Incremental bidirectional sync between container /work and AgentWorkspaceService."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import subprocess
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from ...namespace import get_env
from ..agent_workspace import (
    WRITABLE_WORKSPACE_AREAS,
    AgentWorkspaceService,
    normalize_workspace_rel_path,
)
from ..workspace_snapshot import ShadowGitRepo, WorkspaceSnapshotStore

MAX_WORK_SYNC_FILES = 200
MAX_WORK_SYNC_SINGLE_BYTES = 10 * 1024 * 1024
MAX_WORK_SYNC_TOTAL_BYTES = 25 * 1024 * 1024


def is_sandbox_auto_sync_work_enabled() -> bool:
    raw = str(get_env("SANDBOX_AUTO_SYNC_WORK", default="true") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}

_CONTAINER_PUSH_SCRIPT = r"""
import base64, json, os, posixpath, shutil, sys

payload = json.loads(sys.stdin.read() or "{}")
files = payload.get("files") or []
prune = bool(payload.get("prune_writable_areas"))
ensure_standard_dirs = bool(payload.get("ensure_standard_dirs"))
max_files = int(payload.get("max_files") or 200)
max_single = int(payload.get("max_single") or 10 * 1024 * 1024)
max_total = int(payload.get("max_total") or 25 * 1024 * 1024)
writable = ("notes", "drafts", "scripts", "outputs")

real_work = os.path.realpath("/work")
os.makedirs(real_work, exist_ok=True)
if ensure_standard_dirs:
    for area in writable:
        area_dir = os.path.join(real_work, area)
        if not os.path.islink(area_dir):
            os.makedirs(area_dir, exist_ok=True)

def _clean_rel(raw):
    text = str(raw or "").replace("\\", "/").strip()
    if not text or "\x00" in text or text.startswith("/"):
        return None
    parts = [p for p in text.split("/") if p]
    if not parts:
        return None
    for p in parts:
        if p in (".", "..") or p.startswith(".shadow-git") or p == ".history.lock":
            return None
    if parts[0].startswith(".") or parts[0] == "repo":
        return None
    norm = posixpath.normpath("/".join(parts))
    if not norm or norm in (".", "..") or norm.startswith("/"):
        return None
    return norm

keep_rels = set()
pushed = []
skipped = []
total_bytes = 0

for item in files[:max_files]:
    if not isinstance(item, dict):
        continue
    rel = _clean_rel(item.get("rel_path"))
    if not rel:
        skipped.append(str(item.get("rel_path") or ""))
        continue
    raw_b64 = str(item.get("content_b64") or "")
    try:
        data = base64.b64decode(raw_b64.encode("ascii"), validate=True)
    except Exception:
        skipped.append(rel)
        continue
    if len(data) > max_single or (total_bytes + len(data)) > max_total:
        skipped.append(rel)
        continue
    target = os.path.normpath(os.path.join(real_work, rel))
    if os.path.commonpath([real_work, target]) != real_work:
        skipped.append(rel)
        continue
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    real_parent = os.path.realpath(parent)
    if os.path.commonpath([real_work, real_parent]) != real_work:
        skipped.append(rel)
        continue
    if os.path.islink(target):
        skipped.append(rel)
        continue
    with open(target, "wb") as fh:
        fh.write(data)
    total_bytes += len(data)
    keep_rels.add(rel)
    pushed.append(rel)

pruned = []
if prune:
    for area in writable:
        area_root = os.path.join(real_work, area)
        if not os.path.isdir(area_root) or os.path.islink(area_root):
            continue
        for dirpath, dirnames, filenames in os.walk(area_root, topdown=False, followlinks=False):
            for fname in filenames:
                fpath = os.path.join(dirpath, fname)
                if os.path.islink(fpath):
                    continue
                rel_p = os.path.relpath(fpath, real_work).replace(os.sep, "/")
                if rel_p not in keep_rels:
                    try:
                        os.unlink(fpath)
                        pruned.append(rel_p)
                    except OSError:
                        pass
            for dname in dirnames:
                dpath = os.path.join(dirpath, dname)
                if os.path.islink(dpath):
                    continue
                try:
                    if not os.listdir(dpath):
                        os.rmdir(dpath)
                except OSError:
                    pass

sys.stdout.write(json.dumps({
    "ok": True,
    "pushed": pushed,
    "pushed_count": len(pushed),
    "pruned": pruned,
    "skipped": skipped,
}, ensure_ascii=False))
"""

_CONTAINER_PULL_SCRIPT = r"""
import base64, hashlib, json, os, posixpath, sys

payload = json.loads(sys.stdin.read() or "{}")
max_files = int(payload.get("max_files") or 200)
max_single = int(payload.get("max_single") or 10 * 1024 * 1024)
max_total = int(payload.get("max_total") or 25 * 1024 * 1024)
raw_only = payload.get("only_paths")

def _clean_only(raw):
    text = str(raw or "").replace("\\", "/").strip()
    if not text or "\x00" in text or text.startswith("/"):
        return None
    parts = [p for p in text.split("/") if p]
    if not parts:
        return None
    for p in parts:
        if p in (".", "..") or p.startswith(".") or p == ".history.lock":
            return None
    if parts[0] in ("inputs", "repo"):
        return None
    norm = posixpath.normpath("/".join(parts))
    if not norm or norm in (".", "..") or norm.startswith("/"):
        return None
    return norm

only_set = None
if raw_only is not None:
    only_set = set()
    for item in raw_only:
        cleaned = _clean_only(item)
        if cleaned:
            only_set.add(cleaned)
    if not only_set:
        sys.stdout.write(json.dumps({"ok": True, "files": [], "skipped": []}, ensure_ascii=False))
        raise SystemExit(0)

real_work = os.path.realpath("/work")
files = []
skipped = []
total_bytes = 0

if os.path.isdir(real_work):
    for dirpath, dirnames, filenames in os.walk(real_work, followlinks=False):
        rel_dir = os.path.relpath(dirpath, real_work).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        kept_dirs = []
        for d in sorted(dirnames):
            if d.startswith(".") or d == "__pycache__":
                continue
            if not rel_dir and d in ("inputs", "repo"):
                continue
            dpath = os.path.join(dirpath, d)
            if os.path.islink(dpath):
                skipped.append(f"{rel_dir}/{d}" if rel_dir else d)
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname.startswith(".") or fname.endswith((".pyc", ".tmp")):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            if only_set is not None and rel not in only_set:
                continue
            fpath = os.path.join(dirpath, fname)
            if os.path.islink(fpath):
                skipped.append(rel)
                continue
            real_f = os.path.realpath(fpath)
            if os.path.commonpath([real_work, real_f]) != real_work or not os.path.isfile(real_f):
                skipped.append(rel)
                continue
            if len(files) >= max_files:
                skipped.append(rel)
                continue
            try:
                size = os.path.getsize(real_f)
            except OSError:
                skipped.append(rel)
                continue
            if size > max_single or (total_bytes + size) > max_total:
                skipped.append(rel)
                continue
            try:
                with open(real_f, "rb") as fh:
                    data = fh.read()
            except OSError:
                skipped.append(rel)
                continue
            total_bytes += len(data)
            files.append({
                "rel_path": rel,
                "content_b64": base64.b64encode(data).decode("ascii"),
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })

sys.stdout.write(json.dumps({
    "ok": True,
    "files": files,
    "skipped": skipped,
}, ensure_ascii=False))
"""

_CONTAINER_MANIFEST_SCRIPT = r"""
import hashlib, json, os, sys

payload = json.loads(sys.stdin.read() or "{}")
max_files = int(payload.get("max_files") or 200)
max_single = int(payload.get("max_single") or 10 * 1024 * 1024)
max_total = int(payload.get("max_total") or 25 * 1024 * 1024)

real_work = os.path.realpath("/work")
files = []
skipped = []
total_bytes = 0

if os.path.isdir(real_work):
    for dirpath, dirnames, filenames in os.walk(real_work, followlinks=False):
        rel_dir = os.path.relpath(dirpath, real_work).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        kept_dirs = []
        for d in sorted(dirnames):
            if d.startswith(".") or d == "__pycache__":
                continue
            if not rel_dir and d in ("inputs", "repo"):
                continue
            dpath = os.path.join(dirpath, d)
            if os.path.islink(dpath):
                skipped.append(f"{rel_dir}/{d}" if rel_dir else d)
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname.startswith(".") or fname.endswith((".pyc", ".tmp")):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            fpath = os.path.join(dirpath, fname)
            if os.path.islink(fpath):
                skipped.append(rel)
                continue
            real_f = os.path.realpath(fpath)
            if os.path.commonpath([real_work, real_f]) != real_work or not os.path.isfile(real_f):
                skipped.append(rel)
                continue
            if len(files) >= max_files:
                skipped.append(rel)
                continue
            try:
                size = os.path.getsize(real_f)
            except OSError:
                skipped.append(rel)
                continue
            if size > max_single or (total_bytes + size) > max_total:
                skipped.append(rel)
                continue
            h = hashlib.sha256()
            try:
                with open(real_f, "rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
            except OSError:
                skipped.append(rel)
                continue
            total_bytes += size
            files.append({
                "rel_path": rel,
                "size_bytes": size,
                "sha256": h.hexdigest(),
            })

sys.stdout.write(json.dumps({
    "ok": True,
    "files": files,
    "skipped": skipped,
}, ensure_ascii=False))
"""


def map_container_rel_path_to_workspace(
    rel_path: str,
    *,
    include_top_level: bool = True,
) -> str | None:
    """Map a relative path inside container ``/work`` into a valid workspace path.

    - Preserves ``notes/``, ``drafts/``, ``scripts/``, ``outputs/`` paths.
    - Rejects ``inputs/``, dot-files/dirs, traversal segments, and empty paths.
    - When ``include_top_level`` is True (manual pull), maps top-level files directly
      under ``/work/`` into ``drafts/<name>``; when False (auto-sync), allows only the
      four standard writable areas.
    """
    text = str(rel_path or "").replace("\\", "/").strip()
    if not text or "\x00" in text or text.startswith("/"):
        return None
    parts = [p for p in text.split("/") if p]
    if not parts:
        return None
    for part in parts:
        if part in {".", ".."} or part.startswith(".") or part == ".history.lock":
            return None
    first = parts[0]
    if first in {"inputs", "repo"}:
        return None
    if not include_top_level and first not in WRITABLE_WORKSPACE_AREAS:
        return None
    norm = posixpath.normpath("/".join(parts))
    if not norm or norm in {".", ".."}:
        return None
    candidate = norm if first in WRITABLE_WORKSPACE_AREAS else f"drafts/{norm}"
    try:
        area, clean_rel = normalize_workspace_rel_path(candidate)
    except ValueError:
        return None
    if area not in WRITABLE_WORKSPACE_AREAS:
        return None
    return clean_rel


def _run_container_sync_script(
    docker_bin: str,
    container_name: str,
    script: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    cmd = [docker_bin, "exec", "-i", container_name, "python3", "-I", "-c", script]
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
        raise RuntimeError(f"容器 /work 同步失败 (rc={proc.returncode}): {err or 'unknown error'}")
    raw_out = proc.stdout.decode("utf-8", errors="replace").strip()
    data = json.loads(raw_out or "{}")
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError("容器 /work 同步返回无效响应")
    return data


def push_files_to_container(
    docker_bin: str,
    container_name: str,
    files: list[dict[str, str]],
    *,
    env: dict[str, str] | None = None,
    prune_writable_areas: bool = False,
    ensure_standard_dirs: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Push validated ``[{rel_path, content_b64}]`` payloads into container ``/work``."""
    return _run_container_sync_script(
        docker_bin,
        container_name,
        _CONTAINER_PUSH_SCRIPT,
        {
            "files": list(files or []),
            "prune_writable_areas": bool(prune_writable_areas),
            "ensure_standard_dirs": bool(ensure_standard_dirs),
            "max_files": MAX_WORK_SYNC_FILES,
            "max_single": MAX_WORK_SYNC_SINGLE_BYTES,
            "max_total": MAX_WORK_SYNC_TOTAL_BYTES,
        },
        env=env,
        timeout=timeout,
    )


def _normalize_only_paths(only_paths: list[str] | None) -> list[str] | None:
    if only_paths is None:
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in only_paths:
        text = str(raw or "").replace("\\", "/").strip()
        if not text or "\x00" in text or text.startswith("/"):
            continue
        parts = [p for p in text.split("/") if p]
        if not parts or any(p in {".", ".."} or p.startswith(".") or p == ".history.lock" for p in parts):
            continue
        if parts[0] == "inputs":
            continue
        norm = posixpath.normpath("/".join(parts))
        if not norm or norm in {".", ".."} or norm in seen:
            continue
        seen.add(norm)
        cleaned.append(norm)
    return cleaned


def pull_files_from_container(
    docker_bin: str,
    container_name: str,
    *,
    only_paths: list[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Pull eligible files from container ``/work`` (skipping ``inputs/``, dotfiles, symlinks)."""
    filtered_paths = _normalize_only_paths(only_paths)
    if filtered_paths is not None and not filtered_paths:
        return {"ok": True, "files": [], "skipped": []}
    payload: dict[str, Any] = {
        "max_files": MAX_WORK_SYNC_FILES,
        "max_single": MAX_WORK_SYNC_SINGLE_BYTES,
        "max_total": MAX_WORK_SYNC_TOTAL_BYTES,
    }
    if filtered_paths is not None:
        payload["only_paths"] = filtered_paths
    return _run_container_sync_script(
        docker_bin,
        container_name,
        _CONTAINER_PULL_SCRIPT,
        payload,
        env=env,
        timeout=timeout,
    )


def list_container_work_manifest(
    docker_bin: str,
    container_name: str,
    *,
    env: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Return metadata-only manifest (rel_path, size_bytes, sha256) of container ``/work``."""
    return _run_container_sync_script(
        docker_bin,
        container_name,
        _CONTAINER_MANIFEST_SCRIPT,
        {
            "max_files": MAX_WORK_SYNC_FILES,
            "max_single": MAX_WORK_SYNC_SINGLE_BYTES,
            "max_total": MAX_WORK_SYNC_TOTAL_BYTES,
        },
        env=env,
        timeout=timeout,
    )


def _host_workspace_hashes(workspace_service: AgentWorkspaceService) -> dict[str, str]:
    existing_hashes: dict[str, str] = {}
    with suppress(Exception):
        for entry in workspace_service.list_files():
            rel_key = str(entry.get("path") or entry.get("rel_path") or "").strip()
            if not rel_key:
                continue
            digest = str(entry.get("sha256") or "").strip().lower()
            if not digest:
                with suppress(Exception):
                    abs_path = workspace_service._abs_path(rel_key)
                    if os.path.isfile(abs_path):
                        h = hashlib.sha256()
                        with open(abs_path, "rb") as fh:
                            for chunk in iter(lambda: fh.read(65536), b""):
                                h.update(chunk)
                        digest = h.hexdigest().lower()
            existing_hashes[rel_key] = digest
    return existing_hashes


def compute_unsynced_work_files(
    workspace_service: AgentWorkspaceService,
    container_manifest_files: list[dict[str, Any]],
    *,
    include_top_level: bool = True,
) -> list[str]:
    """Compare container manifest sha256 hashes against host workspace and return unsynced paths."""
    existing_hashes = _host_workspace_hashes(workspace_service)
    unsynced: set[str] = set()
    for item in container_manifest_files or []:
        if not isinstance(item, dict):
            continue
        raw_rel = str(item.get("rel_path") or "").strip()
        ws_rel = map_container_rel_path_to_workspace(raw_rel, include_top_level=include_top_level)
        if not ws_rel:
            continue
        c_sha = str(item.get("sha256") or "").strip().lower()
        if not c_sha or existing_hashes.get(ws_rel) != c_sha:
            unsynced.add(ws_rel)
    return sorted(unsynced)


def compute_changed_container_paths(
    workspace_service: AgentWorkspaceService,
    container_manifest_files: list[dict[str, Any]],
    *,
    include_top_level: bool = False,
) -> list[str]:
    """Return sorted container relative paths that differ from host workspace by sha256."""
    existing_hashes = _host_workspace_hashes(workspace_service)
    changed: set[str] = set()
    for item in container_manifest_files or []:
        if not isinstance(item, dict):
            continue
        raw_rel = str(item.get("rel_path") or "").strip()
        ws_rel = map_container_rel_path_to_workspace(raw_rel, include_top_level=include_top_level)
        if not ws_rel:
            continue
        norm_container = posixpath.normpath("/".join(p for p in raw_rel.replace("\\", "/").split("/") if p))
        c_sha = str(item.get("sha256") or "").strip().lower()
        if not c_sha or existing_hashes.get(ws_rel) != c_sha:
            changed.add(norm_container)
    return sorted(changed)


def compute_workspace_sync_status(
    workspace_service: AgentWorkspaceService,
    container_manifest_files: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Classify container vs host workspace diffs without ever deleting host files."""
    existing_hashes = _host_workspace_hashes(workspace_service)
    unsynced: set[str] = set()
    auto_sync: set[str] = set()
    manual_only: set[str] = set()
    container_standard_rels: set[str] = set()

    for item in container_manifest_files or []:
        if not isinstance(item, dict):
            continue
        raw_rel = str(item.get("rel_path") or "").strip()
        std_rel = map_container_rel_path_to_workspace(raw_rel, include_top_level=False)
        any_rel = std_rel or map_container_rel_path_to_workspace(raw_rel, include_top_level=True)
        if not any_rel:
            continue
        if std_rel:
            container_standard_rels.add(std_rel)
        c_sha = str(item.get("sha256") or "").strip().lower()
        if not c_sha or existing_hashes.get(any_rel) != c_sha:
            unsynced.add(any_rel)
            if std_rel:
                auto_sync.add(std_rel)
            else:
                norm_container = posixpath.normpath(
                    "/".join(p for p in raw_rel.replace("\\", "/").split("/") if p)
                )
                manual_only.add(norm_container)

    host_only = sorted(
        rel
        for rel in existing_hashes
        if (rel.split("/", 1)[0] in WRITABLE_WORKSPACE_AREAS) and (rel not in container_standard_rels)
    )
    return {
        "unsynced_files": sorted(unsynced),
        "auto_sync_files": sorted(auto_sync),
        "manual_only_files": sorted(manual_only),
        "host_only_files": host_only,
    }


def collect_host_workspace_payloads(
    workspace_service: AgentWorkspaceService,
    *,
    include_inputs: bool = False,
) -> tuple[list[dict[str, str]], list[str]]:
    """Collect host workspace files as ``[{rel_path, content_b64}]`` respecting sync limits."""
    payloads: list[dict[str, str]] = []
    skipped: list[str] = []
    total_bytes = 0
    items = workspace_service.list_files()
    for item in items:
        rel = str(item.get("path") or item.get("rel_path") or "").strip()
        area = str(item.get("area") or "").strip()
        if not rel:
            continue
        if not include_inputs and area == "inputs":
            continue
        if len(payloads) >= MAX_WORK_SYNC_FILES:
            skipped.append(rel)
            continue
        size = int(item.get("size_bytes") or 0)
        if size > MAX_WORK_SYNC_SINGLE_BYTES or (total_bytes + size) > MAX_WORK_SYNC_TOTAL_BYTES:
            skipped.append(rel)
            continue
        try:
            workspace_service._hydrate_if_needed(rel)
            abs_path = workspace_service._abs_path(rel)
            if not os.path.isfile(abs_path):
                skipped.append(rel)
                continue
            with open(abs_path, "rb") as fh:
                data = fh.read()
        except Exception:
            skipped.append(rel)
            continue
        if len(data) > MAX_WORK_SYNC_SINGLE_BYTES or (total_bytes + len(data)) > MAX_WORK_SYNC_TOTAL_BYTES:
            skipped.append(rel)
            continue
        total_bytes += len(data)
        payloads.append(
            {
                "rel_path": rel,
                "content_b64": base64.b64encode(data).decode("ascii"),
            }
        )
    return payloads, skipped


def apply_container_files_to_host_workspace(
    workspace_service: AgentWorkspaceService,
    snapshot_store: WorkspaceSnapshotStore | None,
    *,
    bot_id: str,
    work_tree: str,
    git_dir: str,
    files: list[dict[str, Any]],
    skipped_from_container: list[str] | None = None,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    label: str = "沙箱 /work 同步",
    include_top_level: bool = True,
    snapshot_kind: str = "sandbox_sync",
) -> dict[str, Any]:
    """Incrementally write changed container files into host workspace and capture a snapshot."""
    existing_hashes = _host_workspace_hashes(workspace_service)

    synced_files: list[str] = []
    unchanged_count = 0
    skipped: list[str] = [str(s) for s in (skipped_from_container or []) if str(s)]
    total_bytes = 0

    for item in files or []:
        if not isinstance(item, dict):
            continue
        raw_rel = str(item.get("rel_path") or "").strip()
        ws_rel = map_container_rel_path_to_workspace(raw_rel, include_top_level=include_top_level)
        if not ws_rel:
            if raw_rel:
                skipped.append(raw_rel)
            continue
        if len(synced_files) + unchanged_count >= MAX_WORK_SYNC_FILES:
            skipped.append(raw_rel)
            continue
        raw_b64 = str(item.get("content_b64") or "")
        try:
            data = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except Exception:
            skipped.append(raw_rel)
            continue
        if len(data) > MAX_WORK_SYNC_SINGLE_BYTES or (total_bytes + len(data)) > MAX_WORK_SYNC_TOTAL_BYTES:
            skipped.append(raw_rel)
            continue
        digest = hashlib.sha256(data).hexdigest().lower()
        total_bytes += len(data)
        if existing_hashes.get(ws_rel) == digest:
            unchanged_count += 1
            continue
        workspace_service.write_file(ws_rel, data)
        existing_hashes[ws_rel] = digest
        synced_files.append(ws_rel)

    snapshot_id: str | None = None
    if synced_files and snapshot_store is not None and ShadowGitRepo.is_available():
        with suppress(Exception):
            snap = snapshot_store.capture_snapshot(
                work_tree,
                git_dir,
                bot_id=bot_id,
                kind=snapshot_kind,
                label=label,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                deduplicate_same_tree=True,
            )
            if isinstance(snap, dict) and snap.get("snapshot_id"):
                snapshot_id = str(snap["snapshot_id"])

    return {
        "synced_files": synced_files,
        "unchanged_count": unchanged_count,
        "skipped": skipped,
        "snapshot_id": snapshot_id,
    }


def auto_sync_standard_areas_from_container(
    workspace_service: AgentWorkspaceService,
    snapshot_store: WorkspaceSnapshotStore | None,
    *,
    bot_id: str,
    work_tree: str,
    git_dir: str,
    fetch_manifest_fn: Callable[[], dict[str, Any]],
    pull_paths_fn: Callable[[list[str]], dict[str, Any]],
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    snapshot_kind: str = "sandbox_auto_sync",
    label: str = "沙箱 /work 自动增量同步",
) -> dict[str, Any]:
    """Manifest-first selective auto-sync restricted to the four standard writable areas."""
    if not is_sandbox_auto_sync_work_enabled():
        return {
            "synced_files": [],
            "unchanged_count": 0,
            "skipped": [],
            "snapshot_id": None,
            "disabled": True,
        }
    manifest = fetch_manifest_fn() or {}
    changed = compute_changed_container_paths(
        workspace_service,
        list(manifest.get("files") or []),
        include_top_level=False,
    )
    if not changed:
        return {
            "synced_files": [],
            "unchanged_count": 0,
            "skipped": list(manifest.get("skipped") or []),
            "snapshot_id": None,
        }
    pulled = pull_paths_fn(changed) or {}
    return apply_container_files_to_host_workspace(
        workspace_service,
        snapshot_store,
        bot_id=bot_id,
        work_tree=work_tree,
        git_dir=git_dir,
        files=list(pulled.get("files") or []),
        skipped_from_container=list(pulled.get("skipped") or []),
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
        label=label,
        include_top_level=False,
        snapshot_kind=snapshot_kind,
    )


__all__ = [
    "MAX_WORK_SYNC_FILES",
    "MAX_WORK_SYNC_SINGLE_BYTES",
    "MAX_WORK_SYNC_TOTAL_BYTES",
    "apply_container_files_to_host_workspace",
    "auto_sync_standard_areas_from_container",
    "collect_host_workspace_payloads",
    "compute_changed_container_paths",
    "compute_unsynced_work_files",
    "compute_workspace_sync_status",
    "is_sandbox_auto_sync_work_enabled",
    "list_container_work_manifest",
    "map_container_rel_path_to_workspace",
    "pull_files_from_container",
    "push_files_to_container",
]
