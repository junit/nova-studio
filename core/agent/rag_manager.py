# -*- coding: utf-8 -*-
"""
企业私有知识库与运维手册管理（轻量级 RAG）：
支持文档切片（MD/TXT/DOCX/PDF/JSON）、纯 Python BM25 倒排检索、知识召回与 Prompt 动态注入
"""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
import contextvars
import logging
import os
import re
import json
import math
import threading
import time
import uuid
from typing import Any, Dict, List, Optional
import weakref

import numpy as np

from .rag_embeddings import (
    DEFAULT_VECTOR_MIN_SIMILARITY,
    cosine_similarity_batch,
    decode_vector_b64,
    embed_texts,
    encode_vector_b64,
    rerank_documents,
    resolve_rag_runtime_configs,
    rrf_fuse,
)

logger = logging.getLogger("tim.agent.rag_manager")

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback keeps process-local safety
    fcntl = None

from .file_parser import (
    MAX_PDF_FILE_BYTES,
    MAX_PDF_PAGES,
    format_file_size,
    validate_zip_archive,
)
from core.namespace import (
    CANONICAL_DATABASE_FILENAME,
    get_env,
)
from core.persistence import (
    SqliteBotMetadataStore,
    database_path as resolve_database_path,
)
from core.runtime_context import runtime_auth_scope, runtime_user_id, runtime_user_partition

MAX_RAG_TEXT_CHARS = 2_000_000
MAX_RAG_CHUNKS = 5_000
MAX_RAG_PDF_PAGES = MAX_PDF_PAGES
MAX_RAG_QUERY_CHARS = 4_096
MAX_RAG_DOCS_PER_SCOPE = 100
MAX_RAG_BYTES_PER_SCOPE = 50 * 1024 * 1024
MAX_RAG_CHUNK_CHARS = 650
ASYNC_INDEX_THRESHOLD_BYTES = 512 * 1024
HEAVY_RAG_EXTENSIONS = frozenset({"pdf", "docx"})


def tokenize(text: str) -> List[str]:
    """
    中英文混合分词：
    - 英文、数字及下划线标识符切分
    - 中文字符单字 (unigram) + 二元连续字 (bi-gram)，提供极高召回率且无需庞大外部 ML 分词依赖
    """
    if not text:
        return []
    clean = text.lower()
    tokens = []

    # 1. 英文、数字与代码标识符
    words = re.findall(r"[a-z0-9_\-\./:]+", clean)
    tokens.extend(words)

    # 2. 中文单字与二元相邻字
    cn_chars = re.findall(r"[\u4e00-\u9fa5]", clean)
    for i, ch in enumerate(cn_chars):
        tokens.append(ch)
        if i < len(cn_chars) - 1:
            tokens.append(ch + cn_chars[i + 1])

    return tokens


class RagManager:
    """轻量级知识库与文档检索引擎 (Pure Python BM25 + Section Chunking)"""

    def __init__(self, data_root: Optional[str] = None, *, database_url: str | None = None):
        explicit_data_root = data_root is not None
        if not data_root:
            base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
            configured_data_dir = get_env("DATA_DIR")
            data_root = os.path.join(
                configured_data_dir or os.path.join(base_dir, "data"),
                "bots",
            )
        self.data_root = data_root
        if database_url is not None and str(database_url).strip():
            database_target = str(database_url).strip()
        elif explicit_data_root:
            database_target = os.path.join(
                os.path.dirname(os.path.abspath(self.data_root)),
                CANONICAL_DATABASE_FILENAME,
            )
        else:
            database_target = resolve_database_path()
        self.database_path = resolve_database_path(database_target)
        self.metadata_store = SqliteBotMetadataStore(self.database_path)
        self._lock = threading.RLock()
        self._partition_locks_guard = threading.Lock()
        self._partition_locks: weakref.WeakValueDictionary[str, threading.RLock] = weakref.WeakValueDictionary()
        self._file_lock_state = threading.local()
        self._index_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rag-index")
        self._futures_lock = threading.Lock()
        self._pending_futures: dict[str, Future[Any]] = {}
        self._rag_config_resolver = None
        self._http_client = None

    def _resolve_rag_configs(self) -> tuple[dict[str, Any], dict[str, Any]]:
        if callable(self._rag_config_resolver):
            return self._rag_config_resolver()
        return resolve_rag_runtime_configs()

    def _attach_embeddings(self, chunks_data: list[dict[str, Any]]) -> tuple[bool, str]:
        if not chunks_data:
            return False, ""
        emb_cfg, _ = self._resolve_rag_configs()
        if not (emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url")):
            return False, ""
        model_name = str(emb_cfg["model_name"])
        try:
            texts = [
                f"{c.get('title', '')}\n{c.get('content', '')}".strip()
                for c in chunks_data
            ]
            vectors = embed_texts(
                texts,
                model_name=model_name,
                base_url=str(emb_cfg["base_url"]),
                api_key=str(emb_cfg.get("api_key") or ""),
                db_path=self.database_path,
                http_client=self._http_client,
            )
            for chunk, vec in zip(chunks_data, vectors):
                b64, dim = encode_vector_b64(vec)
                chunk["embedding_b64"] = b64
                chunk["embedding_model"] = model_name
                chunk["embedding_dim"] = dim
            return True, model_name
        except Exception as exc:
            logger.warning("RAG embedding generation failed (falling back to BM25): %s", exc)
            return False, ""

    @staticmethod
    def should_async_index(
        filename: str,
        content_len: int,
        explicit_async: bool | None = None,
    ) -> bool:
        if explicit_async is not None:
            return bool(explicit_async)
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        return content_len > ASYNC_INDEX_THRESHOLD_BYTES or ext in HEAVY_RAG_EXTENSIONS

    def _get_partition_lock(self, lock_key: str) -> threading.RLock:
        with self._partition_locks_guard:
            lock = self._partition_locks.get(lock_key)
            if lock is None:
                lock = threading.RLock()
                self._partition_locks[lock_key] = lock
            return lock

    def _metadata_scope(self, bot_id: str) -> dict[str, str]:
        """Resolve BOT ownership or the public BOT requester's personal scope."""
        bot_manager = None
        try:
            from core.agent.bot_manager import bot_manager
            bot = bot_manager.get_bot(bot_id)
        except Exception:
            bot = None
        if bot:
            return bot_manager._metadata_scope(bot_id, bot=bot)

        # Standalone callers may use a RagManager without a registered
        # BotManager definition. Preserve that mode while still carrying the
        # authenticated issuer/tenant through the SQLite row.
        active_scope = runtime_auth_scope.get()
        effective_user_id = str(runtime_user_id.get() or "")
        return {
            "issuer": active_scope.issuer,
            "tenant_id": active_scope.tenant_id,
            "owner_subject": (
                "" if effective_user_id == "local" else effective_user_id
            ),
        }

    def _bot_scope_matches_runtime(self, bot_id: str) -> bool:
        """Fail closed when the authenticated tenant cannot own this BOT."""
        try:
            from core.agent.bot_manager import bot_manager

            bot = bot_manager.get_bot(bot_id)
            if bot is None:
                # A standalone RagManager can still be used before a
                # BotManager definition exists.
                return True
            active_scope = runtime_auth_scope.get()
            return bot_manager.bot_scope_matches(
                bot,
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
            )
        except Exception:
            return False

    def _get_kb_dir(self, bot_id: str) -> str:
        bot_root = os.path.join(self.data_root, bot_id)
        from core.agent.bot_manager import bot_manager

        bot = bot_manager.get_bot(bot_id)
        partition = runtime_user_partition()
        if bot and bot.visibility == "public" and partition is not None:
            # Never import unowned pre-auth public knowledge into a signed-in
            # user's scope. Its root directory stays quarantined.
            bot_root = os.path.join(bot_root, "users", partition)
        kb_dir = os.path.join(bot_root, "knowledge")
        os.makedirs(kb_dir, mode=0o700, exist_ok=True)
        os.chmod(kb_dir, 0o700)
        files_dir = os.path.join(kb_dir, "files")
        os.makedirs(files_dir, mode=0o700, exist_ok=True)
        os.chmod(files_dir, 0o700)
        return kb_dir

    def _document_blob_uri(self, bot_id: str, stored_name: str) -> str:
        path = self._safe_document_file_path(bot_id, stored_name)
        if path is None:
            raise ValueError("知识库文件路径无效")
        return "local://" + os.path.relpath(path, os.path.dirname(os.path.abspath(self.data_root))).replace(os.sep, "/")

    def _safe_document_file_path(
        self,
        bot_id: str,
        stored_name: Any,
    ) -> Optional[str]:
        """Resolve a stored RAG Blob only inside the BOT files directory."""
        if not isinstance(stored_name, str) or not stored_name:
            return None
        if (
            os.path.isabs(stored_name)
            or os.path.basename(stored_name) != stored_name
            or stored_name in {".", ".."}
        ):
            return None
        kb_dir = self._get_kb_dir(bot_id)
        files_dir = os.path.join(kb_dir, "files")
        if os.path.islink(files_dir):
            return None
        base_path = os.path.abspath(files_dir)
        target_path = os.path.abspath(os.path.join(files_dir, stored_name))
        try:
            if os.path.commonpath((base_path, target_path)) != base_path:
                return None
        except ValueError:
            return None
        resolved_base = os.path.realpath(base_path)
        resolved_target = os.path.realpath(target_path)
        if resolved_base != base_path:
            return None
        try:
            if os.path.commonpath((resolved_base, resolved_target)) != resolved_base:
                return None
        except ValueError:
            return None
        if os.path.lexists(target_path) and os.path.islink(target_path):
            return None
        return target_path

    @contextmanager
    def _storage_lock(self, bot_id: str):
        """Serialize one BOT partition's RAG read/modify/write transaction across threads and workers."""
        kb_dir = self._get_kb_dir(bot_id)
        lock_path = os.path.join(kb_dir, ".rag.lock")
        lock_key = os.path.abspath(lock_path)
        held = getattr(self._file_lock_state, "held", set())
        if lock_key in held:
            yield
            return

        partition_lock = self._get_partition_lock(lock_key)
        with partition_lock:
            if fcntl is None:
                yield
                return
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                with suppress(OSError):
                    os.chmod(lock_path, 0o600)
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                except OSError as exc:
                    raise RuntimeError(f"无法获取知识库文件锁: {lock_path}") from exc
                self._file_lock_state.held = held | {lock_key}
                try:
                    yield
                finally:
                    self._file_lock_state.held = held
                    with suppress(OSError):
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def list_documents(self, bot_id: str) -> List[Dict[str, Any]]:
        """列出指定智能体挂载的所有企业知识库与手册文档"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return []
            scope = self._metadata_scope(bot_id)
            return self.metadata_store.list_rag_documents(bot_id, **scope)

    def get_document(self, bot_id: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """获取单个文档元数据"""
        docs = self.list_documents(bot_id)
        for d in docs:
            if d.get("id") == doc_id:
                return d
        return None

    def get_document_file_path(self, bot_id: str, doc_id: str) -> Optional[str]:
        """获取文档原始文件绝对路径"""
        doc = self.get_document(bot_id, doc_id)
        if not doc:
            return None
        self._get_kb_dir(bot_id)
        stored_name = doc.get("stored_name")
        if stored_name:
            path = self._safe_document_file_path(bot_id, stored_name)
            if path and os.path.isfile(path):
                return path
        return None

    def extract_text_from_bytes(self, filename: str, content: bytes) -> str:
        """从各类型文件中提取文本（MD/TXT/DOCX/PDF/JSON/CSV）"""
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

        if ext in ("md", "txt", "log", "yaml", "yml", "ini"):
            for enc in ("utf-8", "gbk", "latin-1"):
                try:
                    return content.decode(enc)
                except UnicodeDecodeError:
                    continue
            return content.decode("utf-8", errors="replace")

        elif ext == "json":
            try:
                parsed = json.loads(content.decode("utf-8", errors="replace"))
                return json.dumps(parsed, ensure_ascii=False, indent=2)
            except Exception:
                return content.decode("utf-8", errors="replace")

        elif ext == "docx":
            import io
            import docx
            validate_zip_archive(content)
            doc_file = io.BytesIO(content)
            doc = docx.Document(doc_file)
            paras = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    row_texts = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if row_texts:
                        paras.append(" | ".join(row_texts))
            return "\n\n".join(paras)

        elif ext == "pdf":
            import io
            import pypdf
            if len(content) > MAX_PDF_FILE_BYTES:
                raise ValueError(
                    f"PDF 文件超过 {MAX_PDF_FILE_BYTES // (1024 * 1024)} MiB 限制"
                )
            pdf_file = io.BytesIO(content)
            reader = pypdf.PdfReader(pdf_file)
            if len(reader.pages) > MAX_RAG_PDF_PAGES:
                raise ValueError(f"PDF 页数超过 {MAX_RAG_PDF_PAGES} 页限制")
            pages = []
            for idx, page in enumerate(reader.pages):
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(f"--- [第 {idx + 1} 页] ---\n{text.strip()}")
            return "\n\n".join(pages)

        elif ext in ("csv", "tsv"):
            for enc in ("utf-8", "gbk"):
                try:
                    return content.decode(enc)
                except UnicodeDecodeError:
                    continue
            return content.decode("utf-8", errors="replace")

        else:
            return content.decode("utf-8", errors="replace")

    def chunk_text(
        self,
        text: str,
        doc_title: str,
        *,
        chunk_size: int = MAX_RAG_CHUNK_CHARS,
        overlap_lines: int = 2,
    ) -> List[Dict[str, Any]]:
        """
        结构化切片：
        1. 优先按 Markdown 标题或段落分块
        2. 控制单个切片大小在 chunk_size 附近，带有可选上下文重叠行数
        """
        chunks = []
        if not text.strip():
            return chunks

        effective_chunk_size = max(200, min(2000, int(chunk_size or MAX_RAG_CHUNK_CHARS)))
        effective_overlap = max(0, min(6, int(overlap_lines)))

        # 检查是否包含 Markdown 标题；超长单行（如无换行 JSON）强制切分为有界片段
        lines: list[str] = []
        for raw_line in text.split("\n"):
            if len(raw_line) <= effective_chunk_size:
                lines.append(raw_line)
            else:
                for start in range(0, len(raw_line), effective_chunk_size):
                    lines.append(raw_line[start : start + effective_chunk_size])

        current_header = doc_title
        current_chunk_lines: list[str] = []
        current_chunk_len = 0

        for line in lines:
            header_match = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
            if header_match:
                # 遇到新标题且已有内容，结算上一块
                if current_chunk_lines:
                    chunk_text = "\n".join(current_chunk_lines).strip()
                    if chunk_text:
                        chunks.append({
                            "title": current_header,
                            "content": chunk_text
                        })
                    current_chunk_lines = []
                    current_chunk_len = 0
                current_header = header_match.group(2).strip()

            current_chunk_lines.append(line)
            current_chunk_len += len(line) + 1

            # 超过阈值切割一块；超长强制行切片不做重复叠加
            if current_chunk_len >= effective_chunk_size:
                chunk_text = "\n".join(current_chunk_lines).strip()
                if chunk_text:
                    chunks.append({
                        "title": current_header,
                        "content": chunk_text
                    })
                if len(line) >= effective_chunk_size or effective_overlap == 0:
                    current_chunk_lines = []
                    current_chunk_len = 0
                else:
                    overlap = (
                        current_chunk_lines[-effective_overlap:]
                        if len(current_chunk_lines) >= effective_overlap
                        else list(current_chunk_lines)
                    )
                    current_chunk_lines = list(overlap)
                    current_chunk_len = sum(len(l) + 1 for l in overlap)

        if current_chunk_lines:
            chunk_text = "\n".join(current_chunk_lines).strip()
            if chunk_text:
                chunks.append({
                    "title": current_header,
                    "content": chunk_text
                })

        return chunks

    def add_document(
        self,
        bot_id: str,
        filename: str,
        content: bytes,
        tags: Optional[List[str]] = None,
        *,
        folder_path: str = "",
        source_type: str = "upload",
        source_url: str = "",
        chunk_size_override: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        上传并挂载新知识库文件：解析文本 -> 智能切片 -> 计算词频与 Token -> 写入本地索引
        """
        from .shared_kb import normalize_folder_path

        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        safe_filename = os.path.basename(filename)
        norm_folder = normalize_folder_path(folder_path) if str(folder_path or "").strip() else ""

        # Parse before taking the cross-process write lock.  The lock only
        # covers the read/modify/write transaction, so a slow PDF parser does
        # not block unrelated readers for the whole extraction lifetime.
        text = self.extract_text_from_bytes(safe_filename, content)
        if len(text) > MAX_RAG_TEXT_CHARS:
            raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
        raw_chunks = (
            self.chunk_text(text, safe_filename, chunk_size=chunk_size_override)
            if chunk_size_override
            else self.chunk_text(text, safe_filename)
        )
        if len(raw_chunks) > MAX_RAG_CHUNKS:
            raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")

        doc_id = f"doc_{uuid.uuid4().hex}"
        ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "txt"
        chunks_data = []
        for idx, rc in enumerate(raw_chunks):
            chunk_id = f"{doc_id}_c{idx}"
            c_text = rc["content"]
            tokens = tokenize(f"{rc['title']} {c_text}")
            chunks_data.append({
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "doc_name": safe_filename,
                "index": idx,
                "title": rc["title"],
                "content": c_text,
                "tokens": tokens,
                "token_count": len(tokens),
                "enabled": True,
            })

        stored_name = f"{doc_id}_{safe_filename}"
        vector_indexed, embedding_model = self._attach_embeddings(chunks_data)
        doc_meta = {
            "id": doc_id,
            "name": safe_filename,
            "stored_name": stored_name,
            "file_type": ext,
            "folder_path": norm_folder,
            "source_type": str(source_type or "upload"),
            "source_url": str(source_url or ""),
            "size": len(content),
            "size_formatted": format_file_size(len(content)),
            "chunks_count": len(chunks_data),
            "enabled": True,
            "status": "ENABLED",
            "index_status": "ready",
            "vector_indexed": vector_indexed,
            "embedding_model": embedding_model,
            "error_message": "",
            "tags": tags or ["运维手册", "业务规范"],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "preview": text[:200].strip()
        }

        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                raise PermissionError("当前认证范围无权访问该智能体的知识库")
            scope = self._metadata_scope(bot_id)
            existing_docs = self.metadata_store.list_rag_documents(bot_id, **scope)
            if len(existing_docs) >= MAX_RAG_DOCS_PER_SCOPE:
                raise ValueError(f"当前知识库文档数量已达到上限 ({MAX_RAG_DOCS_PER_SCOPE})")
            existing_bytes = sum(int(d.get("size", 0) or 0) for d in existing_docs)
            if existing_bytes + len(content) > MAX_RAG_BYTES_PER_SCOPE:
                raise ValueError(
                    f"当前知识库存储空间超过上限 ({MAX_RAG_BYTES_PER_SCOPE // (1024 * 1024)} MiB)"
                )
            self._get_kb_dir(bot_id)
            stored_path = self._safe_document_file_path(bot_id, stored_name)
            if stored_path is None:
                raise ValueError("知识库文件名不安全")
            temp_path = f"{stored_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, stored_path)
                blob_uri = self._document_blob_uri(bot_id, stored_name)
                blob_store = self._shared_blob_store()
                if blob_store.enabled:
                    blob_store.put_bytes(blob_uri, content)
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=doc_meta,
                    chunks=chunks_data,
                    blob_uri=blob_uri,
                    **self._metadata_scope(bot_id),
                )
            except Exception:
                # The SQLite adapter rolls back its own transaction.  Keep
                # the outer operation safe for fault-injected/custom
                # adapters too: a failure after a commit must not leave a
                # document row whose Blob has already been removed.
                with suppress(Exception):
                    self.metadata_store.delete_rag_document(
                        bot_id,
                        doc_id,
                        **self._metadata_scope(bot_id),
                    )
                with suppress(OSError):
                    os.remove(temp_path)
                with suppress(OSError):
                    os.remove(stored_path)
                raise

            return doc_meta

    def _submit_index_worker(self, bot_id: str, doc_id: str) -> Future[Any]:
        ctx = contextvars.copy_context()
        fut = self._index_executor.submit(ctx.run, self._index_document_worker, bot_id, doc_id)
        with self._futures_lock:
            self._pending_futures[doc_id] = fut

        def _cleanup(done_fut: Future[Any]) -> None:
            with self._futures_lock:
                if self._pending_futures.get(doc_id) is done_fut:
                    self._pending_futures.pop(doc_id, None)

        fut.add_done_callback(_cleanup)
        return fut

    def _shared_blob_store(self):
        from core.blob_store import SharedBlobStore

        meta_path = getattr(getattr(self, "metadata_store", None), "path", None)
        return SharedBlobStore(meta_path if isinstance(meta_path, str) else None)

    def enqueue_document(
        self,
        bot_id: str,
        filename: str,
        content: bytes,
        tags: Optional[List[str]] = None,
        *,
        folder_path: str = "",
        source_type: str = "upload",
        source_url: str = "",
    ) -> Dict[str, Any]:
        """落盘原文件并以 INDEXING 状态入库，立即返回并交由后台线程执行解析与切片。"""
        from .shared_kb import normalize_folder_path

        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        safe_filename = os.path.basename(filename)
        norm_folder = normalize_folder_path(folder_path) if str(folder_path or "").strip() else ""
        doc_id = f"doc_{uuid.uuid4().hex}"
        ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "txt"
        stored_name = f"{doc_id}_{safe_filename}"
        doc_meta = {
            "id": doc_id,
            "name": safe_filename,
            "stored_name": stored_name,
            "file_type": ext,
            "folder_path": norm_folder,
            "source_type": str(source_type or "upload"),
            "source_url": str(source_url or ""),
            "size": len(content),
            "size_formatted": format_file_size(len(content)),
            "chunks_count": 0,
            "enabled": False,
            "status": "INDEXING",
            "index_status": "indexing",
            "error_message": "",
            "tags": tags or ["运维手册", "业务规范"],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "preview": "",
        }

        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                raise PermissionError("当前认证范围无权访问该智能体的知识库")
            scope = self._metadata_scope(bot_id)
            existing_docs = self.metadata_store.list_rag_documents(bot_id, **scope)
            if len(existing_docs) >= MAX_RAG_DOCS_PER_SCOPE:
                raise ValueError(f"当前知识库文档数量已达到上限 ({MAX_RAG_DOCS_PER_SCOPE})")
            existing_bytes = sum(int(d.get("size", 0) or 0) for d in existing_docs)
            if existing_bytes + len(content) > MAX_RAG_BYTES_PER_SCOPE:
                raise ValueError(
                    f"当前知识库存储空间超过上限 ({MAX_RAG_BYTES_PER_SCOPE // (1024 * 1024)} MiB)"
                )
            self._get_kb_dir(bot_id)
            stored_path = self._safe_document_file_path(bot_id, stored_name)
            if stored_path is None:
                raise ValueError("知识库文件名不安全")
            temp_path = f"{stored_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temp_path, 0o600)
                os.replace(temp_path, stored_path)
                blob_uri = self._document_blob_uri(bot_id, stored_name)
                blob_store = self._shared_blob_store()
                if blob_store.enabled:
                    blob_store.put_bytes(blob_uri, content)
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=doc_meta,
                    chunks=[],
                    blob_uri=blob_uri,
                    **scope,
                )
            except Exception:
                with suppress(Exception):
                    self.metadata_store.delete_rag_document(bot_id, doc_id, **scope)
                with suppress(OSError):
                    os.remove(temp_path)
                with suppress(OSError):
                    os.remove(stored_path)
                raise

        self._submit_index_worker(bot_id, doc_id)
        return doc_meta

    def _index_document_worker(self, bot_id: str, doc_id: str) -> None:
        doc = self.get_document(bot_id, doc_id)
        if doc is None:
            return
        safe_filename = str(doc.get("name") or doc_id)
        stored_name = str(doc.get("stored_name") or "")
        stored_path = self._safe_document_file_path(bot_id, stored_name)
        blob_store = self._shared_blob_store()
        if stored_path and not os.path.lexists(stored_path) and blob_store.enabled:
            blob_uri = str(doc.get("blob_uri") or self._document_blob_uri(bot_id, stored_name))
            blob_store.hydrate_to_path(blob_uri, stored_path)

        try:
            if not stored_path or not os.path.isfile(stored_path):
                raise FileNotFoundError("原始文档文件不存在，无法完成索引")
            with open(stored_path, "rb") as stream:
                content = stream.read()
            text = self.extract_text_from_bytes(safe_filename, content)
            if len(text) > MAX_RAG_TEXT_CHARS:
                raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
            raw_chunks = self.chunk_text(text, safe_filename)
            if len(raw_chunks) > MAX_RAG_CHUNKS:
                raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")

            chunks_data = []
            for idx, rc in enumerate(raw_chunks):
                chunk_id = f"{doc_id}_c{idx}"
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunks_data.append({
                    "chunk_id": chunk_id,
                    "doc_id": doc_id,
                    "doc_name": safe_filename,
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "tokens": tokens,
                    "token_count": len(tokens),
                })

            vector_indexed, embedding_model = self._attach_embeddings(chunks_data)

            with self._storage_lock(bot_id):
                if not self._bot_scope_matches_runtime(bot_id):
                    return
                scope = self._metadata_scope(bot_id)
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    # User deleted the document while indexing; never resurrect it.
                    return
                updated_meta = {
                    **latest,
                    "chunks_count": len(chunks_data),
                    "enabled": True,
                    "status": "ENABLED",
                    "index_status": "ready",
                    "vector_indexed": vector_indexed,
                    "embedding_model": embedding_model,
                    "error_message": "",
                    "preview": text[:200].strip(),
                }
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=updated_meta,
                    chunks=chunks_data,
                    blob_uri=self._document_blob_uri(bot_id, stored_name),
                    **scope,
                )
        except Exception as exc:
            with self._storage_lock(bot_id):
                if not self._bot_scope_matches_runtime(bot_id):
                    return
                scope = self._metadata_scope(bot_id)
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    return
                failed_meta = {
                    **latest,
                    "chunks_count": 0,
                    "enabled": False,
                    "status": "FAILED",
                    "index_status": "failed",
                    "error_message": str(exc)[:500],
                }
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=failed_meta,
                    chunks=[],
                    blob_uri=self._document_blob_uri(bot_id, stored_name) if stored_name else None,
                    **scope,
                )

    def retry_document(self, bot_id: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """重试失败文档的后台解析与切片索引。"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return None
            scope = self._metadata_scope(bot_id)
            doc = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
            if doc is None:
                return None
            if doc.get("index_status") == "indexing":
                return doc
            stored_name = str(doc.get("stored_name") or "")
            stored_path = self._safe_document_file_path(bot_id, stored_name)
            blob_store = self._shared_blob_store()
            if stored_path and not os.path.lexists(stored_path) and blob_store.enabled:
                blob_uri = str(doc.get("blob_uri") or self._document_blob_uri(bot_id, stored_name))
                blob_store.hydrate_to_path(blob_uri, stored_path)
            if not stored_path or not os.path.isfile(stored_path):
                raise ValueError("原始文档文件已缺失，请重新上传")
            retrying_meta = {
                **doc,
                "chunks_count": 0,
                "enabled": False,
                "status": "INDEXING",
                "index_status": "indexing",
                "error_message": "",
            }
            self.metadata_store.replace_rag_document(
                bot_id=bot_id,
                document=retrying_meta,
                chunks=[],
                blob_uri=self._document_blob_uri(bot_id, stored_name),
                **scope,
            )

        self._submit_index_worker(bot_id, doc_id)
        return retrying_meta

    def wait_for_indexing(self, doc_id: str | None = None, timeout: float = 10.0) -> None:
        """Wait for one or all queued async RAG indexing jobs (used in tests)."""
        with self._futures_lock:
            if doc_id is not None:
                fut = self._pending_futures.get(doc_id)
                targets = [fut] if fut is not None else []
            else:
                targets = list(self._pending_futures.values())
        for fut in targets:
            fut.result(timeout=timeout)

    def toggle_document(self, bot_id: str, doc_id: str, enabled: Optional[bool] = None) -> bool:
        """启用或禁用某篇文档参与 RAG 语义检索"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return False
            scope = self._metadata_scope(bot_id)
            return self.metadata_store.toggle_rag_document(
                bot_id,
                doc_id,
                enabled,
                **scope,
            )

    def delete_document(self, bot_id: str, doc_id: str) -> bool:
        """删除挂载的文档及其索引切片"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return False
            scope = self._metadata_scope(bot_id)
            target = self.metadata_store.delete_rag_document(
                bot_id,
                doc_id,
                **scope,
            )
            if not target:
                return False

            self._get_kb_dir(bot_id)
            stored_name = target.get("stored_name")
            fpath = self._safe_document_file_path(bot_id, stored_name)
            if fpath and os.path.isfile(fpath):
                with suppress(OSError):
                    os.remove(fpath)
            blob_store = self._shared_blob_store()
            if blob_store.enabled:
                blob_uri = str(target.get("blob_uri") or (self._document_blob_uri(bot_id, stored_name) if stored_name else ""))
                if blob_uri:
                    with suppress(Exception):
                        blob_store.delete_blob(blob_uri)

            return True

    def delete_documents_batch(self, bot_id: str, doc_ids: List[str]) -> Dict[str, Any]:
        """批量删除挂载的知识库文档、索引切片与磁盘原文件。"""
        requested = list(dict.fromkeys(str(item).strip() for item in doc_ids if str(item).strip()))
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return {"deleted_ids": [], "deleted_count": 0, "not_found_ids": requested}
            scope = self._metadata_scope(bot_id)
            deleted_docs = self.metadata_store.batch_delete_rag_documents(
                bot_id,
                requested,
                **scope,
            )
            deleted_ids = [str(item.get("id")) for item in deleted_docs if item.get("id")]
            deleted_set = set(deleted_ids)
            not_found = [item for item in requested if item not in deleted_set]

            self._get_kb_dir(bot_id)
            blob_store = self._shared_blob_store()
            for item in deleted_docs:
                stored_name = item.get("stored_name")
                fpath = self._safe_document_file_path(bot_id, stored_name)
                if fpath and os.path.isfile(fpath):
                    with suppress(OSError):
                        os.remove(fpath)
                if blob_store.enabled:
                    blob_uri = str(item.get("blob_uri") or (self._document_blob_uri(bot_id, stored_name) if stored_name else ""))
                    if blob_uri:
                        with suppress(Exception):
                            blob_store.delete_blob(blob_uri)

            return {
                "deleted_ids": deleted_ids,
                "deleted_count": len(deleted_ids),
                "not_found_ids": not_found,
            }

    def get_folder_tree(self, bot_id: str) -> Dict[str, Any]:
        """聚合私有知识库文档的虚拟目录树。"""
        from .shared_kb import build_folder_tree

        return build_folder_tree(self.list_documents(bot_id))

    def rename_folder(self, bot_id: str, old_path: str, new_path: str) -> int:
        """重命名或合并虚拟文件夹（同时更新子目录路径）。"""
        from .shared_kb import normalize_folder_path

        old_norm = normalize_folder_path(old_path)
        if not old_norm:
            raise ValueError("原文件夹路径不能为空")
        new_norm = normalize_folder_path(new_path)
        if not new_norm:
            raise ValueError("新文件夹路径不能为空")
        if new_norm == old_norm:
            return 0
        if new_norm.startswith(old_norm + "/"):
            raise ValueError("不能将文件夹移动到其自身子目录下")

        updated = 0
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return 0
            scope = self._metadata_scope(bot_id)
            docs = self.metadata_store.list_rag_documents(bot_id, **scope)
            all_chunks = self.metadata_store.list_rag_chunks(bot_id, enabled_only=False, **scope)
            chunks_by_doc: Dict[str, List[Dict[str, Any]]] = {}
            for chk in all_chunks:
                chunks_by_doc.setdefault(str(chk.get("doc_id") or ""), []).append(chk)
            for doc in docs:
                cur_raw = str(doc.get("folder_path") or "").strip()
                cur = normalize_folder_path(cur_raw) if cur_raw else ""
                if cur == old_norm:
                    target_fp = new_norm
                elif cur.startswith(old_norm + "/"):
                    target_fp = new_norm + cur[len(old_norm):]
                else:
                    continue
                new_doc = dict(doc)
                new_doc["folder_path"] = target_fp
                new_doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=new_doc,
                    chunks=chunks_by_doc.get(str(doc.get("id") or ""), []),
                    blob_uri=doc.get("blob_uri") or self._document_blob_uri(bot_id, str(doc.get("stored_name") or "")),
                    **scope,
                )
                updated += 1
        return updated

    def move_documents_folder(
        self,
        bot_id: str,
        doc_ids: List[str],
        folder_path: str,
    ) -> int:
        """批量移动文档到指定虚拟文件夹（传空字符串移回根目录）。"""
        from .shared_kb import normalize_folder_path

        target_fp = normalize_folder_path(folder_path) if str(folder_path or "").strip() else ""
        wanted = {str(item).strip() for item in doc_ids if str(item).strip()}
        if not wanted:
            return 0
        updated = 0
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return 0
            scope = self._metadata_scope(bot_id)
            docs = self.metadata_store.list_rag_documents(bot_id, **scope)
            all_chunks = self.metadata_store.list_rag_chunks(bot_id, enabled_only=False, **scope)
            chunks_by_doc: Dict[str, List[Dict[str, Any]]] = {}
            for chk in all_chunks:
                chunks_by_doc.setdefault(str(chk.get("doc_id") or ""), []).append(chk)
            for doc in docs:
                if str(doc.get("id") or "") not in wanted:
                    continue
                new_doc = dict(doc)
                new_doc["folder_path"] = target_fp
                new_doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=new_doc,
                    chunks=chunks_by_doc.get(str(doc.get("id") or ""), []),
                    blob_uri=doc.get("blob_uri") or self._document_blob_uri(bot_id, str(doc.get("stored_name") or "")),
                    **scope,
                )
                updated += 1
        return updated

    def batch_toggle_documents(
        self,
        bot_id: str,
        doc_ids: List[str],
        enabled: bool,
    ) -> int:
        """批量启用或停用文档。"""
        wanted = list(dict.fromkeys(str(item).strip() for item in doc_ids if str(item).strip()))
        updated = 0
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return 0
            scope = self._metadata_scope(bot_id)
            for doc_id in wanted:
                with suppress(ValueError):
                    if self.metadata_store.toggle_rag_document(bot_id, doc_id, bool(enabled), **scope):
                        updated += 1
        return updated

    def get_document_detail(self, bot_id: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """获取文档详情、原文内容与切片列表（对齐 SharedKbDocDetail 结构）。"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return None
            scope = self._metadata_scope(bot_id)
            doc = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
            if not doc:
                return None
            all_chunks = self.metadata_store.list_rag_chunks(bot_id, enabled_only=False, **scope)
            doc_chunks = [
                c for c in all_chunks if str(c.get("doc_id") or "") == str(doc_id)
            ]
            doc_chunks.sort(key=lambda c: int(c.get("index", 0) or 0))
            formatted_chunks = [
                {
                    "chunk_index": int(c.get("index", idx) or idx),
                    "chunk_id": str(c.get("chunk_id") or f"{doc_id}_c{idx}"),
                    "title": str(c.get("title") or doc.get("name") or ""),
                    "content": str(c.get("content") or ""),
                    "enabled": c.get("enabled") is not False,
                    "token_count": int(c.get("token_count") or 0),
                    "vector_indexed": bool(c.get("embedding_b64")),
                }
                for idx, c in enumerate(doc_chunks)
            ]
            ext = str(doc.get("file_type") or "").lower()
            source_type = str(doc.get("source_type") or "upload")
            editable = source_type in {"manual", "faq"} or ext in {"md", "txt", "log", "yaml", "yml", "json", "csv", "tsv", "ini"}
            raw_content = ""
            stored_name = str(doc.get("stored_name") or "")
            if stored_name:
                self._get_kb_dir(bot_id)
                fpath = self._safe_document_file_path(bot_id, stored_name)
                if fpath and os.path.isfile(fpath):
                    with suppress(OSError):
                        with open(fpath, "rb") as fp:
                            raw_bytes = fp.read(MAX_RAG_TEXT_CHARS * 4)
                        if editable:
                            raw_content = raw_bytes.decode("utf-8", errors="replace")[:MAX_RAG_TEXT_CHARS]
                        else:
                            raw_content = self.extract_text_from_bytes(str(doc.get("name") or "doc.txt"), raw_bytes)[:MAX_RAG_TEXT_CHARS]
            if not raw_content and formatted_chunks:
                raw_content = "\n\n".join(c["content"] for c in formatted_chunks)
            return {
                "doc": doc,
                "content": raw_content,
                "editable": editable,
                "chunks": formatted_chunks,
            }

    def create_manual_document(
        self,
        bot_id: str,
        title: str,
        content: str,
        *,
        tags: Optional[List[str]] = None,
        folder_path: str = "",
    ) -> Dict[str, Any]:
        """在线创建手工 Markdown 文档。"""
        from .shared_kb import _safe_md_filename

        clean_title = str(title or "").strip()
        clean_content = str(content or "").strip()
        if not clean_title:
            raise ValueError("文档标题不能为空")
        if not clean_content:
            raise ValueError("文档内容不能为空")
        return self.add_document(
            bot_id,
            _safe_md_filename(clean_title, fallback="document"),
            clean_content.encode("utf-8"),
            tags=tags or ["在线文档"],
            folder_path=folder_path,
            source_type="manual",
        )

    def update_manual_document(
        self,
        bot_id: str,
        doc_id: str,
        *,
        title: Optional[str] = None,
        content: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """编辑文档内容或标题并重新切片建索引。"""
        from .shared_kb import _safe_md_filename

        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return None
            scope = self._metadata_scope(bot_id)
            doc = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
            if not doc:
                return None
            new_name = str(doc.get("name") or "document.md")
            if title is not None and str(title).strip():
                ext = str(doc.get("file_type") or "md").lower()
                if ext in {"md", "markdown"}:
                    new_name = _safe_md_filename(str(title).strip(), fallback="document")
                else:
                    new_name = os.path.basename(str(title).strip()) or new_name
            stored_name = str(doc.get("stored_name") or "")
            self._get_kb_dir(bot_id)
            fpath = self._safe_document_file_path(bot_id, stored_name) if stored_name else None
            if content is None:
                if fpath and os.path.isfile(fpath):
                    with open(fpath, "rb") as fp:
                        new_bytes = fp.read()
                    text = new_bytes.decode("utf-8", errors="replace")
                else:
                    raise ValueError("未找到原文件内容，请提供 content")
            else:
                text = str(content)
                if not text.strip():
                    raise ValueError("文档内容不能为空")
                new_bytes = text.encode("utf-8")
            if len(text) > MAX_RAG_TEXT_CHARS:
                raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
            raw_chunks = self.chunk_text(text, new_name)
            if len(raw_chunks) > MAX_RAG_CHUNKS:
                raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")
            chunks_data: List[Dict[str, Any]] = []
            for idx, rc in enumerate(raw_chunks):
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunks_data.append({
                    "chunk_id": f"{doc_id}_c{idx}",
                    "doc_id": doc_id,
                    "doc_name": new_name,
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "tokens": tokens,
                    "token_count": len(tokens),
                    "enabled": True,
                })
            vector_indexed, embedding_model = self._attach_embeddings(chunks_data)
            if fpath:
                temp_path = f"{fpath}.{os.getpid()}.{threading.get_ident()}.tmp"
                fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(new_bytes)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temp_path, fpath)
                blob_store = self._shared_blob_store()
                if blob_store.enabled:
                    blob_store.put_bytes(self._document_blob_uri(bot_id, stored_name), new_bytes)
            new_doc = dict(doc)
            new_doc["name"] = new_name
            if tags is not None:
                new_doc["tags"] = [str(t).strip()[:32] for t in tags if str(t).strip()][:16]
            new_doc["size"] = len(new_bytes)
            new_doc["size_formatted"] = format_file_size(len(new_bytes))
            new_doc["chunks_count"] = len(chunks_data)
            new_doc["vector_indexed"] = vector_indexed
            new_doc["embedding_model"] = embedding_model
            new_doc["preview"] = text[:200].strip()
            new_doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            new_doc["version"] = int(doc.get("version") or 1) + 1
            self.metadata_store.replace_rag_document(
                bot_id=bot_id,
                document=new_doc,
                chunks=chunks_data,
                blob_uri=doc.get("blob_uri") or self._document_blob_uri(bot_id, stored_name),
                **scope,
            )
            return new_doc

    def add_faq_entries(
        self,
        bot_id: str,
        entries: List[Dict[str, Any]],
        *,
        folder_path: str = "",
    ) -> List[Dict[str, Any]]:
        """批量导入 FAQ 问答对到智能体私有知识库。"""
        from .shared_kb import _safe_md_filename

        if not entries:
            raise ValueError("FAQ 条目不能为空")
        if len(entries) > 100:
            raise ValueError("单次最多导入 100 条 FAQ")
        created: List[Dict[str, Any]] = []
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
                bot_id,
                _safe_md_filename(q, fallback="faq"),
                "\n".join(lines).encode("utf-8"),
                tags=clean_tags,
                folder_path=folder_path,
                source_type="faq",
                chunk_size_override=2000,
            )
            created.append(doc)
        return created

    def update_chunk(
        self,
        bot_id: str,
        doc_id: str,
        chunk_index: int,
        *,
        title: Optional[str] = None,
        content: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """更新单个切片的标题、内容或启用状态。"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return None
            scope = self._metadata_scope(bot_id)
            doc = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
            if not doc:
                return None
            all_chunks = self.metadata_store.list_rag_chunks(bot_id, enabled_only=False, **scope)
            doc_chunks = [dict(c) for c in all_chunks if str(c.get("doc_id") or "") == str(doc_id)]
            target = next((c for c in doc_chunks if int(c.get("index", -1)) == int(chunk_index)), None)
            if target is None:
                return None
            content_changed = False
            if title is not None:
                target["title"] = str(title).strip() or str(doc.get("name") or "")
                content_changed = True
            if content is not None:
                cleaned = str(content).strip()
                if not cleaned:
                    raise ValueError("切片内容不能为空")
                target["content"] = cleaned
                content_changed = True
            if enabled is not None:
                target["enabled"] = bool(enabled)
            if content_changed:
                tokens = tokenize(f"{target.get('title', '')} {target.get('content', '')}")
                target["tokens"] = tokens
                target["token_count"] = len(tokens)
                self._attach_embeddings([target])
            self.metadata_store.replace_rag_document(
                bot_id=bot_id,
                document=doc,
                chunks=doc_chunks,
                blob_uri=doc.get("blob_uri") or self._document_blob_uri(bot_id, str(doc.get("stored_name") or "")),
                **scope,
            )
            return {
                "chunk_index": int(target.get("index", chunk_index)),
                "chunk_id": str(target.get("chunk_id") or f"{doc_id}_c{chunk_index}"),
                "title": str(target.get("title") or ""),
                "content": str(target.get("content") or ""),
                "enabled": target.get("enabled") is not False,
                "token_count": int(target.get("token_count") or 0),
                "vector_indexed": bool(target.get("embedding_b64")),
            }

    def reparse_document(self, bot_id: str, doc_id: str) -> Optional[Dict[str, Any]]:
        """从已保存的原文件重新解析、切片并更新索引。"""
        with self._storage_lock(bot_id):
            if not self._bot_scope_matches_runtime(bot_id):
                return None
            scope = self._metadata_scope(bot_id)
            doc = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
            if not doc:
                return None
            stored_name = str(doc.get("stored_name") or "")
            self._get_kb_dir(bot_id)
            fpath = self._safe_document_file_path(bot_id, stored_name) if stored_name else None
            if not fpath or not os.path.isfile(fpath):
                raise ValueError("未找到原始文件，无法重新解析")
            with open(fpath, "rb") as fp:
                raw_bytes = fp.read()
            text = self.extract_text_from_bytes(str(doc.get("name") or "doc.txt"), raw_bytes)
            if len(text) > MAX_RAG_TEXT_CHARS:
                raise ValueError(f"知识库文本超过 {MAX_RAG_TEXT_CHARS:,} 字符限制")
            raw_chunks = self.chunk_text(text, str(doc.get("name") or "doc.txt"))
            if len(raw_chunks) > MAX_RAG_CHUNKS:
                raise ValueError(f"知识库切片超过 {MAX_RAG_CHUNKS:,} 块限制")
            chunks_data: List[Dict[str, Any]] = []
            for idx, rc in enumerate(raw_chunks):
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunks_data.append({
                    "chunk_id": f"{doc_id}_c{idx}",
                    "doc_id": doc_id,
                    "doc_name": str(doc.get("name") or "doc.txt"),
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "tokens": tokens,
                    "token_count": len(tokens),
                    "enabled": True,
                })
            vector_indexed, embedding_model = self._attach_embeddings(chunks_data)
            new_doc = dict(doc)
            new_doc["chunks_count"] = len(chunks_data)
            new_doc["vector_indexed"] = vector_indexed
            new_doc["embedding_model"] = embedding_model
            new_doc["index_status"] = "ready"
            new_doc["status"] = "ENABLED" if doc.get("enabled", True) else "DISABLED"
            new_doc["error_message"] = ""
            new_doc["preview"] = text[:200].strip()
            new_doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            new_doc["version"] = int(doc.get("version") or 1) + 1
            self.metadata_store.replace_rag_document(
                bot_id=bot_id,
                document=new_doc,
                chunks=chunks_data,
                blob_uri=doc.get("blob_uri") or self._document_blob_uri(bot_id, stored_name),
                **scope,
            )
            return new_doc

    def search(
        self,
        bot_id: str,
        query: str,
        top_k: int = 4,
        min_score: float = 0.05,
        *,
        include_shared: bool = True,
        shared_kb_ids: Optional[List[str]] = None,
        include_private: bool = True,
    ) -> List[Dict[str, Any]]:
        query = str(query or "").strip()
        if len(query) > MAX_RAG_QUERY_CHARS:
            raise ValueError(
                f"知识库检索问题不能超过 {MAX_RAG_QUERY_CHARS} 个字符"
            )
        if not self._bot_scope_matches_runtime(bot_id):
            return []
        return self._search_unlocked(
            bot_id,
            query,
            top_k=top_k,
            min_score=min_score,
            include_shared=include_shared,
            shared_kb_ids=shared_kb_ids,
            include_private=include_private,
        )

    def reindex_embeddings(self, bot_id: str) -> Dict[str, Any]:
        """为当前智能体已就绪文档补建或重建向量索引。"""
        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        emb_cfg, _ = self._resolve_rag_configs()
        if not (emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url")):
            raise ValueError("尚未启用或配置 Embedding 向量模型，请先在「系统配置 → 模型配置」中开启")
        target_model = str(emb_cfg["model_name"])
        scope = self._metadata_scope(bot_id)
        docs = self.metadata_store.list_rag_documents(bot_id, **scope)
        all_chunks = self.metadata_store.list_rag_chunks(bot_id, enabled_only=False, **scope)
        chunks_by_doc: dict[str, list[dict[str, Any]]] = {}
        for chk in all_chunks:
            chunks_by_doc.setdefault(str(chk.get("doc_id") or ""), []).append(chk)

        updated_docs = 0
        embedded_chunks = 0
        skipped_docs = 0

        for doc in docs:
            doc_id = str(doc.get("id") or "")
            if doc.get("index_status") not in {None, "", "ready"}:
                skipped_docs += 1
                continue
            doc_chunks = chunks_by_doc.get(doc_id) or []
            if not doc_chunks:
                skipped_docs += 1
                continue
            if all(
                c.get("embedding_model") == target_model and c.get("embedding_b64")
                for c in doc_chunks
            ):
                skipped_docs += 1
                continue

            texts = [f"{c.get('title', '')}\n{c.get('content', '')}".strip() for c in doc_chunks]
            vectors = embed_texts(
                texts,
                model_name=target_model,
                base_url=str(emb_cfg["base_url"]),
                api_key=str(emb_cfg.get("api_key") or ""),
                db_path=self.database_path,
                http_client=self._http_client,
            )
            rebuilt_chunks: list[dict[str, Any]] = []
            for idx, (chunk, vec) in enumerate(zip(doc_chunks, vectors)):
                b64, dim = encode_vector_b64(vec)
                rebuilt = dict(chunk)
                rebuilt.setdefault("index", idx)
                rebuilt["embedding_b64"] = b64
                rebuilt["embedding_model"] = target_model
                rebuilt["embedding_dim"] = dim
                rebuilt_chunks.append(rebuilt)

            with self._storage_lock(bot_id):
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    continue
                stored_name = str(latest.get("stored_name") or "")
                updated_meta = {
                    **latest,
                    "vector_indexed": True,
                    "embedding_model": target_model,
                }
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=updated_meta,
                    chunks=rebuilt_chunks,
                    blob_uri=self._document_blob_uri(bot_id, stored_name) if stored_name else None,
                    **scope,
                )
            updated_docs += 1
            embedded_chunks += len(rebuilt_chunks)

        return {
            "updated_docs": updated_docs,
            "embedded_chunks": embedded_chunks,
            "skipped_docs": skipped_docs,
            "model": target_model,
        }

    def _search_unlocked(
        self,
        bot_id: str,
        query: str,
        top_k: int = 4,
        min_score: float = 0.05,
        *,
        include_shared: bool = True,
        shared_kb_ids: Optional[List[str]] = None,
        include_private: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        双层混合检索（本助手私有轻量库 + 已挂载/会话动态选定的共享知识库池）：
        - 仅对已启用的文档切片进行评分
        - 向量或重排未启用/异常时自动无感降级为 BM25
        - 返回带来源标识（私有库 / 共享库名称）的引用句柄结果
        """
        if not self._bot_scope_matches_runtime(bot_id):
            return []
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        scope = self._metadata_scope(bot_id)
        combined: list[dict[str, Any]] = []
        if include_private:
            private_chunks = self.metadata_store.list_rag_chunks(
                bot_id,
                enabled_only=True,
                **scope,
            )
            for chk in private_chunks:
                if chk.get("enabled") is False:
                    continue
                copy = dict(chk)
                copy.setdefault("kb_scope", "private")
                copy.setdefault("kb_name", "私有知识库")
                combined.append(copy)

        if include_shared:
            try:
                from .shared_kb import SharedKnowledgeService

                shared_svc = SharedKnowledgeService(self)
                if shared_kb_ids is None:
                    linked_ids = shared_svc.list_bot_linked_kb_ids(
                        bot_id,
                        issuer=scope.get("issuer"),
                        tenant_id=scope.get("tenant_id"),
                        owner_subject=scope.get("owner_subject", ""),
                    )
                else:
                    valid_ids = {
                        str(kb["kb_id"])
                        for kb in shared_svc.list_kbs(
                            issuer=scope.get("issuer"),
                            tenant_id=scope.get("tenant_id"),
                        )
                    }
                    linked_ids = [kid for kid in shared_kb_ids if kid in valid_ids]
                if linked_ids:
                    combined.extend(
                        shared_svc.list_chunks_for_kbs(
                            linked_ids,
                            issuer=scope.get("issuer"),
                            tenant_id=scope.get("tenant_id"),
                        )
                    )
            except Exception as exc:
                logger.warning("Shared KB lookup failed for bot %s: %s", bot_id, exc)

        return self._score_chunks(combined, clean_query, top_k=top_k, min_score=min_score)

    def _score_chunks(
        self,
        active_chunks: list[dict[str, Any]],
        clean_query: str,
        *,
        top_k: int = 4,
        min_score: float = 0.05,
    ) -> List[Dict[str, Any]]:
        if not active_chunks or not (clean_query or "").strip():
            return []

        chunk_by_id: dict[str, dict[str, Any]] = {}
        for pos, c in enumerate(active_chunks):
            cid = str(c.get("chunk_id") or f"{c.get('doc_id', 'doc')}_c{c.get('index', pos)}")
            c_copy = dict(c)
            c_copy["chunk_id"] = cid
            chunk_by_id[cid] = c_copy

        # 1. BM25 词法打分
        bm25_scores: dict[str, float] = {}
        query_tokens = tokenize(clean_query)
        if query_tokens:
            N = len(chunk_by_id)
            total_len = sum(len(c.get("tokens", [])) for c in chunk_by_id.values())
            avgdl = total_len / N if N > 0 else 1.0
            unique_qt = set(query_tokens)
            df: Dict[str, int] = {}
            for c in chunk_by_id.values():
                chunk_tokens_set = set(c.get("tokens", []))
                for qt in unique_qt:
                    if qt in chunk_tokens_set:
                        df[qt] = df.get(qt, 0) + 1

            k1 = 1.5
            b = 0.75
            for cid, c in chunk_by_id.items():
                c_tokens = c.get("tokens", [])
                doc_len = len(c_tokens)
                score = 0.0
                token_freq: Dict[str, int] = {}
                for t in c_tokens:
                    token_freq[t] = token_freq.get(t, 0) + 1
                for qt in query_tokens:
                    n_qt = df.get(qt, 0)
                    if n_qt == 0:
                        continue
                    idf = math.log(1.0 + (N - n_qt + 0.5) / (n_qt + 0.5))
                    tf = token_freq.get(qt, 0)
                    if tf > 0:
                        score += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (doc_len / avgdl)))
                title = str(c.get("title") or "").lower()
                for qt in query_tokens:
                    if len(qt) >= 2 and qt in title:
                        score += 0.8
                if score >= min_score:
                    bm25_scores[cid] = score

        bm25_ranked = sorted(bm25_scores.items(), key=lambda x: x[1], reverse=True)

        # 2. Embedding 向量语义打分（未启用或调用异常时自动降级）
        emb_cfg, rerank_cfg = self._resolve_rag_configs()
        vector_scores: dict[str, float] = {}
        if emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"):
            target_model = str(emb_cfg["model_name"])
            vec_ids: list[str] = []
            vec_rows: list[np.ndarray] = []
            expected_dim: int | None = None
            for cid, c in chunk_by_id.items():
                if c.get("embedding_model") != target_model:
                    continue
                decoded = decode_vector_b64(str(c.get("embedding_b64") or ""), expected_dim=expected_dim)
                if decoded is None:
                    continue
                if expected_dim is None:
                    expected_dim = int(decoded.size)
                vec_ids.append(cid)
                vec_rows.append(decoded)
            if vec_rows:
                try:
                    q_vecs = embed_texts(
                        [clean_query],
                        model_name=target_model,
                        base_url=str(emb_cfg["base_url"]),
                        api_key=str(emb_cfg.get("api_key") or ""),
                        db_path=self.database_path,
                        http_client=self._http_client,
                    )
                    if q_vecs:
                        matrix = np.vstack(vec_rows)
                        sims = cosine_similarity_batch(q_vecs[0], matrix)
                        for cid, sim_val in zip(vec_ids, sims.tolist()):
                            if sim_val >= DEFAULT_VECTOR_MIN_SIMILARITY:
                                vector_scores[cid] = float(sim_val)
                except Exception as exc:
                    logger.warning("RAG vector search failed (falling back to BM25): %s", exc)

        vector_ranked = sorted(vector_scores.items(), key=lambda x: x[1], reverse=True)

        # 3. 混合融合（RRF）或纯 BM25
        pool_size = max(top_k * 4, 20)
        if vector_ranked:
            fused = rrf_fuse(bm25_ranked[:pool_size], vector_ranked[:pool_size])
            candidate_pairs = fused[:pool_size]
            retrieval_mode = "hybrid"
        else:
            candidate_pairs = bm25_ranked[:pool_size]
            retrieval_mode = "bm25"

        if not candidate_pairs:
            return []

        # 4. 可选 Reranker 精排
        rerank_scores: dict[str, float] = {}
        if (
            rerank_cfg.get("enabled")
            and rerank_cfg.get("model_name")
            and rerank_cfg.get("base_url")
            and len(candidate_pairs) > 1
        ):
            cand_ids = [cid for cid, _ in candidate_pairs]
            cand_texts = [
                f"{chunk_by_id[cid].get('title', '')}\n{chunk_by_id[cid].get('content', '')}".strip()
                for cid in cand_ids
            ]
            try:
                reranked = rerank_documents(
                    clean_query,
                    cand_texts,
                    model_name=str(rerank_cfg["model_name"]),
                    base_url=str(rerank_cfg["base_url"]),
                    api_key=str(rerank_cfg.get("api_key") or ""),
                    top_n=max(top_k, int(rerank_cfg.get("top_n", top_k) or top_k)),
                    db_path=self.database_path,
                    http_client=self._http_client,
                )
                if reranked:
                    new_pairs: list[tuple[str, float]] = []
                    for doc_idx, r_score in reranked:
                        cid = cand_ids[doc_idx]
                        rerank_scores[cid] = r_score
                        new_pairs.append((cid, r_score))
                    candidate_pairs = new_pairs
                    retrieval_mode = f"{retrieval_mode}+rerank"
            except Exception as exc:
                logger.warning("RAG rerank failed (keeping %s order): %s", retrieval_mode, exc)

        # 5. 组装带结构化引用句柄的返回结果
        results: list[Dict[str, Any]] = []
        for cid, final_score in candidate_pairs[:top_k]:
            c = chunk_by_id[cid]
            doc_name = str(c.get("doc_name") or "知识文档")
            chunk_index = int(c.get("index", c.get("chunk_index", 0)) or 0)
            kb_scope = str(c.get("kb_scope") or "private")
            kb_name = str(c.get("kb_name") or ("共享知识库" if kb_scope == "shared" else "私有知识库"))
            citation = (
                f"[共享库:{kb_name}/{doc_name}#{chunk_index}]"
                if kb_scope == "shared"
                else f"[{doc_name}#{chunk_index}]"
            )
            results.append({
                "chunk_id": cid,
                "doc_id": c.get("doc_id"),
                "doc_name": doc_name,
                "chunk_index": chunk_index,
                "kb_scope": kb_scope,
                "kb_id": c.get("kb_id"),
                "kb_name": kb_name,
                "citation": citation,
                "title": c.get("title"),
                "content": c.get("content"),
                "score": round(float(final_score), 4),
                "retrieval_mode": retrieval_mode,
                "bm25_score": round(bm25_scores[cid], 3) if cid in bm25_scores else None,
                "vector_score": round(vector_scores[cid], 4) if cid in vector_scores else None,
                "rerank_score": round(rerank_scores[cid], 4) if cid in rerank_scores else None,
            })
        return results

    def format_chunks_for_prompt(self, chunks: List[Dict[str, Any]]) -> str:
        """将检索到的切片格式化为规范的 Prompt 注入段落"""
        if not chunks:
            return ""
        lines = [
            "## 📚 企业私有知识库与运维手册实时召回参考 (Mounted Runbooks & KB)",
            "系统已从挂载的私有业务文档中检索到以下相关依据，引用时请在结论处标注对应来源角标（如 `[文档名#分段号]`）：",
            ""
        ]
        for idx, chk in enumerate(chunks, 1):
            doc_name = chk.get("doc_name", "知识文档")
            chunk_index = chk.get("chunk_index", 0)
            citation = chk.get("citation") or f"[{doc_name}#{chunk_index}]"
            title = chk.get("title", "相关章节")
            content = chk.get("content", "").strip()
            score = chk.get("score", 0)
            mode = chk.get("retrieval_mode") or "bm25"
            lines.append(f"### [参考 {idx}] {citation} - {title} (模式: {mode}, 相关度: {score})")
            lines.append(f"```text\n{content}\n```\n")

        return "\n".join(lines)


rag_manager = RagManager()
