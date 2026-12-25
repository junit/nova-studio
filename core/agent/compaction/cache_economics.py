"""Prompt-cache keep-alive economics and per-run hit-rate summaries
(inspired by Hermes economics.py).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

MIN_KEEP_ALIVE_CACHED_TOKENS = 1024


def should_keep_cache_warm(
    *,
    cached_tokens: int,
    uncached_tokens: int,
    warm_calls_so_far: int,
    had_cache_miss: bool,
    read_discount: float = 0.1,
    write_premium: float = 1.25,
) -> bool:
    """Return True only when warming stays strictly cheaper than a single cache miss."""
    if had_cache_miss:
        return False
    cached = max(0, int(cached_tokens or 0))
    if cached < MIN_KEEP_ALIVE_CACHED_TOKENS:
        return False
    uncached = max(0, int(uncached_tokens or 0))
    warm_cost = cached * float(read_discount) + uncached
    miss_cost = cached * float(write_premium)
    if warm_cost <= 0 or warm_cost >= miss_cost:
        return False
    next_calls = max(0, int(warm_calls_so_far or 0)) + 1
    return (next_calls * warm_cost) <= miss_cost


def summarize_run_cache_economics(
    step_timings: Sequence[Mapping[str, Any]],
    *,
    read_discount: float = 0.1,
    write_premium: float = 1.25,
) -> dict[str, Any]:
    """Aggregate cache hits, estimated savings, and prefix divergences across a run."""
    total_input = 0
    total_cached = 0
    divergence_events: list[dict[str, Any]] = []
    last_cached = 0
    last_uncached = 0
    had_miss_after_hit = False
    saw_hit = False

    for step in step_timings or ():
        if not isinstance(step, Mapping):
            continue
        prompt_tok = max(0, int(step.get("prompt_tokens") or 0))
        cached_tok = max(0, int(step.get("cached_input_tokens") or 0))
        total_input += prompt_tok
        total_cached += cached_tok
        if cached_tok > 0:
            saw_hit = True
        elif saw_hit and prompt_tok >= MIN_KEEP_ALIVE_CACHED_TOKENS:
            had_miss_after_hit = True
        last_cached = cached_tok
        last_uncached = max(0, prompt_tok - cached_tok)
        diverged_at = step.get("prefix_diverged_at")
        if diverged_at:
            divergence_events.append(
                {
                    "step": int(step.get("step") or 0),
                    "diverged_at": str(diverged_at),
                }
            )

    hit_ratio = round(min(1.0, total_cached / total_input), 3) if total_input > 0 else 0.0
    discount_saved = max(0.0, 1.0 - float(read_discount))
    estimated_saved_ratio = (
        round(min(1.0, (total_cached * discount_saved) / total_input), 3)
        if total_input > 0
        else 0.0
    )
    keep_alive_worthwhile = should_keep_cache_warm(
        cached_tokens=last_cached,
        uncached_tokens=last_uncached,
        warm_calls_so_far=0,
        had_cache_miss=had_miss_after_hit or bool(divergence_events),
        read_discount=read_discount,
        write_premium=write_premium,
    )

    return {
        "total_input_tokens": total_input,
        "total_cached_tokens": total_cached,
        "cache_hit_ratio": hit_ratio,
        "estimated_saved_ratio": estimated_saved_ratio,
        "divergence_count": len(divergence_events),
        "divergence_events": divergence_events,
        "keep_alive_worthwhile": keep_alive_worthwhile,
    }


__all__ = [
    "MIN_KEEP_ALIVE_CACHED_TOKENS",
    "should_keep_cache_warm",
    "summarize_run_cache_economics",
]
