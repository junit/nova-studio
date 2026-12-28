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
    clean_passage_for_rerank,
    cosine_similarity_batch,
    decode_vector_b64,
    embed_texts,
    encode_vector_b64,
    rerank_documents,
    resolve_rag_runtime_configs,
    resolve_rag_tuning_params,
    rrf_fuse,
    select_mmr,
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

def _env_int(name: str, default: int, *, min_val: int = 1, max_val: int = 100_000) -> int:
    raw = str(get_env(name) or "").strip()
    if not raw:
        return default
    try:
        return max(min_val, min(max_val, int(raw)))
    except ValueError:
        return default


MAX_RAG_TEXT_CHARS = 2_000_000
MAX_RAG_CHUNKS = 5_000
MAX_RAG_PDF_PAGES = MAX_PDF_PAGES
MAX_RAG_QUERY_CHARS = 4_096
MAX_RAG_DOCS_PER_SCOPE = _env_int("MAX_RAG_DOCS_PER_SCOPE", 500, min_val=10, max_val=50_000)
MAX_RAG_BYTES_PER_SCOPE = (
    _env_int("MAX_RAG_BYTES_PER_SCOPE_MB", 200, min_val=10, max_val=10_240) * 1024 * 1024
)
MAX_RAG_CHUNK_CHARS = 650
ASYNC_INDEX_THRESHOLD_BYTES = 512 * 1024
HEAVY_RAG_EXTENSIONS = frozenset(
    {"pdf", "docx", "xlsx", "pptx", "png", "jpg", "jpeg", "webp", "bmp", "gif"}
)

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_SINGLE_COL_TABLE_SEP_RE = re.compile(r"^\s*\|\s*:?-+:?\s*\|\s*$")
_RERANK_COMPOSITE_MODEL_WEIGHT = 0.65
_RERANK_COMPOSITE_BASE_WEIGHT = 0.35
_RERANK_PRIMARY_THRESHOLD = 0.25
_RERANK_DEGRADED_THRESHOLD = 0.15
_RERANK_FALLBACK_TOP1_MIN = 0.10
_FAQ_SCORE_BOOST = 1.15
_MMR_LAMBDA = 0.7
_SHORT_CHUNK_EXPAND_THRESHOLD = 350
_NEIGHBOR_EXPAND_MAX_CHARS = 900
_SECTION_EXPAND_MAX_CHARS = 1400
_FAQ_DIRECT_HIT_SCORE_THRESHOLD = 0.85


def _faq_exact_question_match(content: str, clean_query: str) -> bool:
    """Return True if an FAQ chunk's standard or similar question matches the query verbatim."""
    def _norm(val: str) -> str:
        s = _normalize_negative_q(val)
        return re.sub(r"[？?！!。.,，、；;：:~～…]+$", "", s)

    norm_q = _norm(clean_query)
    if not norm_q:
        return False
    in_similar_section = False
    for raw_line in str(content or "").splitlines():
        line = raw_line.strip()
        if not line:
            in_similar_section = False
            continue
        low = line.lower()
        for prefix in ("问题：", "问题:", "标准问题：", "标准问题:", "q:", "q：", "### ", "## ", "# "):
            if low.startswith(prefix):
                candidate = line[len(prefix) :].strip()
                if candidate and _norm(candidate) == norm_q:
                    return True
                in_similar_section = False
                break
        else:
            if low.startswith(("相似问：", "相似问:", "相似问题：", "相似问题:")):
                tail = line.split("：", 1)[-1].split(":", 1)[-1].strip()
                if tail and _norm(tail) == norm_q:
                    return True
                in_similar_section = True
            elif in_similar_section and line.startswith(("-", "*", "•")):
                cand = line.lstrip("-*• ").strip()
                if cand and _norm(cand) == norm_q:
                    return True
            elif low.startswith(("答案：", "答案:", "a:", "a：")):
                in_similar_section = False
    return False
_BM25_NORM_PIVOT = 4.0


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    tail = stripped.rstrip()
    return len(tail) >= fence_len and tail == fence_char * len(tail)


def _is_bare_fence_line(line: str) -> bool:
    return bool(_FENCE_OPEN_RE.match(line))


def _is_table_separator(line: str) -> bool:
    if "|" not in line or "-" not in line:
        return False
    return bool(_TABLE_SEP_RE.match(line) or _SINGLE_COL_TABLE_SEP_RE.match(line))


def _normalize_negative_q(q: str) -> str:
    return re.sub(r"\s+", "", str(q or "")).lower()


def _normalize_negative_questions(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        clean = str(item or "").strip()
        if not clean:
            continue
        key = _normalize_negative_q(clean)
        if key in seen:
            continue
        seen.add(key)
        out.append(clean[:300])
        if len(out) >= 20:
            break
    return out


def _join_text_with_overlap(parts: list[str]) -> str:
    """Join sequential chunk texts while removing exact overlapping boundary lines."""
    acc = ""
    for raw_part in parts:
        part = str(raw_part or "").strip()
        if not part:
            continue
        if not acc:
            acc = part
            continue
        if part in acc:
            continue
        if acc in part:
            acc = part
            continue
        acc_lines = acc.split("\n")
        part_lines = part.split("\n")
        max_check = min(len(acc_lines), len(part_lines), 8)
        overlap_len = 0
        for size in range(max_check, 0, -1):
            if [l.strip() for l in acc_lines[-size:]] == [l.strip() for l in part_lines[:size]]:
                # Skip matching purely empty lines unless multi-line match
                if size == 1 and not acc_lines[-1].strip():
                    continue
                overlap_len = size
                break
        if overlap_len > 0:
            remainder = "\n".join(part_lines[overlap_len:]).strip()
            if remainder:
                acc = f"{acc}\n{remainder}"
        else:
            acc = f"{acc}\n\n{part}"
    return acc


_CJK_STOP_CHARS = frozenset(
    "的了是在有和与及或也就都而但把被让给对从到为以之其这那哪么吗呢啊吧呀哦嗯很太更最每各几放"
)

_JIEBA_LOAD_LOCK = threading.Lock()
_JIEBA_MODULE: Any = None
_JIEBA_PROBED = False


def _get_jieba() -> Any | None:
    """Lazy-load optional ``jieba`` tokenizer controlled by ``NOVA_RAG_TOKENIZER``."""
    global _JIEBA_MODULE, _JIEBA_PROBED
    mode = str(os.getenv("NOVA_RAG_TOKENIZER", "auto") or "auto").strip().lower()
    if mode == "ngram":
        return None
    if not _JIEBA_PROBED:
        with _JIEBA_LOAD_LOCK:
            if not _JIEBA_PROBED:
                try:
                    import jieba as _jb  # type: ignore[import-not-found]

                    if hasattr(_jb, "setLogLevel"):
                        _jb.setLogLevel(logging.WARNING)
                    _JIEBA_MODULE = _jb
                except Exception:
                    _JIEBA_MODULE = None
                _JIEBA_PROBED = True
    return _JIEBA_MODULE


def get_active_tokenizer_name() -> str:
    """Return active Chinese tokenizer backend: ``jieba`` or ``ngram``."""
    return "jieba" if _get_jieba() is not None else "ngram"


def tokenize(text: str) -> List[str]:
    """
    中英文混合分词：
    - 英文、数字及下划线标识符切分
    - 中文优先使用可选依赖 jieba (cut_for_search)，未安装或显式指定 ngram 时自动回退为单字 + 二元连续字
    """
    if not text:
        return []
    clean = text.lower()
    tokens: List[str] = []

    # 1. 英文、数字与代码标识符
    words = re.findall(r"[a-z0-9_\-\./:]+", clean)
    tokens.extend(words)

    # 2. 中文分词（jieba 优先，无依赖时回退单字 + 二元字）
    jb = _get_jieba()
    if jb is not None:
        for seg in re.findall(r"[\u4e00-\u9fa5]+", clean):
            for piece in jb.cut_for_search(seg):
                tok = str(piece or "").strip()
                if not tok:
                    continue
                if len(tok) == 1 and tok in _CJK_STOP_CHARS:
                    continue
                tokens.append(tok)
    else:
        cn_chars = re.findall(r"[\u4e00-\u9fa5]", clean)
        for i, ch in enumerate(cn_chars):
            if ch not in _CJK_STOP_CHARS:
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
        self._ocr_fn = None
        self._vlm_describer = None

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
        """从各类型文件中提取文本（MD/TXT/DOCX/PDF/XLSX/PPTX/HTML/图片/JSON/CSV）"""
        from .rag_parsers import (
            IMAGE_EXTENSIONS,
            extract_html_text,
            extract_image_text,
            extract_pdf_text,
            extract_pptx_text,
            extract_xlsx_text,
        )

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

        elif ext == "xlsx":
            return extract_xlsx_text(content)

        elif ext == "pptx":
            return extract_pptx_text(content)

        elif ext in ("html", "htm"):
            return extract_html_text(content)

        elif ext in IMAGE_EXTENSIONS:
            return extract_image_text(
                filename,
                content,
                ocr_fn=self._ocr_fn,
                vlm_describer=self._vlm_describer,
            )

        elif ext == "pdf":
            return extract_pdf_text(
                content,
                ocr_fn=self._ocr_fn,
                vlm_describer=self._vlm_describer,
            )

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
        1. 维护 H1-H4 标题栈生成面包屑 title（代码块内 # 注释不误判为标题）
        2. 保护 Markdown 代码围栏与表格不被腰斩（软上限放宽至 min(chunk_size*2, 1800)）
        3. 超长代码块拆分时自动补闭合与重开围栏；超长表格拆分时续段重复表头
        """
        chunks: List[Dict[str, Any]] = []
        if not text or not text.strip():
            return chunks

        effective_chunk_size = max(200, min(2000, int(chunk_size or MAX_RAG_CHUNK_CHARS)))
        effective_overlap = max(0, min(6, int(overlap_lines)))
        soft_limit = min(effective_chunk_size * 2, 1800)

        raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

        # 阶段 1：将文本解析为结构化段（heading / fence / table / line）
        segments: list[tuple[str, Any]] = []
        idx = 0
        total_lines = len(raw_lines)
        while idx < total_lines:
            line = raw_lines[idx]

            # 1a. Fenced code block (up to 3 leading spaces, 3+ backticks or tildes)
            fence_match = _FENCE_OPEN_RE.match(line)
            if fence_match:
                marker = fence_match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                close_marker = fence_char * fence_len
                body_lines: list[str] = []
                idx += 1
                closed = False
                while idx < total_lines:
                    cur = raw_lines[idx]
                    idx += 1
                    if _is_fence_close(cur, fence_char, fence_len):
                        closed = True
                        break
                    body_lines.append(cur)
                block_lines = [line, *body_lines, close_marker] if closed else [line, *body_lines, close_marker]
                block_text = "\n".join(block_lines)
                if len(block_text) <= soft_limit:
                    segments.append(("fence", block_lines))
                else:
                    # 拆分超长代码块，每段自动闭合与重开围栏
                    budget = max(120, soft_limit - len(line) - len(close_marker) - 4)
                    cur_body: list[str] = []
                    cur_len = 0
                    for b_line in body_lines:
                        if len(b_line) > budget:
                            if cur_body:
                                segments.append(("fence", [line, *cur_body, close_marker]))
                                cur_body = []
                                cur_len = 0
                            for start in range(0, len(b_line), budget):
                                segments.append(("fence", [line, b_line[start : start + budget], close_marker]))
                            continue
                        if cur_body and cur_len + len(b_line) + 1 > budget:
                            segments.append(("fence", [line, *cur_body, close_marker]))
                            cur_body = [b_line]
                            cur_len = len(b_line) + 1
                        else:
                            cur_body.append(b_line)
                            cur_len += len(b_line) + 1
                    if cur_body or not body_lines:
                        segments.append(("fence", [line, *cur_body, close_marker]))
                continue

            # 1b. Markdown pipe table
            if (
                "|" in line
                and idx + 1 < total_lines
                and _is_table_separator(raw_lines[idx + 1])
            ):
                header_lines = [line, raw_lines[idx + 1]]
                data_rows: list[str] = []
                idx += 2
                while idx < total_lines:
                    cur = raw_lines[idx]
                    if cur.strip() and "|" in cur:
                        data_rows.append(cur)
                        idx += 1
                    else:
                        break
                full_lines = [*header_lines, *data_rows]
                if sum(len(l) + 1 for l in full_lines) <= soft_limit:
                    segments.append(("table", full_lines))
                else:
                    header_len = sum(len(l) + 1 for l in header_lines)
                    row_budget = max(120, soft_limit - header_len)
                    cur_rows: list[str] = []
                    cur_len = 0
                    for row in data_rows:
                        if cur_rows and cur_len + len(row) + 1 > row_budget:
                            segments.append(("table", [*header_lines, *cur_rows]))
                            cur_rows = [row]
                            cur_len = len(row) + 1
                        else:
                            cur_rows.append(row)
                            cur_len += len(row) + 1
                    if cur_rows or not data_rows:
                        segments.append(("table", [*header_lines, *cur_rows]))
                continue

            # 1c. Markdown heading (outside code fences)
            header_match = _MD_HEADING_RE.match(line.strip())
            if header_match:
                segments.append(("heading", (len(header_match.group(1)), header_match.group(2).strip(), line)))
                idx += 1
                continue

            # 1d. Normal line (hard-split unusually long single lines)
            if len(line) <= effective_chunk_size:
                segments.append(("line", line))
            else:
                for start in range(0, len(line), effective_chunk_size):
                    segments.append(("line", line[start : start + effective_chunk_size]))
            idx += 1

        # 阶段 2：按预算装箱，保持原子块完整与干净重叠
        heading_stack: list[tuple[int, str]] = []
        current_header = doc_title
        current_chunk_lines: list[str] = []
        current_chunk_len = 0
        only_header = False

        def _flush(*, carry_overlap: bool) -> None:
            nonlocal current_chunk_lines, current_chunk_len, only_header
            if current_chunk_lines:
                chunk_str = "\n".join(current_chunk_lines).strip()
                if chunk_str:
                    chunks.append({"title": current_header, "content": chunk_str})
            if carry_overlap and effective_overlap > 0 and current_chunk_lines:
                non_fence_tail = [l for l in current_chunk_lines[-effective_overlap:] if not _is_bare_fence_line(l)]
                current_chunk_lines = list(non_fence_tail)
                current_chunk_len = sum(len(l) + 1 for l in current_chunk_lines)
            else:
                current_chunk_lines = []
                current_chunk_len = 0
            only_header = False

        for kind, payload in segments:
            if kind == "heading":
                level, heading_text, raw_heading_line = payload
                if current_chunk_lines and not only_header:
                    _flush(carry_overlap=False)
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, heading_text))
                breadcrumb = " > ".join(h for _, h in heading_stack if h)
                current_header = (breadcrumb or doc_title)[:200]
                current_chunk_lines.append(raw_heading_line)
                current_chunk_len += len(raw_heading_line) + 1
                only_header = True
                continue

            if kind in ("fence", "table"):
                block_lines: list[str] = payload
                block_len = sum(len(l) + 1 for l in block_lines)
                if current_chunk_lines and not only_header:
                    if current_chunk_len + block_len > soft_limit or (
                        current_chunk_len + block_len > effective_chunk_size and current_chunk_len > 150
                    ):
                        _flush(carry_overlap=False)
                current_chunk_lines.extend(block_lines)
                current_chunk_len += block_len
                only_header = False
                if current_chunk_len >= effective_chunk_size:
                    _flush(carry_overlap=False)
                continue

            # Normal line
            line = payload
            current_chunk_lines.append(line)
            current_chunk_len += len(line) + 1
            if line.strip():
                only_header = False
            if current_chunk_len >= effective_chunk_size:
                hard_sliced = len(line) >= effective_chunk_size
                _flush(carry_overlap=not hard_sliced)

        if current_chunk_lines:
            _flush(carry_overlap=False)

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
        negative_questions: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        上传并挂载新知识库文件：解析文本 -> 智能切片 -> 计算词频与 Token -> 写入本地索引
        """
        from .shared_kb import normalize_folder_path

        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        safe_filename = os.path.basename(filename)
        norm_folder = normalize_folder_path(folder_path) if str(folder_path or "").strip() else ""
        clean_source_type = str(source_type or "upload")
        clean_neg_qs = _normalize_negative_questions(negative_questions)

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
            chunk_item: dict[str, Any] = {
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "doc_name": safe_filename,
                "index": idx,
                "title": rc["title"],
                "content": c_text,
                "source_type": clean_source_type,
                "tokens": tokens,
                "token_count": len(tokens),
                "enabled": True,
            }
            if clean_neg_qs:
                chunk_item["negative_questions"] = clean_neg_qs
            chunks_data.append(chunk_item)

        stored_name = f"{doc_id}_{safe_filename}"
        vector_indexed, embedding_model = self._attach_embeddings(chunks_data)
        doc_meta = {
            "id": doc_id,
            "name": safe_filename,
            "stored_name": stored_name,
            "file_type": ext,
            "folder_path": norm_folder,
            "source_type": clean_source_type,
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
        if clean_neg_qs:
            doc_meta["negative_questions"] = clean_neg_qs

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

    def _submit_index_worker(
        self,
        bot_id: str,
        doc_id: str,
        *,
        job_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Future[Any]:
        ctx = contextvars.copy_context()
        fut = self._index_executor.submit(
            ctx.run,
            self._index_document_worker,
            bot_id,
            doc_id,
            job_id,
            cancel_event,
        )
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

    def _index_document_worker(
        self,
        bot_id: str,
        doc_id: str,
        job_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        from .rag_jobs import rag_reparse_jobs

        if cancel_event is not None and cancel_event.is_set():
            with self._storage_lock(bot_id):
                if self._bot_scope_matches_runtime(bot_id):
                    scope = self._metadata_scope(bot_id)
                    latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                    if latest is not None:
                        restore_enabled = bool(latest.get("_restore_enabled", True))
                        cleaned = {k: v for k, v in latest.items() if k != "_restore_enabled"}
                        restored_status = "ENABLED" if restore_enabled else "DISABLED"
                        cleaned.update(
                            {
                                "enabled": restore_enabled,
                                "status": restored_status,
                                "index_status": "ready",
                                "error_message": "",
                                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                            }
                        )
                        self.metadata_store.update_rag_document_metadata(
                            bot_id=bot_id,
                            doc_id=doc_id,
                            status=restored_status,
                            document=cleaned,
                            **scope,
                        )
            if job_id:
                rag_reparse_jobs.mark_doc_done(job_id, "cancelled", doc_id=doc_id)
            return

        doc = self.get_document(bot_id, doc_id)
        if doc is None:
            if job_id:
                rag_reparse_jobs.mark_doc_done(job_id, "cancelled", doc_id=doc_id)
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

            doc_source_type = str(doc.get("source_type") or "upload")
            doc_neg_qs = _normalize_negative_questions(doc.get("negative_questions"))
            chunks_data = []
            for idx, rc in enumerate(raw_chunks):
                chunk_id = f"{doc_id}_c{idx}"
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunk_item: dict[str, Any] = {
                    "chunk_id": chunk_id,
                    "doc_id": doc_id,
                    "doc_name": safe_filename,
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "source_type": doc_source_type,
                    "tokens": tokens,
                    "token_count": len(tokens),
                }
                if doc_neg_qs:
                    chunk_item["negative_questions"] = doc_neg_qs
                chunks_data.append(chunk_item)

            vector_indexed, embedding_model = self._attach_embeddings(chunks_data)

            with self._storage_lock(bot_id):
                if not self._bot_scope_matches_runtime(bot_id):
                    return
                scope = self._metadata_scope(bot_id)
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    # User deleted the document while indexing; never resurrect it.
                    return
                restore_enabled = bool(latest.get("_restore_enabled", True))
                cleaned_latest = {k: v for k, v in latest.items() if k != "_restore_enabled"}
                updated_meta = {
                    **cleaned_latest,
                    "chunks_count": len(chunks_data),
                    "enabled": restore_enabled,
                    "status": "ENABLED" if restore_enabled else "DISABLED",
                    "index_status": "ready",
                    "vector_indexed": vector_indexed,
                    "embedding_model": embedding_model,
                    "error_message": "",
                    "preview": text[:200].strip(),
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                    "version": int(latest.get("version") or 1) + 1,
                }
                self.metadata_store.replace_rag_document(
                    bot_id=bot_id,
                    document=updated_meta,
                    chunks=chunks_data,
                    blob_uri=self._document_blob_uri(bot_id, stored_name),
                    **scope,
                )
            if job_id:
                rag_reparse_jobs.mark_doc_done(job_id, "completed", doc_id=doc_id, name=safe_filename)
        except Exception as exc:
            with self._storage_lock(bot_id):
                if not self._bot_scope_matches_runtime(bot_id):
                    if job_id:
                        rag_reparse_jobs.mark_doc_done(
                            job_id, "failed", doc_id=doc_id, name=safe_filename, error=str(exc)
                        )
                    return
                scope = self._metadata_scope(bot_id)
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    if job_id:
                        rag_reparse_jobs.mark_doc_done(job_id, "cancelled", doc_id=doc_id)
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
            if job_id:
                rag_reparse_jobs.mark_doc_done(
                    job_id, "failed", doc_id=doc_id, name=safe_filename, error=str(exc)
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
            doc_source_type = str(doc.get("source_type") or "upload")
            doc_neg_qs = _normalize_negative_questions(doc.get("negative_questions"))
            chunks_data: List[Dict[str, Any]] = []
            for idx, rc in enumerate(raw_chunks):
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunk_item: dict[str, Any] = {
                    "chunk_id": f"{doc_id}_c{idx}",
                    "doc_id": doc_id,
                    "doc_name": new_name,
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "source_type": doc_source_type,
                    "tokens": tokens,
                    "token_count": len(tokens),
                    "enabled": True,
                }
                if doc_neg_qs:
                    chunk_item["negative_questions"] = doc_neg_qs
                chunks_data.append(chunk_item)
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
                negative_questions=entry.get("negative_questions"),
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
            updated_doc = dict(doc)
            updated_doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            updated_doc["version"] = int(doc.get("version") or 1) + 1
            self.metadata_store.replace_rag_document(
                bot_id=bot_id,
                document=updated_doc,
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
            doc_source_type = str(doc.get("source_type") or "upload")
            doc_neg_qs = _normalize_negative_questions(doc.get("negative_questions"))
            chunks_data: List[Dict[str, Any]] = []
            for idx, rc in enumerate(raw_chunks):
                c_text = rc["content"]
                tokens = tokenize(f"{rc['title']} {c_text}")
                chunk_item: dict[str, Any] = {
                    "chunk_id": f"{doc_id}_c{idx}",
                    "doc_id": doc_id,
                    "doc_name": str(doc.get("name") or "doc.txt"),
                    "index": idx,
                    "title": rc["title"],
                    "content": c_text,
                    "source_type": doc_source_type,
                    "tokens": tokens,
                    "token_count": len(tokens),
                    "enabled": True,
                }
                if doc_neg_qs:
                    chunk_item["negative_questions"] = doc_neg_qs
                chunks_data.append(chunk_item)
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

    def reparse_documents_batch(
        self,
        bot_id: str,
        doc_ids: list[str] | None = None,
    ) -> Dict[str, Any]:
        """批量或全量从原文件重新解析、切片并更新索引。"""
        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        scope = self._metadata_scope(bot_id)
        all_docs = self.metadata_store.list_rag_documents(bot_id, **scope)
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
                updated = self.reparse_document(bot_id, doc_id)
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
        bot_id: str,
        doc_ids: list[str] | None = None,
    ) -> Dict[str, Any]:
        """将批量或全量重解析任务提交到后台线程池执行，立即返回排队结果。"""
        if not self._bot_scope_matches_runtime(bot_id):
            raise PermissionError("当前认证范围无权访问该智能体的知识库")
        scope = self._metadata_scope(bot_id)
        all_docs = self.metadata_store.list_rag_documents(bot_id, **scope)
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
        blob_store = self._shared_blob_store()

        for doc in targets:
            doc_id = str(doc.get("id") or "")
            doc_name = str(doc.get("name") or doc_id)
            if (
                str(doc.get("index_status") or "").lower() == "indexing"
                or str(doc.get("status") or "").upper() == "INDEXING"
            ):
                skipped_docs += 1
                continue
            stored_name = str(doc.get("stored_name") or "")
            with self._storage_lock(bot_id):
                latest = self.metadata_store.get_rag_document(bot_id, doc_id, **scope)
                if latest is None:
                    skipped_docs += 1
                    continue
                if (
                    str(latest.get("index_status") or "").lower() == "indexing"
                    or str(latest.get("status") or "").upper() == "INDEXING"
                ):
                    skipped_docs += 1
                    continue
                self._get_kb_dir(bot_id)
                stored_path = self._safe_document_file_path(bot_id, stored_name) if stored_name else None
                if stored_path and not os.path.lexists(stored_path) and blob_store.enabled:
                    blob_uri = str(latest.get("blob_uri") or self._document_blob_uri(bot_id, stored_name))
                    blob_store.hydrate_to_path(blob_uri, stored_path)
                if not stored_path or not os.path.isfile(stored_path):
                    failed_docs.append(
                        {"doc_id": doc_id, "name": doc_name, "error": "未找到原始文件，无法重新解析"}
                    )
                    continue
                restore_enabled = bool(latest.get("enabled", True))
                queued_meta = {
                    **latest,
                    "_restore_enabled": restore_enabled,
                    "enabled": False,
                    "status": "INDEXING",
                    "index_status": "indexing",
                    "error_message": "",
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                    "version": int(latest.get("version") or 1) + 1,
                }
                self.metadata_store.update_rag_document_metadata(
                    bot_id=bot_id,
                    doc_id=doc_id,
                    status="INDEXING",
                    document=queued_meta,
                    **scope,
                )
            queued_doc_ids.append(doc_id)

        from .rag_jobs import rag_reparse_jobs

        job_id, cancel_event, job_snap = rag_reparse_jobs.create_job(
            "private",
            str(bot_id),
            total_docs=len(targets),
            queued_docs=len(queued_doc_ids),
            skipped_docs=skipped_docs,
            failed_docs=failed_docs,
            issuer=str(scope.get("issuer") or ""),
            tenant_id=str(scope.get("tenant_id") or ""),
        )
        for doc_id in queued_doc_ids:
            self._submit_index_worker(bot_id, doc_id, job_id=job_id, cancel_event=cancel_event)

        return {
            "async_reparsing": True,
            "job_id": job_id,
            "job": job_snap,
            "total_docs": len(targets),
            "queued_docs": len(queued_doc_ids),
            "skipped_docs": skipped_docs,
            "failed_docs": failed_docs,
        }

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

    def _search_scoped_sqlite(
        self,
        clean_query: str,
        *,
        top_k: int,
        min_score: float,
        bot_id: str | None = None,
        private_scope: dict[str, str] | None = None,
        shared_kb_ids: list[str] | None = None,
        shared_issuer: str = "",
        shared_tenant_id: str = "",
        shared_kb_limits: dict[str, tuple[int, float]] | None = None,
    ) -> List[Dict[str, Any]] | None:
        """Fast SQLite path using lazy-synced FTS5 + cached float32 vector matrices.

        Returns ``None`` when SQLite FTS5 is unavailable (e.g. PostgreSQL backend)
        so callers transparently fall back to the full-scan path.
        """
        from core.persistence import open_database

        from .rag_index import (
            compute_private_fingerprint,
            compute_shared_fingerprint,
            iter_doc_index_batches,
            list_private_doc_fingerprints,
            list_shared_doc_fingerprints,
            make_chunk_key,
            parse_chunk_key,
            private_scope_key,
            rag_fts_index,
            rag_vector_cache,
            shared_scope_key,
        )

        db_path = str(self.database_path)
        if not rag_fts_index.is_enabled_for(db_path):
            return None
        if not isinstance(self.metadata_store, SqliteBotMetadataStore):
            return None

        active_scopes: list[tuple[bool, str, str, dict[str, str]]] = []
        if bot_id is not None and private_scope is not None:
            p_iss = str(private_scope.get("issuer") or "")
            p_ten = str(private_scope.get("tenant_id") or "")
            p_own = str(private_scope.get("owner_subject") or "")
            s_key = private_scope_key(p_iss, p_ten, p_own, str(bot_id))
            active_scopes.append((False, str(bot_id), s_key, {"issuer": p_iss, "tenant_id": p_ten, "owner_subject": p_own}))
        for kid in shared_kb_ids or []:
            s_key = shared_scope_key(shared_issuer, shared_tenant_id, str(kid))
            active_scopes.append((True, str(kid), s_key, {"issuer": shared_issuer, "tenant_id": shared_tenant_id}))

        if not active_scopes:
            return []

        candidate_limit = max(top_k * 12, 60)
        query_tokens = tokenize(clean_query)
        emb_cfg, _ = self._resolve_rag_configs()
        emb_enabled = bool(emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"))
        target_model = str(emb_cfg.get("model_name") or "").strip() if emb_enabled else ""

        conn = open_database(db_path)
        try:
            fingerprints: dict[str, str] = {}
            all_scope_keys: list[str] = []

            for is_shared, target_id, s_key, sc in active_scopes:
                if is_shared:
                    fp = compute_shared_fingerprint(conn, target_id, issuer=sc["issuer"], tenant_id=sc["tenant_id"])
                else:
                    fp = compute_private_fingerprint(
                        conn,
                        target_id,
                        issuer=sc["issuer"],
                        tenant_id=sc["tenant_id"],
                        owner_subject=sc["owner_subject"],
                    )
                fingerprints[s_key] = fp
                all_scope_keys.append(s_key)

                def _load_doc_fps(_conn=conn, _is_shared=is_shared, _tid=target_id, _sc=sc):
                    if _is_shared:
                        return list_shared_doc_fingerprints(
                            _conn, _tid, issuer=_sc["issuer"], tenant_id=_sc["tenant_id"]
                        )
                    return list_private_doc_fingerprints(
                        _conn,
                        _tid,
                        issuer=_sc["issuer"],
                        tenant_id=_sc["tenant_id"],
                        owner_subject=_sc["owner_subject"],
                    )

                def _load_fts_docs(changed_keys: list[str], _conn=conn, _is_shared=is_shared):
                    out_rows: list[tuple[str, str, str, str]] = []
                    for start in range(0, len(changed_keys), 200):
                        batch = changed_keys[start : start + 200]
                        ph = ",".join("?" for _ in batch)
                        if _is_shared:
                            rows = _conn.execute(
                                f"""
                                SELECT c.document_key, c.chunk_index, c.content, c.metadata_json, d.name
                                FROM shared_kb_chunks c
                                JOIN shared_kb_documents d ON d.document_key = c.document_key
                                WHERE c.document_key IN ({ph}) AND d.status = 'ENABLED'
                                """,
                                tuple(batch),
                            ).fetchall()
                        else:
                            rows = _conn.execute(
                                f"""
                                SELECT c.document_key, c.chunk_index, c.content, c.metadata_json, d.name
                                FROM rag_chunks c
                                JOIN rag_documents d ON d.document_key = c.document_key
                                WHERE c.document_key IN ({ph}) AND d.status = 'ENABLED'
                                """,
                                tuple(batch),
                            ).fetchall()
                        for r in rows:
                            try:
                                meta = json.loads(r[3] or "{}")
                                if not isinstance(meta, dict):
                                    meta = {}
                            except Exception:
                                meta = {}
                            if meta.get("enabled") is False:
                                continue
                            dk = str(r[0])
                            ck = make_chunk_key(_is_shared, dk, int(r[1]))
                            title_str = str(meta.get("title") or r[4] or "")
                            body_str = str(r[2] or "")
                            title_toks = " ".join(tokenize(title_str))
                            stored_tokens = meta.get("tokens")
                            body_toks = (
                                " ".join(str(t) for t in stored_tokens)
                                if isinstance(stored_tokens, list) and stored_tokens
                                else " ".join(tokenize(body_str))
                            )
                            out_rows.append((ck, dk, title_toks, body_toks))
                    return out_rows

                rag_fts_index.sync_scope_incremental(
                    conn, db_path, s_key, fp, _load_doc_fps, _load_fts_docs
                )

            fts_hits = rag_fts_index.search_scopes(conn, db_path, all_scope_keys, query_tokens, limit=candidate_limit)
            if fts_hits is None:
                return None

            matched_chunk_keys: set[str] = {ck for ck, _ in fts_hits}
            vec_scores_by_ckey: dict[str, float] = {}
            vector_search_executed = False

            if emb_enabled and target_model:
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
                        q_vec = q_vecs[0]
                        vector_search_executed = True
                        for is_shared, target_id, s_key, sc in active_scopes:
                            fp = fingerprints[s_key]

                            def _load_vec_matrix(_conn=conn, _is_shared=is_shared, _tid=target_id, _sc=sc, _model=target_model):
                                if _is_shared:
                                    rows = _conn.execute(
                                        """
                                        SELECT c.document_key, c.chunk_index, c.metadata_json
                                        FROM shared_kb_chunks c
                                        JOIN shared_kb_documents d ON d.document_key = c.document_key
                                        WHERE d.kb_id = ? AND d.issuer = ? AND d.tenant_id = ? AND d.status = 'ENABLED'
                                        """,
                                        (_tid, _sc["issuer"], _sc["tenant_id"]),
                                    ).fetchall()
                                else:
                                    rows = _conn.execute(
                                        """
                                        SELECT c.document_key, c.chunk_index, c.metadata_json
                                        FROM rag_chunks c
                                        JOIN rag_documents d ON d.document_key = c.document_key
                                        WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                                          AND d.owner_subject = ? AND d.status = 'ENABLED'
                                        """,
                                        (_tid, _sc["issuer"], _sc["tenant_id"], _sc["owner_subject"]),
                                    ).fetchall()
                                keys_out: list[str] = []
                                vecs_out: list[np.ndarray] = []
                                exp_dim: int | None = None
                                for r in rows:
                                    try:
                                        meta = json.loads(r[2] or "{}")
                                    except Exception:
                                        continue
                                    if not isinstance(meta, dict) or meta.get("enabled") is False:
                                        continue
                                    if str(meta.get("embedding_model") or "") != _model:
                                        continue
                                    decoded = decode_vector_b64(str(meta.get("embedding_b64") or ""), expected_dim=exp_dim)
                                    if decoded is None:
                                        continue
                                    if exp_dim is None:
                                        exp_dim = int(decoded.size)
                                    keys_out.append(make_chunk_key(_is_shared, str(r[0]), int(r[1])))
                                    vecs_out.append(decoded)
                                if not vecs_out:
                                    return [], np.zeros((0, 0), dtype=np.float32)
                                return keys_out, np.vstack(vecs_out)

                            hits = rag_vector_cache.search_scope(
                                db_path,
                                s_key,
                                target_model,
                                fp,
                                q_vec,
                                _load_vec_matrix,
                                top_n=candidate_limit,
                                min_sim=resolve_rag_tuning_params()["vector_min_sim"],
                            )
                            for ck, sim in hits:
                                matched_chunk_keys.add(ck)
                                prev = vec_scores_by_ckey.get(ck)
                                if prev is None or sim > prev:
                                    vec_scores_by_ckey[ck] = sim
                except Exception as exc:
                    logger.warning("RAG cached vector search failed (falling back to FTS5 BM25): %s", exc)
                    vector_search_executed = True

            if not matched_chunk_keys:
                return []

            # Fetch matched chunks PLUS immediate ±1 neighbor indices for short-chunk expansion
            private_needed: dict[str, set[int]] = {}
            shared_needed: dict[str, set[int]] = {}
            for ck in matched_chunk_keys:
                parsed = parse_chunk_key(ck)
                if parsed is None:
                    continue
                is_shared, doc_key, c_idx = parsed
                target_map = shared_needed if is_shared else private_needed
                idx_set = target_map.setdefault(doc_key, set())
                idx_set.add(c_idx)
                if c_idx > 0:
                    idx_set.add(c_idx - 1)
                idx_set.add(c_idx + 1)

            candidate_chunks: list[dict[str, Any]] = []
            precomputed_vec_by_cid: dict[str, float] = {}

            for batch in iter_doc_index_batches(private_needed, max_params=200):
                or_clauses: list[str] = []
                params: list[Any] = []
                for doc_key, idx_list in batch:
                    placeholders = ",".join("?" for _ in idx_list)
                    or_clauses.append(f"(c.document_key = ? AND c.chunk_index IN ({placeholders}))")
                    params.append(doc_key)
                    params.extend(idx_list)
                rows = conn.execute(
                    f"""
                    SELECT c.document_key, c.document_id, c.chunk_index, c.content, c.metadata_json, d.name
                    FROM rag_chunks c
                    JOIN rag_documents d ON d.document_key = c.document_key
                    WHERE d.status = 'ENABLED' AND ({' OR '.join(or_clauses)})
                    """,
                    tuple(params),
                ).fetchall()
                for r in rows:
                    try:
                        meta = json.loads(r[4] or "{}")
                        if not isinstance(meta, dict):
                            meta = {}
                    except Exception:
                        meta = {}
                    if meta.get("enabled") is False:
                        continue
                    c_idx = int(r[2])
                    cid = str(meta.get("chunk_id") or f"{r[1]}_c{c_idx}")
                    chk_dict: dict[str, Any] = {
                        "chunk_id": cid,
                        "doc_id": str(r[1]),
                        "doc_name": str(meta.get("doc_name") or r[5] or ""),
                        "index": c_idx,
                        "title": str(meta.get("title") or r[5] or ""),
                        "content": str(r[3] or ""),
                        "tokens": meta.get("tokens") if isinstance(meta.get("tokens"), list) else [],
                        "token_count": int(meta.get("token_count") or 0),
                        "enabled": True,
                        "kb_scope": "private",
                        "kb_name": "私有知识库",
                    }
                    if meta.get("source_type"):
                        chk_dict["source_type"] = str(meta["source_type"])
                    if isinstance(meta.get("negative_questions"), list) and meta.get("negative_questions"):
                        chk_dict["negative_questions"] = list(meta["negative_questions"])
                    if meta.get("embedding_b64"):
                        chk_dict["embedding_b64"] = str(meta["embedding_b64"])
                        chk_dict["embedding_model"] = str(meta.get("embedding_model") or "")
                        chk_dict["embedding_dim"] = int(meta.get("embedding_dim") or 0)
                    candidate_chunks.append(chk_dict)
                    ck = make_chunk_key(False, str(r[0]), c_idx)
                    if ck in vec_scores_by_ckey:
                        precomputed_vec_by_cid[cid] = vec_scores_by_ckey[ck]

            for batch in iter_doc_index_batches(shared_needed, max_params=200):
                or_clauses = []
                params = []
                for doc_key, idx_list in batch:
                    placeholders = ",".join("?" for _ in idx_list)
                    or_clauses.append(f"(c.document_key = ? AND c.chunk_index IN ({placeholders}))")
                    params.append(doc_key)
                    params.extend(idx_list)
                rows = conn.execute(
                    f"""
                    SELECT c.document_key, c.chunk_index, c.metadata_json, d.kb_id, k.name AS kb_name
                    FROM shared_kb_chunks c
                    JOIN shared_kb_documents d ON d.document_key = c.document_key
                    JOIN shared_knowledge_bases k ON k.kb_id = d.kb_id
                    WHERE d.status = 'ENABLED' AND ({' OR '.join(or_clauses)})
                    """,
                    tuple(params),
                ).fetchall()
                for r in rows:
                    try:
                        chk = json.loads(r[2] or "{}")
                    except Exception:
                        continue
                    if not isinstance(chk, dict) or chk.get("enabled", True) is False:
                        continue
                    c_idx = int(r[1])
                    cid = str(chk.get("chunk_id") or f"{chk.get('doc_id', 'sdoc')}_c{c_idx}")
                    chk["chunk_id"] = cid
                    chk["kb_scope"] = "shared"
                    chk["kb_id"] = str(r[3])
                    chk["kb_name"] = str(r[4])
                    candidate_chunks.append(chk)
                    ck = make_chunk_key(True, str(r[0]), c_idx)
                    if ck in vec_scores_by_ckey:
                        precomputed_vec_by_cid[cid] = vec_scores_by_ckey[ck]
        finally:
            conn.close()

        return self._score_chunks(
            candidate_chunks,
            clean_query,
            top_k=top_k,
            min_score=min_score,
            precomputed_vector_scores=precomputed_vec_by_cid if vector_search_executed else None,
            skip_vector_search=vector_search_executed,
            shared_kb_limits=shared_kb_limits,
        )

    def _search_scoped_postgres(
        self,
        clean_query: str,
        *,
        top_k: int,
        min_score: float,
        bot_id: str | None = None,
        private_scope: dict[str, str] | None = None,
        shared_kb_ids: list[str] | None = None,
        shared_issuer: str = "",
        shared_tenant_id: str = "",
        shared_kb_limits: dict[str, tuple[int, float]] | None = None,
    ) -> List[Dict[str, Any]] | None:
        """Fast PostgreSQL path using sidecar tsvector/GIN and optional pgvector."""
        from core.persistence import open_database

        from .rag_index import (
            compute_private_fingerprint,
            compute_shared_fingerprint,
            iter_doc_index_batches,
            list_private_doc_fingerprints,
            list_shared_doc_fingerprints,
            make_chunk_key,
            parse_chunk_key,
            private_scope_key,
            rag_vector_cache,
            shared_scope_key,
        )
        from .rag_pg_index import rag_pg_index

        db_path = str(self.database_path)
        if not rag_pg_index.is_enabled_for(db_path):
            return None

        active_scopes: list[tuple[bool, str, str, dict[str, str]]] = []
        if bot_id is not None and private_scope is not None:
            p_iss = str(private_scope.get("issuer") or "")
            p_ten = str(private_scope.get("tenant_id") or "")
            p_own = str(private_scope.get("owner_subject") or "")
            s_key = private_scope_key(p_iss, p_ten, p_own, str(bot_id))
            active_scopes.append((False, str(bot_id), s_key, {"issuer": p_iss, "tenant_id": p_ten, "owner_subject": p_own}))
        for kid in shared_kb_ids or []:
            s_key = shared_scope_key(shared_issuer, shared_tenant_id, str(kid))
            active_scopes.append((True, str(kid), s_key, {"issuer": shared_issuer, "tenant_id": shared_tenant_id}))

        if not active_scopes:
            return []

        candidate_limit = max(top_k * 12, 60)
        query_tokens = tokenize(clean_query)
        emb_cfg, _ = self._resolve_rag_configs()
        emb_enabled = bool(emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"))
        target_model = str(emb_cfg.get("model_name") or "").strip() if emb_enabled else ""

        conn = open_database(db_path)
        try:
            fingerprints: dict[str, str] = {}
            all_scope_keys: list[str] = []
            pgvec_ok = rag_pg_index.ensure_tables(conn, db_path)

            for is_shared, target_id, s_key, sc in active_scopes:
                if is_shared:
                    fp = compute_shared_fingerprint(conn, target_id, issuer=sc["issuer"], tenant_id=sc["tenant_id"])
                else:
                    fp = compute_private_fingerprint(
                        conn,
                        target_id,
                        issuer=sc["issuer"],
                        tenant_id=sc["tenant_id"],
                        owner_subject=sc["owner_subject"],
                    )
                fingerprints[s_key] = fp
                all_scope_keys.append(s_key)

                def _load_doc_fps(_conn=conn, _is_shared=is_shared, _tid=target_id, _sc=sc):
                    if _is_shared:
                        return list_shared_doc_fingerprints(_conn, _tid, issuer=_sc["issuer"], tenant_id=_sc["tenant_id"])
                    return list_private_doc_fingerprints(
                        _conn,
                        _tid,
                        issuer=_sc["issuer"],
                        tenant_id=_sc["tenant_id"],
                        owner_subject=_sc["owner_subject"],
                    )

                def _load_pg_docs(changed_keys: list[str], _conn=conn, _is_shared=is_shared, _pgvec=pgvec_ok, _model=target_model):
                    out_rows: list[tuple[Any, ...]] = []
                    for start in range(0, len(changed_keys), 200):
                        batch = changed_keys[start : start + 200]
                        ph = ",".join("?" for _ in batch)
                        if _is_shared:
                            rows = _conn.execute(
                                f"""
                                SELECT c.document_key, c.chunk_index, c.content, c.metadata_json, d.name
                                FROM shared_kb_chunks c
                                JOIN shared_kb_documents d ON d.document_key = c.document_key
                                WHERE c.document_key IN ({ph}) AND d.status = 'ENABLED'
                                """,
                                tuple(batch),
                            ).fetchall()
                        else:
                            rows = _conn.execute(
                                f"""
                                SELECT c.document_key, c.chunk_index, c.content, c.metadata_json, d.name
                                FROM rag_chunks c
                                JOIN rag_documents d ON d.document_key = c.document_key
                                WHERE c.document_key IN ({ph}) AND d.status = 'ENABLED'
                                """,
                                tuple(batch),
                            ).fetchall()
                        for r in rows:
                            try:
                                meta = json.loads(r[3] or "{}")
                                if not isinstance(meta, dict):
                                    meta = {}
                            except Exception:
                                meta = {}
                            if meta.get("enabled") is False:
                                continue
                            dk = str(r[0])
                            ck = make_chunk_key(_is_shared, dk, int(r[1]))
                            title_str = str(meta.get("title") or r[4] or "")
                            body_str = str(r[2] or "")
                            title_toks = " ".join(tokenize(title_str))
                            stored_tokens = meta.get("tokens")
                            body_toks = (
                                " ".join(str(t) for t in stored_tokens)
                                if isinstance(stored_tokens, list) and stored_tokens
                                else " ".join(tokenize(body_str))
                            )
                            if _pgvec and _model and str(meta.get("embedding_model") or "") == _model:
                                decoded = decode_vector_b64(str(meta.get("embedding_b64") or ""))
                                if decoded is not None:
                                    out_rows.append((ck, dk, title_toks, body_toks, _model, decoded))
                                    continue
                            out_rows.append((ck, dk, title_toks, body_toks))
                    return out_rows

                rag_pg_index.sync_scope_incremental(
                    conn, db_path, s_key, fp, _load_doc_fps, _load_pg_docs
                )

            lex_hits = rag_pg_index.search_scopes(conn, db_path, all_scope_keys, query_tokens, limit=candidate_limit)
            if lex_hits is None:
                return None

            matched_chunk_keys: set[str] = {ck for ck, _ in lex_hits}
            vec_scores_by_ckey: dict[str, float] = {}
            vector_search_executed = False

            if emb_enabled and target_model:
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
                        q_vec = q_vecs[0]
                        vector_search_executed = True
                        pgvec_hits = rag_pg_index.search_vectors_pgvector(
                            conn,
                            db_path,
                            all_scope_keys,
                            target_model,
                            q_vec,
                            limit=candidate_limit,
                            min_sim=resolve_rag_tuning_params()["vector_min_sim"],
                        )
                        if pgvec_hits is not None:
                            for ck, sim in pgvec_hits:
                                matched_chunk_keys.add(ck)
                                prev = vec_scores_by_ckey.get(ck)
                                if prev is None or sim > prev:
                                    vec_scores_by_ckey[ck] = sim
                        else:
                            for is_shared, target_id, s_key, sc in active_scopes:
                                fp = fingerprints[s_key]

                                def _load_vec_matrix(_conn=conn, _is_shared=is_shared, _tid=target_id, _sc=sc, _model=target_model):
                                    if _is_shared:
                                        rows = _conn.execute(
                                            """
                                            SELECT c.document_key, c.chunk_index, c.metadata_json
                                            FROM shared_kb_chunks c
                                            JOIN shared_kb_documents d ON d.document_key = c.document_key
                                            WHERE d.kb_id = ? AND d.issuer = ? AND d.tenant_id = ? AND d.status = 'ENABLED'
                                            """,
                                            (_tid, _sc["issuer"], _sc["tenant_id"]),
                                        ).fetchall()
                                    else:
                                        rows = _conn.execute(
                                            """
                                            SELECT c.document_key, c.chunk_index, c.metadata_json
                                            FROM rag_chunks c
                                            JOIN rag_documents d ON d.document_key = c.document_key
                                            WHERE d.bot_id = ? AND d.issuer = ? AND d.tenant_id = ?
                                              AND d.owner_subject = ? AND d.status = 'ENABLED'
                                            """,
                                            (_tid, _sc["issuer"], _sc["tenant_id"], _sc["owner_subject"]),
                                        ).fetchall()
                                    keys_out: list[str] = []
                                    vecs_out: list[np.ndarray] = []
                                    exp_dim: int | None = None
                                    for r in rows:
                                        try:
                                            meta = json.loads(r[2] or "{}")
                                        except Exception:
                                            continue
                                        if not isinstance(meta, dict) or meta.get("enabled") is False:
                                            continue
                                        if str(meta.get("embedding_model") or "") != _model:
                                            continue
                                        decoded = decode_vector_b64(str(meta.get("embedding_b64") or ""), expected_dim=exp_dim)
                                        if decoded is None:
                                            continue
                                        if exp_dim is None:
                                            exp_dim = int(decoded.size)
                                        keys_out.append(make_chunk_key(_is_shared, str(r[0]), int(r[1])))
                                        vecs_out.append(decoded)
                                    if not vecs_out:
                                        return [], np.zeros((0, 0), dtype=np.float32)
                                    return keys_out, np.vstack(vecs_out)

                                hits = rag_vector_cache.search_scope(
                                    db_path,
                                    s_key,
                                    target_model,
                                    fp,
                                    q_vec,
                                    _load_vec_matrix,
                                    top_n=candidate_limit,
                                    min_sim=resolve_rag_tuning_params()["vector_min_sim"],
                                )
                                for ck, sim in hits:
                                    matched_chunk_keys.add(ck)
                                    prev = vec_scores_by_ckey.get(ck)
                                    if prev is None or sim > prev:
                                        vec_scores_by_ckey[ck] = sim
                except Exception as exc:
                    logger.warning("RAG PostgreSQL vector search failed (falling back to lexical): %s", exc)
                    vector_search_executed = True

            if not matched_chunk_keys:
                return []

            private_needed: dict[str, set[int]] = {}
            shared_needed: dict[str, set[int]] = {}
            for ck in matched_chunk_keys:
                parsed = parse_chunk_key(ck)
                if parsed is None:
                    continue
                is_shared, doc_key, c_idx = parsed
                target_map = shared_needed if is_shared else private_needed
                idx_set = target_map.setdefault(doc_key, set())
                idx_set.add(c_idx)
                if c_idx > 0:
                    idx_set.add(c_idx - 1)
                idx_set.add(c_idx + 1)

            candidate_chunks: list[dict[str, Any]] = []
            precomputed_vec_by_cid: dict[str, float] = {}

            for batch in iter_doc_index_batches(private_needed, max_params=200):
                or_clauses: list[str] = []
                params: list[Any] = []
                for doc_key, idx_list in batch:
                    placeholders = ",".join("?" for _ in idx_list)
                    or_clauses.append(f"(c.document_key = ? AND c.chunk_index IN ({placeholders}))")
                    params.append(doc_key)
                    params.extend(idx_list)
                rows = conn.execute(
                    f"""
                    SELECT c.document_key, c.document_id, c.chunk_index, c.content, c.metadata_json, d.name
                    FROM rag_chunks c
                    JOIN rag_documents d ON d.document_key = c.document_key
                    WHERE d.status = 'ENABLED' AND ({' OR '.join(or_clauses)})
                    """,
                    tuple(params),
                ).fetchall()
                for r in rows:
                    try:
                        meta = json.loads(r[4] or "{}")
                        if not isinstance(meta, dict):
                            meta = {}
                    except Exception:
                        meta = {}
                    if meta.get("enabled") is False:
                        continue
                    c_idx = int(r[2])
                    cid = str(meta.get("chunk_id") or f"{r[1]}_c{c_idx}")
                    chk_dict: dict[str, Any] = {
                        "chunk_id": cid,
                        "doc_id": str(r[1]),
                        "doc_name": str(meta.get("doc_name") or r[5] or ""),
                        "index": c_idx,
                        "title": str(meta.get("title") or r[5] or ""),
                        "content": str(r[3] or ""),
                        "tokens": meta.get("tokens") if isinstance(meta.get("tokens"), list) else [],
                        "token_count": int(meta.get("token_count") or 0),
                        "enabled": True,
                        "kb_scope": "private",
                        "kb_name": "私有知识库",
                    }
                    if meta.get("source_type"):
                        chk_dict["source_type"] = str(meta["source_type"])
                    if isinstance(meta.get("negative_questions"), list) and meta.get("negative_questions"):
                        chk_dict["negative_questions"] = list(meta["negative_questions"])
                    candidate_chunks.append(chk_dict)
                    ck = make_chunk_key(False, str(r[0]), c_idx)
                    if ck in vec_scores_by_ckey:
                        precomputed_vec_by_cid[cid] = vec_scores_by_ckey[ck]

            for batch in iter_doc_index_batches(shared_needed, max_params=200):
                or_clauses = []
                params = []
                for doc_key, idx_list in batch:
                    placeholders = ",".join("?" for _ in idx_list)
                    or_clauses.append(f"(c.document_key = ? AND c.chunk_index IN ({placeholders}))")
                    params.append(doc_key)
                    params.extend(idx_list)
                rows = conn.execute(
                    f"""
                    SELECT c.document_key, c.chunk_index, c.metadata_json, d.kb_id, k.name AS kb_name
                    FROM shared_kb_chunks c
                    JOIN shared_kb_documents d ON d.document_key = c.document_key
                    JOIN shared_knowledge_bases k ON k.kb_id = d.kb_id
                    WHERE d.status = 'ENABLED' AND ({' OR '.join(or_clauses)})
                    """,
                    tuple(params),
                ).fetchall()
                for r in rows:
                    try:
                        chk = json.loads(r[2] or "{}")
                    except Exception:
                        continue
                    if not isinstance(chk, dict) or chk.get("enabled", True) is False:
                        continue
                    c_idx = int(r[1])
                    cid = str(chk.get("chunk_id") or f"{chk.get('doc_id', 'sdoc')}_c{c_idx}")
                    chk["chunk_id"] = cid
                    chk["kb_scope"] = "shared"
                    chk["kb_id"] = str(r[3])
                    chk["kb_name"] = str(r[4])
                    candidate_chunks.append(chk)
                    ck = make_chunk_key(True, str(r[0]), c_idx)
                    if ck in vec_scores_by_ckey:
                        precomputed_vec_by_cid[cid] = vec_scores_by_ckey[ck]
        finally:
            conn.close()

        return self._score_chunks(
            candidate_chunks,
            clean_query,
            top_k=top_k,
            min_score=min_score,
            precomputed_vector_scores=precomputed_vec_by_cid if vector_search_executed else None,
            skip_vector_search=vector_search_executed,
            shared_kb_limits=shared_kb_limits,
        )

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
        - SQLite 下优先走持久化 FTS5 索引 + 缓存 float32 向量矩阵（仅回表命中切片及其 ±1 邻居）
        - PostgreSQL 或 FTS5 不可用时自动回退全量内存扫描
        - 向量或重排未启用/异常时自动无感降级为 BM25
        """
        if not self._bot_scope_matches_runtime(bot_id):
            return []
        clean_query = (query or "").strip()
        if not clean_query:
            return []

        scope = self._metadata_scope(bot_id)
        linked_ids: list[str] = []
        shared_kb_limits: dict[str, tuple[int, float]] = {}
        if include_shared:
            try:
                from .shared_kb import SharedKnowledgeService

                shared_svc = SharedKnowledgeService(self)
                all_tenant_kbs = shared_svc.list_kbs(
                    issuer=scope.get("issuer"),
                    tenant_id=scope.get("tenant_id"),
                )
                kb_by_id = {str(kb["kb_id"]): kb for kb in all_tenant_kbs}
                if shared_kb_ids is None:
                    linked_ids = shared_svc.list_bot_linked_kb_ids(
                        bot_id,
                        issuer=scope.get("issuer"),
                        tenant_id=scope.get("tenant_id"),
                        owner_subject=scope.get("owner_subject", ""),
                    )
                else:
                    linked_ids = [kid for kid in shared_kb_ids if kid in kb_by_id]
                for kid in linked_ids:
                    kb_meta = kb_by_id.get(kid)
                    if kb_meta is not None:
                        shared_kb_limits[kid] = (
                            max(1, int(kb_meta.get("retrieval_top_k", 4) or 4)),
                            max(0.0, float(0.05 if kb_meta.get("retrieval_min_score") is None else kb_meta.get("retrieval_min_score"))),
                        )
            except Exception as exc:
                logger.warning("Shared KB lookup failed for bot %s: %s", bot_id, exc)

        from ..runtime_context import record_rag_trace

        started_ns = time.time_ns()

        # Fast path: SQLite FTS5 + cached vector matrix
        fast_results = self._search_scoped_sqlite(
            clean_query,
            top_k=top_k,
            min_score=min_score,
            bot_id=bot_id if include_private else None,
            private_scope=scope if include_private else None,
            shared_kb_ids=linked_ids if include_shared else [],
            shared_issuer=str(scope.get("issuer") or ""),
            shared_tenant_id=str(scope.get("tenant_id") or ""),
            shared_kb_limits=shared_kb_limits or None,
        )
        if fast_results is not None:
            ended_ns = time.time_ns()
            record_rag_trace(
                {
                    "backend": "sqlite_fts5",
                    "mode": str(fast_results[0].get("retrieval_mode") or "bm25") if fast_results else "bm25",
                    "result_count": len(fast_results),
                    "elapsed_ms": round((ended_ns - started_ns) / 1_000_000.0, 2),
                    "started_at_ns": started_ns,
                    "ended_at_ns": ended_ns,
                    "query_preview": clean_query[:120],
                }
            )
            return fast_results

        # Fast path: PostgreSQL sidecar tsvector/GIN (+ optional pgvector)
        pg_results = self._search_scoped_postgres(
            clean_query,
            top_k=top_k,
            min_score=min_score,
            bot_id=bot_id if include_private else None,
            private_scope=scope if include_private else None,
            shared_kb_ids=linked_ids if include_shared else [],
            shared_issuer=str(scope.get("issuer") or ""),
            shared_tenant_id=str(scope.get("tenant_id") or ""),
            shared_kb_limits=shared_kb_limits or None,
        )
        if pg_results is not None:
            ended_ns = time.time_ns()
            record_rag_trace(
                {
                    "backend": "pg_tsvector",
                    "mode": str(pg_results[0].get("retrieval_mode") or "bm25") if pg_results else "bm25",
                    "result_count": len(pg_results),
                    "elapsed_ms": round((ended_ns - started_ns) / 1_000_000.0, 2),
                    "started_at_ns": started_ns,
                    "ended_at_ns": ended_ns,
                    "query_preview": clean_query[:120],
                }
            )
            return pg_results

        # Fallback path: non-FTS5 / degraded backend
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

        if include_shared and linked_ids:
            try:
                from .shared_kb import SharedKnowledgeService

                combined.extend(
                    SharedKnowledgeService(self).list_chunks_for_kbs(
                        linked_ids,
                        issuer=scope.get("issuer"),
                        tenant_id=scope.get("tenant_id"),
                    )
                )
            except Exception as exc:
                logger.warning("Shared KB lookup failed for bot %s: %s", bot_id, exc)

        fallback_results = self._score_chunks(
            combined,
            clean_query,
            top_k=top_k,
            min_score=min_score,
            shared_kb_limits=shared_kb_limits or None,
        )
        ended_ns = time.time_ns()
        record_rag_trace(
            {
                "backend": "memory_fallback",
                "mode": str(fallback_results[0].get("retrieval_mode") or "bm25") if fallback_results else "bm25",
                "result_count": len(fallback_results),
                "elapsed_ms": round((ended_ns - started_ns) / 1_000_000.0, 2),
                "started_at_ns": started_ns,
                "ended_at_ns": ended_ns,
                "query_preview": clean_query[:120],
            }
        )
        return fallback_results

    def inspect_embedding_health(
        self,
        chunks: list[dict[str, Any]],
        emb_cfg: dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """Inspect whether stored chunks match the currently configured embedding model."""
        if emb_cfg is None:
            emb_cfg, _ = self._resolve_rag_configs()
        enabled = bool(
            emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url")
        )
        active_model = str(emb_cfg.get("model_name") or "").strip() if enabled else ""
        total = len(chunks)
        matched = 0
        mismatched = 0
        unindexed = 0
        if enabled:
            for c in chunks:
                b64 = str(c.get("embedding_b64") or "")
                model = str(c.get("embedding_model") or "").strip()
                if not b64:
                    unindexed += 1
                elif model != active_model:
                    mismatched += 1
                else:
                    matched += 1
        stale = mismatched + unindexed if enabled else 0
        warnings: list[str] = []
        if enabled and stale > 0:
            parts: list[str] = []
            if mismatched > 0:
                parts.append(f"{mismatched} 个切片向量模型与当前模型（{active_model}）不一致")
            if unindexed > 0:
                parts.append(f"{unindexed} 个切片尚未构建向量")
            warnings.append(f"检测到{'、'.join(parts)}，建议点击「重建向量」以恢复完整语义召回。")
        return {
            "embedding_configured": enabled,
            "active_model": active_model,
            "total_chunks": total,
            "matched_chunks": matched,
            "mismatched_chunks": mismatched,
            "unindexed_chunks": unindexed,
            "stale_chunks": stale,
            "warnings": warnings,
        }

    def collect_search_warnings(
        self,
        bot_id: str,
        *,
        include_shared: bool = True,
        shared_kb_ids: Optional[List[str]] = None,
        include_private: bool = True,
    ) -> list[str]:
        """Return non-fatal warnings (e.g. stale/mismatched embeddings) for a search scope."""
        emb_cfg, _ = self._resolve_rag_configs()
        if not (emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url")):
            return []
        if not self._bot_scope_matches_runtime(bot_id):
            return []
        scope = self._metadata_scope(bot_id)
        chunks: list[dict[str, Any]] = []
        if include_private:
            chunks.extend(
                c
                for c in self.metadata_store.list_rag_chunks(bot_id, enabled_only=True, **scope)
                if c.get("enabled") is not False
            )
        if include_shared:
            with suppress(Exception):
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
                    chunks.extend(
                        shared_svc.list_chunks_for_kbs(
                            linked_ids,
                            issuer=scope.get("issuer"),
                            tenant_id=scope.get("tenant_id"),
                        )
                    )
        return list(self.inspect_embedding_health(chunks, emb_cfg).get("warnings") or [])

    def _expand_and_merge_results(
        self,
        selected_pairs: list[tuple[str, float]],
        chunk_by_id: dict[str, dict[str, Any]],
        active_chunks: list[dict[str, Any]],
        *,
        bm25_scores: dict[str, float],
        vector_scores: dict[str, float],
        rerank_scores: dict[str, float],
        faq_boosted_ids: set[str],
        retrieval_mode: str,
        clean_query: str = "",
    ) -> List[Dict[str, Any]]:
        """Merge consecutive hit chunks from the same doc and expand short chunks with neighbors."""
        if not selected_pairs:
            return []

        # Lookup table over all active chunks in this search call (zero extra DB reads).
        doc_chunk_lookup: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        for raw_c in active_chunks:
            scope = str(raw_c.get("kb_scope") or "private")
            kb_id = str(raw_c.get("kb_id") or "")
            doc_id = str(raw_c.get("doc_id") or "")
            c_idx = int(raw_c.get("index", raw_c.get("chunk_index", 0)) or 0)
            if doc_id:
                doc_chunk_lookup[(scope, kb_id, doc_id, c_idx)] = raw_c

        # Group selected hits by document while tracking original rank order.
        grouped: dict[tuple[str, str, str], list[tuple[int, str, float, int]]] = {}
        for rank_pos, (cid, score) in enumerate(selected_pairs):
            c = chunk_by_id[cid]
            scope = str(c.get("kb_scope") or "private")
            kb_id = str(c.get("kb_id") or "")
            doc_id = str(c.get("doc_id") or "")
            c_idx = int(c.get("index", c.get("chunk_index", 0)) or 0)
            grouped.setdefault((scope, kb_id, doc_id), []).append((c_idx, cid, float(score), rank_pos))

        merged_entries: list[tuple[float, int, Dict[str, Any]]] = []
        for (scope, kb_id, doc_id), items in grouped.items():
            items.sort(key=lambda t: t[0])
            # Partition into runs of consecutive chunk indices.
            runs: list[list[tuple[int, str, float, int]]] = []
            for item in items:
                if runs and item[0] == runs[-1][-1][0] + 1:
                    runs[-1].append(item)
                elif runs and item[0] == runs[-1][-1][0]:
                    # Deduplicate identical chunk index keeping higher score.
                    if item[2] > runs[-1][-1][2]:
                        runs[-1][-1] = item
                else:
                    runs.append([item])

            for run in runs:
                best_item = max(run, key=lambda t: (t[2], -t[3]))
                best_cid = best_item[1]
                best_score = best_item[2]
                best_rank = min(t[3] for t in run)
                base_c = chunk_by_id[best_cid]
                hit_indices = [t[0] for t in run]
                start_idx = hit_indices[0]
                end_idx = hit_indices[-1]
                parts = [str(chunk_by_id[t[1]].get("content") or "") for t in run]
                merged_content = _join_text_with_overlap(parts)

                # Short-chunk neighbor expansion for non-FAQ hits.
                expanded_start = start_idx
                expanded_end = end_idx
                is_faq = str(base_c.get("source_type") or "").lower() == "faq"
                if (
                    doc_id
                    and not is_faq
                    and len(merged_content) < _SHORT_CHUNK_EXPAND_THRESHOLD
                ):
                    cur_text = merged_content
                    prev_c = doc_chunk_lookup.get((scope, kb_id, doc_id, expanded_start - 1))
                    next_c = doc_chunk_lookup.get((scope, kb_id, doc_id, expanded_end + 1))
                    if prev_c is not None and len(cur_text) < _NEIGHBOR_EXPAND_MAX_CHARS:
                        prev_text = str(prev_c.get("content") or "").strip()
                        if prev_text:
                            remaining = _NEIGHBOR_EXPAND_MAX_CHARS - len(cur_text)
                            if len(prev_text) > remaining:
                                prev_slice = prev_text[-remaining:]
                            else:
                                prev_slice = prev_text
                            candidate_joined = _join_text_with_overlap([prev_slice, cur_text])
                            if candidate_joined != cur_text:
                                cur_text = candidate_joined
                                expanded_start -= 1
                    if next_c is not None and len(cur_text) < _NEIGHBOR_EXPAND_MAX_CHARS:
                        next_text = str(next_c.get("content") or "").strip()
                        if next_text:
                            remaining = _NEIGHBOR_EXPAND_MAX_CHARS - len(cur_text)
                            if len(next_text) > remaining:
                                next_slice = next_text[:remaining]
                            else:
                                next_slice = next_text
                            candidate_joined = _join_text_with_overlap([cur_text, next_slice])
                            if candidate_joined != cur_text:
                                cur_text = candidate_joined
                                expanded_end += 1
                    merged_content = cur_text

                # Same-section parent completion for non-FAQ hits sharing exact heading breadcrumb.
                base_title = str(base_c.get("title") or "").strip()
                if doc_id and not is_faq and base_title and len(merged_content) < _SECTION_EXPAND_MAX_CHARS:
                    cur_text = merged_content
                    prev_c = doc_chunk_lookup.get((scope, kb_id, doc_id, expanded_start - 1))
                    if prev_c is not None and str(prev_c.get("title") or "").strip() == base_title:
                        prev_text = str(prev_c.get("content") or "").strip()
                        if prev_text and len(cur_text) + len(prev_text) + 2 <= _SECTION_EXPAND_MAX_CHARS:
                            joined = _join_text_with_overlap([prev_text, cur_text])
                            if joined != cur_text:
                                cur_text = joined
                                expanded_start -= 1
                    next_c = doc_chunk_lookup.get((scope, kb_id, doc_id, expanded_end + 1))
                    if next_c is not None and str(next_c.get("title") or "").strip() == base_title:
                        next_text = str(next_c.get("content") or "").strip()
                        if next_text and len(cur_text) + len(next_text) + 2 <= _SECTION_EXPAND_MAX_CHARS:
                            joined = _join_text_with_overlap([cur_text, next_text])
                            if joined != cur_text:
                                cur_text = joined
                                expanded_end += 1
                    merged_content = cur_text

                doc_name = str(base_c.get("doc_name") or "知识文档")
                kb_name = str(base_c.get("kb_name") or ("共享知识库" if scope == "shared" else "私有知识库"))
                citation = (
                    f"[共享库:{kb_name}/{doc_name}#{start_idx}]"
                    if scope == "shared"
                    else f"[{doc_name}#{start_idx}]"
                )
                entry: Dict[str, Any] = {
                    "chunk_id": best_cid,
                    "doc_id": base_c.get("doc_id"),
                    "doc_name": doc_name,
                    "chunk_index": start_idx,
                    "kb_scope": scope,
                    "kb_id": base_c.get("kb_id"),
                    "kb_name": kb_name,
                    "citation": citation,
                    "title": base_c.get("title"),
                    "content": merged_content,
                    "score": round(float(best_score), 4),
                    "retrieval_mode": retrieval_mode,
                    "bm25_score": round(bm25_scores[best_cid], 3) if best_cid in bm25_scores else None,
                    "vector_score": round(vector_scores[best_cid], 4) if best_cid in vector_scores else None,
                    "rerank_score": round(rerank_scores[best_cid], 4) if best_cid in rerank_scores else None,
                }
                if len(hit_indices) > 1:
                    entry["merged_chunk_indices"] = hit_indices
                if expanded_start != start_idx or expanded_end != end_idx:
                    entry["expanded_range"] = [expanded_start, expanded_end]
                if any(t[1] in faq_boosted_ids for t in run):
                    entry["faq_boosted"] = True
                if is_faq and (
                    _faq_exact_question_match(merged_content, clean_query)
                    or rerank_scores.get(best_cid, 0.0) >= 0.85
                    or vector_scores.get(best_cid, 0.0) >= 0.88
                    or (retrieval_mode != "bm25" and best_score >= _FAQ_DIRECT_HIT_SCORE_THRESHOLD)
                ):
                    entry["faq_direct_hit"] = True
                if str(base_c.get("source_type") or ""):
                    entry["source_type"] = str(base_c.get("source_type"))
                merged_entries.append((best_score, best_rank, entry))

        merged_entries.sort(key=lambda t: (-t[0], t[1]))
        return [t[2] for t in merged_entries]

    def _score_chunks(
        self,
        active_chunks: list[dict[str, Any]],
        clean_query: str,
        *,
        top_k: int = 4,
        min_score: float = 0.05,
        precomputed_vector_scores: dict[str, float] | None = None,
        skip_vector_search: bool = False,
        shared_kb_limits: dict[str, tuple[int, float]] | None = None,
    ) -> List[Dict[str, Any]]:
        if not active_chunks or not (clean_query or "").strip():
            return []

        norm_query_exact = _normalize_negative_q(clean_query)
        chunk_by_id: dict[str, dict[str, Any]] = {}
        token_sets: dict[str, set[str]] = {}
        for pos, c in enumerate(active_chunks):
            # Exact negative-question exclusion for FAQ chunks.
            neg_qs = c.get("negative_questions")
            if neg_qs and isinstance(neg_qs, list):
                if any(_normalize_negative_q(nq) == norm_query_exact for nq in neg_qs if nq):
                    continue
            cid = str(c.get("chunk_id") or f"{c.get('doc_id', 'doc')}_c{c.get('index', pos)}")
            c_copy = dict(c)
            c_copy["chunk_id"] = cid
            chunk_by_id[cid] = c_copy
            toks = c_copy.get("tokens")
            if isinstance(toks, list) and toks:
                token_sets[cid] = {str(t) for t in toks}
            else:
                token_sets[cid] = set(tokenize(f"{c_copy.get('title', '')} {c_copy.get('content', '')}"))

        if not chunk_by_id:
            return []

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
            has_multi_char_qt = any(len(qt) >= 2 for qt in unique_qt)
            for cid, c in chunk_by_id.items():
                c_tokens = c.get("tokens", [])
                doc_len = len(c_tokens)
                score = 0.0
                token_freq: Dict[str, int] = {}
                for t in c_tokens:
                    token_freq[t] = token_freq.get(t, 0) + 1
                matched_multi_char = False
                for qt in query_tokens:
                    n_qt = df.get(qt, 0)
                    if n_qt == 0:
                        continue
                    idf = math.log(1.0 + (N - n_qt + 0.5) / (n_qt + 0.5))
                    tf = token_freq.get(qt, 0)
                    if tf > 0:
                        if len(qt) >= 2:
                            matched_multi_char = True
                        score += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (doc_len / avgdl)))
                title = str(c.get("title") or "").lower()
                for qt in query_tokens:
                    if len(qt) >= 2 and qt in title:
                        matched_multi_char = True
                        score += 0.8
                if has_multi_char_qt and not matched_multi_char:
                    continue
                if score >= min_score:
                    bm25_scores[cid] = score

        bm25_ranked = sorted(bm25_scores.items(), key=lambda x: x[1], reverse=True)

        # 2. Embedding 向量语义打分（优先复用缓存矩阵结果；未启用或调用异常时自动降级）
        tuning = resolve_rag_tuning_params()
        emb_cfg, rerank_cfg = self._resolve_rag_configs()
        vector_scores: dict[str, float] = {}
        if precomputed_vector_scores is not None:
            for cid, sim_val in precomputed_vector_scores.items():
                if cid in chunk_by_id and sim_val >= tuning["vector_min_sim"]:
                    vector_scores[cid] = float(sim_val)
        elif not skip_vector_search and emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"):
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
                            if sim_val >= tuning["vector_min_sim"]:
                                vector_scores[cid] = float(sim_val)
                except Exception as exc:
                    logger.warning("RAG vector search failed (falling back to BM25): %s", exc)

        vector_ranked = sorted(vector_scores.items(), key=lambda x: x[1], reverse=True)

        # 3. 混合融合（归一化 RRF）或纯 BM25
        pool_size = min(max(top_k * 5, 25), 40)
        base_score_map: dict[str, float] = {}
        if vector_ranked:
            fused = rrf_fuse(
                bm25_ranked[:pool_size],
                vector_ranked[:pool_size],
                k=tuning["rrf_k"],
                normalize=True,
            )
            candidate_pairs = fused[:pool_size]
            for cid, n_score in candidate_pairs:
                base_score_map[cid] = float(n_score)
            retrieval_mode = "hybrid"
        else:
            candidate_pairs = bm25_ranked[:pool_size]
            for cid, raw_bm25 in candidate_pairs:
                base_score_map[cid] = raw_bm25 / (raw_bm25 + _BM25_NORM_PIVOT)
            retrieval_mode = "bm25"

        if not candidate_pairs:
            return []

        # 4. 可选 Reranker 精排：Passage 清洗 + 复合分 + 阈值降级/top1 兜底
        rerank_scores: dict[str, float] = {}
        if (
            rerank_cfg.get("enabled")
            and rerank_cfg.get("model_name")
            and rerank_cfg.get("base_url")
            and len(candidate_pairs) > 1
        ):
            cand_ids = [cid for cid, _ in candidate_pairs]
            cand_texts = [
                clean_passage_for_rerank(
                    f"{chunk_by_id[cid].get('title', '')}\n{chunk_by_id[cid].get('content', '')}".strip()
                )
                for cid in cand_ids
            ]
            try:
                reranked = rerank_documents(
                    clean_query,
                    cand_texts,
                    model_name=str(rerank_cfg["model_name"]),
                    base_url=str(rerank_cfg["base_url"]),
                    api_key=str(rerank_cfg.get("api_key") or ""),
                    top_n=len(cand_ids),
                    db_path=self.database_path,
                    http_client=self._http_client,
                )
                if reranked:
                    scored_raw: list[tuple[str, float, float]] = []
                    for doc_idx, r_score in reranked:
                        cid = cand_ids[doc_idx]
                        rerank_scores[cid] = r_score
                        base_s = base_score_map.get(cid, 0.0)
                        composite = max(
                            0.0,
                            min(
                                1.0,
                                tuning["rerank_model_weight"] * r_score
                                + tuning["rerank_base_weight"] * base_s,
                            ),
                        )
                        scored_raw.append((cid, r_score, composite))
                    # 阈值过滤：主阈值 -> 降级 -> top1 兜底
                    filtered = [t for t in scored_raw if t[1] >= tuning["rerank_primary"]]
                    if not filtered:
                        filtered = [t for t in scored_raw if t[1] >= tuning["rerank_degraded"]]
                    if not filtered and scored_raw:
                        top_one = max(scored_raw, key=lambda t: t[1])
                        if top_one[1] >= tuning["rerank_fallback_top1"]:
                            filtered = [top_one]
                    if filtered:
                        filtered.sort(key=lambda t: t[2], reverse=True)
                        candidate_pairs = [(cid, comp) for cid, _, comp in filtered]
                        retrieval_mode = f"{retrieval_mode}+rerank"
            except Exception as exc:
                logger.warning("RAG rerank failed (keeping %s order): %s", retrieval_mode, exc)

        # 5. FAQ 温和加权（不封顶到 1.0，避免高分 FAQ 彼此打平）
        faq_boosted_ids: set[str] = set()
        boosted_pairs: list[tuple[str, float]] = []
        for cid, sc in candidate_pairs:
            if str(chunk_by_id[cid].get("source_type") or "").lower() == "faq":
                boosted_pairs.append((cid, float(sc) * _FAQ_SCORE_BOOST))
                faq_boosted_ids.add(cid)
            else:
                boosted_pairs.append((cid, float(sc)))
        boosted_pairs.sort(key=lambda item: item[1], reverse=True)

        # 5b. 可选：应用共享知识库级 retrieval_top_k / retrieval_min_score 约束
        if shared_kb_limits:
            kept_per_kb: dict[str, int] = {}
            limited_pairs: list[tuple[str, float]] = []
            for cid, sc in boosted_pairs:
                chk_meta = chunk_by_id[cid]
                if str(chk_meta.get("kb_scope") or "private") == "shared":
                    kb_id = str(chk_meta.get("kb_id") or "")
                    limit_pair = shared_kb_limits.get(kb_id)
                    if limit_pair is not None:
                        kb_top_k, kb_min_score = limit_pair
                        if float(sc) < max(0.0, float(kb_min_score)):
                            continue
                        used = kept_per_kb.get(kb_id, 0)
                        if used >= max(1, int(kb_top_k)):
                            continue
                        kept_per_kb[kb_id] = used + 1
                limited_pairs.append((cid, sc))
            boosted_pairs = limited_pairs
            if not boosted_pairs:
                return []

        # 6. MMR 多样性去重（避免同一文档的相邻碎片霸榜）
        selected_pairs = select_mmr(
            boosted_pairs,
            top_k=top_k,
            lambda_mult=tuning["mmr_lambda"],
            token_sets=token_sets,
        )

        # 7. 顺序块合并 + 短块邻居扩展 + 组装返回结构
        return self._expand_and_merge_results(
            selected_pairs,
            chunk_by_id,
            active_chunks,
            bm25_scores=bm25_scores,
            vector_scores=vector_scores,
            rerank_scores=rerank_scores,
            faq_boosted_ids=faq_boosted_ids,
            retrieval_mode=retrieval_mode,
            clean_query=clean_query,
        )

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
