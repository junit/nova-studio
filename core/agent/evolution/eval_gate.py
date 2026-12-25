"""Eval-gated evolution verification for Nova Studio skill proposals.

Blocks syntax-broken or high-risk skill drafts outright, and when matching eval
cases plus a replay callback are available, requires proof that candidate pass
rate does not regress and step count does not balloon before surfacing a proposal.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EvalGateDecision:
    passed: bool
    mode: str
    ast_ok: bool
    security_risk_level: str
    baseline_pass_rate: float | None = None
    candidate_pass_rate: float | None = None
    baseline_avg_steps: float | None = None
    candidate_avg_steps: float | None = None
    cases_evaluated: int = 0
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "mode": self.mode,
            "ast_ok": self.ast_ok,
            "security_risk_level": self.security_risk_level,
            "baseline_pass_rate": self.baseline_pass_rate,
            "candidate_pass_rate": self.candidate_pass_rate,
            "baseline_avg_steps": self.baseline_avg_steps,
            "candidate_avg_steps": self.candidate_avg_steps,
            "cases_evaluated": self.cases_evaluated,
            "reasons": list(self.reasons),
        }


def evaluate_skill_proposal(
    distilled_bundle: Mapping[str, Any],
    *,
    eval_cases: Sequence[Mapping[str, Any]] = (),
    replay_fn: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]] | None = None,
    max_step_regression_ratio: float = 1.15,
) -> EvalGateDecision:
    """Gate a skill draft through static safety checks and optional eval replay."""
    ast_err = distilled_bundle.get("ast_error")
    ast_ok = not bool(ast_err)
    scan = distilled_bundle.get("security_scan") if isinstance(distilled_bundle.get("security_scan"), Mapping) else {}
    risk_level = str(scan.get("verdict") or scan.get("risk_level") or scan.get("severity") or "low").strip().lower()
    reasons: list[str] = []

    if not ast_ok:
        reasons.append(f"AST 语法/安全校验未通过: {ast_err}")
    if risk_level in {"dangerous", "high", "critical", "blocked"}:
        reasons.append(f"静态安全扫描风险等级过高 ({risk_level})")

    if reasons:
        return EvalGateDecision(
            passed=False,
            mode="static_only",
            ast_ok=ast_ok,
            security_risk_level=risk_level,
            reasons=tuple(reasons),
        )

    draft = distilled_bundle.get("draft") if isinstance(distilled_bundle.get("draft"), Mapping) else {}
    if not eval_cases or not callable(replay_fn):
        return EvalGateDecision(
            passed=True,
            mode="static_only",
            ast_ok=True,
            security_risk_level=risk_level,
            reasons=("通过 AST 与静态安全门控（无匹配评测集，未执行对比回放）",),
        )

    base_pass_total = 0
    cand_pass_total = 0
    base_steps_total = 0.0
    cand_steps_total = 0.0
    evaluated = 0

    for case in eval_cases:
        res = replay_fn(case, draft)
        if not isinstance(res, Mapping):
            continue
        evaluated += 1
        baseline_metrics = case.get("baseline_metrics") if isinstance(case.get("baseline_metrics"), Mapping) else {}
        base_ok = bool(res.get("baseline_passed", baseline_metrics.get("passed", True)))
        cand_ok = bool(res.get("candidate_passed", res.get("passed", False)))
        base_steps = max(1, int(res.get("baseline_steps", baseline_metrics.get("steps", 1)) or 1))
        cand_steps = max(1, int(res.get("candidate_steps", res.get("steps", 1)) or 1))
        base_pass_total += 1 if base_ok else 0
        cand_pass_total += 1 if cand_ok else 0
        base_steps_total += base_steps
        cand_steps_total += cand_steps

    if evaluated == 0:
        return EvalGateDecision(
            passed=True,
            mode="static_only",
            ast_ok=True,
            security_risk_level=risk_level,
            reasons=("通过静态门控（回放结果为空）",),
        )

    base_rate = round(base_pass_total / evaluated, 3)
    cand_rate = round(cand_pass_total / evaluated, 3)
    base_avg = round(base_steps_total / evaluated, 2)
    cand_avg = round(cand_steps_total / evaluated, 2)

    gate_reasons: list[str] = []
    passed = True
    if cand_rate < base_rate:
        passed = False
        gate_reasons.append(f"候选技能通过率退化 ({base_rate:.1%} -> {cand_rate:.1%})")
    elif cand_rate == base_rate:
        if base_rate < 1.0 and cand_avg >= base_avg:
            passed = False
            gate_reasons.append(
                f"基线存在失败用例，但候选技能既未提升通过率 ({cand_rate:.1%}) 也未缩短步数 ({base_avg} -> {cand_avg})"
            )
        elif cand_avg > base_avg * float(max_step_regression_ratio):
            passed = False
            gate_reasons.append(
                f"通过率持平但平均步数恶化超过 {max_step_regression_ratio:.2f}x ({base_avg} -> {cand_avg})"
            )

    if passed and not gate_reasons:
        gate_reasons.append(
            f"评测门控通过：通过率 {base_rate:.1%} -> {cand_rate:.1%}，平均步数 {base_avg} -> {cand_avg}"
        )

    return EvalGateDecision(
        passed=passed,
        mode="static_and_eval",
        ast_ok=True,
        security_risk_level=risk_level,
        baseline_pass_rate=base_rate,
        candidate_pass_rate=cand_rate,
        baseline_avg_steps=base_avg,
        candidate_avg_steps=cand_avg,
        cases_evaluated=evaluated,
        reasons=tuple(gate_reasons),
    )


def build_structural_eval_replay_fn(
    distilled_bundle: Mapping[str, Any],
    *,
    tool_calls: Sequence[Mapping[str, Any]] = (),
    assistant_content: str = "",
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]:
    """Build a deterministic, zero-LLM replay verifier against EvalStore cases.

    Checks AST cleanliness, non-empty script code, expected tool coverage, and
    expected keyword coverage against the candidate skill draft and observed turn
    outputs so online ``after_turn`` proposals earn empirical ``static_and_eval``
    gating without incurring extra LLM calls.
    """
    ast_err = distilled_bundle.get("ast_error")
    observed_tools: set[str] = set()
    for tc in tool_calls or ():
        if isinstance(tc, Mapping):
            tname = str(tc.get("name") or tc.get("tool_name") or "").strip().lower()
            if tname:
                observed_tools.add(tname)

    def _replay(case: Mapping[str, Any], draft: Mapping[str, Any]) -> Mapping[str, Any]:
        code = str(draft.get("python_code") or draft.get("code") or "").strip()
        desc = str(draft.get("description") or "")
        name = str(draft.get("name") or "")
        haystack = f"{name}\n{desc}\n{code}\n{assistant_content}".lower()

        baseline_metrics = (
            case.get("baseline_metrics")
            if isinstance(case.get("baseline_metrics"), Mapping)
            else {}
        )
        expected_tools = [
            str(t).strip().lower()
            for t in (case.get("expected_tools") or ())
            if str(t).strip()
        ]
        expected_keywords = [
            str(k).strip().lower()
            for k in (case.get("expected_keywords") or ())
            if str(k).strip()
        ]

        baseline_passed = bool(baseline_metrics.get("passed", True))
        raw_steps = baseline_metrics.get("steps")
        if raw_steps is not None and int(raw_steps or 0) > 0:
            baseline_steps = int(raw_steps)
        else:
            baseline_steps = max(1, len(expected_tools) or len(observed_tools) or 2)

        tools_ok = True
        code_lower = code.lower()
        for tool_name in expected_tools:
            if tool_name in {"run_python", "run_script_skill"}:
                continue
            if tool_name not in observed_tools and tool_name not in code_lower:
                tools_ok = False
                break

        keywords_ok = all(kw in haystack for kw in expected_keywords)
        candidate_passed = (not bool(ast_err)) and bool(code) and tools_ok and keywords_ok
        candidate_steps = 1 if candidate_passed else baseline_steps

        return {
            "baseline_passed": baseline_passed,
            "candidate_passed": candidate_passed,
            "baseline_steps": baseline_steps,
            "candidate_steps": candidate_steps,
        }

    return _replay


__all__ = [
    "EvalGateDecision",
    "build_structural_eval_replay_fn",
    "evaluate_skill_proposal",
]
