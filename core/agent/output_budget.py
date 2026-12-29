"""Max-min fair (water-filling) output budget allocation for batched tool results.

Inspired by WeKnora ``output_budget.go``: entries smaller than an equal share
keep their full text and donate their slack to oversized entries, preventing a
single giant record from pushing sibling records out of the result window.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any

DEFAULT_FAIR_TRUNCATE_MARKER = "\n…[已按公平预算截断]"

TOOL_OUTPUT_BUDGET_CHARS: dict[str, int] = {
    "search_knowledge": 12_000,
    "read_knowledge_doc": 14_000,
    "grep_files": 10_000,
    "sandbox_ls": 10_000,
    "sandbox_read": 24_000,
    "sandbox_diff": 20_000,
    "web_search": 8_000,
    "web_fetch": 14_000,
    "cloud_call": 12_000,
    "delegate_batch": 14_000,
}

_COLLECTION_KEYS: tuple[str, ...] = (
    "items",
    "results",
    "records",
    "rows",
    "matches",
    "data",
    "list",
    "files",
    "entries",
    "GroupList",
    "MemberList",
    "UserList",
    "tasks",
)


def resolve_tool_output_budget(
    tool_name: str,
    default_limit: int | None,
    tool: Any | None = None,
) -> int | None:
    """Resolve effective output char cap for a tool, never exceeding ``default_limit``."""
    base = int(default_limit) if isinstance(default_limit, int) and default_limit > 0 else None
    override: int | None = None
    explicit = getattr(tool, "output_budget_chars", None) if tool is not None else None
    if isinstance(explicit, int) and explicit > 0:
        override = explicit
    else:
        reg_val = TOOL_OUTPUT_BUDGET_CHARS.get(str(tool_name or "").strip())
        if isinstance(reg_val, int) and reg_val > 0:
            override = reg_val
    if base is None:
        return override
    if override is None:
        return base
    return min(base, override)


def _compact_json_len(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return len(str(value))


def _trim_dict_to_budget(
    entry: Mapping[str, Any],
    cap: int,
    *,
    marker: str,
) -> Any:
    current = {str(k): v for k, v in entry.items()}
    if _compact_json_len(current) <= cap:
        return current
    str_keys = [k for k, v in current.items() if isinstance(v, str)]
    if str_keys:
        # Leave modest room for JSON keys, braces, quotes, and commas.
        overhead = max(0, _compact_json_len(current) - sum(len(current[k]) for k in str_keys))
        str_budget = max(0, cap - overhead)
        if str_budget > 0:
            raw_vals = [current[k] for k in str_keys]
            trimmed_vals = apply_fair_item_budgets(raw_vals, total_chars=str_budget, marker=marker)
            for k, new_val in zip(str_keys, trimmed_vals):
                current[k] = new_val
            if _compact_json_len(current) <= cap:
                return current
    raw_serialized = json.dumps(current, ensure_ascii=False, default=str)
    return truncate_fairly(raw_serialized, cap, marker=marker)


def _budget_collection(
    items: Sequence[Any],
    *,
    collection_budget: int,
    marker: str,
) -> list[Any]:
    raw_list = list(items)
    if not raw_list:
        return raw_list
    sizes = [_compact_json_len(item) for item in raw_list]
    caps = split_budget_fairly(collection_budget, sizes)
    out: list[Any] = []
    for item, size, cap in zip(raw_list, sizes, caps):
        if size <= cap:
            out.append(item)
        elif isinstance(item, str):
            out.append(truncate_fairly(item, cap, marker=marker))
        elif isinstance(item, Mapping):
            out.append(_trim_dict_to_budget(item, cap, marker=marker))
        else:
            out.append(truncate_fairly(json.dumps(item, ensure_ascii=False, default=str), cap, marker=marker))
    return out


def _select_collection_key(data: Mapping[str, Any]) -> str | None:
    for key in _COLLECTION_KEYS:
        val = data.get(key)
        if isinstance(val, list) and len(val) >= 2:
            return key
    best_key: str | None = None
    best_size = 0
    for key, val in data.items():
        if isinstance(val, list) and len(val) >= 2:
            sz = _compact_json_len(val)
            if sz > best_size:
                best_size = sz
                best_key = str(key)
    return best_key


def budget_structured_output(
    result: Any,
    *,
    total_chars: int,
    marker: str = DEFAULT_FAIR_TRUNCATE_MARKER,
) -> tuple[Any, bool]:
    """Fairly budget oversized list/dict tool outputs while keeping valid JSON structure.

    Returns ``(budgeted_value, was_budgeted)``.
    """
    budget = int(total_chars or 0)
    if budget <= 0:
        return result, False
    full_len = _compact_json_len(result)
    if full_len <= budget:
        return result, False

    if isinstance(result, (list, tuple)) and len(result) >= 2:
        # Reserve minimal bracket/comma slack so serialized output fits budget.
        inner_budget = max(64, budget - len(result) * 2 - 16)
        budgeted = _budget_collection(result, collection_budget=inner_budget, marker=marker)
        return budgeted, True

    if isinstance(result, Mapping):
        target_key = _select_collection_key(result)
        if target_key is None:
            return result, False
        coll = result[target_key]
        meta_reserve = 120
        overhead = full_len - _compact_json_len(coll)
        inner_budget = max(64, budget - overhead - meta_reserve)
        budgeted_coll = _budget_collection(coll, collection_budget=inner_budget, marker=marker)
        new_obj = dict(result)
        new_obj[target_key] = budgeted_coll
        new_obj["_output_budget"] = {
            "applied": True,
            "field": target_key,
            "total_items": len(coll),
            "budget_chars": budget,
        }
        return new_obj, True

    return result, False


def apply_step_batch_output_budget(
    outputs: Sequence[str],
    *,
    step_budget_chars: int,
    marker: str = DEFAULT_FAIR_TRUNCATE_MARKER,
) -> list[str]:
    """Fairly share ``step_budget_chars`` across parallel tool outputs in one step."""
    raw = [str(item or "") for item in outputs]
    budget = int(step_budget_chars or 0)
    if len(raw) < 2 or budget <= 0 or sum(len(s) for s in raw) <= budget:
        return raw
    caps = split_budget_fairly(budget, [len(s) for s in raw])
    return [truncate_fairly(text, cap, marker=marker) for text, cap in zip(raw, caps)]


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
    "TOOL_OUTPUT_BUDGET_CHARS",
    "apply_fair_item_budgets",
    "apply_step_batch_output_budget",
    "budget_structured_output",
    "resolve_tool_output_budget",
    "split_budget_fairly",
    "truncate_fairly",
]
