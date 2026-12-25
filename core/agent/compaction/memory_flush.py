"""Idempotent pre-compaction memory flush (inspired by OpenClaw memory-flush).

Before Level-2 semantic compaction drops older history messages, extracts a
compact, secret-redacted digest of critical identifiers, user constraints, and
file operations into durable long-term memory — once per compaction epoch, and
never during read-only, non-persisted, or untrusted-web-tainted runs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..secret_redaction import redact_secrets
from .gap_check import extract_critical_identifiers

DEFAULT_MAX_FLUSH_CHARS = 1200


@dataclass(frozen=True)
class MemoryFlushResult:
    flushed: bool
    epoch: int
    skipped_reason: str = ""
    saved_key: str = ""
    summary_chars: int = 0


def build_pre_compaction_snapshot(
    compacted_messages: Sequence[Mapping[str, Any]],
    *,
    file_ops_xml: str = "",
    max_chars: int = DEFAULT_MAX_FLUSH_CHARS,
) -> str:
    """Build a deterministic, zero-LLM, secret-redacted digest before compaction."""
    if not compacted_messages and not (file_ops_xml or "").strip():
        return ""

    parts: list[str] = []

    user_points: list[str] = []
    for msg in reversed(compacted_messages or ()):
        if str(msg.get("role") or "").strip().lower() != "user":
            continue
        raw = msg.get("content")
        text = ""
        if isinstance(raw, str):
            text = raw.strip()
        elif isinstance(raw, list):
            text = " ".join(
                str(p.get("text") or "").strip()
                for p in raw
                if isinstance(p, Mapping) and p.get("type") == "text"
            ).strip()
        if not text:
            continue
        cleaned = redact_secrets(" ".join(text.split()))[:180]
        if cleaned and cleaned not in user_points:
            user_points.append(cleaned)
        if len(user_points) >= 4:
            break
    if user_points:
        user_points.reverse()
        parts.append("用户关键诉求: " + " | ".join(user_points))

    identifiers = extract_critical_identifiers(compacted_messages)
    if identifiers:
        redacted_ids = [redact_secrets(str(i)) for i in identifiers[:16]]
        parts.append("关键标识: " + ", ".join(redacted_ids))

    clean_xml = redact_secrets(str(file_ops_xml or "").strip())
    if clean_xml:
        parts.append(clean_xml[:400])

    if not parts:
        return ""
    digest = "\n".join(parts).strip()
    return digest[: max(120, int(max_chars or DEFAULT_MAX_FLUSH_CHARS))]


@dataclass
class PreCompactionMemoryFlusher:
    """Idempotent per-epoch pre-compaction memory flusher."""

    topic_id: str = ""
    key_prefix: str = "compaction_snapshot"
    flushed_epochs: set[int] = field(default_factory=set)

    @property
    def target_key(self) -> str:
        suffix = str(self.topic_id or "").strip() or "default"
        safe_suffix = "".join(ch if ch.isalnum() or ch in {"_", "-", ":"} else "_" for ch in suffix)[:48]
        return f"{self.key_prefix}:{safe_suffix}"

    def flush(
        self,
        epoch: int,
        compacted_messages: Sequence[Mapping[str, Any]],
        *,
        file_ops_xml: str = "",
        save_fn: Callable[[str, str], Any] | None = None,
        read_only: bool = False,
        tainted: bool = False,
        skip_persist: bool = False,
        max_chars: int = DEFAULT_MAX_FLUSH_CHARS,
    ) -> MemoryFlushResult:
        eff_epoch = int(epoch)
        if eff_epoch in self.flushed_epochs:
            return MemoryFlushResult(flushed=False, epoch=eff_epoch, skipped_reason="already_flushed")
        if read_only:
            return MemoryFlushResult(flushed=False, epoch=eff_epoch, skipped_reason="read_only_mode")
        if skip_persist:
            return MemoryFlushResult(flushed=False, epoch=eff_epoch, skipped_reason="skip_history_persist")
        if tainted:
            return MemoryFlushResult(flushed=False, epoch=eff_epoch, skipped_reason="untrusted_web_tainted")
        if not callable(save_fn):
            return MemoryFlushResult(flushed=False, epoch=eff_epoch, skipped_reason="no_save_fn")

        snapshot = build_pre_compaction_snapshot(
            compacted_messages,
            file_ops_xml=file_ops_xml,
            max_chars=max_chars,
        )
        if not snapshot:
            return MemoryFlushResult(flushed=False, epoch=eff_epoch, skipped_reason="empty_snapshot")

        key = self.target_key
        save_fn(key, snapshot)
        self.flushed_epochs.add(eff_epoch)
        return MemoryFlushResult(
            flushed=True,
            epoch=eff_epoch,
            saved_key=key,
            summary_chars=len(snapshot),
        )


__all__ = [
    "DEFAULT_MAX_FLUSH_CHARS",
    "MemoryFlushResult",
    "PreCompactionMemoryFlusher",
    "build_pre_compaction_snapshot",
]
