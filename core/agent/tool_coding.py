"""Container-native Coding tools (ls / read / edit / write / diff & repo lifecycle)."""

from __future__ import annotations

import os
from typing import Any

from .permission_policy import is_approval_granted
from .tool_base import BaseTool as Tool
from .tool_runtime import _get_tool_dep, _register_tool_deps
from .tool_workspace import _resolve_workspace_file

MAX_REPO_ARCHIVE_BYTES = 20 * 1024 * 1024
_ALLOWED_ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".tar")


class _BaseSandboxCodingTool(Tool):
    output_type = "object"

    def __init__(
        self,
        bot_id: str,
        bot_manager: Any,
        executor_getter: Any | None = None,
        generated_files: Any | None = None,
        approval_requester: Any | None = None,
    ) -> None:
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            executor_getter=executor_getter,
            generated_files=generated_files,
            approval_requester=approval_requester,
        )

    def _resolve_executor(self) -> tuple[Any | None, dict[str, Any] | None]:
        getter = _get_tool_dep(self, "executor_getter")
        executor = getter() if callable(getter) else None
        if executor is None:
            return None, {
                "ok": False,
                "error": "当前会话未启用容器沙箱，无法操作容器内代码仓库",
            }
        return executor, None

    def _require_writable(self, action_label: str) -> dict[str, Any] | None:
        from ..runtime_context import is_read_only_mode

        if is_read_only_mode():
            return {
                "ok": False,
                "error": f"当前会话处于「只读安全模式」，已禁止通过 {self.name} 执行写操作（{action_label}）。",
            }
        return None


class SandboxLsTool(_BaseSandboxCodingTool):
    name = "sandbox_ls"
    concurrent_safe = True
    description = (
        "列出容器代码沙箱 /work/repo（默认）或 /work 指定子目录下的文件树结构，"
        "默认跳过 .git、node_modules、__pycache__、.venv、dist、build 等噪音目录。"
    )
    inputs = {
        "path": {
            "type": "string",
            "nullable": True,
            "description": "可选：相对路径（默认 /work/repo）或 /work/... 路径",
        },
        "glob": {
            "type": "string",
            "nullable": True,
            "description": "可选：通配符过滤（如 '*.py' 或 'src/*.ts'）",
        },
        "max_depth": {
            "type": "integer",
            "nullable": True,
            "description": "可选：遍历深度（1~8），默认 3",
        },
        "limit": {
            "type": "integer",
            "nullable": True,
            "description": "可选：最多返回条目数（1~500），默认 200",
        },
        "include_ignored": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：是否包含 .git / node_modules / __pycache__ 等忽略目录，默认 false",
        },
    }

    def forward(
        self,
        path: str | None = "",
        glob: str | None = None,
        max_depth: int | None = 3,
        limit: int | None = 200,
        include_ignored: bool | None = False,
    ) -> dict[str, Any]:
        executor, err = self._resolve_executor()
        if err is not None:
            return err
        if not hasattr(executor, "coding_fs_list"):
            return {"ok": False, "error": "当前沙箱执行器不支持 coding_fs_list 协议"}
        return executor.coding_fs_list(
            path=str(path or ""),
            glob=glob,
            max_depth=int(max_depth or 3),
            limit=int(limit or 200),
            include_ignored=bool(include_ignored),
        )


class SandboxReadTool(_BaseSandboxCodingTool):
    name = "sandbox_read"
    concurrent_safe = True
    description = (
        "按行号切片读取容器代码沙箱 /work/repo（或 /work/...）中的文本文件，"
        "拒绝二进制与超大文件，并返回总行数、当前区间与 sha256。"
    )
    inputs = {
        "path": {
            "type": "string",
            "description": "文件路径（默认相对于 /work/repo，也支持 repo/... 或 /work/...）",
        },
        "start_line": {
            "type": "integer",
            "nullable": True,
            "description": "可选：起始行号（1-based），默认 1",
        },
        "end_line": {
            "type": "integer",
            "nullable": True,
            "description": "可选：结束行号（1-based，含）",
        },
        "max_lines": {
            "type": "integer",
            "nullable": True,
            "description": "可选：最多返回行数（1~1000），默认 300",
        },
    }

    def forward(
        self,
        path: str,
        start_line: int | None = 1,
        end_line: int | None = None,
        max_lines: int | None = 300,
    ) -> dict[str, Any]:
        executor, err = self._resolve_executor()
        if err is not None:
            return err
        if not hasattr(executor, "coding_fs_read"):
            return {"ok": False, "error": "当前沙箱执行器不支持 coding_fs_read 协议"}
        return executor.coding_fs_read(
            str(path or ""),
            start_line=int(start_line or 1),
            end_line=end_line,
            max_lines=int(max_lines or 300),
        )


class SandboxEditTool(_BaseSandboxCodingTool):
    name = "sandbox_edit"
    concurrent_safe = False
    handles_own_read_only = True
    description = (
        "对容器代码沙箱 /work/repo 中的文本文件执行精准字符串锚点替换（原子写入并返回 unified diff）。"
        "默认要求 old_text 唯一匹配；若存在多处匹配需补充上下文或显式传 replace_all=true。"
    )
    inputs = {
        "path": {
            "type": "string",
            "description": "目标文件路径（默认相对于 /work/repo）",
        },
        "old_text": {
            "type": "string",
            "description": "待替换的原始文本片段（需精确匹配缩进与换行）",
        },
        "new_text": {
            "type": "string",
            "description": "替换后的新文本片段",
        },
        "replace_all": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：是否替换全部匹配项，默认 false",
        },
        "expected_count": {
            "type": "integer",
            "nullable": True,
            "description": "可选：期望匹配次数，不一致则拒绝写入",
        },
    }

    def is_mutating_call(self, arguments: Any | None = None) -> bool:
        del arguments
        return True

    def forward(
        self,
        path: str,
        old_text: str,
        new_text: str,
        replace_all: bool | None = False,
        expected_count: int | None = None,
    ) -> dict[str, Any]:
        blocked = self._require_writable("编辑代码文件")
        if blocked is not None:
            return blocked
        executor, err = self._resolve_executor()
        if err is not None:
            return err
        if not hasattr(executor, "coding_fs_edit"):
            return {"ok": False, "error": "当前沙箱执行器不支持 coding_fs_edit 协议"}
        return executor.coding_fs_edit(
            str(path or ""),
            str(old_text if old_text is not None else ""),
            str(new_text if new_text is not None else ""),
            replace_all=bool(replace_all),
            expected_count=expected_count,
        )


class SandboxWriteTool(_BaseSandboxCodingTool):
    name = "sandbox_write"
    concurrent_safe = False
    handles_own_read_only = True
    description = (
        "在容器代码沙箱 /work/repo（或 /work/...，禁止 inputs/ 与 .git/）中新建或覆写文本文件，"
        "原子写入并在覆写时返回 unified diff。"
    )
    inputs = {
        "path": {
            "type": "string",
            "description": "目标文件路径（默认相对于 /work/repo）",
        },
        "content": {
            "type": "string",
            "description": "要写入的完整文本内容",
        },
        "overwrite": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：目标已存在时是否允许覆写，默认 true",
        },
        "create_dirs": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：父目录不存在时是否自动创建，默认 true",
        },
    }

    def is_mutating_call(self, arguments: Any | None = None) -> bool:
        del arguments
        return True

    def forward(
        self,
        path: str,
        content: str,
        overwrite: bool | None = True,
        create_dirs: bool | None = True,
    ) -> dict[str, Any]:
        blocked = self._require_writable("写入代码文件")
        if blocked is not None:
            return blocked
        executor, err = self._resolve_executor()
        if err is not None:
            return err
        if not hasattr(executor, "coding_fs_write"):
            return {"ok": False, "error": "当前沙箱执行器不支持 coding_fs_write 协议"}
        return executor.coding_fs_write(
            str(path or ""),
            str(content if content is not None else ""),
            create_dirs=bool(True if create_dirs is None else create_dirs),
            overwrite=bool(True if overwrite is None else overwrite),
        )


class SandboxDiffTool(_BaseSandboxCodingTool):
    name = "sandbox_diff"
    concurrent_safe = False
    handles_own_read_only = True
    description = (
        "查看容器代码仓库 /work/repo 的 Git 变更状态与 diff，导出 .patch 补丁到文件中心，"
        "或将用户上传的代码压缩包（.zip / .tar.gz / .tgz / .tar）安全解压至 /work/repo。"
        "action 支持 diff（默认）/ status / export_patch / extract_archive。"
    )
    inputs = {
        "action": {
            "type": "string",
            "nullable": True,
            "description": "可选：diff（默认）/ status / export_patch / extract_archive",
        },
        "path": {
            "type": "string",
            "nullable": True,
            "description": "可选：限定仓库或子路径（默认 /work/repo）",
        },
        "stat_only": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：action=diff 时是否仅返回变更统计",
        },
        "include_untracked": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：是否将未跟踪的新文本文件纳入 diff/patch，默认 true",
        },
        "patch_name": {
            "type": "string",
            "nullable": True,
            "description": "可选：action=export_patch 导出的补丁文件名（默认 changes.patch）",
        },
        "archive_file": {
            "type": "string",
            "nullable": True,
            "description": "可选：action=extract_archive 必填，工作区或上传目录中的代码压缩包文件名",
        },
        "clean_target": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：action=extract_archive 解压前是否清空 /work/repo，默认 false",
        },
        "init_git_baseline": {
            "type": "boolean",
            "nullable": True,
            "description": "可选：action=extract_archive 解压后若无 .git 是否自动建立初始基线提交，默认 true",
        },
    }

    def is_mutating_call(self, arguments: Any | None = None) -> bool:
        args = arguments if isinstance(arguments, dict) else {}
        eff_action = str(args.get("action") or "diff").strip().lower()
        return eff_action in {"export_patch", "extract_archive"}

    def _guard_export_patch(self, patch_name: str) -> dict[str, Any] | None:
        from ..runtime_context import is_untrusted_web_tainted

        blocked = self._require_writable("导出代码补丁")
        if blocked is not None:
            return blocked
        if is_untrusted_web_tainted():
            approval_requester = _get_tool_dep(self, "approval_requester", None)
            if not callable(approval_requester):
                return {
                    "ok": False,
                    "blocked": True,
                    "taint_blocked": True,
                    "error": "当前上下文包含未受信网页内容，已阻止直接通过 sandbox_diff export_patch 向文件中心发布补丁（需人工确认）。",
                }
            decision = approval_requester(
                {
                    "approval_id": f"appr_{os.urandom(12).hex()}",
                    "kind": "tainted_publish",
                    "api_path": "sandbox_diff:export_patch",
                    "target_summary": [patch_name],
                    "warning": "检测到未受信网页内容尝试导出并发布代码补丁，请确认安全后再放行。",
                }
            )
            if not is_approval_granted(decision):
                return {
                    "ok": False,
                    "blocked": True,
                    "taint_blocked": True,
                    "error": "未获人工批准，已阻止在未受信网页上下文下导出代码补丁。",
                }
        return None

    def forward(
        self,
        action: str | None = "diff",
        path: str | None = "",
        stat_only: bool | None = False,
        include_untracked: bool | None = True,
        patch_name: str | None = "changes.patch",
        archive_file: str | None = None,
        clean_target: bool | None = False,
        init_git_baseline: bool | None = True,
    ) -> dict[str, Any]:
        eff_action = str(action or "diff").strip().lower() or "diff"
        if eff_action not in {"diff", "status", "export_patch", "extract_archive"}:
            return {"ok": False, "error": f"不支持的 sandbox_diff action: {eff_action}"}

        if eff_action == "extract_archive":
            blocked = self._require_writable("解压代码压缩包")
            if blocked is not None:
                return blocked
            raw_archive = str(archive_file or "").strip()
            if not raw_archive:
                return {"ok": False, "error": "extract_archive 需要提供 archive_file 参数"}
            executor, err = self._resolve_executor()
            if err is not None:
                return err
            if not hasattr(executor, "coding_repo_extract"):
                return {"ok": False, "error": "当前沙箱执行器不支持 coding_repo_extract 协议"}
            bot_manager = _get_tool_dep(self, "bot_manager")
            bot_id = _get_tool_dep(self, "bot_id")
            gen_files = _get_tool_dep(self, "generated_files", None)
            display_name, resolved = _resolve_workspace_file(
                bot_manager,
                bot_id,
                raw_archive,
                generated_files=gen_files,
            )
            clean_name = os.path.basename(str(display_name or resolved).replace("\\", "/")) or os.path.basename(resolved)
            if not clean_name.lower().endswith(_ALLOWED_ARCHIVE_SUFFIXES):
                return {
                    "ok": False,
                    "error": f"不支持的代码压缩包格式: {clean_name}（仅支持 .zip / .tar.gz / .tgz / .tar）",
                }
            size = os.path.getsize(resolved)
            if size <= 0:
                return {"ok": False, "error": "压缩包为空"}
            if size > MAX_REPO_ARCHIVE_BYTES:
                return {
                    "ok": False,
                    "error": f"压缩包大小 ({size} 字节) 超过 20 MiB 上限",
                }
            with open(resolved, "rb") as fh:
                archive_bytes = fh.read()
            return executor.coding_repo_extract(
                archive_name=clean_name,
                archive_bytes=archive_bytes,
                target_subdir="repo",
                clean_target=bool(clean_target),
                strip_single_root=True,
                init_git_baseline=bool(True if init_git_baseline is None else init_git_baseline),
            )

        if eff_action == "export_patch":
            raw_patch = os.path.basename(str(patch_name or "changes.patch").replace("\\", "/")).strip()
            safe_patch_name = raw_patch or "changes.patch"
            if not safe_patch_name.lower().endswith(".patch"):
                safe_patch_name = f"{safe_patch_name}.patch"
            blocked = self._guard_export_patch(safe_patch_name)
            if blocked is not None:
                return blocked
            executor, err = self._resolve_executor()
            if err is not None:
                return err
            if not hasattr(executor, "coding_fs_diff"):
                return {"ok": False, "error": "当前沙箱执行器不支持 coding_fs_diff 协议"}
            res = executor.coding_fs_diff(
                path=str(path or ""),
                action="export_patch",
                stat_only=False,
                include_untracked=bool(True if include_untracked is None else include_untracked),
            )
            if not res.get("ok"):
                return res
            patch_text = str(res.get("patch_text") or res.get("diff") or "")
            if not patch_text.strip():
                return {"ok": False, "error": "当前没有可导出的代码变更（diff 为空）"}
            patch_bytes = patch_text.encode("utf-8")
            gen_files = _get_tool_dep(self, "generated_files", None)
            saved: dict[str, Any] | None = None
            if gen_files is not None and hasattr(gen_files, "save_file"):
                maybe_saved = gen_files.save_file(safe_patch_name, patch_bytes, publish=True)
                if isinstance(maybe_saved, dict):
                    saved = maybe_saved
            return {
                "ok": True,
                "action": "export_patch",
                "published_file": saved,
                "files_changed": list(res.get("files_changed") or []),
                "stats": str(res.get("stats") or ""),
                "patch_bytes": len(patch_bytes),
                "truncated": bool(res.get("truncated")),
                "patch_preview": patch_text[:4000],
            }

        executor, err = self._resolve_executor()
        if err is not None:
            return err
        if not hasattr(executor, "coding_fs_diff"):
            return {"ok": False, "error": "当前沙箱执行器不支持 coding_fs_diff 协议"}
        return executor.coding_fs_diff(
            path=str(path or ""),
            action=eff_action,
            stat_only=bool(stat_only),
            include_untracked=bool(True if include_untracked is None else include_untracked),
        )


__all__ = [
    "MAX_REPO_ARCHIVE_BYTES",
    "SandboxDiffTool",
    "SandboxEditTool",
    "SandboxLsTool",
    "SandboxReadTool",
    "SandboxWriteTool",
    "_BaseSandboxCodingTool",
]
