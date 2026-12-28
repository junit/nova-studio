"""Protocol-level inline citation verification and hallucination guard."""

from __future__ import annotations

import re
from typing import Any

INLINE_CITATION_RE = re.compile(r"\[(?:共享库:[^\]/\n]+/)?[^\]#\n]+#\d+\]")


def extract_inline_citations(answer_text: str) -> list[str]:
    """Extract deduplicated inline citation tags in order of appearance."""
    seen: set[str] = set()
    out: list[str] = []
    for match in INLINE_CITATION_RE.findall(str(answer_text or "")):
        if match not in seen:
            seen.add(match)
            out.append(match)
    return out


def _valid_tags_for_item(item: dict[str, Any]) -> set[str]:
    tags: set[str] = set()
    raw_cite = str(item.get("citation") or "").strip()
    if raw_cite:
        tags.add(raw_cite)
    doc_name = str(item.get("doc_name") or "").strip()
    kb_scope = str(item.get("kb_scope") or "private").strip()
    kb_name = str(item.get("kb_name") or "").strip()

    indices: set[int] = set()
    base_idx = item.get("chunk_index", item.get("index"))
    if base_idx is not None:
        try:
            indices.add(int(base_idx))
        except (TypeError, ValueError):
            pass

    exp_range = item.get("expanded_range")
    if isinstance(exp_range, (list, tuple)) and len(exp_range) == 2:
        try:
            lo, hi = int(exp_range[0]), int(exp_range[1])
            if 0 <= lo <= hi and (hi - lo) <= 50:
                indices.update(range(lo, hi + 1))
        except (TypeError, ValueError):
            pass

    merged = item.get("merged_chunk_indices")
    if isinstance(merged, (list, tuple)):
        for m in merged[:50]:
            try:
                indices.add(int(m))
            except (TypeError, ValueError):
                pass

    if doc_name:
        for idx in indices:
            tags.add(f"[{doc_name}#{idx}]")
            if kb_scope == "shared" and kb_name:
                tags.add(f"[共享库:{kb_name}/{doc_name}#{idx}]")
    return tags


def audit_answer_citations(
    answer_text: str,
    collected_citations: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fail-closed audit of inline citations in a final model answer.

    Returns ``(enriched_citations, audit_summary)`` where every inline citation
    is checked strictly against the active turn's retrieved chunks.
    """
    refs = extract_inline_citations(answer_text)
    allowlist: set[str] = set()
    item_tags: list[set[str]] = []
    for raw in collected_citations or []:
        if not isinstance(raw, dict):
            item_tags.append(set())
            continue
        tags = _valid_tags_for_item(raw)
        item_tags.append(tags)
        allowlist.update(tags)

    verified_refs = [r for r in refs if r in allowlist]
    verified_set = set(verified_refs)
    unverified_refs = [r for r in refs if r not in allowlist]

    enriched: list[dict[str, Any]] = []
    for raw, tags in zip(collected_citations or [], item_tags):
        if not isinstance(raw, dict):
            continue
        copy = dict(raw)
        copy["verified_in_answer"] = bool(tags & verified_set)
        enriched.append(copy)

    audit = {
        "referenced_count": len(refs),
        "verified_count": len(verified_refs),
        "unverified_count": len(unverified_refs),
        "unverified_refs": unverified_refs,
    }
    return enriched, audit


__all__ = [
    "INLINE_CITATION_RE",
    "audit_answer_citations",
    "extract_inline_citations",
]
