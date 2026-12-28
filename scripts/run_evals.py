#!/usr/bin/env python3
"""Run Nova Studio offline (and optional live) business regression evaluations."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from evals.runner import (  # noqa: E402
    build_env_llm_judge_fn,
    compare_eval_reports,
    format_eval_summary,
    run_live_evals,
    run_multiturn_suite,
    run_offline_evals,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nova Studio 业务回归评测运行器")
    parser.add_argument(
        "--category",
        action="append",
        dest="categories",
        default=None,
        help="只运行指定分类（可多次传入）",
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        default=None,
        help="只运行指定用例 ID（可多次传入）",
    )
    parser.add_argument(
        "--json-out",
        default="",
        help="将完整 JSON 评测报告写入指定路径",
    )
    parser.add_argument(
        "--compare",
        default="",
        help="与历史基线 JSON 报告对比，检测分数退化或回归失败项",
    )
    parser.add_argument(
        "--min-pass-rate",
        type=float,
        default=1.0,
        help="最低通过率门禁 (0.0 - 1.0，默认 1.0)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="同时执行基于真实 LLM API 的在线探测评测（未配置环境变量时跳过）",
    )
    parser.add_argument(
        "--multiturn",
        action="store_true",
        help="执行多轮端到端对话评测场景",
    )
    parser.add_argument(
        "--multiturn-file",
        default="",
        help="自定义多轮评测场景 JSON 文件路径（自动启用多轮评测）",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="在多轮评测中启用 fail-closed LLM-as-Judge 评分（需配置 EVAL_LIVE_*）",
    )
    parser.add_argument(
        "--rag",
        action="store_true",
        help="同时执行离线 RAG 检索评测套件",
    )
    parser.add_argument(
        "--rag-only",
        action="store_true",
        help="仅执行离线 RAG 检索评测套件（跳过 agent 用例）",
    )
    parser.add_argument(
        "--rag-mode",
        choices=("bm25", "hybrid"),
        default="bm25",
        help="RAG 评测模式（默认 bm25）",
    )
    parser.add_argument(
        "--rag-min-recall",
        type=float,
        default=0.85,
        help="RAG Recall@K 最低通过门禁（默认 0.85）",
    )
    args = parser.parse_args(argv)

    if args.rag_only:
        from evals.rag_eval import format_rag_eval_summary, run_rag_evals

        rag_report = run_rag_evals(mode=args.rag_mode)
        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps({"rag": rag_report}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        print(format_rag_eval_summary(rag_report))
        return 0 if float(rag_report["recall_at_k"]) >= float(args.rag_min_recall) else 1

    report = run_offline_evals(categories=args.categories, case_ids=args.cases)
    report_dict = report.to_dict()

    comparison = None
    if args.compare:
        baseline = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        comparison = compare_eval_reports(baseline, report_dict)
        report_dict["comparison"] = comparison

    if args.live:
        live_res = run_live_evals()
        report_dict["live"] = live_res
        if not live_res.get("skipped"):
            print(
                f"Live Evals ({live_res.get('model')}): "
                f"{live_res.get('passed')}/{live_res.get('total')} passed"
            )
        else:
            print(live_res.get("reason"))

    multiturn_below_gate = False
    if args.multiturn or args.multiturn_file:
        scenarios = None
        if args.multiturn_file:
            raw_mt = json.loads(Path(args.multiturn_file).read_text(encoding="utf-8"))
            scenarios = raw_mt["scenarios"] if isinstance(raw_mt, dict) and "scenarios" in raw_mt else list(raw_mt)
        judge_fn = None
        judge_skip_reason = None
        if args.judge:
            judge_fn, judge_skip_reason = build_env_llm_judge_fn()
            if judge_skip_reason:
                print(judge_skip_reason)
        mt_res = run_multiturn_suite(scenarios, judge_fn=judge_fn)
        if judge_skip_reason:
            mt_res["judge_skipped_reason"] = judge_skip_reason
        report_dict["multiturn"] = mt_res
        print(
            f"Multi-turn Evals (judge={'on' if mt_res['judge_enabled'] else 'off'}): "
            f"{mt_res['passed']}/{mt_res['total']} passed ({mt_res['overall_score'] * 100:.1f}%)"
        )
        for item in mt_res.get("results") or []:
            if not item.get("passed"):
                print(f"  [MT FAIL] {item['id']} ({item['title']}): {item['detail']}")
        multiturn_below_gate = float(mt_res["overall_score"]) < float(args.min_pass_rate)

    rag_below_gate = False
    if args.rag:
        from evals.rag_eval import format_rag_eval_summary, run_rag_evals

        rag_report = run_rag_evals(mode=args.rag_mode)
        report_dict["rag"] = rag_report
        print(format_rag_eval_summary(rag_report))
        rag_below_gate = float(rag_report["recall_at_k"]) < float(args.rag_min_recall)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report_dict, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    print(format_eval_summary(report_dict, comparison=comparison))

    has_regression = bool(comparison and comparison.get("regressions"))
    below_gate = report.overall_score < float(args.min_pass_rate)
    return 1 if (has_regression or below_gate or multiturn_below_gate or rag_below_gate) else 0


if __name__ == "__main__":
    raise SystemExit(main())
