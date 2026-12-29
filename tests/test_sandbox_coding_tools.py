"""Tests for Stage 2 Batch 2B: container-native Coding tools, /work/repo isolation, and patch export."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import threading
import zipfile
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.agent.capabilities import (
    CAPABILITY_CATALOG,
    CapabilityContext,
    CapabilitySnapshot,
    build_capability_tools,
)
from core.agent.models import BotCapabilities
from core.agent.output_budget import resolve_tool_output_budget
from core.agent.permission_policy import (
    EXPLICIT_ACTIONS,
    extract_tool_action_and_resources,
)
from core.agent.sandbox import protocol as sb_proto
from core.agent.sandbox import work_sync
from core.agent.sandbox import worker as sb_worker
from core.agent.sandbox.protocol import BaseRpcSandboxExecutor
from core.agent.tool_coding import (
    SandboxDiffTool,
    SandboxEditTool,
    SandboxLsTool,
    SandboxReadTool,
    SandboxWriteTool,
)
from core.runtime_context import (
    read_only_mode_scope,
    runtime_auth_scope,
    runtime_untrusted_web_tainted,
)


class _DummyChannel:
    def send(self, message: dict[str, Any]) -> None:
        del message

    def recv(self) -> dict[str, Any]:
        raise EOFError


def _make_worker_session(work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> sb_worker._SandboxSession:
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_WORK_DIR", str(work_dir))
    return sb_worker._SandboxSession(_DummyChannel())


def _build_zip_bytes(entries: dict[str, bytes], *, symlink_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in entries.items():
            zf.writestr(rel, data)
        if symlink_name:
            info = zipfile.ZipInfo(symlink_name)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"/etc/passwd")
    return buf.getvalue()


def _build_targz_bytes(entries: dict[str, bytes], *, symlink_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in entries.items():
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if symlink_name:
            sym = tarfile.TarInfo(name=symlink_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)
    return buf.getvalue()


class _PipeRpcExecutor(BaseRpcSandboxExecutor):
    """Minimal BaseRpcSandboxExecutor running standalone worker.py over stdio pipes."""

    def __init__(self, work_dir: Path) -> None:
        super().__init__(timeout_seconds=15.0)
        self._work_dir = str(work_dir)
        self._proc: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()

    def _start_backend(self) -> None:
        import shutil

        repo_root = Path(__file__).resolve().parents[1]
        stage_dir = Path(self._work_dir).parent / f"opt_nova_{os.getpid()}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_root / "core" / "agent" / "executor_transport.py", stage_dir / "executor_transport.py")
        shutil.copy2(repo_root / "core" / "agent" / "file_capabilities.py", stage_dir / "file_capabilities.py")
        shutil.copy2(repo_root / "core" / "agent" / "sandbox" / "worker.py", stage_dir / "worker.py")
        env = dict(os.environ)
        env["NOVA_STUDIO_SANDBOX_WORK_DIR"] = self._work_dir
        self._proc = subprocess.Popen(
            [sys.executable, "-I", str(stage_dir / "worker.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def _is_backend_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _send_message(self, message: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        frame = sb_proto.pack_frame(message)
        with self._write_lock:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()

    def _recv_exact(self, stream: io.BufferedReader, n: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < n:
            part = stream.read(n - len(chunks))
            if not part:
                return b""
            chunks.extend(part)
        return bytes(chunks)

    def _recv_message(self, timeout: float) -> dict[str, Any] | None:
        del timeout
        assert self._proc is not None and self._proc.stdout is not None
        header = self._recv_exact(self._proc.stdout, 4)
        if len(header) < 4:
            return None
        (length,) = struct.unpack("!I", header)
        payload = self._recv_exact(self._proc.stdout, length)
        if len(payload) < length:
            return None
        return sb_proto.unpack_payload(payload)

    def _terminate_backend(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        with suppress(Exception):
            if proc.stdin:
                proc.stdin.close()
        with suppress(Exception):
            proc.terminate()
        with suppress(Exception):
            proc.wait(timeout=3.0)
        if proc.poll() is None:
            with suppress(Exception):
                proc.kill()
                proc.wait(timeout=2.0)


# ---------------------------------------------------------------------------
# 1. Worker-side unit tests
# ---------------------------------------------------------------------------


def test_worker_list_read_write_edit_and_ignore_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    session = _make_worker_session(tmp_path, monkeypatch)

    empty = session.coding_fs_list()
    assert empty["ok"] is True
    assert empty["exists"] is False
    assert empty["entries"] == []
    assert "extract_archive" in empty["hint"]

    w1 = session.coding_fs_write("src/app.py", "def greet():\n    return 'hi'\n")
    assert w1["ok"] is True
    assert w1["created"] is True
    assert w1["path"] == "repo/src/app.py"

    # overwrite=False refused
    w_dup = session.coding_fs_write("src/app.py", "x = 1\n", overwrite=False)
    assert w_dup["ok"] is False

    # populate ignored noise dirs + binary file
    (tmp_path / "repo" / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "repo" / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n")
    (tmp_path / "repo" / "__pycache__").mkdir(parents=True)
    (tmp_path / "repo" / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"\x00\x01\x02")
    (tmp_path / "repo" / "bin.dat").write_bytes(b"hello\x00world")

    ls_default = session.coding_fs_list()
    rels = [e["rel"] for e in ls_default["entries"]]
    assert "src/app.py" in rels
    assert not any("node_modules" in r or "__pycache__" in r for r in rels)

    ls_glob = session.coding_fs_list(glob="*.py")
    assert [e["rel"] for e in ls_glob["entries"]] == ["src/app.py"]

    ls_all = session.coding_fs_list(include_ignored=True, max_depth=4)
    assert any("node_modules" in e["rel"] for e in ls_all["entries"])

    rd = session.coding_fs_read("src/app.py", start_line=1, end_line=2)
    assert rd["ok"] is True
    assert rd["total_lines"] == 2
    assert "   1 | def greet():" in rd["content"]
    assert "   2 |     return 'hi'" in rd["content"]

    rd_bin = session.coding_fs_read("bin.dat")
    assert rd_bin["ok"] is False
    assert "二进制" in rd_bin["error"]

    # Unique edit + diff
    ed = session.coding_fs_edit("src/app.py", "return 'hi'", "return 'hello world'")
    assert ed["ok"] is True
    assert ed["replacements"] == 1
    assert "-    return 'hi'" in ed["diff"]
    assert "+    return 'hello world'" in ed["diff"]

    # Whitespace/indent mismatch hint
    ed_ws = session.coding_fs_edit("src/app.py", "def greet():\n  return 'hello world'", "def greet():\n  return 'x'")
    assert ed_ws["ok"] is False
    assert "缩进" in ed_ws["error"]

    # Ambiguous edit rejected unless replace_all=True
    session.coding_fs_write("src/dup.py", "x = 1\ny = 1\nz = 1\n")
    ed_amb = session.coding_fs_edit("src/dup.py", "= 1", "= 2")
    assert ed_amb["ok"] is False
    assert "3 处" in ed_amb["error"]
    assert "[1, 2, 3]" in ed_amb["error"]

    ed_exp = session.coding_fs_edit("src/dup.py", "= 1", "= 2", replace_all=True, expected_count=2)
    assert ed_exp["ok"] is False

    ed_all = session.coding_fs_edit("src/dup.py", "= 1", "= 2", replace_all=True, expected_count=3)
    assert ed_all["ok"] is True
    assert ed_all["replacements"] == 3


def test_worker_path_jailing_and_read_only_areas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    session = _make_worker_session(tmp_path, monkeypatch)
    outside = tmp_path.parent / f"{tmp_path.name}_outside.txt"
    outside.write_text("secret")
    (tmp_path / "repo").mkdir(parents=True, exist_ok=True)
    link_path = tmp_path / "repo" / "escape.txt"
    link_path.symlink_to(outside)

    try:
        assert session.coding_fs_read("/etc/passwd")["ok"] is False
        assert session.coding_fs_read("../secret.txt")["ok"] is False
        assert session.coding_fs_read("escape.txt")["ok"] is False
        assert session.coding_fs_write("escape.txt", "pwn")["ok"] is False
        assert session.coding_fs_write("inputs/data.csv", "pwn")["ok"] is False
        assert session.coding_fs_write("/work/inputs/data.csv", "pwn")["ok"] is False
        assert session.coding_fs_write(".git/config", "pwn")["ok"] is False
        assert session.coding_fs_write("bad\x00name.py", "pwn")["ok"] is False

        # Valid areas under /work
        assert session.coding_fs_write("scripts/helper.py", "print(1)\n")["path"] == "scripts/helper.py"
        assert session.coding_fs_write("/work/repo/a.py", "a = 1\n")["path"] == "repo/a.py"
        assert session.coding_fs_read("repo/a.py")["ok"] is True
    finally:
        with suppress(OSError):
            outside.unlink()


def test_worker_archive_extract_git_baseline_diff_and_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    session = _make_worker_session(tmp_path, monkeypatch)

    # Non-git fallback before extraction
    session.coding_fs_write("plain.txt", "hello\n")
    no_git = session.coding_fs_diff()
    assert no_git["ok"] is True
    assert no_git["is_git_repo"] is False

    # Keep a file in /work/scripts to verify clean_target only cleans /work/repo
    session.coding_fs_write("scripts/keep.py", "keep = True\n")

    # Malicious archives rejected
    zip_slip = _build_zip_bytes({"../evil.txt": b"boom"})
    import base64

    res_slip = session.coding_repo_extract(
        archive_name="evil.zip",
        archive_b64=base64.b64encode(zip_slip).decode("ascii"),
    )
    assert res_slip["ok"] is False

    tar_sym = _build_targz_bytes({"proj/a.py": b"1"}, symlink_name="proj/link")
    res_sym = session.coding_repo_extract(
        archive_name="sym.tar.gz",
        archive_b64=base64.b64encode(tar_sym).decode("ascii"),
    )
    assert res_sym["ok"] is False
    assert "符号链接" in res_sym["error"]

    res_ext = session.coding_repo_extract(
        archive_name="bad.exe",
        archive_b64=base64.b64encode(b"MZ").decode("ascii"),
    )
    assert res_ext["ok"] is False

    # Valid zip with single root stripped + git baseline
    good_zip = _build_zip_bytes(
        {
            "myrepo-main/app.py": b"def add(a, b):\n    return a - b\n",
            "myrepo-main/README.md": b"# Demo\n",
            "__MACOSX/._app.py": b"junk",
        }
    )
    ext = session.coding_repo_extract(
        archive_name="myrepo.zip",
        archive_b64=base64.b64encode(good_zip).decode("ascii"),
        clean_target=True,
        strip_single_root=True,
        init_git_baseline=True,
    )
    assert ext["ok"] is True
    assert ext["extracted_files_count"] == 2
    assert ext["stripped_root"] == "myrepo-main"
    assert (tmp_path / "scripts" / "keep.py").is_file()
    assert not (tmp_path / "repo" / "plain.txt").exists()
    assert ext["git_baseline_initialized"] is True

    # Edit tracked + add untracked, check status/diff/export_patch
    assert session.coding_fs_edit("app.py", "a - b", "a + b")["ok"] is True
    assert session.coding_fs_write("tests/test_app.py", "def test_ok():\n    assert True\n")["ok"] is True

    st = session.coding_fs_diff(action="status")
    assert st["ok"] is True
    assert st["is_git_repo"] is True
    assert st["clean"] is False
    assert "app.py" in st["modified"]
    assert "tests/test_app.py" in st["untracked"]

    df = session.coding_fs_diff(action="diff")
    assert df["ok"] is True
    assert "-    return a - b" in df["diff"]
    assert "+    return a + b" in df["diff"]
    assert "tests/test_app.py" in df["diff"]

    patch = session.coding_fs_diff(action="export_patch")
    assert patch["ok"] is True
    assert "patch_text" in patch
    assert "+    return a + b" in patch["patch_text"]


# ---------------------------------------------------------------------------
# 2. Standalone subprocess RPC round-trip (verifies zero relative imports)
# ---------------------------------------------------------------------------


def test_standalone_worker_rpc_and_chunked_extract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    executor = _PipeRpcExecutor(tmp_path)
    try:
        assert executor.coding_fs_write("mod.py", "VAL = 1\n")["ok"] is True
        rd = executor.coding_fs_read("mod.py")
        assert rd["ok"] is True and "VAL = 1" in rd["content"]
        ed = executor.coding_fs_edit("mod.py", "VAL = 1", "VAL = 42")
        assert ed["ok"] is True
        ls = executor.coding_fs_list()
        assert ls["ok"] is True and any(e["rel"] == "mod.py" for e in ls["entries"])

        # Force chunked staging path via small inline limit
        monkeypatch.setattr(sb_proto, "_INLINE_ARCHIVE_LIMIT_BYTES", 32)
        monkeypatch.setattr(sb_proto, "_ARCHIVE_CHUNK_BYTES", 64)
        arc = _build_targz_bytes({"demo/main.py": b"print('chunked')\n" * 20})
        ext = executor.coding_repo_extract(
            archive_name="demo.tar.gz",
            archive_bytes=arc,
            clean_target=True,
            init_git_baseline=True,
        )
        assert ext["ok"] is True
        assert ext["extracted_files_count"] == 1
        assert executor.coding_fs_read("main.py")["content"].find("chunked") >= 0

        # Unknown RPC kind returns error immediately without hanging
        with executor._lifecycle_lock:
            executor._send_message({"kind": "nonexistent_rpc_cmd"})
            err_reply = executor._run_rpc_loop(timeout_seconds=5.0, expect_kind="coding_fs_result")
        assert err_reply["kind"] == "error"
    finally:
        executor.close()


# ---------------------------------------------------------------------------
# 3. Capability gating, read-only, taint guard, work_sync, policy & budget
# ---------------------------------------------------------------------------


def test_capability_three_level_gating_and_tool_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    archive_path = uploads / "proj.zip"
    archive_path.write_bytes(_build_zip_bytes({"proj/a.py": b"x = 1\n"}))

    fake_db = str(tmp_path / "test.db")

    class _FakeManager:
        database_path = fake_db

        def __init__(self, caps: BotCapabilities) -> None:
            self._bot = SimpleNamespace(
                id="b1",
                capabilities=caps,
                service_scope="all",
                can_create_bots=False,
                knowledge_retrieval=None,
            )

        def get_bot(self, bot_id: str):
            return self._bot if bot_id == "b1" else None

        def get_uploads_dir(self, bot_id: str) -> str:
            return str(uploads)

        def _uploads_dir(self, bot_id: str) -> str:
            return str(uploads)

    scope = runtime_auth_scope.get()
    defs = CAPABILITY_CATALOG.definitions()
    all_ids = {d.id for d in defs}
    base_disabled = all_ids - {"files", "sandbox_shell"}
    snap_off = CapabilitySnapshot(
        definitions=defs,
        disabled_ids=frozenset(base_disabled),
        enabled_ids=frozenset({"files", "sandbox_shell"}),
        version=1,
        catalog_version=CAPABILITY_CATALOG.version,
        issuer=scope.issuer,
        tenant_id=scope.tenant_id,
        database_path=fake_db,
    )
    snap_on = CapabilitySnapshot(
        definitions=defs,
        disabled_ids=frozenset(all_ids - {"files", "sandbox_shell", "sandbox_coding"}),
        enabled_ids=frozenset({"files", "sandbox_shell", "sandbox_coding"}),
        version=1,
        catalog_version=CAPABILITY_CATALOG.version,
        issuer=scope.issuer,
        tenant_id=scope.tenant_id,
        database_path=fake_db,
    )

    mgr_analytics = _FakeManager(BotCapabilities(sandbox_template="analytics"))
    mgr_coding = _FakeManager(BotCapabilities(sandbox_template="coding"))
    mgr_denied = _FakeManager(BotCapabilities(sandbox_template="coding", sandbox_coding=False))

    def _tool_names(mgr, snap, template):
        ctx = CapabilityContext(
            "b1",
            mgr,
            None,
            snapshot=snap,
            sandbox_template=template,
            allowed_services=(),
        )
        return {t.name for t in build_capability_tools(ctx)}

    coding_names = {"sandbox_ls", "sandbox_read", "sandbox_edit", "sandbox_write", "sandbox_diff"}
    assert not (coding_names & _tool_names(mgr_coding, snap_off, "coding"))
    assert not (coding_names & _tool_names(mgr_analytics, snap_on, "analytics"))
    assert coding_names <= _tool_names(mgr_coding, snap_on, "coding")
    assert not (coding_names & _tool_names(mgr_denied, snap_on, "coding"))

    # Read-only & taint guards on tool wrappers
    import base64

    session = _make_worker_session(tmp_path / "work", monkeypatch)

    class _SessionAdapter:
        def __getattr__(self, name: str):
            return getattr(session, name)

        def coding_repo_extract(self, *, archive_name: str, archive_bytes: bytes, **kwargs: Any):
            return session.coding_repo_extract(
                archive_name=archive_name,
                archive_b64=base64.b64encode(archive_bytes).decode("ascii"),
                **kwargs,
            )

    exec_adapter = _SessionAdapter()
    saved_calls: list[tuple[str, bytes, bool]] = []

    class _FakeGenFiles:
        def save_file(self, name: str, data: bytes, publish: bool = False):
            saved_calls.append((name, data, publish))
            return {"name": name, "size": len(data), "published": publish}

    t_ls = SandboxLsTool("b1", mgr_coding, executor_getter=lambda: exec_adapter)
    t_read = SandboxReadTool("b1", mgr_coding, executor_getter=lambda: exec_adapter)
    t_write = SandboxWriteTool("b1", mgr_coding, executor_getter=lambda: exec_adapter)
    t_edit = SandboxEditTool("b1", mgr_coding, executor_getter=lambda: exec_adapter)
    t_diff = SandboxDiffTool(
        "b1",
        mgr_coding,
        executor_getter=lambda: exec_adapter,
        generated_files=_FakeGenFiles(),
    )

    assert t_diff.forward(action="extract_archive", archive_file="proj.zip")["ok"] is True
    assert t_edit.forward(path="a.py", old_text="x = 1", new_text="x = 2")["ok"] is True

    with read_only_mode_scope(True):
        assert t_ls.forward()["ok"] is True
        assert t_read.forward(path="a.py")["ok"] is True
        assert t_diff.forward(action="status")["ok"] is True
        assert t_write.forward(path="b.py", content="1")["ok"] is False
        assert t_edit.forward(path="a.py", old_text="x = 2", new_text="x = 3")["ok"] is False
        assert t_diff.forward(action="export_patch")["ok"] is False
        assert t_diff.forward(action="extract_archive", archive_file="proj.zip")["ok"] is False

    # Taint guard: denied without approval requester
    tok_taint = runtime_untrusted_web_tainted.set([True])
    try:
        denied = t_diff.forward(action="export_patch", patch_name="fix.patch")
        assert denied["ok"] is False and denied["taint_blocked"] is True
        assert saved_calls == []

        t_diff_approved = SandboxDiffTool(
            "b1",
            mgr_coding,
            executor_getter=lambda: session,
            generated_files=_FakeGenFiles(),
            approval_requester=lambda req: {"approved": True},
        )
        ok_exp = t_diff_approved.forward(action="export_patch", patch_name="fix")
        assert ok_exp["ok"] is True
        assert ok_exp["published_file"]["name"] == "fix.patch"
        assert saved_calls and saved_calls[0][2] is True
    finally:
        runtime_untrusted_web_tainted.reset(tok_taint)


def test_work_sync_excludes_repo_and_policy_budget(tmp_path: Path):
    assert work_sync.map_container_rel_path_to_workspace("repo/src/app.py") is None
    assert work_sync.map_container_rel_path_to_workspace("repo/README.md", include_top_level=True) is None
    assert work_sync.map_container_rel_path_to_workspace("scripts/ok.py") == "scripts/ok.py"

    fake_work = tmp_path / "work"
    (fake_work / "repo" / "src").mkdir(parents=True)
    (fake_work / "repo" / "src" / "main.py").write_text("print('repo')\n")
    (fake_work / "scripts").mkdir(parents=True)
    (fake_work / "scripts" / "ok.py").write_text("print('ok')\n")

    for script in (work_sync._CONTAINER_MANIFEST_SCRIPT, work_sync._CONTAINER_PULL_SCRIPT):
        patched = script.replace('os.path.realpath("/work")', repr(os.path.realpath(str(fake_work))))
        proc = subprocess.run(
            [sys.executable, "-I", "-c", patched],
            input=b"{}",
            capture_output=True,
            check=True,
        )
        data = json.loads(proc.stdout.decode("utf-8"))
        rels = [item["rel_path"] for item in data["files"]]
        assert "scripts/ok.py" in rels
        assert not any(r.startswith("repo/") or r == "repo" for r in rels)

    assert "sandbox_diff:export_patch" in EXPLICIT_ACTIONS
    assert extract_tool_action_and_resources("sandbox_diff", {"action": "export_patch", "patch_name": "a.patch"}) == (
        "sandbox_diff:export_patch",
        ["a.patch"],
    )
    assert extract_tool_action_and_resources("sandbox_diff", {"action": "extract_archive", "archive_file": "r.zip"}) == (
        "sandbox_diff:extract_archive",
        ["r.zip"],
    )
    assert extract_tool_action_and_resources("sandbox_edit", {"path": "src/a.py"}) == ("sandbox_edit", ["src/a.py"])
    assert resolve_tool_output_budget("sandbox_ls", 50_000) == 10_000
    assert resolve_tool_output_budget("sandbox_read", 50_000) == 24_000
    assert resolve_tool_output_budget("sandbox_diff", 50_000) == 20_000
