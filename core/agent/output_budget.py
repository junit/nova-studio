"""Max-min fair (water-filling) output budget allocation for batched tool results.

Inspired by WeKnora ``output_budget.go``: entries smaller than an equal share
keep their full text and donate their slack to oversized entries, preventing a
single giant record from pushing sibling records out of the result window.
"""

from __future__ import annotations

from collections.abc import Sequence

DEFAULT_FAIR_TRUNCATE_MARKER = "\n…[已按公平预算截断]"


def split_budget_fairly(total: int, sizes: Sequence[int]) -> list[int]:
    """Allocate ``total`` across ``sizes`` using max-min fair water-filling.

    Guarantees ``0 <= caps[i] <= max(0, sizes[i])`` and ``sum(caps) <= max(0, total)``.
    """
    n = len(sizes)
    caps = [0] * n
    if n == 0 or total <= 0:
        return caps

    norm_sizes = [max(0, int(s or 0)) for s in sizes]
    settled = [False] * n
    remaining = int(total)
    unsettled = n

    while unsettled > 0:
        share = remaining // unsettled
        if share <= 0:
            break
        progressed = False
        for i in range(n):
            if settled[i] or norm_sizes[i] > share:
                continue
            caps[i] = norm_sizes[i]
            settled[i] = True
            remaining -= norm_sizes[i]
            unsettled -= 1
            progressed = True
        if not progressed:
            for i in range(n):
                if not settled[i]:
                    caps[i] = share
            break
    return caps


def truncate_fairly(
    text: str,
    limit: int,
    *,
    marker: str = DEFAULT_FAIR_TRUNCATE_MARKER,
) -> str:
    """Truncate ``text`` to at most ``limit`` characters preserving head content."""
    s = str(text or "")
    cap = int(limit or 0)
    if cap <= 0:
        return ""
    if len(s) <= cap:
        return s
    if cap <= len(marker):
        return s[:cap]
    return s[: cap - len(marker)] + marker


def apply_fair_item_budgets(
    items: Sequence[str],
    *,
    total_chars: int,
    marker: str = DEFAULT_FAIR_TRUNCATE_MARKER,
) -> list[str]:
    """Fairly budget a sequence of string items to fit within ``total_chars``."""
    raw = [str(item or "") for item in items]
    if not raw:
        return []
    caps = split_budget_fairly(total_chars, [len(x) for x in raw])
    return [truncate_fairly(text, cap, marker=marker) for text, cap in zip(raw, caps)]


__all__ = [
    "DEFAULT_FAIR_TRUNCATE_MARKER",
    "apply_fair_item_budgets",
    "split_budget_fairly",
    "truncate_fairly",
]
