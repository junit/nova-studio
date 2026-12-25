"""Deterministic watermark-based tool-output clearing (inspired by Alma toolclear.go).

Replaces stale, oversized, non-media tool outputs up to a persistent watermark
``tool_call_id`` so subsequent requests clear the exact same prefix positions and
preserve provider-side KV prompt cache stability.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..context_runtime import estimate_text_tokens

KEEP_LAST_TOOL_RESULTS = 3
MIN_CLEARABLE_CHARS = 600
MIN_SAVED_TOKENS = 8_000
MAX_PROTECTED_TOKENS = 40_000
CLEARED_PLACEHOLDER = (
    "[该历史工具输出已按水位线清理以节省上下文；如需细节可重新调用或查看落盘文件]"
)


@dataclass(frozen=True)
class ToolClearResult:
    rounds: list[dict[str, Any]]
    cleared_count: int
    saved_tokens: int
    watermark_tool_call_id: str | None
    cleared_call_ids: tuple[str, ...]
    watermark_advanced: bool


def _is_media_content(content: Any) -> bool:
    if isinstance(content, str):
        return "data:image/" in content
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, Mapping):
                continue
            ptype = str(part.get("type") or "").lower()
            if ptype in {"image", "image_url", "input_image"}:
                return True
            if isinstance(part.get("image_url"), Mapping) and part["image_url"].get("url"):
                return True
    return False


def _estimate_tokens(text: str) -> int:
    return estimate_text_tokens(text)


def clear_old_tool_outputs(
    tool_rounds: Sequence[Mapping[str, Any]],
    *,
    existing_watermark: str | None = None,
    target_context_tokens: int = 128_000,
    keep_last_results: int = KEEP_LAST_TOOL_RESULTS,
    min_clearable_chars: int = MIN_CLEARABLE_CHARS,
    min_saved_tokens: int = MIN_SAVED_TOKENS,
    force: bool = False,
) -> ToolClearResult:
    """Clear stale oversized tool outputs deterministically using a monotonic watermark."""
    if not tool_rounds:
        return ToolClearResult(
            rounds=[],
            cleared_count=0,
            saved_tokens=0,
            watermark_tool_call_id=existing_watermark,
            cleared_call_ids=(),
            watermark_advanced=False,
        )

    # Flatten tool messages in wire order: (round_idx, msg_idx, call_id, text_len, is_media, est_tokens)
    entries: list[tuple[int, int, str, int, bool, int]] = []
    for r_idx, rnd in enumerate(tool_rounds):
        for m_idx, tmsg in enumerate(rnd.get("tool_messages") or []):
            call_id = str(tmsg.get("tool_call_id") or "")
            content = tmsg.get("content")
            is_media = _is_media_content(content)
            text = content if isinstance(content, str) else ""
            entries.append((r_idx, m_idx, call_id, len(text), is_media, _estimate_tokens(text)))

    if not entries:
        return ToolClearResult(
            rounds=[dict(r) for r in tool_rounds],
            cleared_count=0,
            saved_tokens=0,
            watermark_tool_call_id=existing_watermark,
            cleared_call_ids=(),
            watermark_advanced=False,
        )

    existing_wm_idx = -1
    if existing_watermark:
        for pos, entry in enumerate(entries):
            if entry[2] == existing_watermark:
                existing_wm_idx = pos
                break

    # Protect the trailing N tool results and up to min(40k, 25% of target window) tokens.
    protected_budget = min(MAX_PROTECTED_TOKENS, max(0, int(target_context_tokens * 0.25)))
    protected_start = len(entries)
    acc_tokens = 0
    kept_count = 0
    for pos in range(len(entries) - 1, -1, -1):
        est_tok = entries[pos][5]
        if kept_count < max(0, keep_last_results):
            kept_count += 1
            acc_tokens += est_tok
            protected_start = pos
            continue
        if acc_tokens + est_tok <= protected_budget:
            acc_tokens += est_tok
            protected_start = pos
            continue
        break

    # New clearable candidates sit strictly after the existing watermark and before protection.
    placeholder_tokens = _estimate_tokens(CLEARED_PLACEHOLDER)
    new_candidate_positions: list[int] = []
    new_saved_tokens = 0
    for pos in range(existing_wm_idx + 1, protected_start):
        _r_idx, _m_idx, _cid, text_len, is_media, est_tok = entries[pos]
        if is_media or text_len < min_clearable_chars:
            continue
        saving = max(0, est_tok - placeholder_tokens)
        if saving > 0:
            new_candidate_positions.append(pos)
            new_saved_tokens += saving

    advance = bool(new_candidate_positions) and (force or new_saved_tokens >= min_saved_tokens)
    effective_wm_idx = new_candidate_positions[-1] if advance else existing_wm_idx
    effective_wm_id = entries[effective_wm_idx][2] if effective_wm_idx >= 0 and entries[effective_wm_idx][2] else existing_watermark

    if effective_wm_idx < 0:
        return ToolClearResult(
            rounds=[dict(r) for r in tool_rounds],
            cleared_count=0,
            saved_tokens=0,
            watermark_tool_call_id=existing_watermark,
            cleared_call_ids=(),
            watermark_advanced=False,
        )

    cleared_coords: set[tuple[int, int]] = set()
    cleared_ids: list[str] = []
    total_saved = 0
    for pos in range(0, effective_wm_idx + 1):
        r_idx, m_idx, cid, text_len, is_media, est_tok = entries[pos]
        if is_media or text_len < min_clearable_chars:
            continue
        cleared_coords.add((r_idx, m_idx))
        if cid:
            cleared_ids.append(cid)
        total_saved += max(0, est_tok - placeholder_tokens)

    out_rounds: list[dict[str, Any]] = []
    for r_idx, rnd in enumerate(tool_rounds):
        new_rnd = dict(rnd)
        tmsgs = rnd.get("tool_messages")
        if tmsgs:
            new_tmsgs: list[dict[str, Any]] = []
            for m_idx, tmsg in enumerate(tmsgs):
                if (r_idx, m_idx) in cleared_coords:
                    new_tmsgs.append({**tmsg, "content": CLEARED_PLACEHOLDER})
                else:
                    new_tmsgs.append(dict(tmsg))
            new_rnd["tool_messages"] = new_tmsgs
        out_rounds.append(new_rnd)

    return ToolClearResult(
        rounds=out_rounds,
        cleared_count=len(cleared_coords),
        saved_tokens=total_saved,
        watermark_tool_call_id=effective_wm_id,
        cleared_call_ids=tuple(cleared_ids),
        watermark_advanced=advance,
    )


__all__ = [
    "CLEARED_PLACEHOLDER",
    "KEEP_LAST_TOOL_RESULTS",
    "MAX_PROTECTED_TOKENS",
    "MIN_CLEARABLE_CHARS",
    "MIN_SAVED_TOKENS",
    "ToolClearResult",
    "clear_old_tool_outputs",
]
