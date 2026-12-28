"""Thread-safe, checkpoint-serializable opaque handle registry (P2-6).

Maps host-side resource identifiers (knowledge ``doc_id``/``kb_id``, web ``url``,
and workspace filenames) to short session-scoped opaque handles (``doc_1``,
``url_1``, ``file_1``) so the LLM never fabricates resource IDs or probes
unseen URLs. Inspired by WeKnora's ``modelcontext`` handle boundary.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

HANDLE_PATTERN = re.compile(r"^(doc|url|file)_([1-9]\d*)$")
_URL_EXTRACT_RE = re.compile(
    r"https?://[^\s<>\"'\]\)\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+"
)
_TRAILING_URL_PUNCT = ".,;:!?）」。，；：、）】》\"'"
MAX_HANDLES_PER_KIND = 500


class HandleResolutionError(ValueError):
    """Raised when a model-supplied handle or resource reference is invalid or unauthorized."""


def is_handle(value: str, *, kind: str | None = None) -> bool:
    """Return True if ``value`` matches the canonical opaque handle format."""
    m = HANDLE_PATTERN.match(str(value or "").strip())
    if not m:
        return False
    return kind is None or m.group(1) == kind


def extract_urls_from_text(text: str) -> list[str]:
    """Extract deduplicated http(s) URLs from free-form text, stripping trailing punctuation."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in _URL_EXTRACT_RE.findall(str(text or "")):
        cleaned = raw.rstrip(_TRAILING_URL_PUNCT).strip()
        if not cleaned or cleaned in seen:
            continue
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _normalize_url_safe(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        from .web_access import normalize_llm_web_url

        return normalize_llm_web_url(raw)
    except Exception:
        # Fallback canonicalization: drop fragment while keeping scheme/host/path/query.
        parts = urlsplit(raw)
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            return raw
        rebuilt = f"{parts.scheme.lower()}://{parts.netloc}{parts.path or '/'}"
        if parts.query:
            rebuilt += f"?{parts.query}"
        return rebuilt


class SessionHandleRegistry:
    """Per-session bidirectional registry mapping opaque handles to real host resources."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._next_ids: dict[str, int] = {"doc": 1, "url": 1, "file": 1}
        self._docs: dict[str, dict[str, str]] = {}
        self._doc_rev: dict[tuple[str, str, str], str] = {}
        self._urls: dict[str, dict[str, str]] = {}
        self._url_rev: dict[str, str] = {}
        self._files: dict[str, dict[str, str]] = {}
        self._file_rev: dict[str, str] = {}

    def _evict_oldest_if_full(
        self,
        store: dict[str, dict[str, str]],
        rev: dict[Any, str],
        key_fn: Any,
    ) -> None:
        if len(store) < MAX_HANDLES_PER_KIND:
            return
        oldest_handle = next(iter(store))
        entry = store.pop(oldest_handle)
        rev_key = key_fn(entry)
        if rev.get(rev_key) == oldest_handle:
            rev.pop(rev_key, None)

    def _mint_next_id(self, kind: str) -> str:
        num = int(self._next_ids.get(kind, 1) or 1)
        self._next_ids[kind] = num + 1
        return f"{kind}_{num}"

    def mint_doc(
        self,
        *,
        doc_id: str,
        kb_scope: str = "private",
        kb_id: str = "",
        doc_name: str = "",
    ) -> str:
        clean_id = str(doc_id or "").strip()
        if not clean_id:
            return ""
        norm_scope = "shared" if str(kb_scope or "").strip().lower() == "shared" else "private"
        clean_kb = str(kb_id or "").strip() if norm_scope == "shared" else ""
        clean_name = str(doc_name or "").strip()
        rev_key = (norm_scope, clean_kb, clean_id)
        with self._lock:
            existing = self._doc_rev.get(rev_key)
            if existing and existing in self._docs:
                if clean_name and not self._docs[existing].get("doc_name"):
                    self._docs[existing]["doc_name"] = clean_name
                return existing
            self._evict_oldest_if_full(
                self._docs,
                self._doc_rev,
                lambda e: (e.get("kb_scope", "private"), e.get("kb_id", ""), e.get("doc_id", "")),
            )
            handle = self._mint_next_id("doc")
            self._docs[handle] = {
                "doc_id": clean_id,
                "kb_scope": norm_scope,
                "kb_id": clean_kb,
                "doc_name": clean_name,
            }
            self._doc_rev[rev_key] = handle
            return handle

    def resolve_doc(self, handle_or_id: str) -> dict[str, str]:
        clean = str(handle_or_id or "").strip()
        if not clean:
            raise HandleResolutionError("文档句柄不能为空。")
        with self._lock:
            entry = self._docs.get(clean)
            if entry is None:
                raise HandleResolutionError(
                    f"无效或未授权的文档句柄 `{clean}`（不允许直接编造或猜测文档 ID）。"
                )
            return {"handle": clean, **entry}

    def mint_url(self, url: str, *, title: str = "") -> str:
        norm = _normalize_url_safe(url)
        if not norm:
            return ""
        domain = urlsplit(norm).netloc
        clean_title = str(title or "").strip()[:200]
        with self._lock:
            existing = self._url_rev.get(norm)
            if existing and existing in self._urls:
                if clean_title and not self._urls[existing].get("title"):
                    self._urls[existing]["title"] = clean_title
                return existing
            self._evict_oldest_if_full(
                self._urls,
                self._url_rev,
                lambda e: e.get("url", ""),
            )
            handle = self._mint_next_id("url")
            self._urls[handle] = {
                "url": norm,
                "domain": domain,
                "title": clean_title,
            }
            self._url_rev[norm] = handle
            return handle

    def seed_urls_from_text(self, text: str) -> list[str]:
        handles: list[str] = []
        for raw_url in extract_urls_from_text(text):
            h = self.mint_url(raw_url)
            if h:
                handles.append(h)
        return handles

    def resolve_url(self, handle_or_url: str) -> dict[str, str]:
        clean = str(handle_or_url or "").strip()
        if not clean:
            raise HandleResolutionError("链接句柄不能为空。")
        with self._lock:
            if is_handle(clean, kind="url"):
                entry = self._urls.get(clean)
                if entry is None:
                    raise HandleResolutionError(f"无效或未授权的链接句柄 `{clean}`。")
                return {"handle": clean, **entry}
            norm = _normalize_url_safe(clean)
            handle = self._url_rev.get(norm)
            if handle and handle in self._urls:
                return {"handle": handle, **self._urls[handle]}
            raise HandleResolutionError(
                f"链接 `{clean}` 未在当前会话的用户消息或搜索结果中出现，已阻止直接访问。"
            )

    def mint_file(self, filename: str, *, saved_name: str = "") -> str:
        clean_name = str(filename or "").strip()
        clean_saved = str(saved_name or "").strip()
        rev_key = clean_saved or clean_name
        if not rev_key:
            return ""
        with self._lock:
            existing = self._file_rev.get(rev_key)
            if existing and existing in self._files:
                return existing
            self._evict_oldest_if_full(
                self._files,
                self._file_rev,
                lambda e: e.get("saved_name") or e.get("filename") or "",
            )
            handle = self._mint_next_id("file")
            self._files[handle] = {
                "filename": clean_name or clean_saved,
                "saved_name": clean_saved or clean_name,
            }
            self._file_rev[rev_key] = handle
            return handle

    def resolve_file(self, handle_or_name: str) -> str:
        clean = str(handle_or_name or "").strip()
        if not clean:
            raise HandleResolutionError("文件句柄不能为空。")
        with self._lock:
            if is_handle(clean, kind="file"):
                entry = self._files.get(clean)
                if entry is None:
                    raise HandleResolutionError(f"无效或未授权的文件句柄 `{clean}`。")
                return str(entry.get("saved_name") or entry.get("filename") or "")
            return clean

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "next_ids": dict(self._next_ids),
                "docs": {k: dict(v) for k, v in self._docs.items()},
                "urls": {k: dict(v) for k, v in self._urls.items()},
                "files": {k: dict(v) for k, v in self._files.items()},
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "SessionHandleRegistry":
        reg = cls()
        if not isinstance(data, Mapping):
            return reg
        raw_next = data.get("next_ids")
        if isinstance(raw_next, Mapping):
            for kind in ("doc", "url", "file"):
                try:
                    val = int(raw_next.get(kind, 1) or 1)
                except (TypeError, ValueError):
                    val = 1
                reg._next_ids[kind] = max(1, val)

        raw_docs = data.get("docs")
        if isinstance(raw_docs, Mapping):
            for handle, entry in raw_docs.items():
                h = str(handle or "").strip()
                if not is_handle(h, kind="doc") or not isinstance(entry, Mapping):
                    continue
                doc_id = str(entry.get("doc_id") or "").strip()
                if not doc_id:
                    continue
                scope = "shared" if str(entry.get("kb_scope") or "").strip().lower() == "shared" else "private"
                kb_id = str(entry.get("kb_id") or "").strip() if scope == "shared" else ""
                doc_name = str(entry.get("doc_name") or "").strip()
                reg._docs[h] = {
                    "doc_id": doc_id,
                    "kb_scope": scope,
                    "kb_id": kb_id,
                    "doc_name": doc_name,
                }
                reg._doc_rev[(scope, kb_id, doc_id)] = h
                num = int(h.split("_", 1)[1])
                reg._next_ids["doc"] = max(reg._next_ids["doc"], num + 1)

        raw_urls = data.get("urls")
        if isinstance(raw_urls, Mapping):
            for handle, entry in raw_urls.items():
                h = str(handle or "").strip()
                if not is_handle(h, kind="url") or not isinstance(entry, Mapping):
                    continue
                url = str(entry.get("url") or "").strip()
                if not url:
                    continue
                domain = str(entry.get("domain") or urlsplit(url).netloc).strip()
                title = str(entry.get("title") or "").strip()
                reg._urls[h] = {"url": url, "domain": domain, "title": title}
                reg._url_rev[url] = h
                num = int(h.split("_", 1)[1])
                reg._next_ids["url"] = max(reg._next_ids["url"], num + 1)

        raw_files = data.get("files")
        if isinstance(raw_files, Mapping):
            for handle, entry in raw_files.items():
                h = str(handle or "").strip()
                if not is_handle(h, kind="file") or not isinstance(entry, Mapping):
                    continue
                fname = str(entry.get("filename") or "").strip()
                sname = str(entry.get("saved_name") or fname).strip()
                if not (fname or sname):
                    continue
                reg._files[h] = {"filename": fname or sname, "saved_name": sname or fname}
                reg._file_rev[sname or fname] = h
                num = int(h.split("_", 1)[1])
                reg._next_ids["file"] = max(reg._next_ids["file"], num + 1)

        return reg


__all__ = [
    "HANDLE_PATTERN",
    "HandleResolutionError",
    "MAX_HANDLES_PER_KIND",
    "SessionHandleRegistry",
    "extract_urls_from_text",
    "is_handle",
]
