"""Unified experience tri-store recall & distillation (Skills x Memory/Guidelines x Knowledge)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from .context_assembly import (
    COMPACT_STATIC_THRESHOLD,
    CORE_GUIDELINES_STATIC,
    CORE_MEMORIES_STATIC,
    CORE_SKILLS_STATIC,
    DYNAMIC_RECALL_GUIDELINES_K,
    DYNAMIC_RECALL_MEMORIES_K,
    DYNAMIC_RECALL_SKILLS_K,
    tokenize_for_relevance,
)
from .models import LearnedGuideline, MemoryItem, ScriptSkillItem
from .secret_redaction import redact_secrets
from .skill_distill import distill_script_skill_draft
from .tool_base import BaseTool as Tool
from .tool_runtime import _get_tool_dep, _register_tool_deps

ExperienceSource = Literal["skill", "guideline", "memory", "knowledge"]

_ACTIONABLE_RULE_RE = re.compile(
    r"(?:建议|注意|避免|优先|必须|根因|排查|确保|切勿|不要|应该|需要先|检查)"
)
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)、])\s*")


@dataclass
class UnifiedExperienceHit:
    source: ExperienceSource
    id: str
    title: str
    snippet: str
    score: float
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _score_lexical(query_tokens: set[str], text: str) -> float:
    if not query_tokens:
        return 0.0
    item_tokens = tokenize_for_relevance(text)
    overlap = query_tokens & item_tokens
    if not overlap:
        return 0.0
    return sum(2.0 if len(tok) >= 2 else 0.5 for tok in overlap)


def _clip(text: str, limit: int) -> str:
    clean = str(text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


_AUTO_RECALL_CHITCHAT_PHRASES = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "ok",
        "okay",
        "yes",
        "no",
        "thanks",
        "thank you",
        "thx",
        "bye",
        "good",
        "great",
        "cool",
        "nice",
        "sure",
        "continue",
        "go on",
        "你好",
        "您好",
        "嗨",
        "哈喽",
        "在吗",
        "早",
        "早上好",
        "下午好",
        "晚上好",
        "谢谢",
        "感谢",
        "多谢",
        "好的",
        "嗯",
        "嗯嗯",
        "行",
        "可以",
        "收到",
        "明白",
        "了解",
        "知道了",
        "没问题",
        "继续",
        "接着说",
        "再见",
        "拜拜",
        "辛苦了",
        "哈哈",
        "哈哈哈",
    }
)


def should_auto_recall_knowledge(query: str) -> bool:
    """Lightweight intent gate skipping auto RAG recall on greetings and short acks."""
    q = str(query or "").strip().lower()
    q = re.sub(r"^[\s!！?？。.,，~～…·、]+|[\s!！?？。.,，~～…·、]+$", "", q)
    if len(q) <= 1:
        return False
    if q in _AUTO_RECALL_CHITCHAT_PHRASES:
        return False
    if not tokenize_for_relevance(q):
        return False
    return True


def recall_unified_experience(
    *,
    query: str,
    bot_id: str,
    memories: Sequence[MemoryItem],
    guidelines: Sequence[LearnedGuideline],
    skills: Sequence[ScriptSkillItem],
    rag_manager_obj: Any = None,
    memory_enabled: bool = True,
    prompt_enabled: bool = True,
    skills_enabled: bool = True,
    knowledge_enabled: bool = True,
    knowledge_top_k: int = 3,
    knowledge_min_score: float = 0.15,
    respect_intent_gate: bool = True,
    recent_turns: Sequence[Mapping[str, Any]] | None = None,
    llm_cfg: Any | None = None,
    sources_filter: Sequence[str] | None = None,
    skip_static_dedup: bool = False,
    max_total_chars: int = 3600,
) -> dict[str, Any]:
    """Recall and fuse relevant entries from Script Skills, Guidelines, Memories, and Knowledge Base."""
    allowed_sources = (
        {str(s).strip().lower() for s in sources_filter if str(s).strip()}
        if sources_filter
        else {"skill", "guideline", "memory", "knowledge"}
    )
    q_tokens = tokenize_for_relevance(query)
    hits: list[UnifiedExperienceHit] = []

    # 1. Script Skills (always surface top-2 high-confidence matching skills even if statically pinned)
    if skills_enabled and "skill" in allowed_sources and skills:
        static_names = (
            set()
            if skip_static_dedup
            else ({s.name for s in skills[:CORE_SKILLS_STATIC]} if len(skills) > COMPACT_STATIC_THRESHOLD else {s.name for s in skills})
        )
        scored_skills: list[tuple[float, int, ScriptSkillItem, bool]] = []
        for idx, skill in enumerate(skills):
            raw_text = f"{skill.name} {skill.description} {' '.join((skill.input_schema or {}).keys())}"
            score = _score_lexical(q_tokens, raw_text)
            in_static = skill.name in static_names
            if score > 0 or (skip_static_dedup and not q_tokens):
                scored_skills.append((score, len(skills) - idx, skill, in_static))
        scored_skills.sort(key=lambda r: (r[0], r[1]), reverse=True)
        pinned_surfaced = 0
        overflow_surfaced = 0
        for score, _recency, skill, in_static in scored_skills:
            if not skip_static_dedup and in_static:
                if score >= 2.0 and pinned_surfaced < 2:
                    pinned_surfaced += 1
                else:
                    continue
            else:
                if overflow_surfaced >= DYNAMIC_RECALL_SKILLS_K:
                    continue
                overflow_surfaced += 1
            hits.append(
                UnifiedExperienceHit(
                    source="skill",
                    id=skill.name,
                    title=skill.name,
                    snippet=_clip(
                        f"{skill.description} (入参: {json.dumps(skill.input_schema, ensure_ascii=False)})",
                        240,
                    ),
                    score=round(score + 0.5, 3),
                    extra={"input_schema": dict(skill.input_schema or {}), "revision": skill.revision},
                )
            )

    # 2. Learned Guidelines
    if prompt_enabled and "guideline" in allowed_sources and guidelines:
        static_ids = (
            set()
            if (skip_static_dedup or len(guidelines) <= COMPACT_STATIC_THRESHOLD)
            else {g.id for g in guidelines[-CORE_GUIDELINES_STATIC:]}
        )
        if skip_static_dedup or len(guidelines) > COMPACT_STATIC_THRESHOLD:
            scored_g: list[tuple[float, int, LearnedGuideline]] = []
            for idx, g in enumerate(guidelines):
                if g.id in static_ids:
                    continue
                score = _score_lexical(q_tokens, f"{g.instruction} {g.reason}")
                if score > 0 or (skip_static_dedup and not q_tokens):
                    scored_g.append((score, idx, g))
            scored_g.sort(key=lambda r: (r[0], r[1]), reverse=True)
            for score, _idx, g in scored_g[:DYNAMIC_RECALL_GUIDELINES_K]:
                detail = g.instruction + (f" （背景: {g.reason}）" if g.reason else "")
                hits.append(
                    UnifiedExperienceHit(
                        source="guideline",
                        id=g.id,
                        title=_clip(g.instruction, 48),
                        snippet=_clip(detail, 260),
                        score=round(score, 3),
                    )
                )

    # 3. Long-term Memories
    if memory_enabled and "memory" in allowed_sources and memories:
        static_keys = (
            set()
            if (skip_static_dedup or len(memories) <= COMPACT_STATIC_THRESHOLD)
            else {m.key for m in memories[:CORE_MEMORIES_STATIC]}
        )
        if skip_static_dedup or len(memories) > COMPACT_STATIC_THRESHOLD:
            scored_m: list[tuple[float, int, MemoryItem]] = []
            for idx, m in enumerate(memories):
                if m.key in static_keys:
                    continue
                score = _score_lexical(q_tokens, f"{m.key} {m.content}")
                if score > 0 or (skip_static_dedup and not q_tokens):
                    scored_m.append((score, len(memories) - idx, m))
            scored_m.sort(key=lambda r: (r[0], r[1]), reverse=True)
            for score, _recency, m in scored_m[:DYNAMIC_RECALL_MEMORIES_K]:
                hits.append(
                    UnifiedExperienceHit(
                        source="memory",
                        id=m.key,
                        title=m.key,
                        snippet=_clip(m.content, 240),
                        score=round(score, 3),
                    )
                )

    # 4. Knowledge Base (RAG)
    allow_auto_rag = (
        not respect_intent_gate
        or skip_static_dedup
        or should_auto_recall_knowledge(query)
    )
    if (
        knowledge_enabled
        and allow_auto_rag
        and "knowledge" in allowed_sources
        and rag_manager_obj is not None
        and str(query or "").strip()
    ):
        try:
            from .rag_query_rewrite import expand_query_locally, rewrite_query_with_history

            rag_query = (
                rewrite_query_with_history(query, recent_turns, llm_cfg=llm_cfg)
                if (recent_turns and llm_cfg is not None)
                else query
            )
            chunks = (
                rag_manager_obj.search(
                    bot_id,
                    rag_query,
                    top_k=max(1, int(knowledge_top_k)),
                    min_score=max(0.0, float(knowledge_min_score)),
                )
                or []
            )
            if not chunks:
                expanded = expand_query_locally(rag_query)
                if expanded:
                    chunks = (
                        rag_manager_obj.search(
                            bot_id,
                            expanded,
                            top_k=max(1, int(knowledge_top_k)),
                            min_score=max(0.0, float(knowledge_min_score)),
                        )
                        or []
                    )
        except Exception:
            chunks = []
        if chunks:
            from ..runtime_context import record_citations

            record_citations(chunks)
        for chk in chunks:
            if not isinstance(chk, dict):
                continue
            doc_name = str(chk.get("doc_name") or "知识库文档")
            title = str(chk.get("title") or doc_name)
            content = str(chk.get("content") or "")
            raw_score = float(chk.get("score") or 0.0)
            hits.append(
                UnifiedExperienceHit(
                    source="knowledge",
                    id=str(chk.get("chunk_id") or chk.get("doc_id") or title),
                    title=f"{doc_name} · {title}" if title != doc_name else doc_name,
                    snippet=_clip(content, 480),
                    score=round(raw_score, 3),
                    extra={
                        "doc_name": doc_name,
                        "retrieval_mode": chk.get("retrieval_mode") or "bm25",
                        "faq_direct_hit": bool(chk.get("faq_direct_hit")),
                    },
                )
            )

    counts = {
        "skill": sum(1 for h in hits if h.source == "skill"),
        "guideline": sum(1 for h in hits if h.source == "guideline"),
        "memory": sum(1 for h in hits if h.source == "memory"),
        "knowledge": sum(1 for h in hits if h.source == "knowledge"),
    }

    prompt_section = _format_unified_prompt_section(hits, max_total_chars=max_total_chars)
    return {
        "hits": [h.to_dict() for h in hits],
        "counts": counts,
        "prompt_section": prompt_section,
    }


def _format_unified_prompt_section(
    hits: Sequence[UnifiedExperienceHit],
    *,
    max_total_chars: int = 3600,
) -> str:
    if not hits:
        return ""
    grouped: dict[ExperienceSource, list[UnifiedExperienceHit]] = {
        "skill": [],
        "guideline": [],
        "memory": [],
        "knowledge": [],
    }
    for hit in hits:
        grouped[hit.source].append(hit)

    parts: list[str] = ["## 🔎 动态上下文按需召回 · 经验三库联动 (Skill × Memory/Guideline × Knowledge)"]
    used = len(parts[0])

    def _append_group(header: str, lines: list[str]) -> None:
        nonlocal used
        if not lines or used >= max_total_chars:
            return
        block_lines = [header]
        for line in lines:
            if used + len(line) + 2 > max_total_chars:
                break
            block_lines.append(line)
            used += len(line) + 2
        if len(block_lines) > 1:
            parts.append("\n".join(block_lines))
            used += len(header) + 2

    _append_group(
        "### ⚡ 匹配的可执行技能（可直接 `run_script_skill` 复用）",
        [f"- `{h.id}`: {h.snippet}" for h in grouped["skill"]],
    )
    _append_group(
        "### 🛡️ 历史行为准则",
        [f"- {h.snippet}" for h in grouped["guideline"]],
    )
    _append_group(
        "### 🧠 相关长期记忆",
        [f"- `{h.id}`: {h.snippet}" for h in grouped["memory"]],
    )
    _append_group(
        "### 📚 关联知识库片段",
        [
            (
                f"- **[{h.title}]** ({(h.extra.get('retrieval_mode') or 'bm25').upper()}) "
                f"{'【FAQ 高置信标准答案：请优先直接采用以下标准回答，勿随意改写关键结论】 ' if h.extra.get('faq_direct_hit') else ''}"
                f"{h.snippet}"
            )
            for h in grouped["knowledge"]
        ],
    )

    return "\n\n".join(parts) if len(parts) > 1 else ""


class SearchExperienceTool(Tool):
    name = "search_experience"
    concurrent_safe = True
    description = (
        "一次性联动检索「脚本技能库 + 行为准则/长期记忆 + 私有知识库」三类历史经验。"
        "排查复杂问题或不确定是否有现成 SOP、踩坑规则、可复用脚本时，优先调用此工具。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "要检索的问题、错误码、接口名或业务关键词",
        },
        "sources": {
            "type": "array",
            "nullable": True,
            "description": "可选：限定检索库子集，如 [\"skill\", \"guideline\", \"memory\", \"knowledge\"]",
        },
    }
    output_type = "object"

    def __init__(
        self,
        bot_id: str,
        bot_manager: Any,
        *,
        capability_snapshot: Any = None,
        context_kind: str = "agent",
    ) -> None:
        super().__init__()
        _register_tool_deps(
            self,
            bot_id=bot_id,
            bot_manager=bot_manager,
            capability_snapshot=capability_snapshot,
            context_kind=str(context_kind or "agent"),
        )

    def forward(self, query: str, sources: list[str] | None = None) -> dict[str, Any]:
        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        snapshot = _get_tool_dep(self, "capability_snapshot")
        context_kind = str(_get_tool_dep(self, "context_kind") or "agent")
        bot = bot_manager.get_bot(bot_id)
        if not bot:
            return {"hits": [], "counts": {"skill": 0, "guideline": 0, "memory": 0, "knowledge": 0}}
        if snapshot is None and hasattr(bot_manager, "settings_store"):
            try:
                from .capabilities import load_capability_snapshot

                snapshot = load_capability_snapshot(bot_manager)
            except Exception:
                snapshot = None
        if snapshot is not None and hasattr(snapshot, "enabled"):
            memory_ok = bool(snapshot.enabled("memory", context_kind))
            prompt_ok = bool(snapshot.enabled("prompt", context_kind))
            skills_ok = bool(snapshot.enabled("script_skills", context_kind))
            knowledge_ok = bool(snapshot.enabled("knowledge", context_kind))
        else:
            memory_ok = True
            prompt_ok = True
            skills_ok = True
            knowledge_ok = True

        from .rag_manager import rag_manager as _rag_mgr

        memories = bot_manager.list_memories(bot_id) if memory_ok else []
        skills = bot_manager.list_script_skills(bot_id) if skills_ok else []
        res = recall_unified_experience(
            query=str(query or ""),
            bot_id=bot_id,
            memories=memories,
            guidelines=bot.learned_guidelines if prompt_ok else [],
            skills=skills,
            rag_manager_obj=_rag_mgr if knowledge_ok else None,
            memory_enabled=memory_ok,
            prompt_enabled=prompt_ok,
            skills_enabled=skills_ok,
            knowledge_enabled=knowledge_ok,
            sources_filter=sources,
            skip_static_dedup=True,
        )
        return {
            "query": str(query or ""),
            "counts": res["counts"],
            "hits": res["hits"],
        }


def _slug_key(text: str) -> str:
    ascii_parts = re.findall(r"[A-Za-z0-9_]+", text)
    if ascii_parts:
        slug = "_".join(ascii_parts[:4]).lower()
        return slug[:40]
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "_", text).strip("_")
    return cleaned[:24] or "troubleshooting_fact"


def distill_turn_experience(
    *,
    user_prompt: str,
    assistant_content: str,
    code_blocks: Sequence[dict[str, Any]] | None = None,
    existing_memories: Sequence[MemoryItem] = (),
    existing_guidelines: Sequence[LearnedGuideline] = (),
    existing_skills: Sequence[ScriptSkillItem] = (),
    high_risk_keywords: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Extract secret-redacted Skill, Guideline, Memory, and Knowledge Doc candidates from a turn."""
    safe_prompt = redact_secrets(str(user_prompt or "").strip())
    safe_answer = redact_secrets(str(assistant_content or "").strip())
    blocks = list(code_blocks or [])

    # 1. Script Skill draft (if executable code steps exist)
    skill_draft: dict[str, Any] | None = None
    has_code = any(isinstance(b, dict) and str(b.get("code") or "").strip() for b in blocks)
    if has_code:
        existing_names = {s.name for s in existing_skills}
        distilled = distill_script_skill_draft(
            user_prompt=safe_prompt,
            assistant_content=safe_answer,
            code_blocks=blocks,
            existing_names=existing_names,
            high_risk_keywords=list(high_risk_keywords) if high_risk_keywords else None,
        )
        skill_draft = distilled.get("draft") if isinstance(distilled, dict) else None

    # 2. Guideline candidates (actionable rules / caveats)
    existing_g_norm = {
        re.sub(r"\s+", "", str(g.instruction or "").lower())
        for g in existing_guidelines
    }
    guideline_candidates: list[dict[str, str]] = []
    for raw_line in safe_answer.splitlines():
        line = _BULLET_PREFIX_RE.sub("", raw_line).strip()
        if len(line) < 12 or len(line) > 220:
            continue
        if line.startswith("#") or line.startswith("```"):
            continue
        if _ACTIONABLE_RULE_RE.search(line):
            norm = re.sub(r"\s+", "", line.lower())
            if norm in existing_g_norm:
                continue
            existing_g_norm.add(norm)
            guideline_candidates.append(
                {
                    "instruction": line,
                    "reason": _clip(f"源自排障对话：{safe_prompt or '历史经验总结'}", 100),
                }
            )
            if len(guideline_candidates) >= 2:
                break

    if not guideline_candidates and safe_answer:
        first_para = next(
            (p.strip() for p in re.split(r"\n{2,}", safe_answer) if p.strip() and not p.strip().startswith("#")),
            "",
        )
        if first_para:
            candidate_text = _clip(first_para.replace("\n", " "), 180)
            norm = re.sub(r"\s+", "", candidate_text.lower())
            if len(candidate_text) >= 12 and norm not in existing_g_norm:
                guideline_candidates.append(
                    {
                        "instruction": candidate_text,
                        "reason": _clip(f"源自排障对话：{safe_prompt or '历史经验总结'}", 100),
                    }
                )

    # 3. Memory candidates (concise key/value facts)
    existing_m_keys = {str(m.key or "").strip().lower() for m in existing_memories}
    memory_candidates: list[dict[str, str]] = []
    topic_seed = _clip(safe_prompt or safe_answer, 60)
    base_key = f"exp_{_slug_key(topic_seed)}"
    candidate_key = base_key
    suffix = 2
    while candidate_key.lower() in existing_m_keys:
        candidate_key = f"{base_key}_{suffix}"
        suffix += 1
    if safe_answer:
        summary_lines = [
            _BULLET_PREFIX_RE.sub("", ln).strip()
            for ln in safe_answer.splitlines()
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("```")
        ]
        fact_content = _clip("；".join(summary_lines[:3]), 280)
        if fact_content:
            memory_candidates.append({"key": candidate_key, "content": fact_content})

    # 4. Knowledge Base Markdown postmortem document
    ts_label = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    doc_title = _clip(safe_prompt.replace("\n", " "), 40) or "排障经验复盘"
    filename = f"exp_{_slug_key(doc_title)}_{ts_label}.md"
    code_section = ""
    if blocks:
        snippets = []
        for idx, blk in enumerate(blocks[:6], 1):
            if not isinstance(blk, dict):
                continue
            code_txt = redact_secrets(str(blk.get("code") or "").strip())
            if not code_txt:
                continue
            tool_label = str(blk.get("tool_name") or "run_python")
            snippets.append(f"### 步骤 {idx} ({tool_label})\n```\n{_clip(code_txt, 800)}\n```")
        if snippets:
            code_section = "## 执行过程摘要\n\n" + "\n\n".join(snippets) + "\n\n"

    kb_content = (
        f"# 排障复盘：{doc_title}\n\n"
        f"- 沉淀时间（UTC）：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"- 标签：经验复盘\n\n"
        f"## 问题描述\n\n{safe_prompt or '（未提供原始问题）'}\n\n"
        f"{code_section}"
        f"## 排查结论与建议\n\n{safe_answer or '（未提供结论正文）'}\n"
    )

    return {
        "skill_draft": skill_draft,
        "guidelines": guideline_candidates,
        "memories": memory_candidates,
        "knowledge_doc": {
            "filename": filename,
            "title": f"排障复盘：{doc_title}",
            "tags": ["经验复盘"],
            "content": kb_content,
        },
    }


__all__ = [
    "SearchExperienceTool",
    "UnifiedExperienceHit",
    "distill_turn_experience",
    "recall_unified_experience",
]
