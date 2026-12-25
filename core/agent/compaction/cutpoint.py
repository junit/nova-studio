"""Safe compaction cut-point selection (inspired by WeKnora cutpoint.go).

Guarantees a cut point never lands on ``role == "tool"`` or splits an
``assistant(tool_calls)`` message from its following ``tool`` results.
Treats ``keep_recent_tokens`` as a ceiling rather than a floor and returns
``nothing_to_compact=True`` when no prefix can be compacted safely.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CutPointDecision:
    cut_index: int
    split_turn: bool
    nothing_to_compact: bool
    compacted_tokens: int
    kept_tokens: int


def _default_estimate_msg_tokens(msg: Mapping[str, Any]) -> int:
    total_chars = 0
    content = msg.get("content")
    if isinstance(content, str):
        total_chars += len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping):
                if isinstance(part.get("text"), str):
                    total_chars += len(part["text"])
                elif part.get("type") in {"image", "image_url", "input_image"}:
                    total_chars += 1024
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str):
        total_chars += len(reasoning)
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        total_chars += len(str(tcs))
    return max(4, total_chars // 4 + 4)


def is_safe_cut_point(messages: Sequence[Mapping[str, Any]], idx: int) -> bool:
    """Return True iff slicing ``messages[:idx]`` and ``messages[idx:]`` is protocol-safe."""
    if idx < 0 or idx > len(messages):
        return False
    if idx == 0 or idx == len(messages):
        return True
    target = messages[idx]
    role = str(target.get("role") or "").strip().lower()
    if role in {"tool", "system"}:
        return False
    prev = messages[idx - 1]
    prev_role = str(prev.get("role") or "").strip().lower()
    if prev_role == "assistant" and prev.get("tool_calls") and role == "tool":
        return False
    return True


def _build_atomic_groups(messages: Sequence[Mapping[str, Any]]) -> list[tuple[int, int]]:
    """Group messages into indivisible ``(start, end)`` spans."""
    groups: list[tuple[int, int]] = []
    idx = 0
    n = len(messages)
    while idx < n:
        msg = messages[idx]
        role = str(msg.get("role") or "").strip().lower()
        if role == "assistant" and msg.get("tool_calls"):
            end = idx + 1
            while end < n and str(messages[end].get("role") or "").strip().lower() == "tool":
                end += 1
            groups.append((idx, end))
            idx = end
            continue
        if role == "tool":
            # Orphan tool message: bind with the preceding group when possible.
            if groups:
                prev_start, _ = groups[-1]
                groups[-1] = (prev_start, idx + 1)
            else:
                groups.append((idx, idx + 1))
            idx += 1
            continue
        groups.append((idx, idx + 1))
        idx += 1
    return groups


def select_cut_point(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_recent_tokens: int,
    estimate_msg_tokens: Callable[[Mapping[str, Any]], int] | None = None,
) -> CutPointDecision:
    """Choose the safest prefix cut point treating ``keep_recent_tokens`` as a ceiling."""
    if not messages:
        return CutPointDecision(
            cut_index=0,
            split_turn=False,
            nothing_to_compact=True,
            compacted_tokens=0,
            kept_tokens=0,
        )

    estimator = estimate_msg_tokens or _default_estimate_msg_tokens
    groups = _build_atomic_groups(messages)
    if len(groups) <= 1:
        total = sum(estimator(m) for m in messages)
        return CutPointDecision(
            cut_index=0,
            split_turn=False,
            nothing_to_compact=True,
            compacted_tokens=0,
            kept_tokens=total,
        )

    group_tokens = [
        sum(estimator(messages[i]) for i in range(start, end))
        for start, end in groups
    ]
    total_tokens = sum(group_tokens)
    budget = max(0, int(keep_recent_tokens))

    # Always keep the final atomic group; add earlier groups while within ceiling.
    kept_tokens = group_tokens[-1]
    keep_group_start = len(groups) - 1
    for g_idx in range(len(groups) - 2, -1, -1):
        cand = group_tokens[g_idx]
        if kept_tokens + cand <= budget:
            kept_tokens += cand
            keep_group_start = g_idx
        else:
            break

    # Advance past any leading system message so it never gets folded.
    cut_index = groups[keep_group_start][0]
    while cut_index < len(messages) and str(messages[cut_index].get("role") or "").strip().lower() == "system":
        cut_index += 1

    # Ensure protocol safety defensively.
    while cut_index > 0 and not is_safe_cut_point(messages, cut_index):
        cut_index -= 1

    if cut_index <= 0:
        return CutPointDecision(
            cut_index=0,
            split_turn=False,
            nothing_to_compact=True,
            compacted_tokens=0,
            kept_tokens=total_tokens,
        )

    compacted_tokens = sum(estimator(m) for m in messages[:cut_index])
    actual_kept_tokens = total_tokens - compacted_tokens
    cut_role = str(messages[cut_index].get("role") or "").strip().lower()
    split_turn = cut_role != "user"

    return CutPointDecision(
        cut_index=cut_index,
        split_turn=split_turn,
        nothing_to_compact=False,
        compacted_tokens=compacted_tokens,
        kept_tokens=actual_kept_tokens,
    )


__all__ = [
    "CutPointDecision",
    "is_safe_cut_point",
    "select_cut_point",
]
