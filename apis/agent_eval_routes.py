"""HTTP routes for captured agent evaluation cases, one-click replay, and run comparisons."""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core.agent.eval_store import (
    EvalStore,
    compare_eval_runs,
    run_captured_replay_and_save,
    run_offline_golden_and_save,
)
from core.auth import CurrentUser, current_user, require_admin

from . import agent_dependencies
from .agent_dependencies import require_bot_access

router = APIRouter(prefix="/evals", tags=["AI BOT Evals"])


def _get_eval_store() -> EvalStore:
    db_path = getattr(getattr(agent_dependencies.bot_manager, "settings_store", None), "path", None)
    return EvalStore(db_path=db_path)


class CaptureEvalCasePayload(BaseModel):
    bot_id: str = Field(..., min_length=1, max_length=128)
    source_message_id: Optional[str] = Field(default="", max_length=128)
    title: Optional[str] = Field(default="", max_length=160)
    category: Optional[str] = Field(default="captured", max_length=64)
    prompt: Optional[str] = Field(default="", max_length=20000)
    assistant_content: Optional[str] = Field(default="", max_length=40000)
    expected_tools: list[str] = Field(default_factory=list, max_length=30)
    expected_keywords: list[str] = Field(default_factory=list, max_length=30)
    baseline_metrics: dict = Field(default_factory=dict)


class RunEvalPayload(BaseModel):
    mode: Literal["offline_golden", "captured_replay"] = "offline_golden"
    execution_mode: Literal["deterministic_check", "live_replay"] = "deterministic_check"
    case_ids: Optional[list[str]] = Field(default=None, max_length=100)
    model_override: Optional[str] = Field(default=None, max_length=160)
    reasoning_effort: Optional[Literal["default", "off", "low", "medium", "high"]] = None


class CompareEvalRunsPayload(BaseModel):
    baseline_run_id: str = Field(..., min_length=1, max_length=128)
    candidate_run_id: str = Field(..., min_length=1, max_length=128)


@router.get("/cases")
def list_eval_cases(
    limit: int = Query(default=100, ge=1, le=500),
    user: CurrentUser = Depends(current_user),
):
    store = _get_eval_store()
    owner_filter = None if user.is_admin else user.subject
    return {"cases": store.list_cases(limit=limit, owner_id=owner_filter)}


@router.post("/cases/capture")
def capture_eval_case(
    payload: CaptureEvalCasePayload,
    user: CurrentUser = Depends(current_user),
):
    require_bot_access(payload.bot_id, user)
    bot = agent_dependencies.bot_manager.get_bot(payload.bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    prompt = str(payload.prompt or "").strip()
    expected_tools = list(payload.expected_tools or [])
    baseline_metrics = dict(payload.baseline_metrics or {})
    source_msg_id = str(payload.source_message_id or "").strip()

    if (not prompt or not expected_tools) and source_msg_id:
        history = agent_dependencies.bot_manager.get_history(payload.bot_id, limit=500)
        for idx, msg in enumerate(history):
            if str(msg.get("id") or "") != source_msg_id:
                continue
            meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
            if not prompt:
                for prev in reversed(history[:idx]):
                    if prev.get("role") == "user" and str(prev.get("content") or "").strip():
                        prompt = str(prev.get("content") or "").strip()
                        break
            if not expected_tools:
                code_blocks = meta.get("code_blocks") or []
                for cb in code_blocks:
                    if isinstance(cb, dict):
                        tname = str(cb.get("tool_name") or "").strip()
                        if tname and tname not in expected_tools:
                            expected_tools.append(tname)
            if not baseline_metrics and isinstance(meta.get("metrics"), dict):
                baseline_metrics = dict(meta["metrics"])
            break

    if not prompt:
        raise HTTPException(status_code=422, detail="未找到对应的用户提问 prompt，请手动提供")

    store = _get_eval_store()
    case = store.capture_case(
        bot_id=payload.bot_id,
        bot_name=bot.name,
        title=str(payload.title or "").strip(),
        category=str(payload.category or "captured").strip() or "captured",
        source_message_id=source_msg_id,
        prompt=prompt,
        expected_tools=expected_tools,
        expected_keywords=payload.expected_keywords,
        baseline_metrics=baseline_metrics,
        owner_id=str(getattr(user, "subject", "") or ""),
    )
    return {"success": True, "case": case}


@router.delete("/cases/{case_id}")
def delete_eval_case(
    case_id: str,
    user: CurrentUser = Depends(current_user),
):
    store = _get_eval_store()
    existing = store.get_case(case_id)
    if not existing:
        raise HTTPException(status_code=404, detail="评测用例不存在")
    if not user.is_admin and str(existing.get("owner_id") or "") != str(user.subject or ""):
        raise HTTPException(status_code=403, detail="无权删除其他成员收录的评测用例")
    deleted = store.delete_case(case_id)
    return {"success": bool(deleted), "case_id": case_id}


@router.get("/runs")
def list_eval_runs(
    limit: int = Query(default=30, ge=1, le=200),
    _user: CurrentUser = Depends(require_admin),
):
    store = _get_eval_store()
    return {"runs": store.list_runs(limit=limit)}


@router.get("/runs/{run_id}")
def get_eval_run(
    run_id: str,
    _user: CurrentUser = Depends(require_admin),
):
    store = _get_eval_store()
    run = store.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="评测记录不存在")
    return {"run": run}


@router.post("/run")
def run_eval_suite(
    payload: RunEvalPayload,
    user: CurrentUser = Depends(require_admin),
):
    store = _get_eval_store()
    created_by = str(getattr(user, "subject", "") or "")
    try:
        if payload.mode == "offline_golden":
            run = run_offline_golden_and_save(
                store,
                created_by=created_by,
                model_label="offline-golden",
            )
        else:
            run = run_captured_replay_and_save(
                store,
                agent_dependencies.bot_manager,
                agent_dependencies.agent_engine,
                case_ids=payload.case_ids,
                execution_mode=payload.execution_mode,
                model_override=payload.model_override,
                reasoning_effort=payload.reasoning_effort,
                created_by=created_by,
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "run": run}


@router.post("/compare")
def compare_eval_runs_route(
    payload: CompareEvalRunsPayload,
    _user: CurrentUser = Depends(require_admin),
):
    store = _get_eval_store()
    base = store.get_run(payload.baseline_run_id)
    cand = store.get_run(payload.candidate_run_id)
    if not base or not cand:
        raise HTTPException(status_code=404, detail="指定的基线或对比评测记录不存在")
    diff = compare_eval_runs(base, cand)
    return {"success": True, "comparison": diff}
