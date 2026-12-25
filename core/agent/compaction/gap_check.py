"""Post-compaction identifier extraction, gap checking, deterministic repair,
and degraded raw-archive fallback (inspired by Alma identifiers.go/gaps.go and
WeKnora compactor.go).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..secret_redaction import redact_secrets

MAX_IDENTIFIERS = 200

_BACKTICK_SPAN_RE = re.compile(r"`([A-Za-z0-9_./:@\-]{3,120})`")
_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%\-]{6,160}")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:/work/|/[A-Za-z0-9_.-]+/|[A-Za-z0-9_.-]+/)[A-Za-z0-9_./\-]{2,120}\.[A-Za-z0-9]{1,8}"
)
_TASK_ID_RE = re.compile(r"\b(?:run|msg|call|ast|usr|topic)[-_][A-Za-z0-9_\-]{6,48}\b")
_ABBREV_PATH_RE = re.compile(r"(?:~/\.\.\.[A-Za-z0-9_./\-]*|\.\.\./[A-Za-z0-9_./\-]+)")
_HARD_ANCHOR_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception|Denied|Expired|NotFound|Exceeded)(?:\.[A-Za-z0-9]+)*\b"),
    re.compile(r"@TGS#[A-Za-z0-9_]+"),
    re.compile(r"\b[A-Za-z0-9][A-Za-z0-9_.-]{1,60}\.(?:py|ts|tsx|js|jsx|go|json|yaml|yml|csv|xlsx|pdf|docx|sql|md|log)\b"),
)


@dataclass(frozen=True)
class CompactionGapReport:
    missing_identifiers: tuple[str, ...]
    abbreviated_paths: tuple[str, ...]
    dropped_open_items: tuple[str, ...]

    @property
    def has_gaps(self) -> bool:
        return bool(self.missing_identifiers or self.abbreviated_paths or self.dropped_open_items)

    def to_summary_dict(self, *, repaired: bool = False) -> dict[str, Any]:
        return {
            "missing_count": len(self.missing_identifiers),
            "abbreviated_count": len(self.abbreviated_paths),
            "dropped_open_count": len(self.dropped_open_items),
            "repaired": bool(repaired),
        }


def extract_critical_identifiers(
    messages: Sequence[Mapping[str, Any]],
    *,
    limit: int = MAX_IDENTIFIERS,
) -> list[str]:
    """Extract up to ``limit`` code spans, URLs, paths, task IDs, and hard anchors."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        val = redact_secrets(str(raw or "")).strip().rstrip(".,;:")
        if not val or len(val) < 3 or len(val) > 160 or "[REDACTED" in val:
            return
        key = val.lower()
        if key in seen or len(found) >= limit:
            return
        seen.add(key)
        found.append(val)

    def _scan_text(text: str) -> None:
        if not text:
            return
        redacted = redact_secrets(text)
        for pat in (_BACKTICK_SPAN_RE, _URL_RE, _PATH_RE, _TASK_ID_RE, *_HARD_ANCHOR_RES):
            for match in pat.findall(redacted):
                _add(match)
                if len(found) >= limit:
                    return

    for msg in messages:
        if len(found) >= limit:
            break
        content = msg.get("content")
        if isinstance(content, str):
            _scan_text(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                    _scan_text(part["text"])
        meta = msg.get("metadata")
        if isinstance(meta, Mapping):
            for tc in meta.get("tool_calls") or []:
                if isinstance(tc, Mapping):
                    _scan_text(str(tc.get("args") or tc.get("arguments") or ""))

    return found[:limit]


def _item_covered(item: str, summary_low: str) -> bool:
    norm_item = re.sub(r"\s+", "", item.strip().lower())
    if not norm_item:
        return True
    norm_summary = re.sub(r"\s+", "", summary_low)
    if norm_item in norm_summary:
        return True
    tokens = [tok for tok in re.split(r"[\s,.;:!?()（）【】\[\]/_、，。；：！？]+", item.lower()) if len(tok) >= 2]
    if not tokens:
        return True
    hits = sum(1 for tok in tokens if tok in summary_low)
    return hits / len(tokens) >= 0.5


def check_summary_gaps(
    summary_text: str,
    source_identifiers: Sequence[str],
    *,
    prior_open_items: Sequence[str] = (),
) -> CompactionGapReport:
    """Verify a compacted summary against source identifiers and prior open work."""
    text = str(summary_text or "")
    low = text.lower()

    missing: list[str] = []
    seen_missing: set[str] = set()
    for ident in source_identifiers:
        clean = str(ident or "").strip()
        if not clean:
            continue
        key = clean.lower()
        if key not in low and key not in seen_missing:
            seen_missing.add(key)
            missing.append(clean)

    abbrev = tuple(dict.fromkeys(_ABBREV_PATH_RE.findall(text)))

    dropped_open: list[str] = []
    for item in prior_open_items:
        clean_item = str(item or "").strip()
        if clean_item and not _item_covered(clean_item, low):
            dropped_open.append(clean_item)

    return CompactionGapReport(
        missing_identifiers=tuple(missing),
        abbreviated_paths=abbrev,
        dropped_open_items=tuple(dropped_open),
    )


def repair_summary_with_gaps(
    summary_text: str,
    report: CompactionGapReport,
    *,
    file_ops_block: str = "",
    max_missing_append: int = 30,
) -> str:
    """Deterministically append missing identifiers, dropped open work, and file ops."""
    parts = [str(summary_text or "").rstrip()]

    if report.dropped_open_items:
        parts.append(
            "■ 续接保留未决事项:\n"
            + "\n".join(f"  - {redact_secrets(item)}" for item in report.dropped_open_items)
        )

    if report.missing_identifiers and "<identifiers>" not in parts[0]:
        kept = [redact_secrets(x) for x in report.missing_identifiers[:max_missing_append]]
        parts.append("<identifiers>\n" + "\n".join(kept) + "\n</identifiers>")

    if file_ops_block.strip() and "<read-files>" not in parts[0] and "<modified-files>" not in parts[0]:
        parts.append(file_ops_block.strip())

    return "\n\n".join(p for p in parts if p).strip()


def build_degraded_archive(
    messages: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = 4000,
    file_ops_block: str = "",
) -> dict[str, Any]:
    """Build a bounded raw-excerpt fallback archive when semantic compaction fails."""
    identifiers = extract_critical_identifiers(messages, limit=40)
    lines: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "msg")
        content = msg.get("content")
        text = content if isinstance(content, str) else str(content or "")
        text = redact_secrets(re.sub(r"\s+", " ", text).strip())
        if text:
            lines.append(f"[{role}] {text[:240]}")

    joined = "\n".join(lines)
    if len(joined) > max_chars:
        head_len = max(200, int(max_chars * 0.45))
        tail_len = max(200, max_chars - head_len - 48)
        joined = joined[:head_len] + "\n...(中间已降级归档省略)...\n" + joined[-tail_len:]

    parts = ["【上下文降级原始归档】", joined] if joined else ["【上下文降级原始归档】"]
    if identifiers:
        parts.append("<identifiers>\n" + "\n".join(identifiers) + "\n</identifiers>")
    if file_ops_block.strip():
        parts.append(file_ops_block.strip())

    return {
        "degraded": True,
        "summary": "\n\n".join(parts).strip(),
        "identifiers": identifiers,
    }


__all__ = [
    "MAX_IDENTIFIERS",
    "CompactionGapReport",
    "build_degraded_archive",
    "check_summary_gaps",
    "extract_critical_identifiers",
    "repair_summary_with_gaps",
]
