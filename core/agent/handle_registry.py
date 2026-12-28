"""Thread-safe, checkpoint-serializable opaque handle registry (P2-6).

Maps host-side resource identifiers (knowledge ``doc_id``/``kb_id``, web ``url``,
and workspace filenames) to short session-scoped opaque handles (``doc_1``,
``url_1``, ``file_1``) so the LLM never fabricates resource IDs or probes
unseen URLs. Inspired by WeKnora's ``modelcontext`` handle boundary.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

HANDLE_PATTERN = re.compile(r"^(doc|url|file|res)_([1-9]\d*)$")
_URL_EXTRACT_RE = re.compile(
    r"https?://[^\s<>\"'\]\)\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+"
)
_PROTECTED_API_PREFIX = "/api/agent/"
_PROTECTED_API_URL_RE = re.compile(r"/api/agent/[^\s\)\"'<>]+")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_]")
_PATH_STOP_RE = re.compile(r"[\s\)\]`'\"，,；;。：:<>?\u3000-\u303f\uff00-\uffef]")
_API_URL_STOP_RE = re.compile(r"[\s\)\"'<>]")
_MAX_UNCLOSED_SPAN = 512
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
        self._version: int = 0
        self._next_ids: dict[str, int] = {"doc": 1, "url": 1, "file": 1, "res": 1}
        self._docs: dict[str, dict[str, str]] = {}
        self._doc_rev: dict[tuple[str, str, str], str] = {}
        self._urls: dict[str, dict[str, str]] = {}
        self._url_rev: dict[str, str] = {}
        self._files: dict[str, dict[str, str]] = {}
        self._file_rev: dict[str, str] = {}
        self._mcp_resources: dict[str, dict[str, str]] = {}
        self._mcp_res_rev: dict[tuple[str, str], str] = {}

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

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
                    self._version += 1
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
            self._version += 1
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

    def mint_mcp_resource(
        self,
        *,
        extension_id: str,
        uri: str,
        name: str = "",
        mime_type: str = "",
    ) -> str:
        clean_ext = str(extension_id or "").strip()
        clean_uri = str(uri or "").strip()
        if not clean_ext or not clean_uri:
            return ""
        clean_name = str(name or "").strip()[:200]
        clean_mime = str(mime_type or "").strip()[:120]
        rev_key = (clean_ext, clean_uri)
        with self._lock:
            existing = self._mcp_res_rev.get(rev_key)
            if existing and existing in self._mcp_resources:
                entry = self._mcp_resources[existing]
                updated = False
                if clean_name and not entry.get("name"):
                    entry["name"] = clean_name
                    updated = True
                if clean_mime and not entry.get("mime_type"):
                    entry["mime_type"] = clean_mime
                    updated = True
                if updated:
                    self._version += 1
                return existing
            self._evict_oldest_if_full(
                self._mcp_resources,
                self._mcp_res_rev,
                lambda e: (e.get("extension_id", ""), e.get("uri", "")),
            )
            handle = self._mint_next_id("res")
            self._mcp_resources[handle] = {
                "extension_id": clean_ext,
                "uri": clean_uri,
                "name": clean_name,
                "mime_type": clean_mime,
            }
            self._mcp_res_rev[rev_key] = handle
            self._version += 1
            return handle

    def resolve_mcp_resource(
        self,
        handle_or_uri: str,
        *,
        extension_id: str = "",
        allow_unregistered_uri: bool = False,
    ) -> dict[str, str]:
        clean = str(handle_or_uri or "").strip()
        clean_ext = str(extension_id or "").strip()
        if not clean:
            raise HandleResolutionError("MCP 资源句柄不能为空。")
        with self._lock:
            if is_handle(clean, kind="res"):
                entry = self._mcp_resources.get(clean)
                if entry is None:
                    raise HandleResolutionError(f"无效或未授权的 MCP 资源句柄 `{clean}`。")
                if clean_ext and entry.get("extension_id") != clean_ext:
                    raise HandleResolutionError(
                        f"MCP 资源句柄 `{clean}` 不属于当前扩展连接，已阻止跨连接越权读取。"
                    )
                return {"handle": clean, **entry}
            if clean_ext:
                existing = self._mcp_res_rev.get((clean_ext, clean))
                if existing and existing in self._mcp_resources:
                    return {"handle": existing, **self._mcp_resources[existing]}
            if allow_unregistered_uri and clean_ext:
                handle = self.mint_mcp_resource(extension_id=clean_ext, uri=clean)
                entry = self._mcp_resources[handle]
                return {"handle": handle, **entry}
            raise HandleResolutionError(
                f"MCP 资源 `{clean}` 未在当前会话目录中登记，请先调用 list-resources 并使用返回的 res_N 句柄。"
            )

    def _redaction_triggers(
        self,
        internal_path_roots: Sequence[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Return (sensitive_literals, normalized_internal_roots) used by streaming redaction."""
        with self._lock:
            docs_snapshot = list(self._docs.values())
            res_snapshot = list(self._mcp_resources.values())
        literals: set[str] = set()
        for entry in docs_snapshot:
            doc_id = str(entry.get("doc_id") or "").strip()
            if len(doc_id) >= 6:
                literals.add(doc_id)
            if entry.get("kb_scope") == "shared":
                kb_id = str(entry.get("kb_id") or "").strip()
                if len(kb_id) >= 8:
                    literals.add(kb_id)
        for entry in res_snapshot:
            uri = str(entry.get("uri") or "").strip()
            if len(uri) < 8:
                continue
            scheme = urlsplit(uri).scheme.lower()
            if scheme in {"http", "https"} or not scheme:
                continue
            literals.add(uri)

        normalized_roots: set[str] = set()
        for raw_root in internal_path_roots or ():
            clean_root = str(raw_root or "").strip()
            if not clean_root:
                continue
            for candidate in (os.path.abspath(clean_root), os.path.realpath(clean_root)):
                norm = candidate.rstrip("/")
                if len(norm) >= 4 and norm != "/":
                    normalized_roots.add(norm)
        return sorted(literals, key=len, reverse=True), sorted(normalized_roots, key=len, reverse=True)

    def sanitize_final_answer(
        self,
        text: str,
        *,
        internal_path_roots: Sequence[str] | None = None,
    ) -> tuple[str, list[dict[str, str]]]:
        """Redact leaked internal doc/kb IDs, non-public MCP URIs, and server data paths.

        Only paths under explicit ``internal_path_roots`` are redacted so normal user
        coding/ops paths (e.g. ``/Users/...`` or ``/home/...``) stay untouched.
        Legitimate ``/api/agent/...`` download links and public ``http(s)://`` URLs
        are preserved verbatim.
        """
        raw = str(text or "")
        if not raw:
            return raw, []

        with self._lock:
            docs_snapshot = [(h, dict(e)) for h, e in self._docs.items()]
            res_snapshot = [(h, dict(e)) for h, e in self._mcp_resources.items()]

        placeholders: list[str] = []

        def _stash_api_url(match: re.Match[str]) -> str:
            idx = len(placeholders)
            placeholders.append(match.group(0))
            return f"\x00NOVA_API_URL_{idx}\x00"

        redactions: list[dict[str, str]] = []
        working = _PROTECTED_API_URL_RE.sub(_stash_api_url, raw)

        # 1. Replace registered internal doc_id values (length >= 6)
        doc_targets: list[tuple[str, str, str]] = []
        kb_targets: set[str] = set()
        for handle, entry in docs_snapshot:
            doc_id = str(entry.get("doc_id") or "").strip()
            doc_name = str(entry.get("doc_name") or "").strip()
            if len(doc_id) >= 6:
                replacement = f"《{doc_name}》" if doc_name else handle
                doc_targets.append((doc_id, replacement, handle))
            if entry.get("kb_scope") == "shared":
                kb_id = str(entry.get("kb_id") or "").strip()
                if len(kb_id) >= 8:
                    kb_targets.add(kb_id)

        def _replace_literal(value: str, replacement: str, kind: str, handle: str = "") -> None:
            nonlocal working
            if value not in working:
                return
            prefix = r"(?<![A-Za-z0-9_])" if re.match(r"^[A-Za-z0-9_]", value) else ""
            suffix = r"(?![A-Za-z0-9_])" if re.search(r"[A-Za-z0-9_]$", value) else ""
            pattern = re.compile(f"{prefix}{re.escape(value)}{suffix}")
            working, count = pattern.subn(replacement, working)
            if count > 0:
                entry = {"kind": kind, "count": str(count)}
                if handle:
                    entry["handle"] = handle
                redactions.append(entry)

        # 2. Replace registered non-public MCP resource URIs (scheme not http/https, length >= 8)
        mcp_targets: list[tuple[str, str, str]] = []
        for handle, entry in res_snapshot:
            uri = str(entry.get("uri") or "").strip()
            if len(uri) < 8:
                continue
            scheme = urlsplit(uri).scheme.lower()
            if scheme in {"http", "https"} or not scheme:
                continue
            res_name = str(entry.get("name") or "").strip()
            mcp_targets.append((uri, res_name or handle, handle))

        for uri, repl, handle in sorted(mcp_targets, key=lambda t: len(t[0]), reverse=True):
            _replace_literal(uri, repl, "mcp_resource_uri", handle)

        for doc_id, repl, handle in sorted(doc_targets, key=lambda t: len(t[0]), reverse=True):
            _replace_literal(doc_id, repl, "doc_id", handle)

        for kb_id in sorted(kb_targets, key=len, reverse=True):
            _replace_literal(kb_id, "[共享知识库]", "kb_id")

        # 3. Mask leaked server-internal data paths only (never clobber user coding/ops paths)
        normalized_roots: set[str] = set()
        for raw_root in internal_path_roots or ():
            clean_root = str(raw_root or "").strip()
            if not clean_root:
                continue
            for candidate in (os.path.abspath(clean_root), os.path.realpath(clean_root)):
                norm = candidate.rstrip("/")
                if len(norm) >= 4 and norm != "/":
                    normalized_roots.add(norm)

        if normalized_roots:
            root_alt = "|".join(re.escape(r) for r in sorted(normalized_roots, key=len, reverse=True))
            stop_chars = r"\s\)\]`'\"，,；;。：:<>?\u3000-\u303f\uff00-\uffef"
            root_path_re = re.compile(
                rf"(?:(?<=^)|(?<=[{stop_chars}(\[]))"
                rf"((?:{root_alt})(?:/[^{stop_chars}]*)?)"
                rf"(?=$|[{stop_chars}])"
            )
            path_count = 0

            def _redact_internal_path(match: re.Match[str]) -> str:
                nonlocal path_count
                p = match.group(1)
                path_count += 1
                if "/uploads/" in p or "/workspace/" in p:
                    basename = p.rsplit("/", 1)[-1].strip()
                    if basename:
                        return f"[工作区文件: {basename}]"
                return "[内部路径已脱敏]"

            working = root_path_re.sub(_redact_internal_path, working)
            if path_count > 0:
                redactions.append({"kind": "host_path", "count": str(path_count)})

        # Restore protected /api/agent/... download links verbatim
        for idx, original in enumerate(placeholders):
            working = working.replace(f"\x00NOVA_API_URL_{idx}\x00", original)

        return working, redactions

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "next_ids": dict(self._next_ids),
                "docs": {k: dict(v) for k, v in self._docs.items()},
                "urls": {k: dict(v) for k, v in self._urls.items()},
                "files": {k: dict(v) for k, v in self._files.items()},
                "mcp_resources": {k: dict(v) for k, v in self._mcp_resources.items()},
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "SessionHandleRegistry":
        reg = cls()
        if not isinstance(data, Mapping):
            return reg
        raw_next = data.get("next_ids")
        if isinstance(raw_next, Mapping):
            for kind in ("doc", "url", "file", "res"):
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

        raw_mcp_resources = data.get("mcp_resources")
        if isinstance(raw_mcp_resources, Mapping):
            for handle, entry in raw_mcp_resources.items():
                h = str(handle or "").strip()
                if not is_handle(h, kind="res") or not isinstance(entry, Mapping):
                    continue
                ext_id = str(entry.get("extension_id") or "").strip()
                uri = str(entry.get("uri") or "").strip()
                if not ext_id or not uri:
                    continue
                name = str(entry.get("name") or "").strip()
                mime_type = str(entry.get("mime_type") or "").strip()
                reg._mcp_resources[h] = {
                    "extension_id": ext_id,
                    "uri": uri,
                    "name": name,
                    "mime_type": mime_type,
                }
                reg._mcp_res_rev[(ext_id, uri)] = h
                num = int(h.split("_", 1)[1])
                reg._next_ids["res"] = max(reg._next_ids["res"], num + 1)

        return reg


class StreamingAnswerSanitizer:
    """Incremental holdback filter preventing split-chunk leaks of internal IDs/paths."""

    def __init__(
        self,
        registry: SessionHandleRegistry,
        *,
        internal_path_roots: Sequence[str] | None = None,
    ) -> None:
        self._registry = registry
        self._internal_roots = tuple(internal_path_roots or ())
        self._buffer = ""
        self._seen_version = -1
        self._literals: list[str] = []
        self._roots: list[str] = []
        self._triggers: list[str] = []
        self._redactions: list[dict[str, str]] = []

    def _refresh_targets(self) -> None:
        current_ver = self._registry.version
        if self._seen_version == current_ver:
            return
        self._literals, self._roots = self._registry._redaction_triggers(self._internal_roots)
        self._triggers = (
            [*self._literals, *self._roots, _PROTECTED_API_PREFIX]
            if (self._literals or self._roots)
            else []
        )
        self._seen_version = current_ver

    @property
    def redactions(self) -> list[dict[str, str]]:
        return list(self._redactions)

    def reset(self) -> None:
        self._buffer = ""
        self._redactions.clear()

    def _compute_holdback(self, buf: str) -> int:
        if not buf or not self._triggers:
            return 0
        holdback = 0

        # Case 1: unclosed /api/agent/... download link must stay intact so it is never redacted
        api_idx = buf.rfind(_PROTECTED_API_PREFIX)
        if (
            api_idx != -1
            and (len(buf) - api_idx) <= _MAX_UNCLOSED_SPAN
            and not _API_URL_STOP_RE.search(buf[api_idx:])
        ):
            holdback = max(holdback, len(buf) - api_idx)

        # Case 2: unclosed server-internal path starting with a configured root
        for root in self._roots:
            r_idx = buf.rfind(root)
            if (
                r_idx != -1
                and (len(buf) - r_idx) <= _MAX_UNCLOSED_SPAN
                and not _PATH_STOP_RE.search(buf[r_idx:])
            ):
                holdback = max(holdback, len(buf) - r_idx)

        # Case 3: complete sensitive literal at end whose right word boundary is undecided
        for lit in self._literals:
            if _WORD_CHAR_RE.match(lit[-1]) and buf.endswith(lit):
                holdback = max(holdback, len(lit))

        # Case 4: partial suffix matching a proper prefix of any trigger
        for trig in self._triggers:
            max_k = min(len(buf), len(trig) - 1)
            for k in range(max_k, holdback, -1):
                if buf.endswith(trig[:k]):
                    holdback = k
                    break

        # Case 5: left word-boundary guard so embedded tokens like prefix<id>suffix stay intact
        emit_end = len(buf) - holdback
        while (
            emit_end > 0
            and (len(buf) - emit_end) < _MAX_UNCLOSED_SPAN
            and _WORD_CHAR_RE.match(buf[emit_end - 1])
        ):
            emit_end -= 1
        holdback = len(buf) - emit_end

        return min(holdback, len(buf))

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        self._refresh_targets()
        if not self._triggers and not self._buffer:
            return delta
        self._buffer += delta
        holdback = self._compute_holdback(self._buffer)
        emit_end = len(self._buffer) - holdback
        if emit_end <= 0:
            return ""
        safe_raw = self._buffer[:emit_end]
        self._buffer = self._buffer[emit_end:]
        sanitized, reds = self._registry.sanitize_final_answer(
            safe_raw,
            internal_path_roots=self._internal_roots,
        )
        if reds:
            self._redactions.extend(reds)
        return sanitized

    def flush(self) -> str:
        if not self._buffer:
            return ""
        self._refresh_targets()
        raw = self._buffer
        self._buffer = ""
        if not self._triggers:
            return raw
        sanitized, reds = self._registry.sanitize_final_answer(
            raw,
            internal_path_roots=self._internal_roots,
        )
        if reds:
            self._redactions.extend(reds)
        return sanitized


__all__ = [
    "HANDLE_PATTERN",
    "HandleResolutionError",
    "MAX_HANDLES_PER_KIND",
    "SessionHandleRegistry",
    "StreamingAnswerSanitizer",
    "extract_urls_from_text",
    "is_handle",
]
