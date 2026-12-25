"""Hybrid RAG primitives: vector encoding, cosine search, RRF fusion, embedding & rerank clients."""

from __future__ import annotations

import base64
import logging
from collections.abc import Sequence
from typing import Any

import httpx2
import numpy as np

from .model_url_guard import create_guarded_httpx_client, validate_model_base_url

logger = logging.getLogger("tim.agent.rag_embeddings")

DEFAULT_RRF_K = 60
DEFAULT_VECTOR_MIN_SIMILARITY = 0.15


def encode_vector_b64(vec: Sequence[float] | np.ndarray) -> tuple[str, int]:
    """L2-normalize a vector, encode as little-endian float32 base64, and return ``(b64, dim)``."""
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        raise ValueError("向量为空或包含非法数值")
    norm = float(np.linalg.norm(arr))
    if norm > 0.0:
        arr = arr / norm
    return base64.b64encode(arr.tobytes()).decode("ascii"), int(arr.size)


def decode_vector_b64(b64_str: str, expected_dim: int | None = None) -> np.ndarray | None:
    """Decode a base64-encoded float32 vector; return ``None`` on invalid payload or dim mismatch."""
    if not b64_str or not isinstance(b64_str, str):
        return None
    try:
        raw = base64.b64decode(b64_str.encode("ascii"), validate=True)
        if not raw or len(raw) % 4 != 0:
            return None
        arr = np.frombuffer(raw, dtype=np.float32).copy()
    except Exception:
        return None
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    if expected_dim is not None and arr.size != expected_dim:
        return None
    return arr


def cosine_similarity_batch(query_vec: np.ndarray, doc_matrix: np.ndarray) -> np.ndarray:
    """Compute cosine similarity between a query vector and a row-wise document matrix."""
    q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
    q_norm = float(np.linalg.norm(q))
    if q_norm > 0.0:
        q = q / q_norm
    mat = np.asarray(doc_matrix, dtype=np.float32)
    if mat.ndim != 2 or mat.shape[0] == 0:
        return np.zeros((0,), dtype=np.float32)
    if mat.shape[1] != q.shape[0]:
        raise ValueError(f"向量维度不匹配: query={q.shape[0]}, doc={mat.shape[1]}")
    norms = np.linalg.norm(mat, axis=1)
    safe_norms = np.where(norms > 0.0, norms, 1.0)
    sims = (mat @ q) / safe_norms
    return np.where(norms > 0.0, sims, 0.0).astype(np.float32)


def rrf_fuse(
    bm25_ranked: list[tuple[str, float]],
    vector_ranked: list[tuple[str, float]],
    *,
    k: int = DEFAULT_RRF_K,
    bm25_weight: float = 1.0,
    vector_weight: float = 1.2,
) -> list[tuple[str, float]]:
    """Fuse BM25 and dense vector rankings via Reciprocal Rank Fusion (RRF)."""
    scores: dict[str, float] = {}
    for rank, (chunk_id, _raw_score) in enumerate(bm25_ranked, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + bm25_weight / (k + rank)
    for rank, (chunk_id, _raw_score) in enumerate(vector_ranked, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + vector_weight / (k + rank)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


def _embedding_endpoint_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    low = clean.lower()
    if low.endswith("/embeddings") or low.endswith("/api/embed"):
        return clean
    if low.endswith("/v1"):
        return f"{clean}/embeddings"
    return f"{clean}/v1/embeddings"


def _rerank_endpoint_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    low = clean.lower()
    if low.endswith("/rerank") or low.endswith("/reranks"):
        return clean
    if low.endswith("/v1"):
        return f"{clean}/rerank"
    return f"{clean}/v1/rerank"


def resolve_rag_endpoint_credentials(llm_cfg: Any, sub_cfg: Any) -> tuple[str, str]:
    """Resolve ``(base_url, api_key)`` for an Embedding or Rerank config.

    Supports reusing the active global provider, any saved provider profile,
    or an explicit custom endpoint/key without leaking credentials across hosts.
    """
    source = str(getattr(sub_cfg, "provider", "") or "").strip()
    custom_base = str(getattr(sub_cfg, "base_url", "") or "").strip()
    custom_key = str(getattr(sub_cfg, "api_key", "") or "").strip()

    global_provider = str(getattr(llm_cfg, "provider", "") or "").strip()
    global_base = str(getattr(llm_cfg, "base_url", "") or "").strip()
    global_key = str(getattr(llm_cfg, "api_key", "") or "").strip()
    profiles = getattr(llm_cfg, "provider_profiles", None) or {}

    def _lookup_profile(pid: str) -> tuple[str, str]:
        pid_low = pid.lower()
        if pid_low == global_provider.lower():
            return global_base, global_key
        for p_key, p_val in profiles.items():
            if str(p_key or "").strip().lower() == pid_low:
                return (
                    str(getattr(p_val, "base_url", "") or "").strip(),
                    str(getattr(p_val, "api_key", "") or "").strip(),
                )
        return "", ""

    if source.lower() == "custom" or (not source and custom_base):
        base = custom_base or global_base
        key = custom_key or (
            global_key
            if (not custom_base or custom_base.rstrip("/") == global_base.rstrip("/"))
            else ""
        )
        return base, key

    if source:
        prof_base, prof_key = _lookup_profile(source)
        return (prof_base or custom_base), (prof_key or custom_key)

    return global_base, (custom_key or global_key)


def resolve_rag_runtime_configs(bot_manager: Any | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve effective ``(embedding_cfg, rerank_cfg)`` inheriting active or selected provider."""
    mgr = bot_manager
    if mgr is None:
        try:
            from .bot_manager import bot_manager as default_mgr

            mgr = default_mgr
        except Exception:
            mgr = None
    if mgr is None or not hasattr(mgr, "get_llm_config"):
        return (
            {"enabled": False, "provider": "", "model_name": "", "base_url": "", "api_key": ""},
            {"enabled": False, "provider": "", "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
        )
    try:
        llm_cfg = mgr.get_llm_config()
    except Exception:
        return (
            {"enabled": False, "provider": "", "model_name": "", "base_url": "", "api_key": ""},
            {"enabled": False, "provider": "", "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
        )
    emb = getattr(llm_cfg, "embedding", None)
    rerank = getattr(llm_cfg, "rerank", None)
    emb_base, emb_key = resolve_rag_endpoint_credentials(llm_cfg, emb)
    rerank_base, rerank_key = resolve_rag_endpoint_credentials(llm_cfg, rerank)
    emb_cfg = {
        "enabled": bool(getattr(emb, "enabled", False)),
        "provider": str(getattr(emb, "provider", "") or "").strip(),
        "model_name": str(getattr(emb, "model_name", "") or "").strip(),
        "base_url": emb_base,
        "api_key": emb_key,
    }
    rerank_cfg = {
        "enabled": bool(getattr(rerank, "enabled", False)),
        "provider": str(getattr(rerank, "provider", "") or "").strip(),
        "model_name": str(getattr(rerank, "model_name", "") or "").strip(),
        "base_url": rerank_base,
        "api_key": rerank_key,
        "top_n": max(1, min(20, int(getattr(rerank, "top_n", 4) or 4))),
    }
    return emb_cfg, rerank_cfg


def embed_texts(
    texts: list[str],
    *,
    model_name: str,
    base_url: str,
    api_key: str = "",
    db_path: str | None = None,
    batch_size: int = 32,
    timeout: float = 20.0,
    http_client: Any | None = None,
) -> list[np.ndarray]:
    """Request normalized float32 embeddings using OpenAI `/v1/embeddings` or Ollama `/api/embed`."""
    if not texts:
        return []
    safe_base = base_url.strip()
    if http_client is None:
        safe_base = validate_model_base_url(safe_base, db_path=db_path)
    url = _embedding_endpoint_url(safe_base)
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"

    is_ollama_native = url.lower().endswith("/api/embed")
    client = http_client or create_guarded_httpx_client(timeout=timeout)
    owns_client = http_client is None
    vectors: list[np.ndarray] = []
    try:
        step = max(1, int(batch_size or 32))
        for start in range(0, len(texts), step):
            batch = texts[start : start + step]
            payload = (
                {"model": model_name, "input": batch}
                if is_ollama_native
                else {"model": model_name, "input": batch}
            )
            resp = client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                detail = (getattr(resp, "text", "") or "")[:300]
                raise RuntimeError(f"Embedding 请求失败 (HTTP {resp.status_code}): {detail}")
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                items = sorted(
                    (item for item in body["data"] if isinstance(item, dict)),
                    key=lambda item: int(item.get("index", 0) or 0),
                )
                if len(items) != len(batch):
                    raise RuntimeError("Embedding 返回向量数量与输入不一致")
                for item in items:
                    arr = np.asarray(item.get("embedding") or [], dtype=np.float32).reshape(-1)
                    if arr.size == 0 or not np.all(np.isfinite(arr)):
                        raise RuntimeError("Embedding 返回空或非法向量")
                    norm = float(np.linalg.norm(arr))
                    vectors.append(arr / norm if norm > 0.0 else arr)
            elif isinstance(body, dict) and isinstance(body.get("embeddings"), list):
                embs = body["embeddings"]
                if len(embs) != len(batch):
                    raise RuntimeError("Ollama Embedding 返回向量数量与输入不一致")
                for raw_vec in embs:
                    arr = np.asarray(raw_vec or [], dtype=np.float32).reshape(-1)
                    if arr.size == 0 or not np.all(np.isfinite(arr)):
                        raise RuntimeError("Embedding 返回空或非法向量")
                    norm = float(np.linalg.norm(arr))
                    vectors.append(arr / norm if norm > 0.0 else arr)
            else:
                raise RuntimeError("Embedding 响应格式无法识别（缺少 data 或 embeddings 字段）")
    finally:
        if owns_client:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()
    return vectors


def rerank_documents(
    query: str,
    documents: list[str],
    *,
    model_name: str,
    base_url: str,
    api_key: str = "",
    top_n: int = 4,
    db_path: str | None = None,
    timeout: float = 15.0,
    http_client: Any | None = None,
) -> list[tuple[int, float]]:
    """Call a Cohere/Jina/SiliconFlow or DashScope compatible reranker endpoint.

    Returns ``[(doc_index, relevance_score), ...]`` sorted descending by score.
    """
    if not documents:
        return []
    safe_base = base_url.strip()
    if http_client is None:
        safe_base = validate_model_base_url(safe_base, db_path=db_path)
    url = _rerank_endpoint_url(safe_base)
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model_name,
        "query": query,
        "documents": documents,
        "top_n": min(max(1, int(top_n)), len(documents)),
    }

    client = http_client or create_guarded_httpx_client(timeout=timeout)
    owns_client = http_client is None
    try:
        resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            detail = (getattr(resp, "text", "") or "")[:300]
            raise RuntimeError(f"Rerank 请求失败 (HTTP {resp.status_code}): {detail}")
        body = resp.json()
    finally:
        if owns_client:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()

    raw_results = None
    if isinstance(body, dict):
        if isinstance(body.get("results"), list):
            raw_results = body["results"]
        elif isinstance(body.get("output"), dict) and isinstance(body["output"].get("results"), list):
            raw_results = body["output"]["results"]
    if not raw_results:
        raise RuntimeError("Rerank 响应格式无法识别（缺少 results 字段）")

    ranked: list[tuple[int, float]] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        idx = item.get("index")
        score = item.get("relevance_score", item.get("score"))
        if not isinstance(idx, int) or idx < 0 or idx >= len(documents):
            continue
        try:
            ranked.append((idx, float(score)))
        except (TypeError, ValueError):
            continue
    ranked.sort(key=lambda pair: pair[1], reverse=True)
    return ranked


__all__ = [
    "DEFAULT_RRF_K",
    "DEFAULT_VECTOR_MIN_SIMILARITY",
    "cosine_similarity_batch",
    "decode_vector_b64",
    "embed_texts",
    "encode_vector_b64",
    "rerank_documents",
    "resolve_rag_endpoint_credentials",
    "resolve_rag_runtime_configs",
    "rrf_fuse",
]
