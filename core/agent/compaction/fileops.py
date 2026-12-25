"""Mechanical file-operation ledger (inspired by WeKnora fileops.go).

Tracks files read, written, downloaded, or published across tool rounds without
relying on an LLM to remember paths across compaction boundaries.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

MAX_TRACKED_FILES = 50

_READ_TOOLS = frozenset(
    {
        "read_file",
        "read_file_lines",
        "grep_files",
        "list_files",
        "inspect_image",
        "query_table",
    }
)
_WRITE_TOOLS = frozenset(
    {
        "save_file",
        "write_file",
        "create_pdf_report",
        "browser_download",
        "publish_file",
        "render_chart",
    }
)
_PATH_ARG_KEYS = ("file_path", "path", "filename", "output_path", "target_path")

_PY_WRITE_PATH_RE = re.compile(
    r"""(?:save_file|to_csv|to_excel|create_pdf_report)\(\s*['"]([^'"\n]{1,160})['"]"""
)
_PY_OPEN_WRITE_RE = re.compile(
    r"""open\(\s*['"]([^'"\n]{1,160})['"]\s*,\s*['"][wax+]+['"]"""
)
_PY_OPEN_READ_RE = re.compile(
    r"""open\(\s*['"]([^'"\n]{1,160})['"](?:\s*,\s*['"]r[bt]?['"])?\s*\)"""
)


@dataclass
class FileOpsLedger:
    read_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "read_files": list(self.read_files),
            "modified_files": list(self.modified_files),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None, *, max_files: int = MAX_TRACKED_FILES) -> FileOpsLedger:
        if not isinstance(raw, Mapping):
            return cls()
        reads = _dedupe_capped(raw.get("read_files") or [], max_files=max_files)
        writes = _dedupe_capped(raw.get("modified_files") or [], max_files=max_files)
        return cls(read_files=reads, modified_files=writes)


def _clean_path(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or len(text) > 240 or "\n" in text:
        return ""
    return text


def _dedupe_capped(items: Sequence[Any], *, max_files: int = MAX_TRACKED_FILES) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        cleaned = _clean_path(raw)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    if len(out) > max_files:
        out = out[-max_files:]
    return out


def _parse_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return dict(raw_args)
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {}
    return {}


def extract_file_ops_from_rounds(
    tool_rounds: Sequence[Mapping[str, Any]],
    *,
    existing: FileOpsLedger | None = None,
    max_files: int = MAX_TRACKED_FILES,
) -> FileOpsLedger:
    """Scan ``assistant_message.tool_calls`` and return an updated bounded ledger."""
    reads: list[str] = list(existing.read_files) if existing else []
    writes: list[str] = list(existing.modified_files) if existing else []

    for rnd in tool_rounds:
        amsg = rnd.get("assistant_message")
        if not isinstance(amsg, Mapping):
            continue
        for tc in amsg.get("tool_calls") or []:
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else tc
            name = str(fn.get("name") or "").strip()
            args = _parse_args(fn.get("arguments"))
            if name in _READ_TOOLS:
                for key in _PATH_ARG_KEYS:
                    val = _clean_path(args.get(key))
                    if val:
                        reads.append(val)
                        break
            elif name in _WRITE_TOOLS:
                for key in _PATH_ARG_KEYS:
                    val = _clean_path(args.get(key))
                    if val:
                        writes.append(val)
                        break
            elif name == "run_python":
                code = str(args.get("code") or "")
                if code:
                    for match in _PY_WRITE_PATH_RE.findall(code):
                        writes.append(match)
                    for match in _PY_OPEN_WRITE_RE.findall(code):
                        writes.append(match)
                    for match in _PY_OPEN_READ_RE.findall(code):
                        reads.append(match)

    return FileOpsLedger(
        read_files=_dedupe_capped(reads, max_files=max_files),
        modified_files=_dedupe_capped(writes, max_files=max_files),
    )


def render_file_ops_xml(ledger: FileOpsLedger | None) -> str:
    """Render tracked read/modified files as compact XML tags for prompt continuity."""
    if ledger is None:
        return ""
    blocks: list[str] = []
    if ledger.read_files:
        blocks.append("<read-files>\n" + "\n".join(ledger.read_files) + "\n</read-files>")
    if ledger.modified_files:
        blocks.append("<modified-files>\n" + "\n".join(ledger.modified_files) + "\n</modified-files>")
    return "\n".join(blocks)


__all__ = [
    "MAX_TRACKED_FILES",
    "FileOpsLedger",
    "extract_file_ops_from_rounds",
    "render_file_ops_xml",
]
