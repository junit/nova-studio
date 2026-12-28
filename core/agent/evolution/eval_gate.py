"""Eval-gated evolution verification for Nova Studio skill proposals.

Blocks syntax-broken or high-risk skill drafts outright, and when matching eval
cases plus a replay callback are available, requires proof that candidate pass
rate does not regress and step count does not balloon before surfacing a proposal.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from ..sandbox import (
    ExecutionTimeoutError,
    SandboxUnavailableError,
    create_sandbox_executor,
)
from ..skill_security_scan import scan_script_skill

_BLOCKED_RISK_LEVELS = frozenset({"dangerous", "high", "critical", "blocked"})
_SKILL_ENTRYPOINT_BRIDGE = (
    "\n\nif not callable(globals().get('execute')):\n"
    "    if callable(globals().get('run')):\n"
    "        execute = run\n"
    "    else:\n"
    "        raise RuntimeError('Missing top-level callable run(**kwargs) or execute(**kwargs)')\n"
)


def _scan_skill_code(code: str) -> tuple[str | None, dict[str, Any]]:
    """Run AST syntax check and static security scan on candidate skill code."""
    ast_err: str | None = None
    try:
        ast.parse(code)
    except SyntaxError as exc:
        ast_err = f"SyntaxError: {exc.msg} (line {exc.lineno or 1})"
    report = scan_script_skill(code)
    return ast_err, report.to_dict()


def _make_mock_tool_stub(prefix: str, mocks: Mapping[str, Any]) -> Callable[..., Any]:
    def _stub(action: Any, data: Any = None, **extra: Any) -> Any:
        del data, extra
        action_key = str(action or "")
        full_key = f"{prefix}:{action_key}"
        if full_key in mocks:
            return mocks[full_key]
        if action_key in mocks:
            return mocks[action_key]
        return {"ok": True, "stub": prefix, "action": action_key, "mock": True}

    return _stub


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
    used_sandbox_replay = False
    sandbox_unavailable_count = 0

    for case in eval_cases:
        res = replay_fn(case, draft)
        if not isinstance(res, Mapping):
            continue
        evaluated += 1
        if str(res.get("execution_mode") or "") == "sandbox_replay":
            used_sandbox_replay = True
        if bool(res.get("sandbox_unavailable")):
            sandbox_unavailable_count += 1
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

    if not passed and sandbox_unavailable_count > 0:
        gate_reasons.insert(
            0,
            f"容器沙箱不可用（{sandbox_unavailable_count}/{evaluated} 条回放用例未执行），"
            "默认 fail-closed 拒绝放行；请启动容器沙箱或显式设置 NOVA_STUDIO_SKILL_SANDBOX_EVAL_ENABLED=false 后重试",
        )

    if passed and not gate_reasons:
        gate_reasons.append(
            f"评测门控通过：通过率 {base_rate:.1%} -> {cand_rate:.1%}，平均步数 {base_avg} -> {cand_avg}"
        )

    return EvalGateDecision(
        passed=passed,
        mode="static_and_sandbox_eval" if used_sandbox_replay else "static_and_eval",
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


def run_skill_in_sandbox(
    python_code: str,
    *,
    kwargs: Mapping[str, Any] | None = None,
    mock_tool_outputs: Mapping[str, Any] | None = None,
    timeout_seconds: float = 5.0,
    executor_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute a candidate skill inside the container/remote sandbox (fail-closed).

    Never executes untrusted skill code in a host Python process.
    """
    code = str(python_code or "")
    if not code.strip():
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": "Candidate skill code is empty",
            "timed_out": False,
            "backend": "container_sandbox",
        }

    ast_err, scan_dict = _scan_skill_code(code)
    verdict = str(scan_dict.get("verdict") or "safe").strip().lower()
    if ast_err:
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": f"Blocked by static syntax check: {ast_err}",
            "timed_out": False,
            "backend": "container_sandbox",
        }
    if verdict in _BLOCKED_RISK_LEVELS:
        summary = str(scan_dict.get("summary") or f"verdict={verdict}")
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": f"Blocked by static security scan: {summary}",
            "timed_out": False,
            "backend": "container_sandbox",
        }

    timeout = max(0.5, min(30.0, float(timeout_seconds or 5.0)))
    mocks = dict(mock_tool_outputs or {}) if isinstance(mock_tool_outputs, Mapping) else {}
    wrapped_code = code.rstrip() + _SKILL_ENTRYPOINT_BRIDGE
    factory = executor_factory or create_sandbox_executor
    executor: Any = None
    try:
        executor = factory(timeout_seconds=timeout)
        executor.additional_functions = {
            "cloud_call": _make_mock_tool_stub("cloud_call", mocks),
            "im_call": _make_mock_tool_stub("im_call", mocks),
            "live_call": _make_mock_tool_stub("live_call", mocks),
        }
        reply = executor.execute_skill(
            wrapped_code,
            dict(kwargs or {}),
            timeout_seconds=timeout,
        )
    except ExecutionTimeoutError as exc:
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": f"TimeoutExpired: {exc}",
            "timed_out": True,
            "backend": "container_sandbox",
        }
    except SandboxUnavailableError as exc:
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": f"SandboxUnavailable: {exc}",
            "timed_out": False,
            "sandbox_unavailable": True,
            "backend": "container_sandbox",
        }
    except Exception as exc:
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": f"{type(exc).__name__}: {exc}",
            "timed_out": False,
            "backend": "container_sandbox",
        }
    finally:
        if executor is not None:
            with suppress(Exception):
                executor.close()

    if not isinstance(reply, Mapping):
        return {
            "ok": False,
            "result": None,
            "stdout": "",
            "error": "Sandbox returned an invalid skill_result payload",
            "timed_out": False,
            "backend": "container_sandbox",
        }
    return {
        "ok": bool(reply.get("ok")),
        "result": reply.get("value"),
        "stdout": str(reply.get("logs") or "")[:4000],
        "error": str(reply.get("error") or ""),
        "timed_out": False,
        "backend": "container_sandbox",
    }


def run_skill_in_isolated_subprocess(
    python_code: str,
    *,
    kwargs: Mapping[str, Any] | None = None,
    mock_tool_outputs: Mapping[str, Any] | None = None,
    timeout_seconds: float = 5.0,
    executor_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Compatibility alias forwarding to container/remote ``run_skill_in_sandbox``."""
    return run_skill_in_sandbox(
        python_code,
        kwargs=kwargs,
        mock_tool_outputs=mock_tool_outputs,
        timeout_seconds=timeout_seconds,
        executor_factory=executor_factory,
    )


def build_sandbox_eval_replay_fn(
    distilled_bundle: Mapping[str, Any],
    *,
    timeout_seconds: float = 5.0,
    executor_runner: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    executor_factory: Callable[..., Any] | None = None,
    fallback_tool_calls: Sequence[Mapping[str, Any]] = (),
    fallback_assistant_content: str = "",
) -> Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]:
    """Build a replay verifier that runs candidate skills inside the container sandbox.

    Falls back to ``build_structural_eval_replay_fn`` for cases that do not declare
    ``replay_kwargs`` or ``sandbox_replay: True``. Refuses execution outright when
    static AST or security checks fail or when no container sandbox is available.
    """
    bundle_ast_err = distilled_bundle.get("ast_error")
    has_bundle_scan = isinstance(distilled_bundle.get("security_scan"), Mapping)
    bundle_scan = distilled_bundle.get("security_scan") if has_bundle_scan else {}
    bundle_risk_level = str(bundle_scan.get("verdict") or bundle_scan.get("risk_level") or "safe").strip().lower()
    structural = build_structural_eval_replay_fn(
        distilled_bundle,
        tool_calls=fallback_tool_calls,
        assistant_content=fallback_assistant_content,
    )

    def _replay(case: Mapping[str, Any], draft: Mapping[str, Any]) -> Mapping[str, Any]:
        wants_sandbox = bool(case.get("sandbox_replay")) or isinstance(case.get("replay_kwargs"), Mapping)
        if not wants_sandbox:
            return structural(case, draft)

        baseline_metrics = case.get("baseline_metrics") if isinstance(case.get("baseline_metrics"), Mapping) else {}
        baseline_passed = bool(baseline_metrics.get("passed", True))
        baseline_steps = max(1, int(baseline_metrics.get("steps") or 2))

        code = str(draft.get("python_code") or draft.get("code") or "").strip()
        ast_err = bundle_ast_err
        risk_level = bundle_risk_level
        if not has_bundle_scan and code:
            scanned_ast_err, scan_dict = _scan_skill_code(code)
            ast_err = ast_err or scanned_ast_err
            risk_level = str(scan_dict.get("verdict") or "safe").strip().lower()
        elif not ast_err and code:
            try:
                ast.parse(code)
            except SyntaxError as exc:
                ast_err = f"SyntaxError: {exc.msg} (line {exc.lineno or 1})"

        if ast_err or risk_level in _BLOCKED_RISK_LEVELS:
            return {
                "baseline_passed": baseline_passed,
                "candidate_passed": False,
                "baseline_steps": baseline_steps,
                "candidate_steps": baseline_steps,
                "execution_mode": "sandbox_replay",
                "error": str(ast_err or f"blocked by static scan ({risk_level})"),
            }

        kwargs = dict(case.get("replay_kwargs") or {}) if isinstance(case.get("replay_kwargs"), Mapping) else {}
        mocks = dict(case.get("mock_tool_outputs") or {}) if isinstance(case.get("mock_tool_outputs"), Mapping) else {}

        if callable(executor_runner):
            exec_res = dict(executor_runner(code, kwargs) or {})
        else:
            exec_res = run_skill_in_sandbox(
                code,
                kwargs=kwargs,
                mock_tool_outputs=mocks,
                timeout_seconds=timeout_seconds,
                executor_factory=executor_factory,
            )

        ok = (
            bool(exec_res.get("ok"))
            and not bool(exec_res.get("timed_out"))
            and not bool(exec_res.get("sandbox_unavailable"))
        )
        result_val = exec_res.get("result")
        stdout_text = str(exec_res.get("stdout") or "")
        combined = (json.dumps(result_val, ensure_ascii=False, default=str) + "\n" + stdout_text).lower()

        required_keywords = [
            str(k).strip().lower()
            for k in (case.get("expected_output_contains") or case.get("expected_keywords") or ())
            if str(k).strip()
        ]
        keywords_ok = all(kw in combined for kw in required_keywords)

        required_keys = [
            str(k).strip()
            for k in (case.get("expected_json_keys") or ())
            if str(k).strip()
        ]
        keys_ok = True
        if required_keys:
            keys_ok = isinstance(result_val, Mapping) and all(k in result_val for k in required_keys)

        passed = ok and keywords_ok and keys_ok
        return {
            "baseline_passed": baseline_passed,
            "candidate_passed": passed,
            "baseline_steps": baseline_steps,
            "candidate_steps": 1 if passed else baseline_steps,
            "execution_mode": "sandbox_replay",
            "sandbox_unavailable": bool(exec_res.get("sandbox_unavailable")),
            "error": str(exec_res.get("error") or ""),
        }

    return _replay


__all__ = [
    "EvalGateDecision",
    "build_sandbox_eval_replay_fn",
    "build_structural_eval_replay_fn",
    "evaluate_skill_proposal",
    "run_skill_in_isolated_subprocess",
    "run_skill_in_sandbox",
]
