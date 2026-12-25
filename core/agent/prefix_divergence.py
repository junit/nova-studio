"""Prefix divergence detector for LLM prompt-cache diagnostics.

Computes canonical blake2b-16 digests for each cache-sensitive prompt segment
in wire order (``model`` -> ``tools`` -> ``system`` -> ``messages[i]``),
stripping ``cache_control`` markers so marker placement changes do not produce
false positives.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

_DIGEST_BYTES = 8  # 16 hex chars


def strip_cache_control(obj: Any) -> Any:
    """Return a copy of ``obj`` with all dict ``cache_control`` keys removed."""
    if isinstance(obj, dict):
        return {k: strip_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [strip_cache_control(item) for item in obj]
    if isinstance(obj, tuple):
        return [strip_cache_control(item) for item in obj]
    return obj


def _canonical_digest(value: Any) -> str:
    payload = json.dumps(
        strip_cache_control(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8", errors="replace")
    return hashlib.blake2b(payload, digest_size=_DIGEST_BYTES).hexdigest()


@dataclass(frozen=True)
class PrefixSnapshot:
    model: str
    tools_digest: str
    system_digest: str
    message_digests: tuple[str, ...]


@dataclass(frozen=True)
class PrefixDivergence:
    diverged: bool
    diverged_at: str | None
    matched_messages: int
    prev_messages: int
    curr_messages: int


class PrefixDivergenceTracker:
    """Tracks step-to-step prompt prefix stability inside a single agent run."""

    def __init__(self) -> None:
        self._previous: PrefixSnapshot | None = None

    def reset(self) -> None:
        self._previous = None

    @staticmethod
    def build_snapshot(
        model_id: str,
        tools: list[dict[str, Any]] | None,
        messages: list[dict[str, Any]],
    ) -> PrefixSnapshot:
        system_msgs: list[dict[str, Any]] = []
        non_system_msgs: list[dict[str, Any]] = []
        for msg in messages or []:
            if isinstance(msg, dict) and msg.get("role") == "system":
                system_msgs.append(msg)
            else:
                non_system_msgs.append(msg)
        return PrefixSnapshot(
            model=str(model_id or "").strip(),
            tools_digest=_canonical_digest(list(tools or [])),
            system_digest=_canonical_digest(system_msgs),
            message_digests=tuple(_canonical_digest(msg) for msg in non_system_msgs),
        )

    def observe(
        self,
        model_id: str,
        tools: list[dict[str, Any]] | None,
        messages: list[dict[str, Any]],
    ) -> PrefixDivergence:
        curr = self.build_snapshot(model_id, tools, messages)
        prev = self._previous
        self._previous = curr

        if prev is None:
            return PrefixDivergence(
                diverged=False,
                diverged_at=None,
                matched_messages=len(curr.message_digests),
                prev_messages=0,
                curr_messages=len(curr.message_digests),
            )

        prev_len = len(prev.message_digests)
        curr_len = len(curr.message_digests)

        if curr.model != prev.model:
            return PrefixDivergence(
                diverged=True,
                diverged_at="model",
                matched_messages=0,
                prev_messages=prev_len,
                curr_messages=curr_len,
            )
        if curr.tools_digest != prev.tools_digest:
            return PrefixDivergence(
                diverged=True,
                diverged_at="tools",
                matched_messages=0,
                prev_messages=prev_len,
                curr_messages=curr_len,
            )
        if curr.system_digest != prev.system_digest:
            return PrefixDivergence(
                diverged=True,
                diverged_at="system",
                matched_messages=0,
                prev_messages=prev_len,
                curr_messages=curr_len,
            )

        common = min(prev_len, curr_len)
        matched = 0
        for idx in range(common):
            if curr.message_digests[idx] != prev.message_digests[idx]:
                return PrefixDivergence(
                    diverged=True,
                    diverged_at=f"messages[{idx}]",
                    matched_messages=matched,
                    prev_messages=prev_len,
                    curr_messages=curr_len,
                )
            matched += 1

        if curr_len < prev_len:
            return PrefixDivergence(
                diverged=True,
                diverged_at=f"messages[{curr_len}]",
                matched_messages=matched,
                prev_messages=prev_len,
                curr_messages=curr_len,
            )

        return PrefixDivergence(
            diverged=False,
            diverged_at=None,
            matched_messages=matched,
            prev_messages=prev_len,
            curr_messages=curr_len,
        )


__all__ = [
    "PrefixDivergence",
    "PrefixDivergenceTracker",
    "PrefixSnapshot",
    "strip_cache_control",
]
