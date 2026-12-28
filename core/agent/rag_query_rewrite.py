"""Conditional multi-turn query rewrite and zero-cost local query expansion for RAG."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .model_url_guard import create_guarded_httpx_client, validate_model_base_url

logger = logging.getLogger("tim.agent.rag_query_rewrite")

_FOLLOWUP_PREFIXES = (
    "那",
    "还有",
    "另外",
    "但是",
    "如果",
    "再查",
    "继续",
    "and ",
    "but ",
    "what about ",
    "how about ",
)
_ANAPHORA_CUES = (
    "它",
    "这个",
    "那个",
    "上面",
    "前面",
    "刚才",
    "上述",
    "该",
    "呢",
    "怎么办",
    "怎么处理",
    "为什么",
    "it",
    "this",
    "that",
    "they",
    "those",
    "above",
    "previous",
)
_FILLER_RE = re.compile(
    r"(?:请问一下|请问|帮我查一下|帮我看看|帮我查|查一下|怎么排查|如何排查|如何解决|怎么解决|是什么|怎么办|怎么处理|为什么|how to|what is|please|can you|could you)",
    re.IGNORECASE,
)
_IDENT_RE = re.compile(r"[A-Za-z0-9]+(?:[-_/\.][A-Za-z0-9]+)+|[a-z]+(?:[A-Z][a-z0-9]*)+")


def needs_context_query_rewrite(
    query: str,
    recent_turns: Sequence[Mapping[str, Any]] | None,
) -> bool:
    """Decide whether a query likely depends on recent history for retrieval."""
    mode = str(os.getenv("NOVA_RAG_QUERY_REWRITE", "auto") or "auto").strip().lower()
    if mode in {"off", "0", "false", "no"}:
        return False
    if not recent_turns:
        return False
    clean = str(query or "").strip()
    if len(clean) <= 1:
        return False
    low = clean.lower()
    if any(low.startswith(prefix) for prefix in _FOLLOWUP_PREFIXES):
        return True
    if len(clean) <= 28:
        for cue in _ANAPHORA_CUES:
            if cue.isascii():
                if re.search(rf"\b{re.escape(cue)}\b", low):
                    return True
            elif cue in clean:
                return True
    return False


def expand_query_locally(query: str) -> str | None:
    """Zero-cost local query expansion used only as a fallback when initial search hits 0."""
    raw = str(query or "").strip()
    if not raw:
        return None
    parts: list[str] = []
    cleaned = _FILLER_RE.sub(" ", raw)
    cleaned = re.sub(r"[？?！!。.,，、；;：:~～…]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned:
        parts.append(cleaned)

    extra_tokens: list[str] = []
    seen = set(cleaned.lower().split())
    for match in _IDENT_RE.findall(raw):
        # Split hyphen/slash/underscore/dot
        pieces = re.split(r"[-_/\.]+", match)
        for p in pieces:
            # Split camelCase
            for sub in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z]|$)", p):
                low_sub = sub.lower()
                if len(low_sub) >= 2 and low_sub not in seen:
                    seen.add(low_sub)
                    extra_tokens.append(low_sub)

    if extra_tokens:
        parts.extend(extra_tokens)
    expanded = " ".join(parts).strip()
    if not expanded:
        return None
    if re.sub(r"\s+", " ", expanded).lower() == re.sub(r"\s+", " ", raw).lower():
        return None
    return expanded


def _chat_completions_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    low = clean.lower()
    if low.endswith("/chat/completions"):
        return clean
    if low.endswith("/v1"):
        return f"{clean}/chat/completions"
    return f"{clean}/v1/chat/completions"


def rewrite_query_with_history(
    query: str,
    recent_turns: Sequence[Mapping[str, Any]] | None,
    *,
    llm_cfg: Any | None = None,
    db_path: str | None = None,
    timeout: float = 1.5,
    http_client: Any | None = None,
) -> str:
    """Rewrite an elliptical/anaphoric query using a compact 2-turn window (strict fail-open)."""
    raw_query = str(query or "").strip()
    if not needs_context_query_rewrite(raw_query, recent_turns):
        return raw_query
    if llm_cfg is None:
        return raw_query

    model_name = str(
        getattr(llm_cfg, "summary_model_name", "") or getattr(llm_cfg, "model_name", "") or ""
    ).strip()
    base_url = str(getattr(llm_cfg, "base_url", "") or "").strip()
    api_key = str(getattr(llm_cfg, "api_key", "") or "").strip()
    if not model_name or not base_url:
        return raw_query

    hist_lines: list[str] = []
    for msg in list(recent_turns or [])[-4:]:
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "user").strip()
        content = str(msg.get("content") or "").strip().replace("\n", " ")[:240]
        if content:
            hist_lines.append(f"{role}: {content}")
    if not hist_lines:
        return raw_query

    prompt = (
        "请结合以下对话上下文，将最后一句用户提问改写为适合知识库检索的独立完整查询词。"
        "只输出改写后的查询词本身，不要解释，不要加引号。\n\n"
        + "\n".join(hist_lines)
        + f"\nuser_current: {raw_query}"
    )
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 80,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        endpoint = _chat_completions_url(base_url)
        if http_client is not None:
            resp = http_client.post(endpoint, headers=headers, json=payload, timeout=timeout)
        else:
            safe_url = validate_model_base_url(endpoint, db_path=db_path)
            with create_guarded_httpx_client(timeout=timeout) as client:
                resp = client.post(safe_url, headers=headers, json=payload)
        status_code = int(getattr(resp, "status_code", 500))
        if status_code >= 400:
            return raw_query
        data = resp.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            return raw_query
        rewritten = str((choices[0].get("message") or {}).get("content") or "").strip()
        rewritten = rewritten.strip('"\'` \n\r\t')
        if not rewritten or len(rewritten) > 200:
            return raw_query
        return rewritten
    except Exception as exc:
        logger.debug("RAG conditional query rewrite failed (fail-open to raw query): %s", exc)
        return raw_query


__all__ = [
    "expand_query_locally",
    "needs_context_query_rewrite",
    "rewrite_query_with_history",
]
