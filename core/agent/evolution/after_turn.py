"""Async post-turn evolution pipeline with doubling gate, revision detection,
and eval-gated proposal creation (inspired by Alma afterturn/afterturn.go).
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..command_lanes import LANE_BACKGROUND, command_lane_scheduler
from ..skill_distill import distill_script_skill_draft
from .eval_gate import evaluate_skill_proposal
from .skill_quiet import EvolutionStore

logger = logging.getLogger("tim.agent.evolution.after_turn")


def _extract_skill_name_from_call(tc: Mapping[str, Any]) -> str:
    tool_name = str(tc.get("name") or tc.get("tool_name") or "").strip()
    if tool_name != "run_script_skill":
        return ""
    raw_args = tc.get("args") or tc.get("arguments")
    parsed: Mapping[str, Any] = {}
    if isinstance(raw_args, Mapping):
        parsed = raw_args
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            obj = json.loads(raw_args)
            if isinstance(obj, Mapping):
                parsed = obj
        except ValueError:
            parsed = {}
    return str(parsed.get("skill_name") or parsed.get("name") or "").strip()


def detect_skill_revision_target(
    tool_calls: Sequence[Mapping[str, Any]],
    existing_skills: Sequence[Any],
) -> str | None:
    """Detect when a turn ran an existing script skill and patched/failed afterward."""
    known_names = {
        str(getattr(s, "name", "") if not isinstance(s, Mapping) else s.get("name", "")).strip()
        for s in (existing_skills or ())
    }
    known_names.discard("")
    if not known_names:
        return None

    used_skill = ""
    used_idx = -1
    for idx, tc in enumerate(tool_calls or ()):
        if not isinstance(tc, Mapping):
            continue
        candidate = _extract_skill_name_from_call(tc)
        if candidate and candidate in known_names:
            used_skill = candidate
            used_idx = idx
            break
    if not used_skill:
        return None

    # Only propose revising when the skill errored or the agent subsequently wrote workaround Python.
    skill_call = tool_calls[used_idx]
    if bool(skill_call.get("is_error")) or str(skill_call.get("status") or "").lower() == "error":
        return used_skill
    for later in tool_calls[used_idx + 1 :]:
        if isinstance(later, Mapping) and str(later.get("name") or later.get("tool_name") or "") == "run_python":
            return used_skill
    return None


def analyze_turn_for_evolution(
    *,
    store: EvolutionStore,
    bot_id: str,
    topic_id: str | None,
    user_prompt: str,
    assistant_content: str,
    tool_calls: Sequence[Mapping[str, Any]],
    code_blocks: Sequence[Mapping[str, Any]] = (),
    existing_skills: Sequence[Any] = (),
    high_risk_keywords: Sequence[str] | None = None,
    eval_cases: Sequence[Mapping[str, Any]] = (),
    replay_fn: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]] | None = None,
    llm_refiner: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
    incognito: bool = False,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    now: float | None = None,
) -> dict[str, Any]:
    """Run quiet/doubling gating, distill create/revise draft, verify via eval gate, and persist."""
    total_calls = len(tool_calls or ())
    eligible, reason = store.should_analyze_turn(
        bot_id,
        topic_id,
        total_tool_calls=total_calls,
        incognito=incognito,
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
        now=now,
    )
    if not eligible:
        return {"analyzed": False, "reason": reason}

    revision_target = detect_skill_revision_target(tool_calls, existing_skills)
    existing_names = {
        str(getattr(s, "name", "") if not isinstance(s, Mapping) else s.get("name", "")).strip()
        for s in (existing_skills or ())
    }
    distilled = distill_script_skill_draft(
        user_prompt=user_prompt,
        assistant_content=assistant_content,
        code_blocks=code_blocks,
        existing_names=existing_names,
        high_risk_keywords=high_risk_keywords,
    )
    if callable(llm_refiner):
        try:
            refined = llm_refiner(distilled)
            if isinstance(refined, Mapping) and isinstance(refined.get("draft"), Mapping):
                distilled = dict(refined)
        except Exception as refine_exc:
            logger.debug("LLM skill draft refinement skipped: %s", refine_exc)
    draft = dict(distilled.get("draft") or {})
    if revision_target:
        proposal_kind = "revise"
        target_name = revision_target
        draft["name"] = revision_target
    else:
        proposal_kind = "create"
        target_name = str(draft.get("name") or "")

    decision = evaluate_skill_proposal(
        distilled,
        eval_cases=eval_cases,
        replay_fn=replay_fn,
    )
    status = "pending" if decision.passed else "rejected_by_eval"

    store.record_analyzed(
        bot_id,
        topic_id,
        total_tool_calls=total_calls,
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
        now=now,
    )
    proposal = store.save_proposal(
        bot_id=bot_id,
        topic_id=topic_id,
        proposal_kind=proposal_kind,
        target_skill_name=target_name,
        draft=draft,
        eval_gate=decision.to_dict(),
        status=status,
        issuer=issuer,
        tenant_id=tenant_id,
        owner_subject=owner_subject,
        now=now,
    )
    return {
        "analyzed": True,
        "reason": "eligible",
        "proposal": proposal,
        "eval_gate": decision.to_dict(),
    }


class AsyncAfterTurnScheduler:
    """Bounded fail-open background scheduler coalescing per-thread evolution checks."""

    def __init__(self, max_workers: int = 1) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="after-turn-evo")
        self._lock = threading.Lock()
        self._active: set[tuple[str, ...]] = set()
        self._pending: dict[tuple[str, ...], Callable[[], Any]] = {}

    def schedule(self, key: tuple[str, ...], work_fn: Callable[[], Any]) -> bool:
        with self._lock:
            self._pending[key] = work_fn
            if key in self._active:
                return False
            self._active.add(key)
        ctx = contextvars.copy_context()
        self._executor.submit(self._drain, key, ctx)
        return True

    def _drain(self, key: tuple[str, ...], ctx: contextvars.Context) -> None:
        while True:
            with self._lock:
                fn = self._pending.pop(key, None)
                if fn is None:
                    self._active.discard(key)
                    return
            try:
                with command_lane_scheduler.acquire(
                    LANE_BACKGROUND,
                    session_key=f"evo:{':'.join(key)}",
                    timeout_seconds=30.0,
                ):
                    ctx.run(fn)
            except Exception as exc:
                logger.warning("Async after-turn evolution failed for %s: %s", key, exc)


after_turn_scheduler = AsyncAfterTurnScheduler()

__all__ = [
    "AsyncAfterTurnScheduler",
    "after_turn_scheduler",
    "analyze_turn_for_evolution",
    "detect_skill_revision_target",
]
