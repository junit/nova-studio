"""Compaction input budgeting and split-turn prefix partitioning helpers.

Prevents the summarizer itself from overflowing the model context window when
compacting long histories, and preserves the originating user turn prefix when
a cut point splits an in-progress turn.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..context_runtime import estimate_message_tokens


def _default_estimate_msg_tokens(msg: Mapping[str, Any]) -> int:
    return max(4, estimate_message_tokens(msg))


def compute_summarizer_input_budget(
    context_window: int,
    *,
    reserve_tokens: int = 4096,
    existing_summary_tokens: int = 0,
) -> int:
    """Compute a safe token ceiling for a single summarization request."""
    window = max(4000, int(context_window or 0))
    return max(
        2000,
        int(window * 0.60)
        - max(0, int(reserve_tokens or 0))
        - max(0, int(existing_summary_tokens or 0)),
    )


def fit_summarizer_input(
    messages: Sequence[Mapping[str, Any]],
    *,
    max_input_tokens: int,
    estimate_msg_tokens: Callable[[Mapping[str, Any]], int] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Keep the newest suffix of ``messages`` that fits within ``max_input_tokens``.

    Always retains at least the single newest message so summarization can make
    progress. Returns ``(kept_messages, omitted_count)``.
    """
    if not messages:
        return [], 0
    budget = int(max_input_tokens or 0)
    if budget <= 0:
        return [dict(m) for m in messages], 0

    estimator = estimate_msg_tokens or _default_estimate_msg_tokens
    used = 0
    n = len(messages)
    for idx in range(n - 1, -1, -1):
        used += estimator(messages[idx])
        if used > budget and idx < n - 1:
            kept = [dict(m) for m in messages[idx + 1 :]]
            return kept, idx + 1
    return [dict(m) for m in messages], 0


def split_turn_prefix(
    messages: Sequence[Mapping[str, Any]],
    cut_index: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split ``messages[:cut_index]`` into ``(complete_history, turn_prefix)``.

    When ``cut_index`` lands mid-turn (on a non-user message), walks back to the
    nearest preceding ``user`` message so the discarded head of that turn can be
    summarized separately while keeping the retained tail anchored.
    """
    n = len(messages)
    safe_cut = max(0, min(int(cut_index or 0), n))
    if 0 < safe_cut < n:
        cut_role = str(messages[safe_cut].get("role") or "").strip().lower()
        if cut_role != "user":
            turn_start = -1
            for idx in range(safe_cut - 1, -1, -1):
                if str(messages[idx].get("role") or "").strip().lower() == "user":
                    turn_start = idx
                    break
            if 0 <= turn_start < safe_cut:
                return (
                    [dict(m) for m in messages[:turn_start]],
                    [dict(m) for m in messages[turn_start:safe_cut]],
                )
    return [dict(m) for m in messages[:safe_cut]], []


__all__ = [
    "compute_summarizer_input_budget",
    "fit_summarizer_input",
    "split_turn_prefix",
]
