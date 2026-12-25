"""Persistent store and replay runner for captured agent evaluation cases."""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from core.persistence import database_path, open_database
from core.runtime_context import runtime_auth_scope


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _current_scope() -> tuple[str, str]:
    scope = runtime_auth_scope.get()
    if scope is None:
        return "", ""
    return str(scope.issuer or ""), str(scope.tenant_id or "")


_SCHEMA_INIT_LOCK = threading.Lock()
_SCHEMA_INITIALIZED_PATHS: set[str] = set()


class EvalStore:
    """Tenant-scoped SQLite store for captured agent eval cases and historical eval runs."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)
        self._ensure_schema()

    def _connect(self):
        return open_database(self.db_path)

    def _ensure_schema(self) -> None:
        key = str(self.db_path)
        with _SCHEMA_INIT_LOCK:
            if key in _SCHEMA_INITIALIZED_PATHS:
                return
            self._init_schema()
            _SCHEMA_INITIALIZED_PATHS.add(key)

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_eval_cases (
                    case_id TEXT PRIMARY KEY,
                    issuer TEXT NOT NULL DEFAULT '',
                    tenant_id TEXT NOT NULL DEFAULT '',
                    owner_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'captured',
                    bot_id TEXT NOT NULL,
                    bot_name TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL DEFAULT '',
                    prompt TEXT NOT NULL,
                    expected_tools_json TEXT NOT NULL DEFAULT '[]',
                    expected_keywords_json TEXT NOT NULL DEFAULT '[]',
                    baseline_metrics_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_eval_runs (
                    run_id TEXT PRIMARY KEY,
                    issuer TEXT NOT NULL DEFAULT '',
                    tenant_id TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL,
                    model_label TEXT NOT NULL DEFAULT '',
                    total INTEGER NOT NULL DEFAULT 0,
                    passed INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    overall_score REAL NOT NULL DEFAULT 0.0,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    report_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_eval_cases_scope_created
                ON agent_eval_cases(issuer, tenant_id, created_at)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_agent_eval_runs_scope_created
                ON agent_eval_runs(issuer, tenant_id, created_at)
                """
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _row_to_case(row: Any) -> dict[str, Any]:
        return {
            "case_id": row[0],
            "issuer": row[1],
            "tenant_id": row[2],
            "owner_id": row[3],
            "title": row[4],
            "category": row[5],
            "bot_id": row[6],
            "bot_name": row[7],
            "source_message_id": row[8],
            "prompt": row[9],
            "expected_tools": json.loads(row[10] or "[]"),
            "expected_keywords": json.loads(row[11] or "[]"),
            "baseline_metrics": json.loads(row[12] or "{}"),
            "created_at": row[13],
            "updated_at": row[14],
        }

    @staticmethod
    def _row_to_run(row: Any, *, include_report: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "run_id": row[0],
            "issuer": row[1],
            "tenant_id": row[2],
            "created_by": row[3],
            "mode": row[4],
            "model_label": row[5],
            "total": int(row[6] or 0),
            "passed": int(row[7] or 0),
            "failed": int(row[8] or 0),
            "overall_score": float(row[9] or 0.0),
            "duration_ms": float(row[10] or 0.0),
            "created_at": row[12],
        }
        if include_report:
            data["report"] = json.loads(row[11] or "{}")
        return data

    def capture_case(
        self,
        *,
        bot_id: str,
        prompt: str,
        bot_name: str = "",
        title: str = "",
        category: str = "captured",
        source_message_id: str = "",
        expected_tools: Sequence[str] = (),
        expected_keywords: Sequence[str] = (),
        baseline_metrics: dict[str, Any] | None = None,
        owner_id: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        now = _now_iso()
        case_id = f"evalcase_{uuid.uuid4().hex[:12]}"
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ValueError("评测用例 prompt 不能为空")
        clean_title = str(title or "").strip() or (clean_prompt[:40] + ("…" if len(clean_prompt) > 40 else ""))
        clean_tools = list(dict.fromkeys(str(t).strip() for t in expected_tools if str(t).strip()))
        clean_keywords = list(dict.fromkeys(str(k).strip() for k in expected_keywords if str(k).strip()))
        metrics = dict(baseline_metrics or {})

        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO agent_eval_cases (
                    case_id, issuer, tenant_id, owner_id, title, category,
                    bot_id, bot_name, source_message_id, prompt,
                    expected_tools_json, expected_keywords_json, baseline_metrics_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    case_id,
                    eff_iss,
                    eff_tenant,
                    str(owner_id or ""),
                    clean_title,
                    str(category or "captured"),
                    str(bot_id),
                    str(bot_name or ""),
                    str(source_message_id or ""),
                    clean_prompt,
                    json.dumps(clean_tools, ensure_ascii=False),
                    json.dumps(clean_keywords, ensure_ascii=False),
                    json.dumps(metrics, ensure_ascii=False, default=str),
                    now,
                    now,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_case(case_id, issuer=eff_iss, tenant_id=eff_tenant) or {"case_id": case_id}

    def list_cases(
        self,
        *,
        limit: int = 100,
        owner_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        conn = self._connect()
        try:
            if owner_id is not None:
                rows = conn.execute(
                    """
                    SELECT case_id, issuer, tenant_id, owner_id, title, category,
                           bot_id, bot_name, source_message_id, prompt,
                           expected_tools_json, expected_keywords_json, baseline_metrics_json,
                           created_at, updated_at
                    FROM agent_eval_cases
                    WHERE issuer = ? AND tenant_id = ? AND owner_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (eff_iss, eff_tenant, str(owner_id), max(1, min(int(limit), 500))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT case_id, issuer, tenant_id, owner_id, title, category,
                           bot_id, bot_name, source_message_id, prompt,
                           expected_tools_json, expected_keywords_json, baseline_metrics_json,
                           created_at, updated_at
                    FROM agent_eval_cases
                    WHERE issuer = ? AND tenant_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (eff_iss, eff_tenant, max(1, min(int(limit), 500))),
                ).fetchall()
            return [self._row_to_case(r) for r in rows]
        finally:
            conn.close()

    def get_case(
        self,
        case_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT case_id, issuer, tenant_id, owner_id, title, category,
                       bot_id, bot_name, source_message_id, prompt,
                       expected_tools_json, expected_keywords_json, baseline_metrics_json,
                       created_at, updated_at
                FROM agent_eval_cases
                WHERE case_id = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(case_id), eff_iss, eff_tenant),
            ).fetchone()
            return self._row_to_case(row) if row is not None else None
        finally:
            conn.close()

    def delete_case(
        self,
        case_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM agent_eval_cases WHERE case_id = ? AND issuer = ? AND tenant_id = ?",
                (str(case_id), eff_iss, eff_tenant),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def save_run(
        self,
        report_dict: dict[str, Any],
        *,
        mode: str,
        model_label: str = "",
        created_by: str = "",
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        run_id = f"evalrun_{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO agent_eval_runs (
                    run_id, issuer, tenant_id, created_by, mode, model_label,
                    total, passed, failed, overall_score, duration_ms, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    eff_iss,
                    eff_tenant,
                    str(created_by or ""),
                    str(mode),
                    str(model_label or ""),
                    int(report_dict.get("total") or 0),
                    int(report_dict.get("passed") or 0),
                    int(report_dict.get("failed") or 0),
                    float(report_dict.get("overall_score") or 0.0),
                    float(report_dict.get("duration_ms") or 0.0),
                    json.dumps(report_dict, ensure_ascii=False, default=str),
                    now,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_run(run_id, issuer=eff_iss, tenant_id=eff_tenant) or {"run_id": run_id}

    def list_runs(
        self,
        *,
        limit: int = 30,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT run_id, issuer, tenant_id, created_by, mode, model_label,
                       total, passed, failed, overall_score, duration_ms, report_json, created_at
                FROM agent_eval_runs
                WHERE issuer = ? AND tenant_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (eff_iss, eff_tenant, max(1, min(int(limit), 200))),
            ).fetchall()
            return [self._row_to_run(r, include_report=False) for r in rows]
        finally:
            conn.close()

    def get_run(
        self,
        run_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        cur_iss, cur_tenant = _current_scope()
        eff_iss = cur_iss if issuer is None else str(issuer)
        eff_tenant = cur_tenant if tenant_id is None else str(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT run_id, issuer, tenant_id, created_by, mode, model_label,
                       total, passed, failed, overall_score, duration_ms, report_json, created_at
                FROM agent_eval_runs
                WHERE run_id = ? AND issuer = ? AND tenant_id = ?
                """,
                (str(run_id), eff_iss, eff_tenant),
            ).fetchone()
            return self._row_to_run(row, include_report=True) if row is not None else None
        finally:
            conn.close()


def _known_capability_tools() -> set[str]:
    from .capabilities import CAPABILITY_CATALOG

    names: set[str] = {"run_python", "search_tools"}
    for definition in CAPABILITY_CATALOG.definitions():
        names.update(getattr(definition, "tool_names", ()) or ())
    return names


def _build_categories_summary(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for row in results:
        cat = str(row.get("category") or "captured")
        bucket = buckets.setdefault(cat, {"total": 0, "passed": 0, "failed": 0, "score": 0.0})
        bucket["total"] += 1
        if row.get("passed"):
            bucket["passed"] += 1
        else:
            bucket["failed"] += 1
        bucket["score"] += float(row.get("score") or 0.0)
    for bucket in buckets.values():
        bucket["score"] = round(bucket["score"] / max(1, bucket["total"]), 4)
    return buckets


def run_offline_golden_and_save(
    store: EvalStore,
    *,
    created_by: str = "",
    model_label: str = "offline-golden",
) -> dict[str, Any]:
    from evals.runner import run_offline_evals

    report = run_offline_evals()
    report_dict = report.to_dict()
    return store.save_run(
        report_dict,
        mode="offline_golden",
        model_label=model_label,
        created_by=created_by,
    )


def run_captured_replay_and_save(
    store: EvalStore,
    bot_manager: Any,
    engine: Any,
    *,
    case_ids: Sequence[str] | None = None,
    execution_mode: str = "deterministic_check",
    model_override: str | None = None,
    reasoning_effort: str | None = None,
    created_by: str = "",
) -> dict[str, Any]:
    all_cases = store.list_cases(limit=200)
    if case_ids:
        selected_set = {str(cid) for cid in case_ids}
        cases = [c for c in all_cases if c["case_id"] in selected_set]
    else:
        cases = all_cases
    if not cases:
        raise ValueError("当前没有可供回放的已收录评测用例")

    started = time.monotonic()
    results: list[dict[str, Any]] = []
    known_tools = _known_capability_tools()
    eff_mode = "live_replay" if execution_mode == "live_replay" else "deterministic_check"

    llm_override: dict[str, Any] | None = None
    if model_override or reasoning_effort:
        llm_override = {}
        if model_override:
            llm_override["model_name"] = str(model_override).strip()
        if reasoning_effort:
            llm_override["reasoning_effort"] = str(reasoning_effort).strip()

    for case in cases:
        case_started = time.monotonic()
        bot_id = case["bot_id"]
        bot = bot_manager.get_bot(bot_id)
        expected_tools = list(case.get("expected_tools") or [])
        expected_keywords = list(case.get("expected_keywords") or [])
        baseline = dict(case.get("baseline_metrics") or {})

        if eff_mode == "deterministic_check":
            issues: list[str] = []
            if not bot:
                issues.append(f"目标智能体不存在: {bot_id}")
            missing_tools = [t for t in expected_tools if t not in known_tools]
            if missing_tools:
                issues.append(f"预期工具未注册: {', '.join(missing_tools)}")
            if not str(case.get("prompt") or "").strip():
                issues.append("用例 Prompt 为空")
            passed = len(issues) == 0
            detail_parts = []
            if issues:
                detail_parts.append("; ".join(issues))
            else:
                detail_parts.append(f"bot={bot_id} 存在，预期工具 {len(expected_tools)} 项均就绪")
            if baseline.get("steps"):
                detail_parts.append(f"基线步数={baseline.get('steps')}")
            if baseline.get("duration_s"):
                detail_parts.append(f"基线耗时={baseline.get('duration_s')}s")
            results.append(
                {
                    "id": case["case_id"],
                    "category": case.get("category") or "captured",
                    "title": case["title"],
                    "passed": passed,
                    "score": 1.0 if passed else 0.0,
                    "duration_ms": round((time.monotonic() - case_started) * 1000, 2),
                    "detail": " | ".join(detail_parts),
                    "metrics": {"steps": baseline.get("steps"), "duration_s": baseline.get("duration_s")},
                }
            )
            continue

        # Live isolated replay (non-persistent history, high-risk writes rejected)
        if not bot:
            results.append(
                {
                    "id": case["case_id"],
                    "category": case.get("category") or "captured",
                    "title": case["title"],
                    "passed": False,
                    "score": 0.0,
                    "duration_ms": round((time.monotonic() - case_started) * 1000, 2),
                    "detail": f"目标智能体不存在: {bot_id}",
                }
            )
            continue

        tools_used: list[str] = []
        answer_chunks: list[str] = []
        final_answer = ""
        message_content = ""
        error_msg = ""
        steps_count = 0
        run_metrics: dict[str, Any] = {}
        try:
            run_kwargs: dict[str, Any] = {
                "skip_user_append": True,
                "read_only_mode": True,
                "commit_guard": lambda: nullcontext(False),
                "approval_requester": lambda _req: {
                    "approved": False,
                    "reason": "回放评测模式下禁止执行需审批的高危写操作",
                },
            }
            if llm_override:
                run_kwargs["llm_override"] = llm_override
            for event in engine.run_agent_stream(bot_id, case["prompt"], **run_kwargs):
                ev_type = event.get("event") if isinstance(event, dict) else ""
                ev_data = event.get("data") if isinstance(event, dict) else {}
                if ev_type == "code_start":
                    steps_count += 1
                    tname = str((ev_data or {}).get("tool_name") or "").strip()
                    if tname:
                        tools_used.append(tname)
                elif ev_type == "answer_start":
                    if (ev_data or {}).get("reset"):
                        answer_chunks.clear()
                elif ev_type == "chunk":
                    answer_chunks.append(str((ev_data or {}).get("delta") or ""))
                elif ev_type == "message":
                    msg_val = str((ev_data or {}).get("content") or "")
                    if msg_val:
                        message_content = msg_val
                elif ev_type == "error":
                    error_msg = str((ev_data or {}).get("error") or "执行错误")
                elif ev_type == "done":
                    final_answer = str(
                        (ev_data or {}).get("content")
                        or message_content
                        or "".join(answer_chunks)
                    )
                    if isinstance((ev_data or {}).get("metrics"), dict):
                        run_metrics = dict(ev_data["metrics"])
        except Exception as exc:
            error_msg = str(exc)

        if not final_answer:
            final_answer = message_content or "".join(answer_chunks)

        checks_passed = 0
        checks_total = 1
        reasons: list[str] = []
        if not error_msg:
            checks_passed += 1
        else:
            reasons.append(f"异常: {error_msg[:120]}")

        if expected_tools:
            checks_total += 1
            used_set = set(tools_used)
            missing = [t for t in expected_tools if t not in used_set]
            if not missing:
                checks_passed += 1
            else:
                reasons.append(f"未调用工具: {', '.join(missing)}")

        if expected_keywords:
            checks_total += 1
            low_ans = final_answer.lower()
            missing_kw = [k for k in expected_keywords if k.lower() not in low_ans]
            if not missing_kw:
                checks_passed += 1
            else:
                reasons.append(f"缺少关键词: {', '.join(missing_kw)}")

        dur_ms = round((time.monotonic() - case_started) * 1000, 2)
        dur_s = round(dur_ms / 1000.0, 2)
        score = round(checks_passed / max(1, checks_total), 4)
        passed = checks_passed == checks_total

        delta_note = []
        base_dur_val = (
            baseline.get("duration_s")
            if baseline.get("duration_s") is not None
            else baseline.get("elapsed_seconds")
        )
        if base_dur_val is not None:
            try:
                d_dur = round(dur_s - float(base_dur_val), 2)
                delta_note.append(f"耗时Δ={d_dur:+.2f}s")
            except (TypeError, ValueError):
                pass
        base_steps_raw = baseline.get("steps")
        base_steps_val = len(base_steps_raw) if isinstance(base_steps_raw, list) else base_steps_raw
        if base_steps_val is not None:
            try:
                d_steps = steps_count - int(base_steps_val)
                delta_note.append(f"步数Δ={d_steps:+d}")
            except (TypeError, ValueError):
                pass

        detail = (
            f"steps={steps_count}, dur={dur_s}s"
            + (f", {', '.join(delta_note)}" if delta_note else "")
            + (f" | {'; '.join(reasons)}" if reasons else " | 全部断言通过")
        )
        input_tokens_val = (
            run_metrics.get("input_tokens")
            if run_metrics.get("input_tokens") is not None
            else run_metrics.get("prompt_tokens")
        )
        cached_tokens_val = (
            run_metrics.get("cached_input_tokens")
            if run_metrics.get("cached_input_tokens") is not None
            else run_metrics.get("cached_tokens")
        )
        results.append(
            {
                "id": case["case_id"],
                "category": case.get("category") or "captured",
                "title": case["title"],
                "passed": passed,
                "score": score,
                "duration_ms": dur_ms,
                "detail": detail,
                "metrics": {
                    "steps": steps_count,
                    "duration_s": dur_s,
                    "elapsed_seconds": run_metrics.get("elapsed_seconds", dur_s),
                    "tools_used": list(dict.fromkeys(tools_used)),
                    "input_tokens": input_tokens_val,
                    "cached_input_tokens": cached_tokens_val,
                    "prompt_tokens": input_tokens_val,
                    "cached_tokens": cached_tokens_val,
                },
            }
        )

    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    failed_count = total - passed_count
    overall_score = round(sum(float(r["score"]) for r in results) / max(1, total), 4)
    duration_ms = round((time.monotonic() - started) * 1000, 2)

    report_dict = {
        "version": f"replay-{eff_mode}",
        "timestamp": _now_iso(),
        "mode": eff_mode,
        "total": total,
        "passed": passed_count,
        "failed": failed_count,
        "overall_score": overall_score,
        "duration_ms": duration_ms,
        "categories": _build_categories_summary(results),
        "results": results,
    }
    label_parts = [eff_mode]
    if model_override:
        label_parts.append(str(model_override))
    if reasoning_effort:
        label_parts.append(f"reasoning={reasoning_effort}")
    return store.save_run(
        report_dict,
        mode=f"captured_{eff_mode}",
        model_label=" / ".join(label_parts),
        created_by=created_by,
    )


def compare_eval_runs(baseline_run: dict[str, Any], candidate_run: dict[str, Any]) -> dict[str, Any]:
    from evals.runner import compare_eval_reports

    base_report = dict(baseline_run.get("report") or {})
    cand_report = dict(candidate_run.get("report") or {})
    diff = compare_eval_reports(base_report, cand_report)
    base_dur = float(base_report.get("duration_ms") or 0.0)
    cand_dur = float(cand_report.get("duration_ms") or 0.0)

    base_steps = sum(
        int((r.get("metrics") or {}).get("steps") or 0)
        for r in (base_report.get("results") or [])
        if isinstance(r, dict)
    )
    cand_steps = sum(
        int((r.get("metrics") or {}).get("steps") or 0)
        for r in (cand_report.get("results") or [])
        if isinstance(r, dict)
    )
    return {
        "baseline_run_id": baseline_run.get("run_id"),
        "candidate_run_id": candidate_run.get("run_id"),
        "baseline_score": base_report.get("overall_score", 0.0),
        "candidate_score": cand_report.get("overall_score", 0.0),
        "duration_delta_ms": round(cand_dur - base_dur, 2),
        "steps_delta": cand_steps - base_steps,
        **diff,
    }


__all__ = [
    "EvalStore",
    "compare_eval_runs",
    "run_captured_replay_and_save",
    "run_offline_golden_and_save",
]
