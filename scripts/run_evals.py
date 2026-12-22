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
    compare_eval_reports,
    format_eval_summary,
    run_live_evals,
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
    args = parser.parse_args(argv)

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
    return 1 if (has_regression or below_gate) else 0


if __name__ == "__main__":
    raise SystemExit(main())
