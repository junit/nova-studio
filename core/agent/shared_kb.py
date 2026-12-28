"""Shared top-level knowledge base pool store and bot-link helpers.

Reuses ``RagManager`` parsing, chunking, embedding, BM25/RRF fusion, and
reranking so private per-bot KBs and shared multi-bot KBs share one engine.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import Future
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from core.persistence import open_database
from core.runtime_context import runtime_auth_scope

from .file_parser import format_file_size
from .rag_embeddings import encode_vector_b64, embed_texts

DEFAULT_CHUNK_SIZE = 650
DEFAULT_CHUNK_OVERLAP_LINES = 2
VALID_KB_TYPES = frozenset({"document", "faq"})
MAX_FOLDER_PATH_LENGTH = 512


def normalize_folder_path(raw: str | None) -> str:
    """Normalize a virtual folder path (forward-slash separated, no leading/trailing slash).

    Rejects path-traversal segments (``..``) and strips control characters.
    """
    text = str(raw or "").replace("\\", "/")
    text = re.sub(r"[\x00-\x1f\x7f]+", "", text).strip()
    if not text:
        return ""
    parts: list[str] = []
    for seg in text.split("/"):
        cleaned = seg.strip()
        if not cleaned or cleaned == ".":
            continue
        if cleaned == "..":
            raise ValueError("目录路径不能包含 '..'")
        parts.append(cleaned[:120])
    normalized = "/".join(parts)
    if len(normalized) > MAX_FOLDER_PATH_LENGTH:
        raise ValueError(f"目录路径不能超过 {MAX_FOLDER_PATH_LENGTH} 字符")
    return normalized


def extract_folder_and_filename(
    filename: str,
    relative_path: str = "",
    folder_path: str = "",
) -> tuple[str, str]:
    """Derive ``(normalized_folder_path, basename)`` from upload metadata."""
    clean_rel = str(relative_path or "").replace("\\", "/").strip()
    clean_filename = str(filename or "doc.txt").replace("\\", "/").strip()
    if str(folder_path or "").strip():
        resolved_folder = normalize_folder_path(folder_path)
        basename = os.path.basename(clean_filename) or "doc.txt"
        return resolved_folder, basename
    source = clean_rel if "/" in clean_rel else clean_filename
    if "/" in source:
        dir_part, base_part = source.rsplit("/", 1)
        resolved_folder = normalize_folder_path(dir_part)
        basename = base_part.strip() or os.path.basename(clean_filename) or "doc.txt"
        return resolved_folder, basename
    return "", os.path.basename(clean_filename) or "doc.txt"


def build_folder_tree(docs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate flat documents' ``folder_path`` into a nested sorted folder tree."""
    root_count = 0
    direct_counts: dict[str, int] = {}
    for doc in docs or []:
        raw_fp = str(doc.get("folder_path") or "").strip()
        try:
            fp = normalize_folder_path(raw_fp) if raw_fp else ""
        except ValueError:
            fp = ""
        if not fp:
            root_count += 1
        else:
            direct_counts[fp] = direct_counts.get(fp, 0) + 1

    node_map: dict[str, dict[str, Any]] = {}
    for path, cnt in direct_counts.items():
        segs = path.split("/")
        for depth in range(1, len(segs) + 1):
            cur_path = "/".join(segs[:depth])
            node = node_map.get(cur_path)
            if node is None:
                node = {
                    "path": cur_path,
                    "name": segs[depth - 1],
                    "doc_count": 0,
                    "total_count": 0,
                    "children": [],
                }
                node_map[cur_path] = node
            if depth == len(segs):
                node["doc_count"] += cnt
            node["total_count"] += cnt

    top_nodes: list[dict[str, Any]] = []
    for cur_path in sorted(node_map.keys()):
        node = node_map[cur_path]
        if "/" in cur_path:
            parent_path = cur_path.rsplit("/", 1)[0]
            node_map[parent_path]["children"].append(node)
        else:
            top_nodes.append(node)

    def _sort_children(nodes: list[dict[str, Any]]) -> None:
        nodes.sort(key=lambda n: n["name"].lower())
        for child in nodes:
            _sort_children(child["children"])

    _sort_children(top_nodes)
    return {
        "total_count": len(docs or []),
        "root_count": root_count,
        "folders": top_nodes,
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scope_pair(issuer: str | None = None, tenant_id: str | None = None) -> tuple[str, str]:
    active = runtime_auth_scope.get()
    return (
        active.issuer if issuer is None else str(issuer),
        active.tenant_id if tenant_id is None else str(tenant_id),
    )


def _doc_key(kb_id: str, doc_id: str, issuer: str, tenant_id: str) -> str:
    return f"skb:{issuer}:{tenant_id}:{kb_id}:{doc_id}"


def _clamp_kb_config(
    *,
    kb_type: str | None = None,
    chunk_size: int | None = None,
    chunk_overlap_lines: int | None = None,
    retrieval_top_k: int | None = None,
    retrieval_min_score: float | None = None,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = dict(base or {})
    raw_type = str(cfg.get("kb_type") or "document") if kb_type is None else str(kb_type).strip().lower()
    cfg["kb_type"] = raw_type if raw_type in VALID_KB_TYPES else "document"
    raw_size = cfg.get("chunk_size", DEFAULT_CHUNK_SIZE) if chunk_size is None else chunk_size
    cfg["chunk_size"] = max(200, min(2000, int(raw_size or DEFAULT_CHUNK_SIZE)))
    raw_overlap = (
        cfg.get("chunk_overlap_lines", DEFAULT_CHUNK_OVERLAP_LINES)
        if chunk_overlap_lines is None
        else chunk_overlap_lines
    )
    cfg["chunk_overlap_lines"] = max(0, min(6, int(raw_overlap)))
    raw_top_k = cfg.get("retrieval_top_k", 4) if retrieval_top_k is None else retrieval_top_k
    cfg["retrieval_top_k"] = max(1, min(20, int(raw_top_k or 4)))
    raw_min_score = cfg.get("retrieval_min_score", 0.05) if retrieval_min_score is None else retrieval_min_score
    cfg["retrieval_min_score"] = round(max(0.0, min(1.0, float(0.05 if raw_min_score is None else raw_min_score))), 4)
    return cfg


def _safe_md_filename(title: str, fallback: str = "document") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(title or "").strip()).strip(". ")
    cleaned = cleaned[:80] or fallback
    return cleaned if cleaned.lower().endswith(".md") else f"{cleaned}.md"


class SharedKnowledgeService:
    """Tenant-scoped CRUD, indexing, chunk editing, linking, and search for shared KBs."""

    def __init__(self, rag_manager: Any) -> None:
        self._rag = rag_manager
        self._lock = threading.RLock()

    @property
    def _db_path(self) -> str:
        return str(self._rag.database_path)

    def _kb_lock(self, kb_id: str) -> threading.RLock:
        getter = getattr(self._rag, "_get_partition_lock", None)
        if callable(getter):
            return getter(f"shared_kb:{self._db_path}:{kb_id}")
        return self._lock

    def _active_embedding_model(self) -> tuple[bool, str]:
        try:
            emb_cfg, _ = self._rag._resolve_rag_configs()
            enabled = bool(emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"))
            return enabled, (str(emb_cfg.get("model_name") or "").strip() if enabled else "")
        except Exception:
            return False, ""

    @staticmethod
    def _is_doc_vector_stale(meta: dict[str, Any], active_model: str) -> bool:
        if not active_model:
            return False
        if meta.get("index_status") in {"indexing", "failed"}:
            return False
        if meta.get("enabled") is False or str(meta.get("status") or "").upper() == "DISABLED":
            return False
        if not meta.get("vector_indexed"):
            return True
        return str(meta.get("embedding_model") or "").strip() != active_model

    def _kb_files_dir(self, kb_id: str) -> str:
        root = os.path.join(os.path.dirname(os.path.abspath(self._rag.data_root)), "shared_kbs", kb_id, "files")
        os.makedirs(root, mode=0o700, exist_ok=True)
        return root

    def _format_kb_row(
        self,
        row: Any,
        *,
        docs_count: int = 0,
        chunks_count: int = 0,
        linked_bots_count: int = 0,
        stale_vector_docs_count: int = 0,
    ) -> dict[str, Any]:
        try:
            tags = json.loads(row["tags_json"] or "[]")
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        raw_cfg: dict[str, Any] = {}
        try:
            cfg_str = row["config_json"] if "config_json" in row.keys() else "{}"
            loaded = json.loads(cfg_str or "{}")
            if isinstance(loaded, dict):
                raw_cfg = loaded
        except Exception:
            raw_cfg = {}
        cfg = _clamp_kb_config(base=raw_cfg)
        return {
            "kb_id": str(row["kb_id"]),
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "visibility": str(row["visibility"] or "shared"),
            "owner_subject": str(row["owner_subject"] or ""),
            "tags": [str(t) for t in tags[:16]],
            "kb_type": cfg["kb_type"],
            "chunk_size": cfg["chunk_size"],
            "chunk_overlap_lines": cfg["chunk_overlap_lines"],
            "retrieval_top_k": cfg["retrieval_top_k"],
            "retrieval_min_score": cfg["retrieval_min_score"],
            "docs_count": int(docs_count),
            "chunks_count": int(chunks_count),
            "linked_bots_count": int(linked_bots_count),
            "stale_vector_docs_count": int(stale_vector_docs_count),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def list_kbs(self, *, issuer: str | None = None, tenant_id: str | None = None) -> list[dict[str, Any]]:
        iss, ten = _scope_pair(issuer, tenant_id)
        emb_enabled, active_model = self._active_embedding_model()
        conn = open_database(self._db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM shared_knowledge_bases WHERE issuer=? AND tenant_id=? ORDER BY updated_at DESC, name ASC",
                (iss, ten),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                kb_id = str(row["kb_id"])
                d_rows = conn.execute(
                    "SELECT metadata_json FROM shared_kb_documents WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, iss, ten),
                ).fetchall()
                stale_cnt = 0
                if emb_enabled and active_model:
                    for dr in d_rows:
                        try:
                            meta = json.loads(dr["metadata_json"] or "{}")
                            if isinstance(meta, dict) and self._is_doc_vector_stale(meta, active_model):
                                stale_cnt += 1
                        except Exception:
                            continue
                c_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM shared_kb_chunks c "
                    "JOIN shared_kb_documents d ON d.document_key=c.document_key "
                    "WHERE d.kb_id=? AND d.issuer=? AND d.tenant_id=?",
                    (kb_id, iss, ten),
                ).fetchone()
                l_row = conn.execute(
                    "SELECT COUNT(DISTINCT bot_id) AS cnt FROM bot_shared_kb_links WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, iss, ten),
                ).fetchone()
                out.append(
                    self._format_kb_row(
                        row,
                        docs_count=len(d_rows),
                        chunks_count=int(c_row["cnt"] if c_row else 0),
                        linked_bots_count=int(l_row["cnt"] if l_row else 0),
                        stale_vector_docs_count=stale_cnt,
                    )
                )
            return out
        finally:
            conn.close()

    def get_kb(self, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None) -> dict[str, Any] | None:
        iss, ten = _scope_pair(issuer, tenant_id)
        emb_enabled, active_model = self._active_embedding_model()
        conn = open_database(self._db_path)
        try:
            row = conn.execute(
                "SELECT * FROM shared_knowledge_bases WHERE kb_id=? AND issuer=? AND tenant_id=?",
                (kb_id, iss, ten),
            ).fetchone()
            if row is None:
                return None
            d_rows = conn.execute(
                "SELECT metadata_json FROM shared_kb_documents WHERE kb_id=? AND issuer=? AND tenant_id=?",
                (kb_id, iss, ten),
            ).fetchall()
            stale_cnt = 0
            if emb_enabled and active_model:
                for dr in d_rows:
                    try:
                        meta = json.loads(dr["metadata_json"] or "{}")
                        if isinstance(meta, dict) and self._is_doc_vector_stale(meta, active_model):
                            stale_cnt += 1
                    except Exception:
                        continue
            c_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM shared_kb_chunks c "
                "JOIN shared_kb_documents d ON d.document_key=c.document_key "
                "WHERE d.kb_id=? AND d.issuer=? AND d.tenant_id=?",
                (kb_id, iss, ten),
            ).fetchone()
            l_row = conn.execute(
                "SELECT COUNT(DISTINCT bot_id) AS cnt FROM bot_shared_kb_links WHERE kb_id=? AND issuer=? AND tenant_id=?",
                (kb_id, iss, ten),
            ).fetchone()
            return self._format_kb_row(
                row,
                docs_count=len(d_rows),
                chunks_count=int(c_row["cnt"] if c_row else 0),
                linked_bots_count=int(l_row["cnt"] if l_row else 0),
                stale_vector_docs_count=stale_cnt,
            )
        finally:
            conn.close()

    def create_kb(
        self,
        name: str,
        *,
        description: str = "",
        tags: list[str] | None = None,
        kb_type: str = "document",
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap_lines: int = DEFAULT_CHUNK_OVERLAP_LINES,
        retrieval_top_k: int = 4,
        retrieval_min_score: float = 0.05,
        owner_subject: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name or len(clean_name) > 120:
            raise ValueError("共享知识库名称不能为空且不能超过 120 字符")
        iss, ten = _scope_pair(issuer, tenant_id)
        kb_id = f"skb_{uuid.uuid4().hex[:16]}"
        now = _now_iso()
        clean_tags = [str(t).strip()[:32] for t in (tags or []) if str(t).strip()][:16]
        cfg = _clamp_kb_config(
            kb_type=kb_type,
            chunk_size=chunk_size,
            chunk_overlap_lines=chunk_overlap_lines,
            retrieval_top_k=retrieval_top_k,
            retrieval_min_score=retrieval_min_score,
        )
        with self._lock:
            conn = open_database(self._db_path)
            try:
                conn.execute(
                    "INSERT INTO shared_knowledge_bases "
                    "(kb_id, issuer, tenant_id, owner_subject, visibility, name, description, tags_json, config_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'shared', ?, ?, ?, ?, ?, ?)",
                    (
                        kb_id,
                        iss,
                        ten,
                        owner_subject,
                        clean_name,
                        str(description or "").strip()[:1000],
                        json.dumps(clean_tags, ensure_ascii=False),
                        json.dumps(cfg, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        created = self.get_kb(kb_id, issuer=iss, tenant_id=ten)
        assert created is not None
        return created

    def update_kb(
        self,
        kb_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        kb_type: str | None = None,
        chunk_size: int | None = None,
        chunk_overlap_lines: int | None = None,
        retrieval_top_k: int | None = None,
        retrieval_min_score: float | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if existing is None:
            return None
        iss, ten = _scope_pair(issuer, tenant_id)
        next_name = existing["name"] if name is None else str(name).strip()
        if not next_name or len(next_name) > 120:
            raise ValueError("共享知识库名称不能为空且不能超过 120 字符")
        next_desc = existing["description"] if description is None else str(description).strip()[:1000]
        next_tags = existing["tags"] if tags is None else [str(t).strip()[:32] for t in tags if str(t).strip()][:16]
        next_cfg = _clamp_kb_config(
            kb_type=kb_type,
            chunk_size=chunk_size,
            chunk_overlap_lines=chunk_overlap_lines,
            retrieval_top_k=retrieval_top_k,
            retrieval_min_score=retrieval_min_score,
            base={
                "kb_type": existing.get("kb_type", "document"),
                "chunk_size": existing.get("chunk_size", DEFAULT_CHUNK_SIZE),
                "chunk_overlap_lines": existing.get("chunk_overlap_lines", DEFAULT_CHUNK_OVERLAP_LINES),
                "retrieval_top_k": existing.get("retrieval_top_k", 4),
                "retrieval_min_score": existing.get("retrieval_min_score", 0.05),
            },
        )
        with self._lock:
            conn = open_database(self._db_path)
            try:
                conn.execute(
                    "UPDATE shared_knowledge_bases SET name=?, description=?, tags_json=?, config_json=?, updated_at=? "
                    "WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (
                        next_name,
                        next_desc,
                        json.dumps(next_tags, ensure_ascii=False),
                        json.dumps(next_cfg, ensure_ascii=False),
                        _now_iso(),
                        kb_id,
                        iss,
                        ten,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return self.get_kb(kb_id, issuer=iss, tenant_id=ten)

    def delete_kb(self, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None) -> bool:
        iss, ten = _scope_pair(issuer, tenant_id)
        with self._lock:
            conn = open_database(self._db_path)
            try:
                cur = conn.execute(
                    "DELETE FROM shared_knowledge_bases WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, iss, ten),
                )
                conn.commit()
                deleted = (cur.rowcount or 0) > 0
            finally:
                conn.close()
        if deleted:
            import shutil

            files_root = os.path.join(os.path.dirname(os.path.abspath(self._rag.data_root)), "shared_kbs", kb_id)
            if os.path.isdir(files_root):
                shutil.rmtree(files_root, ignore_errors=True)
        return deleted

    def list_documents(self, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None) -> list[dict[str, Any]]:
        iss, ten = _scope_pair(issuer, tenant_id)
        conn = open_database(self._db_path)
        try:
            rows = conn.execute(
                "SELECT metadata_json FROM shared_kb_documents WHERE kb_id=? AND issuer=? AND tenant_id=? ORDER BY created_at DESC",
                (kb_id, iss, ten),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                    if isinstance(meta, dict):
                        out.append(meta)
                except Exception:
                    continue
            return out
        finally:
            conn.close()

    def _build_chunks_data(
        self,
        *,
        doc_id: str,
        filename: str,
        kb: dict[str, Any],
        text: str,
        chunk_size: int | None = None,
        overlap_lines: int | None = None,
        source_type: str = "upload",
        negative_questions: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool, str]:
        from .rag_manager import MAX_RAG_CHUNKS, _normalize_negative_questions, tokenize

        clean_source_type = str(source_type or "upload")
        clean_neg_qs = _normalize_negative_questions(negative_questions)
        raw_chunks = self._rag.chunk_text(
            text,
            filename,
            chunk_size=chunk_size if chunk_size is not None else int(kb.get("chunk_size") or DEFAULT_CHUNK_SIZE),
            overlap_lines=(
                overlap_lines
                if overlap_lines is not None
                else int(kb.get("chunk_overlap_lines", DEFAULT_CHUNK_OVERLAP_LINES))
            ),
        )
        if len(raw_chunks) > MAX_RAG_CHUNKS:
            raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")
        chunks_data: list[dict[str, Any]] = []
        for idx, rc in enumerate(raw_chunks):
            c_text = rc["content"]
            tokens = tokenize(f"{rc['title']} {c_text}")
            chk: dict[str, Any] = {
                "chunk_id": f"{doc_id}_c{idx}",
                "doc_id": doc_id,
                "doc_name": filename,
                "kb_id": kb["kb_id"],
                "kb_name": kb["name"],
                "kb_scope": "shared",
                "index": idx,
                "title": rc["title"],
                "content": c_text,
                "source_type": clean_source_type,
                "tokens": tokens,
                "token_count": len(tokens),
                "enabled": True,
            }
            if clean_neg_qs:
                chk["negative_questions"] = clean_neg_qs
            chunks_data.append(chk)
        vector_indexed, embedding_model = self._rag._attach_embeddings(chunks_data)
        return chunks_data, vector_indexed, embedding_model

    def add_document(
        self,
        kb_id: str,
        filename: str,
        content: bytes,
        *,
        tags: list[str] | None = None,
        source_type: str = "upload",
        source_url: str = "",
        folder_path: str = "",
        chunk_size_override: int | None = None,
        negative_questions: list[str] | None = None,
        owner_subject: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        from .rag_manager import (
            MAX_RAG_BYTES_PER_SCOPE,
            MAX_RAG_DOCS_PER_SCOPE,
            MAX_RAG_TEXT_CHARS,
            _normalize_negative_questions,
        )

        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            raise LookupError("共享知识库不存在")
        iss, ten = _scope_pair(issuer, tenant_id)
        clean_folder = normalize_folder_path(folder_path)
        safe_filename = os.path.basename(filename or "doc.txt")
        clean_source_type = str(source_type or "upload")
        clean_neg_qs = _normalize_negative_questions(negative_questions)
        text = self._rag.extract_text_from_bytes(safe_filename, content)
        if len(text) > MAX_RAG_TEXT_CHARS:
            raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")

        index_text = f"[目录: {clean_folder}]\n\n{text}" if clean_folder else text
        doc_id = f"sdoc_{uuid.uuid4().hex}"
        ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "txt"
        chunks_data, vector_indexed, embedding_model = self._build_chunks_data(
            doc_id=doc_id,
            filename=safe_filename,
            kb=kb,
            text=index_text,
            chunk_size=chunk_size_override,
            source_type=clean_source_type,
            negative_questions=clean_neg_qs,
        )
        stored_name = f"{doc_id}_{safe_filename}"
        doc_meta = {
            "id": doc_id,
            "kb_id": kb_id,
            "name": safe_filename,
            "folder_path": clean_folder,
            "stored_name": stored_name,
            "file_type": ext,
            "source_type": clean_source_type,
            "source_url": str(source_url or "")[:2048],
            "size": len(content),
            "size_formatted": format_file_size(len(content)),
            "chunks_count": len(chunks_data),
            "enabled": True,
            "status": "ENABLED",
            "index_status": "ready",
            "vector_indexed": vector_indexed,
            "embedding_model": embedding_model,
            "error_message": "",
            "tags": tags or kb.get("tags") or ["共享知识"],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "preview": text[:200].strip(),
        }
        if clean_neg_qs:
            doc_meta["negative_questions"] = clean_neg_qs

        with self._kb_lock(kb_id):
            existing = self.list_documents(kb_id, issuer=iss, tenant_id=ten)
            if len(existing) >= MAX_RAG_DOCS_PER_SCOPE:
                raise ValueError(f"当前共享知识库文档数量已达到上限 ({MAX_RAG_DOCS_PER_SCOPE})")
            if sum(int(d.get("size", 0) or 0) for d in existing) + len(content) > MAX_RAG_BYTES_PER_SCOPE:
                raise ValueError(f"当前共享知识库存储空间超过上限 ({MAX_RAG_BYTES_PER_SCOPE // (1024 * 1024)} MiB)")
            dest_path = os.path.join(self._kb_files_dir(kb_id), stored_name)
            with open(dest_path, "wb") as handle:
                handle.write(content)
            now = _now_iso()
            key = _doc_key(kb_id, doc_id, iss, ten)
            conn = open_database(self._db_path)
            try:
                conn.execute(
                    "INSERT INTO shared_kb_documents "
                    "(document_key, document_id, kb_id, issuer, tenant_id, owner_subject, name, blob_uri, status, version, metadata_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ENABLED', 1, ?, ?, ?)",
                    (
                        key,
                        doc_id,
                        kb_id,
                        iss,
                        ten,
                        owner_subject,
                        safe_filename,
                        f"local://shared_kbs/{kb_id}/files/{stored_name}",
                        json.dumps(doc_meta, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                for chk in chunks_data:
                    conn.execute(
                        "INSERT INTO shared_kb_chunks (document_key, document_id, chunk_index, content, metadata_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (key, doc_id, int(chk["index"]), str(chk["content"]), json.dumps(chk, ensure_ascii=False), now),
                    )
                conn.execute(
                    "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (now, kb_id, iss, ten),
                )
                conn.commit()
            finally:
                conn.close()
        return doc_meta

    def _submit_index_worker(
        self,
        kb_id: str,
        doc_id: str,
        issuer: str,
        tenant_id: str,
        *,
        job_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Future[Any]:
        ctx = contextvars.copy_context()
        fut = self._rag._index_executor.submit(
            ctx.run,
            self._index_shared_document_worker,
            kb_id,
            doc_id,
            issuer,
            tenant_id,
            job_id,
            cancel_event,
        )
        with self._rag._futures_lock:
            self._rag._pending_futures[doc_id] = fut

        def _cleanup(done_fut: Future[Any]) -> None:
            with self._rag._futures_lock:
                if self._rag._pending_futures.get(doc_id) is done_fut:
                    self._rag._pending_futures.pop(doc_id, None)

        fut.add_done_callback(_cleanup)
        return fut

    def enqueue_document(
        self,
        kb_id: str,
        filename: str,
        content: bytes,
        *,
        tags: list[str] | None = None,
        source_type: str = "upload",
        source_url: str = "",
        folder_path: str = "",
        negative_questions: list[str] | None = None,
        owner_subject: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """落盘原文件并以 INDEXING 状态入库，立即返回并交由后台线程执行解析与切片。"""
        from .rag_manager import (
            MAX_RAG_BYTES_PER_SCOPE,
            MAX_RAG_DOCS_PER_SCOPE,
            _normalize_negative_questions,
        )

        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            raise LookupError("共享知识库不存在")
        iss, ten = _scope_pair(issuer, tenant_id)
        clean_folder = normalize_folder_path(folder_path)
        safe_filename = os.path.basename(filename or "doc.txt")
        clean_source_type = str(source_type or "upload")
        clean_neg_qs = _normalize_negative_questions(negative_questions)
        doc_id = f"sdoc_{uuid.uuid4().hex}"
        ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "txt"
        stored_name = f"{doc_id}_{safe_filename}"
        doc_meta = {
            "id": doc_id,
            "kb_id": kb_id,
            "name": safe_filename,
            "folder_path": clean_folder,
            "stored_name": stored_name,
            "file_type": ext,
            "source_type": clean_source_type,
            "source_url": str(source_url or "")[:2048],
            "size": len(content),
            "size_formatted": format_file_size(len(content)),
            "chunks_count": 0,
            "enabled": False,
            "status": "INDEXING",
            "index_status": "indexing",
            "vector_indexed": False,
            "embedding_model": "",
            "error_message": "",
            "tags": tags or kb.get("tags") or ["共享知识"],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "preview": "",
        }
        if clean_neg_qs:
            doc_meta["negative_questions"] = clean_neg_qs

        with self._kb_lock(kb_id):
            existing = self.list_documents(kb_id, issuer=iss, tenant_id=ten)
            if len(existing) >= MAX_RAG_DOCS_PER_SCOPE:
                raise ValueError(f"当前共享知识库文档数量已达到上限 ({MAX_RAG_DOCS_PER_SCOPE})")
            if sum(int(d.get("size", 0) or 0) for d in existing) + len(content) > MAX_RAG_BYTES_PER_SCOPE:
                raise ValueError(f"当前共享知识库存储空间超过上限 ({MAX_RAG_BYTES_PER_SCOPE // (1024 * 1024)} MiB)")
            dest_path = os.path.join(self._kb_files_dir(kb_id), stored_name)
            temp_path = f"{dest_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            key = _doc_key(kb_id, doc_id, iss, ten)
            now = _now_iso()
            try:
                fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, dest_path)
                conn = open_database(self._db_path)
                try:
                    conn.execute(
                        "INSERT INTO shared_kb_documents "
                        "(document_key, document_id, kb_id, issuer, tenant_id, owner_subject, name, blob_uri, status, version, metadata_json, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'INDEXING', 1, ?, ?, ?)",
                        (
                            key,
                            doc_id,
                            kb_id,
                            iss,
                            ten,
                            owner_subject,
                            safe_filename,
                            f"local://shared_kbs/{kb_id}/files/{stored_name}",
                            json.dumps(doc_meta, ensure_ascii=False),
                            now,
                            now,
                        ),
                    )
                    conn.execute(
                        "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                        (now, kb_id, iss, ten),
                    )
                    conn.commit()
                finally:
                    conn.close()
            except Exception:
                with suppress(OSError):
                    os.remove(temp_path)
                with suppress(OSError):
                    os.remove(dest_path)
                raise

        self._submit_index_worker(kb_id, doc_id, iss, ten)
        return doc_meta

    def _index_shared_document_worker(
        self,
        kb_id: str,
        doc_id: str,
        issuer: str,
        tenant_id: str,
        job_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        from .rag_jobs import rag_reparse_jobs
        from .rag_manager import MAX_RAG_TEXT_CHARS

        if cancel_event is not None and cancel_event.is_set():
            with self._kb_lock(kb_id):
                now = _now_iso()
                conn = open_database(self._db_path)
                try:
                    row = conn.execute(
                        "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                        (kb_id, doc_id, issuer, tenant_id),
                    ).fetchone()
                    if row is not None:
                        meta = json.loads(row["metadata_json"] or "{}")
                        restore_enabled = bool(meta.pop("_restore_enabled", True))
                        next_status = "ENABLED" if restore_enabled else "DISABLED"
                        meta["enabled"] = restore_enabled
                        meta["status"] = next_status
                        meta["index_status"] = "ready"
                        meta["error_message"] = ""
                        conn.execute(
                            "UPDATE shared_kb_documents SET status=?, metadata_json=?, updated_at=? WHERE document_key=?",
                            (next_status, json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                        )
                        conn.commit()
                finally:
                    conn.close()
            if job_id:
                rag_reparse_jobs.mark_doc_done(job_id, "cancelled", doc_id=doc_id)
            return

        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            if job_id:
                rag_reparse_jobs.mark_doc_done(job_id, "cancelled", doc_id=doc_id)
            return
        conn = open_database(self._db_path)
        try:
            row = conn.execute(
                "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                (kb_id, doc_id, issuer, tenant_id),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return
        meta = json.loads(row["metadata_json"] or "{}")
        doc_key = str(row["document_key"])
        safe_filename = str(meta.get("name") or doc_id)
        stored_name = os.path.basename(str(meta.get("stored_name") or ""))
        clean_folder = str(meta.get("folder_path") or "").strip()
        dest_path = os.path.join(self._kb_files_dir(kb_id), stored_name) if stored_name else ""

        try:
            if not dest_path or not os.path.isfile(dest_path):
                raise FileNotFoundError("原始文档文件不存在，无法完成索引")
            with open(dest_path, "rb") as stream:
                content = stream.read()
            text = self._rag.extract_text_from_bytes(safe_filename, content)
            if len(text) > MAX_RAG_TEXT_CHARS:
                raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
            index_text = f"[目录: {clean_folder}]\n\n{text}" if clean_folder else text
            chunks_data, vector_indexed, embedding_model = self._build_chunks_data(
                doc_id=doc_id,
                filename=safe_filename,
                kb=kb,
                text=index_text,
                source_type=str(meta.get("source_type") or "upload"),
                negative_questions=meta.get("negative_questions"),
            )
            with self._kb_lock(kb_id):
                now = _now_iso()
                conn = open_database(self._db_path)
                try:
                    latest_row = conn.execute(
                        "SELECT metadata_json FROM shared_kb_documents WHERE document_key=?",
                        (doc_key,),
                    ).fetchone()
                    if latest_row is None:
                        # Document was deleted while indexing; never resurrect it.
                        return
                    latest_meta = json.loads(latest_row["metadata_json"] or "{}")
                    restore_enabled = bool(latest_meta.pop("_restore_enabled", True))
                    next_status = "ENABLED" if restore_enabled else "DISABLED"
                    latest_meta.update(
                        {
                            "chunks_count": len(chunks_data),
                            "enabled": restore_enabled,
                            "status": next_status,
                            "index_status": "ready",
                            "vector_indexed": vector_indexed,
                            "embedding_model": embedding_model,
                            "error_message": "",
                            "preview": text[:200].strip(),
                        }
                    )
                    conn.execute(
                        "UPDATE shared_kb_documents SET status=?, metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                        (next_status, json.dumps(latest_meta, ensure_ascii=False), now, doc_key),
                    )
                    conn.execute("DELETE FROM shared_kb_chunks WHERE document_key=?", (doc_key,))
                    for chk in chunks_data:
                        conn.execute(
                            "INSERT INTO shared_kb_chunks (document_key, document_id, chunk_index, content, metadata_json, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (doc_key, doc_id, int(chk["index"]), str(chk["content"]), json.dumps(chk, ensure_ascii=False), now),
                        )
                    conn.execute(
                        "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                        (now, kb_id, issuer, tenant_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
            if job_id:
                rag_reparse_jobs.mark_doc_done(job_id, "completed", doc_id=doc_id, name=safe_filename)
        except Exception as exc:
            with self._kb_lock(kb_id):
                now = _now_iso()
                conn = open_database(self._db_path)
                try:
                    latest_row = conn.execute(
                        "SELECT metadata_json FROM shared_kb_documents WHERE document_key=?",
                        (doc_key,),
                    ).fetchone()
                    if latest_row is None:
                        if job_id:
                            rag_reparse_jobs.mark_doc_done(job_id, "cancelled", doc_id=doc_id)
                        return
                    latest_meta = json.loads(latest_row["metadata_json"] or "{}")
                    latest_meta.update(
                        {
                            "chunks_count": 0,
                            "enabled": False,
                            "status": "FAILED",
                            "index_status": "failed",
                            "error_message": str(exc)[:500],
                        }
                    )
                    conn.execute(
                        "UPDATE shared_kb_documents SET status='FAILED', metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                        (json.dumps(latest_meta, ensure_ascii=False), now, doc_key),
                    )
                    conn.execute("DELETE FROM shared_kb_chunks WHERE document_key=?", (doc_key,))
                    conn.commit()
                finally:
                    conn.close()
            if job_id:
                rag_reparse_jobs.mark_doc_done(
                    job_id, "failed", doc_id=doc_id, name=safe_filename, error=str(exc)
                )

    def retry_document(
        self,
        kb_id: str,
        doc_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """重试失败或中断的共享知识库文档后台索引任务。"""
        iss, ten = _scope_pair(issuer, tenant_id)
        with self._kb_lock(kb_id):
            conn = open_database(self._db_path)
            try:
                row = conn.execute(
                    "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, doc_id, iss, ten),
                ).fetchone()
                if row is None:
                    return None
                meta = json.loads(row["metadata_json"] or "{}")
                if meta.get("index_status") == "indexing":
                    return meta
                stored_name = os.path.basename(str(meta.get("stored_name") or ""))
                dest_path = os.path.join(self._kb_files_dir(kb_id), stored_name) if stored_name else ""
                if not dest_path or not os.path.isfile(dest_path):
                    raise ValueError("原始文档文件已缺失，请重新上传")
                retrying_meta = {
                    **meta,
                    "chunks_count": 0,
                    "enabled": False,
                    "status": "INDEXING",
                    "index_status": "indexing",
                    "error_message": "",
                }
                now = _now_iso()
                conn.execute(
                    "UPDATE shared_kb_documents SET status='INDEXING', metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                    (json.dumps(retrying_meta, ensure_ascii=False), now, row["document_key"]),
                )
                conn.execute("DELETE FROM shared_kb_chunks WHERE document_key=?", (row["document_key"],))
                conn.commit()
            finally:
                conn.close()

        self._submit_index_worker(kb_id, doc_id, iss, ten)
        return retrying_meta

    def wait_for_indexing(self, doc_id: str | None = None, timeout: float = 10.0) -> None:
        self._rag.wait_for_indexing(doc_id=doc_id, timeout=timeout)

    def create_manual_document(
        self,
        kb_id: str,
        title: str,
        content: str,
        *,
        tags: list[str] | None = None,
        owner_subject: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()
        clean_content = str(content or "").strip()
        if not clean_title:
            raise ValueError("文档标题不能为空")
        if not clean_content:
            raise ValueError("文档正文不能为空")
        filename = _safe_md_filename(clean_title)
        body = clean_content if clean_content.startswith("#") else f"# {clean_title}\n\n{clean_content}\n"
        return self.add_document(
            kb_id,
            filename,
            body.encode("utf-8"),
            tags=tags,
            source_type="manual",
            owner_subject=owner_subject,
            issuer=issuer,
            tenant_id=tenant_id,
        )

    def update_manual_document(
        self,
        kb_id: str,
        doc_id: str,
        *,
        title: str | None = None,
        content: str | None = None,
        tags: list[str] | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        from .rag_manager import MAX_RAG_TEXT_CHARS

        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            return None
        iss, ten = _scope_pair(issuer, tenant_id)
        with self._lock:
            conn = open_database(self._db_path)
            try:
                row = conn.execute(
                    "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, doc_id, iss, ten),
                ).fetchone()
                if row is None:
                    return None
                meta = json.loads(row["metadata_json"] or "{}")
                stored_name = os.path.basename(str(meta.get("stored_name") or ""))
                path = os.path.join(self._kb_files_dir(kb_id), stored_name) if stored_name else ""
                existing_name = str(meta.get("name") or "document.md")
                if title is not None and title.strip():
                    clean_title = title.strip()
                    orig_ext = existing_name.rsplit(".", 1)[-1].lower() if "." in existing_name else "md"
                    orig_base = existing_name[: -(len(orig_ext) + 1)] if "." in existing_name else existing_name
                    if clean_title == orig_base or clean_title == existing_name:
                        next_name = existing_name
                    elif orig_ext == "txt" and not clean_title.lower().endswith((".md", ".txt")):
                        safe_base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", clean_title).strip(". ")[:80] or "document"
                        next_name = f"{safe_base}.txt"
                    elif clean_title.lower().endswith((".md", ".txt")):
                        next_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", clean_title).strip(". ")[:84] or existing_name
                    else:
                        next_name = _safe_md_filename(clean_title)
                else:
                    next_name = existing_name
                if content is None:
                    if path and os.path.isfile(path):
                        with open(path, "rb") as handle:
                            raw_bytes = handle.read()
                        next_text = raw_bytes.decode("utf-8", errors="replace")
                    else:
                        next_text = ""
                else:
                    next_text = str(content)
                if len(next_text) > MAX_RAG_TEXT_CHARS:
                    raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
                encoded = next_text.encode("utf-8")
                if path:
                    with open(path, "wb") as handle:
                        handle.write(encoded)
                chunk_override = 2000 if meta.get("source_type") == "faq" else None
                chunks_data, vector_indexed, embedding_model = self._build_chunks_data(
                    doc_id=doc_id,
                    filename=next_name,
                    kb=kb,
                    text=next_text,
                    chunk_size=chunk_override,
                    source_type=str(meta.get("source_type") or "manual"),
                    negative_questions=meta.get("negative_questions"),
                )
                meta["name"] = next_name
                meta["size"] = len(encoded)
                meta["size_formatted"] = format_file_size(len(encoded))
                meta["chunks_count"] = len(chunks_data)
                meta["vector_indexed"] = vector_indexed
                meta["embedding_model"] = embedding_model
                meta["preview"] = next_text[:200].strip()
                if tags is not None:
                    meta["tags"] = [str(t).strip()[:32] for t in tags if str(t).strip()][:16]
                now = _now_iso()
                conn.execute(
                    "UPDATE shared_kb_documents SET name=?, metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                    (next_name, json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                )
                conn.execute("DELETE FROM shared_kb_chunks WHERE document_key=?", (row["document_key"],))
                for chk in chunks_data:
                    conn.execute(
                        "INSERT INTO shared_kb_chunks (document_key, document_id, chunk_index, content, metadata_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (row["document_key"], doc_id, int(chk["index"]), str(chk["content"]), json.dumps(chk, ensure_ascii=False), now),
                    )
                conn.execute(
                    "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (now, kb_id, iss, ten),
                )
                conn.commit()
                return meta
            finally:
                conn.close()

    def add_faq_entries(
        self,
        kb_id: str,
        entries: list[dict[str, Any]],
        *,
        owner_subject: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if not entries:
            raise ValueError("FAQ 条目不能为空")
        if len(entries) > 100:
            raise ValueError("单次最多导入 100 条 FAQ")
        created: list[dict[str, Any]] = []
        for entry in entries:
            q = str(entry.get("question") or "").strip()
            a = str(entry.get("answer") or "").strip()
            if not q or not a:
                raise ValueError("每条 FAQ 的标准问题与标准答案均不能为空")
            similar_raw = entry.get("similar_questions") or []
            similar = [str(s).strip() for s in similar_raw if str(s).strip()][:20]
            lines = [f"# {q}", ""]
            if similar:
                lines.append("## 相似问")
                for s in similar:
                    lines.append(f"- {s}")
                lines.append("")
            lines.append("## 标准答案")
            lines.append(a)
            doc_tags = entry.get("tags")
            clean_tags = (
                [str(t).strip()[:32] for t in doc_tags if str(t).strip()][:16]
                if isinstance(doc_tags, list)
                else ["FAQ"]
            )
            doc = self.add_document(
                kb_id,
                _safe_md_filename(q, fallback="faq"),
                "\n".join(lines).encode("utf-8"),
                tags=clean_tags,
                source_type="faq",
                chunk_size_override=2000,
                negative_questions=entry.get("negative_questions"),
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
            )
            created.append(doc)
        return created

    def get_document_file_path(
        self,
        kb_id: str,
        doc_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> tuple[str, str] | None:
        iss, ten = _scope_pair(issuer, tenant_id)
        conn = open_database(self._db_path)
        try:
            row = conn.execute(
                "SELECT metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                (kb_id, doc_id, iss, ten),
            ).fetchone()
            if row is None:
                return None
            meta = json.loads(row["metadata_json"] or "{}")
            stored_name = os.path.basename(str(meta.get("stored_name") or ""))
            if not stored_name:
                return None
            base_dir = os.path.realpath(self._kb_files_dir(kb_id))
            target = os.path.realpath(os.path.join(base_dir, stored_name))
            if not target.startswith(base_dir + os.sep) or not os.path.isfile(target):
                return None
            return target, str(meta.get("name") or stored_name)
        finally:
            conn.close()

    def get_document_detail(
        self,
        kb_id: str,
        doc_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        iss, ten = _scope_pair(issuer, tenant_id)
        conn = open_database(self._db_path)
        try:
            row = conn.execute(
                "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                (kb_id, doc_id, iss, ten),
            ).fetchone()
            if row is None:
                return None
            meta = json.loads(row["metadata_json"] or "{}")
            crows = conn.execute(
                "SELECT chunk_index, metadata_json FROM shared_kb_chunks WHERE document_key=? ORDER BY chunk_index ASC",
                (row["document_key"],),
            ).fetchall()
            chunks: list[dict[str, Any]] = []
            for cr in crows:
                try:
                    chk = json.loads(cr["metadata_json"] or "{}")
                except Exception:
                    continue
                chunks.append({
                    "chunk_index": int(cr["chunk_index"]),
                    "chunk_id": str(chk.get("chunk_id") or f"{doc_id}_c{cr['chunk_index']}"),
                    "title": str(chk.get("title") or ""),
                    "content": str(chk.get("content") or ""),
                    "enabled": chk.get("enabled", True) is not False,
                    "token_count": int(chk.get("token_count") or len(chk.get("tokens") or [])),
                    "vector_indexed": bool(chk.get("embedding_b64")),
                })
        finally:
            conn.close()

        editable = (
            str(meta.get("source_type") or "") in {"manual", "faq"}
            or str(meta.get("file_type") or "").lower() in {"md", "txt"}
        )
        raw_content = ""
        if editable:
            fp = self.get_document_file_path(kb_id, doc_id, issuer=iss, tenant_id=ten)
            if fp is not None:
                try:
                    with open(fp[0], "rb") as handle:
                        raw_content = handle.read().decode("utf-8", errors="replace")
                except OSError:
                    raw_content = ""
        return {
            "doc": meta,
            "content": raw_content,
            "editable": editable,
            "chunks": chunks,
        }

    def update_chunk(
        self,
        kb_id: str,
        doc_id: str,
        chunk_index: int,
        *,
        title: str | None = None,
        content: str | None = None,
        enabled: bool | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        from .rag_manager import tokenize

        iss, ten = _scope_pair(issuer, tenant_id)
        with self._lock:
            conn = open_database(self._db_path)
            try:
                drow = conn.execute(
                    "SELECT document_key FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, doc_id, iss, ten),
                ).fetchone()
                if drow is None:
                    return None
                crow = conn.execute(
                    "SELECT metadata_json FROM shared_kb_chunks WHERE document_key=? AND chunk_index=?",
                    (drow["document_key"], int(chunk_index)),
                ).fetchone()
                if crow is None:
                    return None
                chk = json.loads(crow["metadata_json"] or "{}")
                text_changed = False
                if title is not None:
                    chk["title"] = str(title).strip()[:300]
                    text_changed = True
                if content is not None:
                    new_content = str(content).strip()
                    if not new_content:
                        raise ValueError("切片内容不能为空")
                    chk["content"] = new_content
                    text_changed = True
                if enabled is not None:
                    chk["enabled"] = bool(enabled)
                if text_changed:
                    tokens = tokenize(f"{chk.get('title', '')} {chk.get('content', '')}")
                    chk["tokens"] = tokens
                    chk["token_count"] = len(tokens)
                    emb_cfg, _ = self._rag._resolve_rag_configs()
                    if emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"):
                        try:
                            vecs = embed_texts(
                                [f"{chk.get('title', '')}\n{chk.get('content', '')}".strip()],
                                model_name=str(emb_cfg["model_name"]),
                                base_url=str(emb_cfg["base_url"]),
                                api_key=str(emb_cfg.get("api_key") or ""),
                                db_path=self._db_path,
                                http_client=self._rag._http_client,
                            )
                            if vecs:
                                b64, dim = encode_vector_b64(vecs[0])
                                chk["embedding_b64"] = b64
                                chk["embedding_model"] = str(emb_cfg["model_name"])
                                chk["embedding_dim"] = dim
                        except Exception:
                            pass
                conn.execute(
                    "UPDATE shared_kb_chunks SET content=?, metadata_json=? WHERE document_key=? AND chunk_index=?",
                    (str(chk.get("content") or ""), json.dumps(chk, ensure_ascii=False), drow["document_key"], int(chunk_index)),
                )
                now = _now_iso()
                conn.execute(
                    "UPDATE shared_kb_documents SET updated_at=?, version=version+1 WHERE document_key=?",
                    (now, drow["document_key"]),
                )
                conn.execute(
                    "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (now, kb_id, iss, ten),
                )
                conn.commit()
                return {
                    "chunk_index": int(chunk_index),
                    "chunk_id": str(chk.get("chunk_id") or f"{doc_id}_c{chunk_index}"),
                    "title": str(chk.get("title") or ""),
                    "content": str(chk.get("content") or ""),
                    "enabled": chk.get("enabled", True) is not False,
                    "token_count": int(chk.get("token_count") or 0),
                    "vector_indexed": bool(chk.get("embedding_b64")),
                }
            finally:
                conn.close()

    def reparse_document(
        self,
        kb_id: str,
        doc_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        from .rag_manager import MAX_RAG_TEXT_CHARS

        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            return None
        iss, ten = _scope_pair(issuer, tenant_id)
        fp = self.get_document_file_path(kb_id, doc_id, issuer=iss, tenant_id=ten)
        if fp is None:
            return None
        abs_path, orig_name = fp
        with open(abs_path, "rb") as handle:
            content = handle.read()
        text = self._rag.extract_text_from_bytes(orig_name, content)
        if len(text) > MAX_RAG_TEXT_CHARS:
            raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")

        with self._lock:
            conn = open_database(self._db_path)
            try:
                row = conn.execute(
                    "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, doc_id, iss, ten),
                ).fetchone()
                if row is None:
                    return None
                meta = json.loads(row["metadata_json"] or "{}")
                chunk_override = 2000 if meta.get("source_type") == "faq" else None
                chunks_data, vector_indexed, embedding_model = self._build_chunks_data(
                    doc_id=doc_id,
                    filename=orig_name,
                    kb=kb,
                    text=text,
                    chunk_size=chunk_override,
                    source_type=str(meta.get("source_type") or "upload"),
                    negative_questions=meta.get("negative_questions"),
                )
                meta["chunks_count"] = len(chunks_data)
                meta["vector_indexed"] = vector_indexed
                meta["embedding_model"] = embedding_model
                meta["preview"] = text[:200].strip()
                now = _now_iso()
                conn.execute(
                    "UPDATE shared_kb_documents SET metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                    (json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                )
                conn.execute("DELETE FROM shared_kb_chunks WHERE document_key=?", (row["document_key"],))
                for chk in chunks_data:
                    conn.execute(
                        "INSERT INTO shared_kb_chunks (document_key, document_id, chunk_index, content, metadata_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (row["document_key"], doc_id, int(chk["index"]), str(chk["content"]), json.dumps(chk, ensure_ascii=False), now),
                    )
                conn.execute(
                    "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (now, kb_id, iss, ten),
                )
                conn.commit()
                return meta
            finally:
                conn.close()

    def reparse_documents_batch(
        self,
        kb_id: str,
        doc_ids: list[str] | None = None,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """批量或全量从原文件重新解析、切片并更新共享知识库索引。"""
        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            raise LookupError("共享知识库不存在")
        all_docs = self.list_documents(kb_id, issuer=issuer, tenant_id=tenant_id)
        if doc_ids is not None:
            requested = list(
                dict.fromkeys(str(d or "").strip() for d in doc_ids if str(d or "").strip())
            )
            docs_by_id = {str(d.get("id") or ""): d for d in all_docs}
            targets = [docs_by_id[did] for did in requested if did in docs_by_id]
        else:
            targets = list(all_docs)

        reparsed_docs = 0
        skipped_docs = 0
        reparsed_chunks = 0
        failed_docs: list[dict[str, str]] = []

        for doc in targets:
            doc_id = str(doc.get("id") or "")
            doc_name = str(doc.get("name") or doc_id)
            if (
                str(doc.get("index_status") or "").lower() == "indexing"
                or str(doc.get("status") or "").upper() == "INDEXING"
            ):
                skipped_docs += 1
                continue
            try:
                updated = self.reparse_document(
                    kb_id,
                    doc_id,
                    issuer=issuer,
                    tenant_id=tenant_id,
                )
            except Exception as exc:
                failed_docs.append(
                    {"doc_id": doc_id, "name": doc_name, "error": str(exc)[:300]}
                )
                continue
            if updated is None:
                skipped_docs += 1
                continue
            reparsed_docs += 1
            reparsed_chunks += int(updated.get("chunks_count") or 0)

        return {
            "total_docs": len(targets),
            "reparsed_docs": reparsed_docs,
            "skipped_docs": skipped_docs,
            "failed_docs": failed_docs,
            "reparsed_chunks": reparsed_chunks,
        }

    def reparse_documents_batch_async(
        self,
        kb_id: str,
        doc_ids: list[str] | None = None,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """将共享知识库批量或全量重解析任务提交到后台线程池执行。"""
        kb = self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id)
        if kb is None:
            raise LookupError("共享知识库不存在")
        iss, ten = _scope_pair(issuer, tenant_id)
        all_docs = self.list_documents(kb_id, issuer=iss, tenant_id=ten)
        if doc_ids is not None:
            requested = list(
                dict.fromkeys(str(d or "").strip() for d in doc_ids if str(d or "").strip())
            )
            docs_by_id = {str(d.get("id") or ""): d for d in all_docs}
            targets = [docs_by_id[did] for did in requested if did in docs_by_id]
        else:
            targets = list(all_docs)

        queued_doc_ids: list[str] = []
        skipped_docs = 0
        failed_docs: list[dict[str, str]] = []

        for doc in targets:
            doc_id = str(doc.get("id") or "")
            doc_name = str(doc.get("name") or doc_id)
            if (
                str(doc.get("index_status") or "").lower() == "indexing"
                or str(doc.get("status") or "").upper() == "INDEXING"
            ):
                skipped_docs += 1
                continue
            with self._kb_lock(kb_id):
                conn = open_database(self._db_path)
                try:
                    row = conn.execute(
                        "SELECT document_key, status, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                        (kb_id, doc_id, iss, ten),
                    ).fetchone()
                    if row is None:
                        skipped_docs += 1
                        continue
                    cur_status = str(row["status"] or "").upper()
                    meta = json.loads(row["metadata_json"] or "{}")
                    if cur_status == "INDEXING" or str(meta.get("index_status") or "").lower() == "indexing":
                        skipped_docs += 1
                        continue
                    stored_name = os.path.basename(str(meta.get("stored_name") or ""))
                    dest_path = os.path.join(self._kb_files_dir(kb_id), stored_name) if stored_name else ""
                    if not dest_path or not os.path.isfile(dest_path):
                        failed_docs.append(
                            {"doc_id": doc_id, "name": doc_name, "error": "未找到原始文件，无法重新解析"}
                        )
                        continue
                    restore_enabled = bool(meta.get("enabled", True)) and cur_status != "DISABLED"
                    meta["_restore_enabled"] = restore_enabled
                    meta["enabled"] = False
                    meta["status"] = "INDEXING"
                    meta["index_status"] = "indexing"
                    meta["error_message"] = ""
                    now = _now_iso()
                    conn.execute(
                        "UPDATE shared_kb_documents SET status='INDEXING', metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                        (json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                    )
                    conn.execute(
                        "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                        (now, kb_id, iss, ten),
                    )
                    conn.commit()
                finally:
                    conn.close()
            queued_doc_ids.append(doc_id)

        from .rag_jobs import rag_reparse_jobs

        job_id, cancel_event, job_snap = rag_reparse_jobs.create_job(
            "shared",
            str(kb_id),
            total_docs=len(targets),
            queued_docs=len(queued_doc_ids),
            skipped_docs=skipped_docs,
            failed_docs=failed_docs,
            issuer=iss,
            tenant_id=ten,
        )
        for doc_id in queued_doc_ids:
            self._submit_index_worker(kb_id, doc_id, iss, ten, job_id=job_id, cancel_event=cancel_event)

        return {
            "async_reparsing": True,
            "job_id": job_id,
            "job": job_snap,
            "total_docs": len(targets),
            "queued_docs": len(queued_doc_ids),
            "skipped_docs": skipped_docs,
            "failed_docs": failed_docs,
        }

    def toggle_document(self, kb_id: str, doc_id: str, enabled: bool, *, issuer: str | None = None, tenant_id: str | None = None) -> dict[str, Any] | None:
        iss, ten = _scope_pair(issuer, tenant_id)
        with self._kb_lock(kb_id):
            conn = open_database(self._db_path)
            try:
                row = conn.execute(
                    "SELECT document_key, status, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, doc_id, iss, ten),
                ).fetchone()
                if row is None:
                    return None
                cur_status = str(row["status"] or "").upper()
                if cur_status in {"INDEXING", "FAILED"}:
                    raise ValueError("文档正在建索引或索引失败，暂无法切换启用状态")
                meta = json.loads(row["metadata_json"] or "{}")
                meta["enabled"] = bool(enabled)
                meta["status"] = "ENABLED" if enabled else "DISABLED"
                now = _now_iso()
                conn.execute(
                    "UPDATE shared_kb_documents SET status=?, metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                    (meta["status"], json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                )
                conn.execute(
                    "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (now, kb_id, iss, ten),
                )
                conn.commit()
                return meta
            finally:
                conn.close()

    def delete_document(self, kb_id: str, doc_id: str, *, issuer: str | None = None, tenant_id: str | None = None) -> bool:
        iss, ten = _scope_pair(issuer, tenant_id)
        stored_name = ""
        with self._lock:
            conn = open_database(self._db_path)
            try:
                row = conn.execute(
                    "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND document_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, doc_id, iss, ten),
                ).fetchone()
                if row is None:
                    return False
                try:
                    stored_name = str(json.loads(row["metadata_json"] or "{}").get("stored_name") or "")
                except Exception:
                    stored_name = ""
                conn.execute("DELETE FROM shared_kb_documents WHERE document_key=?", (row["document_key"],))
                conn.execute(
                    "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (_now_iso(), kb_id, iss, ten),
                )
                conn.commit()
            finally:
                conn.close()
        if stored_name:
            path = os.path.join(self._kb_files_dir(kb_id), os.path.basename(stored_name))
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
        return True

    def batch_toggle_documents(
        self,
        kb_id: str,
        doc_ids: list[str],
        enabled: bool,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        updated = 0
        for doc_id in dict.fromkeys(str(x).strip() for x in doc_ids if str(x).strip()):
            if self.toggle_document(kb_id, doc_id, enabled, issuer=issuer, tenant_id=tenant_id) is not None:
                updated += 1
        return updated

    def batch_delete_documents(
        self,
        kb_id: str,
        doc_ids: list[str],
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        deleted = 0
        for doc_id in dict.fromkeys(str(x).strip() for x in doc_ids if str(x).strip()):
            if self.delete_document(kb_id, doc_id, issuer=issuer, tenant_id=tenant_id):
                deleted += 1
        return deleted

    def list_chunks_for_kbs(self, kb_ids: list[str], *, issuer: str | None = None, tenant_id: str | None = None) -> list[dict[str, Any]]:
        if not kb_ids:
            return []
        iss, ten = _scope_pair(issuer, tenant_id)
        placeholders = ",".join("?" for _ in kb_ids)
        conn = open_database(self._db_path)
        try:
            rows = conn.execute(
                f"SELECT c.metadata_json, d.kb_id, k.name AS kb_name "
                f"FROM shared_kb_chunks c "
                f"JOIN shared_kb_documents d ON d.document_key=c.document_key "
                f"JOIN shared_knowledge_bases k ON k.kb_id=d.kb_id "
                f"WHERE d.status='ENABLED' AND d.issuer=? AND d.tenant_id=? AND d.kb_id IN ({placeholders})",
                (iss, ten, *kb_ids),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    chk = json.loads(row["metadata_json"] or "{}")
                    if not isinstance(chk, dict):
                        continue
                    if chk.get("enabled", True) is False:
                        continue
                    chk["kb_scope"] = "shared"
                    chk["kb_id"] = str(row["kb_id"])
                    chk["kb_name"] = str(row["kb_name"])
                    out.append(chk)
                except Exception:
                    continue
            return out
        finally:
            conn.close()

    def search_kb(
        self,
        kb_id: str,
        query: str,
        *,
        top_k: int | None = None,
        min_score: float | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clean_query = str(query or "").strip()
        if not clean_query:
            return []
        iss, ten = _scope_pair(issuer, tenant_id)
        if top_k is None or min_score is None:
            kb = self.get_kb(kb_id, issuer=iss, tenant_id=ten)
            eff_top_k = int(kb["retrieval_top_k"]) if (kb and top_k is None) else int(4 if top_k is None else top_k)
            eff_min_score = (
                float(kb["retrieval_min_score"])
                if (kb and min_score is None)
                else float(0.05 if min_score is None else min_score)
            )
        else:
            eff_top_k = int(top_k)
            eff_min_score = float(min_score)
        fast_fn = getattr(self._rag, "_search_scoped_sqlite", None)
        if callable(fast_fn):
            fast_results = fast_fn(
                clean_query,
                top_k=eff_top_k,
                min_score=eff_min_score,
                shared_kb_ids=[kb_id],
                shared_issuer=iss,
                shared_tenant_id=ten,
            )
            if fast_results is not None:
                return fast_results
        pg_fn = getattr(self._rag, "_search_scoped_postgres", None)
        if callable(pg_fn):
            pg_results = pg_fn(
                clean_query,
                top_k=eff_top_k,
                min_score=eff_min_score,
                shared_kb_ids=[kb_id],
                shared_issuer=iss,
                shared_tenant_id=ten,
            )
            if pg_results is not None:
                return pg_results
        chunks = self.list_chunks_for_kbs([kb_id], issuer=issuer, tenant_id=tenant_id)
        return self._rag._score_chunks(chunks, clean_query, top_k=eff_top_k, min_score=eff_min_score)

    def collect_kb_warnings(self, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None) -> list[str]:
        chunks = self.list_chunks_for_kbs([kb_id], issuer=issuer, tenant_id=tenant_id)
        return list(self._rag.inspect_embedding_health(chunks).get("warnings") or [])

    def reindex_kb_embeddings(self, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None) -> dict[str, Any]:
        iss, ten = _scope_pair(issuer, tenant_id)
        emb_cfg, _ = self._rag._resolve_rag_configs()
        if not (emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url")):
            raise ValueError("尚未启用或配置 Embedding 向量模型，请先在「系统配置 → 模型配置」中开启")
        target_model = str(emb_cfg["model_name"])
        conn = open_database(self._db_path)
        try:
            doc_rows = conn.execute(
                "SELECT document_key, document_id, metadata_json FROM shared_kb_documents WHERE kb_id=? AND issuer=? AND tenant_id=?",
                (kb_id, iss, ten),
            ).fetchall()
            updated_docs = 0
            embedded_chunks = 0
            for drow in doc_rows:
                crows = conn.execute(
                    "SELECT chunk_index, metadata_json FROM shared_kb_chunks WHERE document_key=? ORDER BY chunk_index ASC",
                    (drow["document_key"],),
                ).fetchall()
                if not crows:
                    continue
                chunks = [json.loads(cr["metadata_json"] or "{}") for cr in crows]
                texts = [f"{c.get('title', '')}\n{c.get('content', '')}".strip() for c in chunks]
                vectors = embed_texts(
                    texts,
                    model_name=target_model,
                    base_url=str(emb_cfg["base_url"]),
                    api_key=str(emb_cfg.get("api_key") or ""),
                    db_path=self._db_path,
                    http_client=self._rag._http_client,
                )
                for cr, chk, vec in zip(crows, chunks, vectors):
                    b64, dim = encode_vector_b64(vec)
                    chk["embedding_b64"] = b64
                    chk["embedding_model"] = target_model
                    chk["embedding_dim"] = dim
                    conn.execute(
                        "UPDATE shared_kb_chunks SET metadata_json=? WHERE document_key=? AND chunk_index=?",
                        (json.dumps(chk, ensure_ascii=False), drow["document_key"], cr["chunk_index"]),
                    )
                    embedded_chunks += 1
                meta = json.loads(drow["metadata_json"] or "{}")
                meta["vector_indexed"] = True
                meta["embedding_model"] = target_model
                conn.execute(
                    "UPDATE shared_kb_documents SET metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                    (json.dumps(meta, ensure_ascii=False), _now_iso(), drow["document_key"]),
                )
                updated_docs += 1
            conn.commit()
            return {"updated_docs": updated_docs, "embedded_chunks": embedded_chunks, "model": target_model}
        finally:
            conn.close()

    def list_bot_linked_kb_ids(self, bot_id: str, *, issuer: str | None = None, tenant_id: str | None = None, owner_subject: str = "") -> list[str]:
        iss, ten = _scope_pair(issuer, tenant_id)
        conn = open_database(self._db_path)
        try:
            rows = conn.execute(
                "SELECT kb_id FROM bot_shared_kb_links WHERE bot_id=? AND issuer=? AND tenant_id=? AND owner_subject=? ORDER BY created_at ASC",
                (bot_id, iss, ten, owner_subject),
            ).fetchall()
            return [str(r["kb_id"]) for r in rows]
        finally:
            conn.close()

    def list_bot_shared_kbs(self, bot_id: str, *, issuer: str | None = None, tenant_id: str | None = None, owner_subject: str = "") -> list[dict[str, Any]]:
        linked_ids = set(self.list_bot_linked_kb_ids(bot_id, issuer=issuer, tenant_id=tenant_id, owner_subject=owner_subject))
        return [{**kb, "linked": kb["kb_id"] in linked_ids} for kb in self.list_kbs(issuer=issuer, tenant_id=tenant_id)]

    def link_kb_to_bot(self, bot_id: str, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None, owner_subject: str = "") -> list[str]:
        if self.get_kb(kb_id, issuer=issuer, tenant_id=tenant_id) is None:
            raise LookupError("共享知识库不存在")
        iss, ten = _scope_pair(issuer, tenant_id)
        with self._lock:
            conn = open_database(self._db_path)
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO bot_shared_kb_links (bot_id, kb_id, issuer, tenant_id, owner_subject, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (bot_id, kb_id, iss, ten, owner_subject, _now_iso()),
                )
                conn.commit()
            finally:
                conn.close()
        return self.list_bot_linked_kb_ids(bot_id, issuer=iss, tenant_id=ten, owner_subject=owner_subject)

    def unlink_kb_from_bot(self, bot_id: str, kb_id: str, *, issuer: str | None = None, tenant_id: str | None = None, owner_subject: str = "") -> list[str]:
        iss, ten = _scope_pair(issuer, tenant_id)
        with self._lock:
            conn = open_database(self._db_path)
            try:
                conn.execute(
                    "DELETE FROM bot_shared_kb_links WHERE bot_id=? AND kb_id=? AND issuer=? AND tenant_id=? AND owner_subject=?",
                    (bot_id, kb_id, iss, ten, owner_subject),
                )
                conn.commit()
            finally:
                conn.close()
        return self.list_bot_linked_kb_ids(bot_id, issuer=iss, tenant_id=ten, owner_subject=owner_subject)

    def get_folder_tree(
        self,
        kb_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        docs = self.list_documents(kb_id, issuer=issuer, tenant_id=tenant_id)
        return build_folder_tree(docs)

    def move_documents_folder(
        self,
        kb_id: str,
        doc_ids: list[str],
        folder_path: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        clean_folder = normalize_folder_path(folder_path)
        target_ids = {str(did).strip() for did in (doc_ids or []) if str(did).strip()}
        if not target_ids:
            return 0
        iss, ten = _scope_pair(issuer, tenant_id)
        updated = 0
        now = _now_iso()
        with self._lock:
            conn = open_database(self._db_path)
            try:
                rows = conn.execute(
                    "SELECT document_key, document_id, metadata_json FROM shared_kb_documents WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, iss, ten),
                ).fetchall()
                for row in rows:
                    if str(row["document_id"]) not in target_ids:
                        continue
                    try:
                        meta = json.loads(row["metadata_json"] or "{}")
                    except Exception:
                        meta = {}
                    meta["folder_path"] = clean_folder
                    conn.execute(
                        "UPDATE shared_kb_documents SET metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                        (json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                    )
                    updated += 1
                if updated:
                    conn.execute(
                        "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                        (now, kb_id, iss, ten),
                    )
                conn.commit()
            finally:
                conn.close()
        return updated

    def rename_folder(
        self,
        kb_id: str,
        old_path: str,
        new_path: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        src = normalize_folder_path(old_path)
        dst = normalize_folder_path(new_path)
        if not src:
            raise ValueError("源目录路径不能为空")
        if not dst:
            raise ValueError("目标目录路径不能为空")
        if src == dst:
            return 0
        if dst.startswith(f"{src}/"):
            raise ValueError("不能将目录移动到其自身子目录下")
        iss, ten = _scope_pair(issuer, tenant_id)
        updated = 0
        now = _now_iso()
        prefix = f"{src}/"
        with self._lock:
            conn = open_database(self._db_path)
            try:
                rows = conn.execute(
                    "SELECT document_key, metadata_json FROM shared_kb_documents WHERE kb_id=? AND issuer=? AND tenant_id=?",
                    (kb_id, iss, ten),
                ).fetchall()
                for row in rows:
                    try:
                        meta = json.loads(row["metadata_json"] or "{}")
                    except Exception:
                        continue
                    cur_fp = str(meta.get("folder_path") or "").strip()
                    if cur_fp == src:
                        next_fp = dst
                    elif cur_fp.startswith(prefix):
                        next_fp = normalize_folder_path(f"{dst}/{cur_fp[len(prefix):]}")
                    else:
                        continue
                    meta["folder_path"] = next_fp
                    conn.execute(
                        "UPDATE shared_kb_documents SET metadata_json=?, updated_at=?, version=COALESCE(version,1)+1 WHERE document_key=?",
                        (json.dumps(meta, ensure_ascii=False), now, row["document_key"]),
                    )
                    updated += 1
                if updated:
                    conn.execute(
                        "UPDATE shared_knowledge_bases SET updated_at=? WHERE kb_id=? AND issuer=? AND tenant_id=?",
                        (now, kb_id, iss, ten),
                    )
                conn.commit()
            finally:
                conn.close()
        return updated
