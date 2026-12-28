"""Workspace file exploration (grep / line-range read) and controlled sandbox shell tools."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from contextlib import suppress
from typing import Any

from .permission_policy import is_approval_granted
from .tool_base import BaseTool as Tool
from .tool_runtime import _get_tool_dep, _register_tool_deps

_SKIP_BINARY_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".7z",
        ".rar",
        ".xlsx",
        ".xls",
        ".docx",
        ".doc",
        ".pptx",
        ".ppt",
        ".mp4",
        ".mp3",
        ".wav",
        ".bin",
        ".exe",
        ".so",
        ".dylib",
        ".parquet",
        ".sqlite",
        ".db",
    }
)

MAX_GREP_FILE_BYTES = 10 * 1024 * 1024
MAX_READ_LINE_WINDOW = 300
MAX_READ_LINE_FILE_BYTES = 20 * 1024 * 1024
MAX_SYNC_SINGLE_BYTES = 10 * 1024 * 1024
MAX_SYNC_TOTAL_BYTES = 25 * 1024 * 1024


def _safe_workspace_file(uploads_dir: str, filename: str) -> str:
    """Resolve a workspace filename strictly inside uploads_dir, blocking path traversal."""
    if not uploads_dir:
        raise ValueError("工作区目录未配置")
    raw = str(filename or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("文件名不能为空")
    if "/" in raw or "\\" in raw or raw in {".", ".."}:
        # Allow rejecting explicit traversal attempts directly
        base = os.path.basename(raw)
        if not base or base in {".", ".."} or ".." in raw.replace("\\", "/").split("/"):
            raise ValueError(f"非法文件路径: {filename}")
        raise ValueError(f"仅支持工作区内的直接文件名，不允许子路径穿越: {filename}")
    real_uploads = os.path.realpath(uploads_dir)
    if not os.path.isdir(real_uploads):
        raise FileNotFoundError(f"工作区文件不存在: {raw}")
    candidate = os.path.realpath(os.path.join(real_uploads, raw))
    if os.path.commonpath([real_uploads, candidate]) != real_uploads:
        raise ValueError(f"非法文件路径: {filename}")
    if not os.path.isfile(candidate):
        raise FileNotFoundError(f"工作区文件不存在: {raw}")
    return candidate


def _is_probably_binary(path: str) -> bool:
    _, ext = os.path.splitext(path.lower())
    if ext in _SKIP_BINARY_EXTS:
        return True
    try:
        with open(path, "rb") as fh:
            sample = fh.read(4096)
    except OSError:
        return True
    return b"\x00" in sample


def _read_text_lines(path: str, *, max_bytes: int) -> list[str]:
    size = os.path.getsize(path)
    if size > max_bytes:
        raise ValueError(f"文件大小（{size} 字节）超出上限（{max_bytes} 字节）")
    with open(path, "rb") as fh:
        raw = fh.read()
    if b"\x00" in raw[:4096]:
        raise ValueError("检测到二进制文件，请使用 query_table / run_python / inspect_image 处理")
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    return text.splitlines()


def _try_build_workspace_service(bot_id: str, bot_manager: Any):
    if not hasattr(bot_manager, "get_workspace_dir"):
        return None
    try:
        return _build_workspace_service_for_tool(bot_id, bot_manager)
    except Exception:
        return None


def _is_workspace_path_spec(raw: str) -> bool:
    from .agent_workspace import WORKSPACE_AREAS

    text = str(raw or "").strip()
    if text.lower().startswith("workspace://"):
        return True
    normalized = text.replace("\\", "/")
    if "/" in normalized:
        top = normalized.split("/", 1)[0]
        if top in WORKSPACE_AREAS:
            return True
    return False


_WORKSPACE_BASENAME_AREA_ORDER = {
    "notes": 0,
    "drafts": 1,
    "outputs": 2,
    "scripts": 3,
    "inputs": 4,
}


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _resolve_scratch_file(generated_files: Any, filename: str) -> tuple[str, str] | None:
    """Resolve a regular non-symlink file inside the current session scratch/spill work_dir."""
    work_dir = getattr(generated_files, "work_dir", None) if generated_files is not None else None
    if not isinstance(work_dir, str) or not work_dir or not os.path.isdir(work_dir):
        return None
    raw = str(filename or "").strip()
    basename = os.path.basename(raw)
    if not basename or basename in {".", ".."} or basename.startswith("."):
        return None
    work_root = os.path.realpath(work_dir)
    if os.path.isabs(raw):
        raw_norm = os.path.normpath(raw)
        candidate = os.path.realpath(raw)
        if (
            not os.path.islink(raw_norm)
            and not os.path.islink(candidate)
            and os.path.commonpath([work_root, candidate]) == work_root
            and os.path.isfile(candidate)
        ):
            return os.path.basename(candidate), candidate
    elif "/" not in raw and "\\" not in raw and ".." not in raw:
        joined = os.path.join(work_root, basename)
        candidate = os.path.realpath(joined)
        if (
            not os.path.islink(joined)
            and not os.path.islink(candidate)
            and os.path.commonpath([work_root, candidate]) == work_root
            and os.path.isfile(candidate)
        ):
            return os.path.basename(candidate), candidate
    return None


def _resolve_workspace_file(
    bot_manager: Any,
    bot_id: str,
    filename: str,
    *,
    generated_files: Any = None,
) -> tuple[str, str]:
    """Resolve a file across session scratch work_dir, uploads_dir, and persistent workspace/."""
    raw = str(filename or "").strip()
    scratch_hit = _resolve_scratch_file(generated_files, raw)
    if scratch_hit is not None:
        return scratch_hit

    if _is_workspace_path_spec(raw):
        svc = _try_build_workspace_service(bot_id, bot_manager)
        if svc is not None:
            rel_path, abs_path = svc.resolve_local_path(raw)
            return f"workspace://{rel_path}", abs_path

    uploads_dir = bot_manager.get_uploads_dir(bot_id) if hasattr(bot_manager, "get_uploads_dir") else ""
    if uploads_dir:
        try:
            resolved = _safe_workspace_file(uploads_dir, raw)
            return os.path.basename(resolved), resolved
        except FileNotFoundError:
            pass
    target_base = os.path.basename(raw)
    list_fn = getattr(bot_manager, "list_bot_files", None)
    if uploads_dir and callable(list_fn):
        try:
            listing = list(list_fn(bot_id) or [])
        except Exception:
            listing = []
        for item in reversed(listing):
            if not isinstance(item, dict):
                continue
            candidates = {
                str(item.get("original_name") or "").strip(),
                str(item.get("name") or "").strip(),
                str(item.get("filename") or "").strip(),
                str(item.get("saved_name") or "").strip(),
            }
            if raw in candidates or target_base in candidates:
                saved = str(item.get("saved_name") or item.get("name") or "").strip()
                if saved:
                    resolved = _safe_workspace_file(uploads_dir, os.path.basename(saved))
                    display = str(item.get("original_name") or item.get("name") or raw)
                    return display, resolved

    svc = _try_build_workspace_service(bot_id, bot_manager)
    if svc is not None and raw:
        try:
            ws_items = svc.list_files()
        except Exception:
            ws_items = []
        matches = [
            item
            for item in ws_items
            if os.path.basename(str(item.get("path") or "")) == raw
        ]
        if matches:
            matches.sort(
                key=lambda it: (
                    _WORKSPACE_BASENAME_AREA_ORDER.get(str(it.get("area") or ""), 99),
                    -float(it.get("updated_at") or 0.0),
                )
            )
            rel_path, abs_path = svc.resolve_local_path(str(matches[0]["path"]))
            return f"workspace://{rel_path}", abs_path

    raise FileNotFoundError(f"工作区文件不存在: {raw}")


def _resolve_target_files(
    bot_manager: Any,
    bot_id: str,
    filename: str | None,
    *,
    generated_files: Any = None,
) -> tuple[str, list[tuple[str, str]]]:
    uploads_dir = bot_manager.get_uploads_dir(bot_id) if hasattr(bot_manager, "get_uploads_dir") else ""
    if filename and str(filename).strip():
        display, resolved = _resolve_workspace_file(
            bot_manager, bot_id, str(filename).strip(), generated_files=generated_files
        )
        return uploads_dir, [(display, resolved)]

    targets: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    seen_names: set[str] = set()
    seen_ws_shas_by_size: dict[int, set[str]] = {}

    svc = _try_build_workspace_service(bot_id, bot_manager)
    if svc is not None:
        try:
            ws_items = svc.list_files()
        except Exception:
            ws_items = []
        for item in ws_items:
            rel_path = str(item.get("path") or "").strip()
            size_bytes = int(item.get("size_bytes") or 0)
            if not rel_path or size_bytes > MAX_GREP_FILE_BYTES:
                continue
            if os.path.splitext(rel_path.lower())[1] in _SKIP_BINARY_EXTS:
                continue
            try:
                norm_rel, abs_path = svc.resolve_local_path(rel_path, hydrate=True)
            except Exception:
                continue
            real_abs = os.path.realpath(abs_path)
            if real_abs in seen_paths or _is_probably_binary(real_abs):
                continue
            seen_paths.add(real_abs)
            sha = str(item.get("sha256") or "").strip().lower()
            if not sha:
                with suppress(OSError):
                    sha = _file_sha256(real_abs)
            if sha:
                try:
                    actual_size = os.path.getsize(real_abs)
                except OSError:
                    actual_size = size_bytes
                seen_ws_shas_by_size.setdefault(actual_size, set()).add(sha)
            targets.append((f"workspace://{norm_rel}", real_abs))

    list_fn = getattr(bot_manager, "list_bot_files", None)
    listing = list(list_fn(bot_id) or []) if callable(list_fn) else []
    real_uploads = os.path.realpath(uploads_dir) if uploads_dir else ""
    if not real_uploads or not os.path.isdir(real_uploads):
        return uploads_dir, targets
    for item in listing:
        if not isinstance(item, dict):
            continue
        candidate_name = str(item.get("saved_name") or item.get("name") or "").strip()
        if not candidate_name or candidate_name in seen_names:
            continue
        base = os.path.basename(candidate_name)
        if not base or base in {".", ".."}:
            continue
        full = os.path.realpath(os.path.join(real_uploads, base))
        if os.path.commonpath([real_uploads, full]) != real_uploads or not os.path.isfile(full):
            continue
        if full in seen_paths:
            continue
        if seen_ws_shas_by_size:
            with suppress(OSError):
                fsize = os.path.getsize(full)
                candidates_sha = seen_ws_shas_by_size.get(fsize)
                if candidates_sha and _file_sha256(full) in candidates_sha:
                    continue
        seen_names.add(candidate_name)
        seen_paths.add(full)
        targets.append((str(item.get("original_name") or base), full))
    return uploads_dir, targets


class GrepFilesTool(Tool):
    name = "grep_files"
    concurrent_safe = True
    description = (
        "在当前智能体工作区的文本/日志/JSON/CSV/Markdown 文件中快速检索关键词或正则表达式，"
        "返回命中文件名、行号与上下文行，适合大日志或报文片段排查而无需手写 Python 脚本。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "要搜索的文本关键词或正则表达式",
        },
        "filename": {
            "type": "string",
            "nullable": True,
            "description": "可选：仅搜索指定文件名（留空则搜索工作区内全部文本文件）",
        },
        "is_regex": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：是否按正则表达式匹配，默认 false（字面量匹配）",
        },
        "case_sensitive": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：是否区分大小写，默认 false",
        },
        "context_lines": {
            "type": "integer",
            "nullable": True,
            "description": "可选：命中行前后附带的上下文行数（0~3），默认 1",
        },
        "max_matches": {
            "type": "integer",
            "nullable": True,
            "description": "可选：最多返回命中条数（1~100），默认 40",
        },
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: Any) -> None:
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        query: str,
        filename: str | None = None,
        is_regex: bool | None = False,
        case_sensitive: bool | None = False,
        context_lines: int | None = 1,
        max_matches: int | None = 40,
    ) -> dict[str, Any]:
        needle = str(query or "")
        if not needle:
            raise ValueError("检索关键词 query 不能为空")
        use_regex = bool(is_regex)
        sensitive = bool(case_sensitive)
        ctx = max(0, min(int(context_lines if context_lines is not None else 1), 3))
        limit = max(1, min(int(max_matches if max_matches is not None else 40), 100))

        flags = 0 if sensitive else re.IGNORECASE
        pattern: re.Pattern[str] | None = None
        if use_regex:
            try:
                pattern = re.compile(needle, flags)
            except re.error as exc:
                raise ValueError(f"正则表达式语法错误: {exc}") from exc
        else:
            needle_cmp = needle if sensitive else needle.lower()

        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        generated_files = _get_tool_dep(self, "generated_files", None)
        _, targets = _resolve_target_files(bot_manager, bot_id, filename, generated_files=generated_files)

        matches: list[dict[str, Any]] = []
        files_searched = 0
        total_matches = 0
        truncated = False

        for display_name, full_path in targets:
            try:
                if os.path.getsize(full_path) > MAX_GREP_FILE_BYTES:
                    continue
                if _is_probably_binary(full_path):
                    continue
                lines = _read_text_lines(full_path, max_bytes=MAX_GREP_FILE_BYTES)
            except Exception:
                continue
            files_searched += 1
            for idx, line in enumerate(lines):
                hit = (
                    bool(pattern.search(line))
                    if pattern is not None
                    else (needle_cmp in (line if sensitive else line.lower()))
                )
                if not hit:
                    continue
                total_matches += 1
                if len(matches) >= limit:
                    truncated = True
                    continue
                before = lines[max(0, idx - ctx) : idx] if ctx > 0 else []
                after = lines[idx + 1 : min(len(lines), idx + 1 + ctx)] if ctx > 0 else []
                from ..runtime_context import runtime_handle_registry

                file_reg = runtime_handle_registry.get()
                match_entry: dict[str, Any] = {
                    "file": display_name,
                    "line": idx + 1,
                    "text": line[:500],
                    "context_before": [b[:300] for b in before],
                    "context_after": [a[:300] for a in after],
                }
                if file_reg is not None:
                    match_entry["file_handle"] = file_reg.mint_file(
                        display_name, saved_name=os.path.basename(resolved)
                    )
                matches.append(match_entry)

        budget_truncated = False
        if matches and sum(len(str(m.get("text") or "")) for m in matches) > 10_000:
            from .output_budget import apply_fair_item_budgets

            raw_texts = [str(m.get("text") or "") for m in matches]
            budgeted_texts = apply_fair_item_budgets(
                raw_texts,
                total_chars=10_000,
            )
            budget_truncated = any(new_txt != old_txt for new_txt, old_txt in zip(budgeted_texts, raw_texts))
            matches = [
                {**m, "text": txt}
                for m, txt in zip(matches, budgeted_texts)
            ]

        result: dict[str, Any] = {
            "query": needle,
            "files_searched": files_searched,
            "total_matches": total_matches,
            "truncated": truncated or budget_truncated,
            "matches": matches,
        }
        if budget_truncated:
            result["hint"] = (
                "部分命中行已按公平预算截断，请调用 read_file_lines(filename=..., start_line=..., end_line=...) 查看完整上下文。"
            )
        return result


class ReadFileLinesTool(Tool):
    name = "read_file_lines"
    concurrent_safe = True
    description = (
        "按行号区间精确读取工作区文本文件片段（单次最多 300 行），带行号前缀。"
        "配合 grep_files 使用可高效查看大日志、配置或导出的 JSON/CSV 报文。"
    )
    inputs = {
        "filename": {
            "type": "string",
            "description": "要读取的工作区文件名（由 list_files 返回）",
        },
        "start_line": {
            "type": "integer",
            "nullable": True,
            "description": "可选：起始行号（从 1 开始），默认 1",
        },
        "end_line": {
            "type": "integer",
            "nullable": True,
            "description": "可选：结束行号（含），默认 start_line + 149，单次最多读取 300 行",
        },
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: Any) -> None:
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(
        self,
        filename: str,
        start_line: int | None = 1,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        generated_files = _get_tool_dep(self, "generated_files", None)
        from ..runtime_context import runtime_handle_registry
        from .handle_registry import HandleResolutionError

        file_reg = runtime_handle_registry.get()
        effective_filename = filename
        if file_reg is not None:
            try:
                effective_filename = file_reg.resolve_file(filename)
            except HandleResolutionError as exc:
                return {"ok": False, "blocked": True, "error": str(exc)}
        display_name, resolved = _resolve_workspace_file(
            bot_manager, bot_id, effective_filename, generated_files=generated_files
        )
        lines = _read_text_lines(resolved, max_bytes=MAX_READ_LINE_FILE_BYTES)
        total_lines = len(lines)

        start = max(1, int(start_line if start_line is not None else 1))
        if end_line is None:
            end = start + 149
        else:
            end = max(start, int(end_line))
        window_capped = False
        if end - start + 1 > MAX_READ_LINE_WINDOW:
            end = start + MAX_READ_LINE_WINDOW - 1
            window_capped = True

        clamped_end = min(end, total_lines)
        selected = lines[start - 1 : clamped_end] if start <= total_lines else []
        formatted = "\n".join(f"L{start + idx}: {line}" for idx, line in enumerate(selected))
        return {
            "filename": display_name,
            "saved_name": os.path.basename(resolved),
            "start_line": start,
            "end_line": clamped_end,
            "total_lines": total_lines,
            "truncated": window_capped or clamped_end < total_lines,
            "content": formatted,
        }


class SandboxShellTool(Tool):
    name = "sandbox_shell"
    concurrent_safe = False
    handles_own_read_only = True
    description = (
        "在隔离容器沙箱的 /work 目录内执行 Shell 命令（无外网、只读根文件系统、受超时与资源限制），"
        "并在当前会话生命周期内复用容器 /work 文件与后台进程。"
        "内置 head/tail/wc/grep/awk/sort/uniq/sed/jq/rg（ripgrep）等工具，适合快速分析大日志或 JSON/CSV 报文；"
        "action 支持 run（默认前台执行）、start_bg（启动后台长任务返回 job_id）、poll_bg（按 offset 增量轮询输出并可选 wait_seconds 与 publish_files）、"
        "stop_bg（终止后台任务进程组）、list_bg（列出后台任务）。"
        "如需读取宿主工作区文件，请通过 sync_files 声明文件名（自动同步至 /work/inputs/）；"
        "如需将 /work 中生成的结果发布回文件中心供用户下载，请通过 publish_files 声明相对路径。"
    )
    inputs = {
        "command": {
            "type": "string",
            "nullable": True,
            "description": "要在容器 /work 内执行的 Shell 命令（action=run/start_bg 必填）",
        },
        "sync_files": {
            "type": "array",
            "nullable": True,
            "description": "可选：需从工作区同步至容器 /work/inputs/ 的文件名列表（支持显示名或 saved_name）",
        },
        "publish_files": {
            "type": "array",
            "nullable": True,
            "description": "可选：命令执行完成后需从容器 /work/ 导出并发布到文件中心的相对路径列表（支持 run / poll_bg）",
        },
        "timeout_seconds": {
            "type": "number",
            "nullable": True,
            "description": "可选：前台 run 超时秒数（1~45），默认 15",
        },
        "action": {
            "type": "string",
            "nullable": True,
            "description": "可选：run（默认）/ start_bg / poll_bg / stop_bg / list_bg",
        },
        "job_id": {
            "type": "string",
            "nullable": True,
            "description": "可选：action=poll_bg / stop_bg 时必填的后台任务 ID",
        },
        "offset": {
            "type": "integer",
            "nullable": True,
            "description": "可选：action=poll_bg 增量读取输出字节偏移量，默认 0",
        },
        "wait_seconds": {
            "type": "number",
            "nullable": True,
            "description": "可选：action=poll_bg 最长等待新输出或结束的秒数（0~30），默认 0",
        },
    }
    output_type = "object"

    def __init__(
        self,
        bot_id: str,
        bot_manager: Any,
        executor_getter: Any | None = None,
        generated_files: Any | None = None,
    ) -> None:
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            executor_getter=executor_getter,
            generated_files=generated_files,
        )

    def is_mutating_call(self, arguments: Any | None = None) -> bool:
        args = arguments if isinstance(arguments, dict) else {}
        raw_publish = args.get("publish_files") or []
        return any(str(p or "").strip() for p in raw_publish)

    def _prepare_sync_payloads(self, sync_files: list[str] | None) -> list[dict[str, str]]:
        if not sync_files:
            return []
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        payloads: list[dict[str, str]] = []
        used_names: set[str] = set()
        total_bytes = 0
        for raw_name in sync_files:
            display_name, resolved = _resolve_workspace_file(bot_manager, bot_id, str(raw_name))
            size = os.path.getsize(resolved)
            if size > MAX_SYNC_SINGLE_BYTES:
                raise ValueError(f"同步文件 {raw_name} 超过 10 MiB 限制")
            total_bytes += size
            if total_bytes > MAX_SYNC_TOTAL_BYTES:
                raise ValueError("单次同步文件总大小超过 25 MiB 限制")
            with open(resolved, "rb") as fh:
                data = fh.read()
            clean_display = str(display_name or "")
            if clean_display.lower().startswith("workspace://"):
                clean_display = clean_display[len("workspace://"):]
            safe_input_name = os.path.basename(clean_display.replace("\\", "/")) or os.path.basename(resolved)
            if safe_input_name in used_names:
                stem, ext = os.path.splitext(safe_input_name)
                idx = 2
                while f"{stem}_{idx}{ext}" in used_names:
                    idx += 1
                safe_input_name = f"{stem}_{idx}{ext}"
            used_names.add(safe_input_name)
            payloads.append(
                {
                    "name": safe_input_name,
                    "content_b64": base64.b64encode(data).decode("ascii"),
                }
            )
        return payloads

    def _save_exported_files(self, res: dict[str, Any], req_publish: list[str]) -> list[dict[str, Any]]:
        published_files: list[dict[str, Any]] = []
        gen_files = _get_tool_dep(self, "generated_files", None)
        if req_publish and gen_files is not None and hasattr(gen_files, "save_file"):
            for item in res.get("exported_files") or []:
                if not isinstance(item, dict):
                    continue
                raw_b64 = str(item.get("content_b64") or "")
                name = os.path.basename(str(item.get("name") or "")).strip()
                if not raw_b64 or not name:
                    continue
                with suppress(Exception):
                    raw_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
                    saved = gen_files.save_file(name, raw_bytes, publish=True)
                    if isinstance(saved, dict):
                        published_files.append(saved)
        return published_files

    def _guard_publish_files(self, req_publish: list[str]) -> dict[str, Any] | None:
        from ..runtime_context import is_read_only_mode, is_untrusted_web_tainted

        if not req_publish:
            return None
        if is_read_only_mode():
            return {
                "success": False,
                "error": "当前会话处于「只读安全模式」，仅允许在隔离容器内做只读分析，已禁止通过 publish_files 发布写回文件。",
            }
        if is_untrusted_web_tainted():
            approval_requester = _get_tool_dep(self, "approval_requester", None)
            if not callable(approval_requester):
                return {
                    "success": False,
                    "blocked": True,
                    "taint_blocked": True,
                    "error": "当前上下文包含未受信网页内容，已阻止直接通过 sandbox_shell publish_files 向文件中心发布文件（需人工确认）。",
                }
            decision = approval_requester(
                {
                    "approval_id": f"appr_{os.urandom(12).hex()}",
                    "kind": "tainted_publish",
                    "api_path": "sandbox_shell:publish_files",
                    "target_summary": req_publish[:10],
                    "warning": "检测到未受信网页内容尝试发布沙箱文件，请确认目标文件安全后再放行。",
                }
            )
            if not is_approval_granted(decision):
                return {
                    "success": False,
                    "blocked": True,
                    "taint_blocked": True,
                    "error": "未获人工批准，已阻止在未受信网页上下文下发布沙箱文件。",
                }
        return None

    def forward(
        self,
        command: str | None = None,
        sync_files: list[str] | None = None,
        publish_files: list[str] | None = None,
        timeout_seconds: float | None = 15.0,
        action: str | None = "run",
        job_id: str | None = None,
        offset: int | None = 0,
        wait_seconds: float | None = 0.0,
    ) -> dict[str, Any]:
        eff_action = str(action or "run").strip().lower() or "run"
        if eff_action not in {"run", "start_bg", "poll_bg", "stop_bg", "list_bg"}:
            raise ValueError(f"不支持的 sandbox_shell action: {eff_action}")

        req_publish = [str(p or "").strip() for p in (publish_files or []) if str(p or "").strip()]
        if eff_action in {"run", "poll_bg"}:
            blocked = self._guard_publish_files(req_publish)
            if blocked is not None:
                return blocked

        executor_getter = _get_tool_dep(self, "executor_getter")
        executor = executor_getter() if callable(executor_getter) else None
        owns_executor = False

        if eff_action in {"start_bg", "poll_bg", "stop_bg", "list_bg"}:
            if executor is None:
                return {
                    "ok": False,
                    "action": eff_action,
                    "error": "后台 Shell 任务依赖当前会话沙箱，请先启用沙箱执行环境。",
                }
            if eff_action == "start_bg":
                cmd = str(command or "").strip()
                if not cmd:
                    raise ValueError("后台 Shell 命令不能为空")
                if not hasattr(executor, "start_shell_background"):
                    raise RuntimeError("当前沙箱执行器不支持 start_shell_background 协议")
                payloads = self._prepare_sync_payloads(list(sync_files) if sync_files else None)
                return executor.start_shell_background(cmd, sync_files=payloads or None)
            if eff_action == "poll_bg":
                clean_id = str(job_id or "").strip()
                if not clean_id:
                    raise ValueError("poll_bg 需要提供 job_id")
                if not hasattr(executor, "poll_shell_background"):
                    raise RuntimeError("当前沙箱执行器不支持 poll_shell_background 协议")
                res = executor.poll_shell_background(
                    clean_id,
                    offset=max(0, int(offset or 0)),
                    wait_seconds=max(0.0, min(float(wait_seconds or 0.0), 30.0)),
                    export_files=req_publish or None,
                )
                published_files = self._save_exported_files(res, req_publish)
                out = dict(res)
                out.pop("exported_files", None)
                if published_files:
                    out["published_files"] = published_files
                return out
            if eff_action == "stop_bg":
                clean_id = str(job_id or "").strip()
                if not clean_id:
                    raise ValueError("stop_bg 需要提供 job_id")
                if not hasattr(executor, "stop_shell_background"):
                    raise RuntimeError("当前沙箱执行器不支持 stop_shell_background 协议")
                return executor.stop_shell_background(clean_id)
            if not hasattr(executor, "list_shell_background"):
                raise RuntimeError("当前沙箱执行器不支持 list_shell_background 协议")
            return executor.list_shell_background()

        cmd = str(command or "").strip()
        if not cmd:
            raise ValueError("Shell 命令不能为空")
        eff_timeout = max(1.0, min(float(timeout_seconds if timeout_seconds is not None else 15.0), 45.0))
        payloads = self._prepare_sync_payloads(list(sync_files) if sync_files else None)

        if executor is None:
            from .sandbox import create_sandbox_executor

            executor = create_sandbox_executor(timeout_seconds=eff_timeout + 5.0)
            owns_executor = True

        if not hasattr(executor, "execute_shell"):
            if owns_executor:
                with suppress(Exception):
                    executor.close()
            raise RuntimeError("当前沙箱执行器不支持 execute_shell 协议")

        try:
            exec_kwargs: dict[str, Any] = {
                "timeout_seconds": eff_timeout,
                "sync_files": payloads or None,
            }
            if req_publish:
                exec_kwargs["export_files"] = req_publish
            res = executor.execute_shell(cmd, **exec_kwargs)
            published_files = self._save_exported_files(res, req_publish)
            out: dict[str, Any] = {
                "ok": bool(res.get("ok")),
                "exit_code": res.get("exit_code"),
                "output": str(res.get("output") or ""),
                "error": res.get("error"),
                "duration_ms": res.get("duration_ms", 0),
                "cwd": res.get("cwd", "/work"),
                "work_files": list(res.get("work_files") or []),
            }
            if published_files:
                out["published_files"] = published_files
            return out
        finally:
            if owns_executor:
                with suppress(Exception):
                    executor.close()


def _build_workspace_service_for_tool(bot_id: str, bot_manager: Any):
    from ..runtime_context import runtime_auth_scope, runtime_user_id
    from .agent_workspace import AgentWorkspaceService

    scope = runtime_auth_scope.get()
    user_id = runtime_user_id.get() or scope.subject or "local"
    ws_dir = (
        bot_manager.get_workspace_dir(bot_id, user_id=user_id)
        if hasattr(bot_manager, "get_workspace_dir")
        else os.path.join(bot_manager._runtime_dir(bot_id, user_id), "workspace")
    )
    db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
    return AgentWorkspaceService(
        ws_dir,
        db_path=db_path if isinstance(db_path, str) else None,
        bot_id=bot_id,
        issuer=scope.issuer,
        tenant_id=scope.tenant_id,
        owner_subject=user_id,
    )


class WriteWorkspaceFileTool(Tool):
    name = "write_workspace_file"
    mutates_state = True
    description = (
        "在智能体持久化工作区（workspace/）中写入或覆盖文件，用于沉淀调研笔记（notes/）、"
        "多轮草稿（drafts/）、分析脚本（scripts/）或结构化产出（outputs/）。inputs/ 为只读区禁止写入。"
    )
    inputs = {
        "path": {"type": "string", "description": "工作区相对路径，如 notes/summary.md、drafts/report.md、scripts/check.py。"},
        "content": {"type": "string", "description": "UTF-8 文本内容。"},
        "area": {"type": "string", "description": "可选：未指定分区前缀时的默认分区（notes/drafts/scripts/outputs，默认 notes）。", "nullable": True},
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: Any):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, path: str, content: str, area: str | None = "notes") -> dict[str, Any]:
        from ..runtime_context import is_read_only_mode, is_untrusted_web_tainted
        from .agent_workspace import normalize_workspace_rel_path

        if is_read_only_mode():
            return {"ok": False, "blocked": True, "error": "当前会话处于只读安全模式，禁止写入工作区文件。"}
        default_area = str(area or "notes").strip().lower() or "notes"
        resolved_area, _rel = normalize_workspace_rel_path(path, default_area=default_area)
        if is_untrusted_web_tainted() and resolved_area == "scripts":
            return {
                "ok": False,
                "blocked": True,
                "taint_blocked": True,
                "error": "当前上下文包含未受信网页内容，已阻止向 scripts/ 分区写入可执行脚本。",
            }
        svc = _build_workspace_service_for_tool(_get_tool_dep(self, "bot_id"), _get_tool_dep(self, "bot_manager"))
        saved = svc.write_file(path, content, default_area=default_area)
        return {"ok": True, "file": saved}


class EditWorkspaceFileTool(Tool):
    name = "edit_workspace_file"
    mutates_state = True
    description = "在智能体持久化工作区中精确替换文本片段（支持 replace_all），自动同步云端存储。"
    inputs = {
        "path": {"type": "string", "description": "工作区相对路径（支持 workspace:// 前缀）。"},
        "old_text": {"type": "string", "description": "要替换的原始文本片段。"},
        "new_text": {"type": "string", "description": "替换后的新文本片段。"},
        "replace_all": {"type": "boolean", "description": "是否替换全部匹配项（默认 false）。", "nullable": True},
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: Any):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, path: str, old_text: str, new_text: str, replace_all: bool | None = False) -> dict[str, Any]:
        from ..runtime_context import is_read_only_mode, is_untrusted_web_tainted
        from .agent_workspace import normalize_workspace_rel_path

        if is_read_only_mode():
            return {"ok": False, "blocked": True, "error": "当前会话处于只读安全模式，禁止编辑工作区文件。"}
        resolved_area, _rel = normalize_workspace_rel_path(path, default_area=None)
        if is_untrusted_web_tainted() and resolved_area == "scripts":
            return {
                "ok": False,
                "blocked": True,
                "taint_blocked": True,
                "error": "当前上下文包含未受信网页内容，已阻止修改 scripts/ 分区可执行脚本。",
            }
        svc = _build_workspace_service_for_tool(_get_tool_dep(self, "bot_id"), _get_tool_dep(self, "bot_manager"))
        saved = svc.edit_file(path, old_text, new_text, replace_all=bool(replace_all))
        return {"ok": True, "file": saved}


class DeleteWorkspaceFileTool(Tool):
    name = "delete_workspace_file"
    mutates_state = True
    description = "删除智能体持久化工作区中的文件（禁止删除只读的 inputs/ 分区文件）。"
    inputs = {
        "path": {"type": "string", "description": "工作区相对路径（支持 workspace:// 前缀）。"},
    }
    output_type = "string"

    def __init__(self, bot_id: str, bot_manager: Any):
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, path: str) -> dict[str, Any]:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return {"ok": False, "blocked": True, "error": "当前会话处于只读安全模式，禁止删除工作区文件。"}
        svc = _build_workspace_service_for_tool(_get_tool_dep(self, "bot_id"), _get_tool_dep(self, "bot_manager"))
        deleted = svc.delete_file(path)
        return {"ok": True, "deleted": deleted, "path": path}


__all__ = [
    "DeleteWorkspaceFileTool",
    "EditWorkspaceFileTool",
    "GrepFilesTool",
    "ReadFileLinesTool",
    "SandboxShellTool",
    "WriteWorkspaceFileTool",
    "_build_workspace_service_for_tool",
    "_safe_workspace_file",
]
