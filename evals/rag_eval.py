"""Offline RAG retrieval benchmark & regression evaluator.

Builds an isolated SQLite-backed BotManager + RagManager + SharedKnowledgeService
from ``evals/rag_eval_dataset.json`` and computes Recall@K, Hit@1, MRR, negative
exclusion pass rate, out-of-domain pass rate, and P50/P95 latency.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

from core.agent.bot_manager import BotManager
from core.agent.rag_manager import RagManager, tokenize
from core.agent.shared_kb import SharedKnowledgeService
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id

DEFAULT_RAG_DATASET_PATH = Path(__file__).resolve().parent / "rag_eval_dataset.json"


class _OfflineHashEmbeddingClient:
    """Deterministic zero-network character/token hash embedding client for offline hybrid benchmarks."""

    DIM = 256

    @classmethod
    def _embed_one(cls, text: str) -> list[float]:
        vec = np.zeros((cls.DIM,), dtype=np.float32)
        for tok in tokenize(text):
            digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % cls.DIM
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[idx] += sign
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= norm
        return vec.tolist()

    def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
        class _Resp:
            def __init__(self, body: dict[str, Any]):
                self.status_code = 200
                self._body = body
                self.text = ""

            def json(self):
                return self._body

        if url.endswith("/embeddings"):
            inputs = list(json.get("input") or [])
            return _Resp(
                {
                    "data": [
                        {"index": i, "embedding": self._embed_one(t)}
                        for i, t in enumerate(inputs)
                    ]
                }
            )
        raise RuntimeError(f"Unsupported offline eval URL: {url}")

    def close(self) -> None:
        pass


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[rank], 3)


def run_rag_evals(
    dataset_path: str | Path | None = None,
    *,
    mode: str = "bm25",
) -> dict[str, Any]:
    """Execute the offline RAG evaluation suite and return structured metrics."""
    norm_mode = str(mode or "bm25").strip().lower()
    if norm_mode not in {"bm25", "hybrid"}:
        raise ValueError(f"不支持的 RAG 评测模式: {mode}（仅支持 bm25 / hybrid）")

    ds_file = Path(dataset_path) if dataset_path else DEFAULT_RAG_DATASET_PATH
    dataset = json.loads(ds_file.read_text(encoding="utf-8"))
    corpus = dataset.get("corpus") or {}
    queries = list(dataset.get("queries") or [])

    with tempfile.TemporaryDirectory(prefix="nova_rag_eval_") as tmp_dir:
        tmp_path = Path(tmp_dir).resolve()
        eval_db = str(tmp_path / "data" / "rag_eval.sqlite3")
        manager = BotManager(data_dir=str(tmp_path / "data"))
        rag = RagManager(data_root=manager.bots_dir, database_url=eval_db)
        shared = SharedKnowledgeService(rag)

        if norm_mode == "hybrid":
            rag._http_client = _OfflineHashEmbeddingClient()
            rag._rag_config_resolver = lambda: (
                {
                    "enabled": True,
                    "model_name": "offline-hash-v1",
                    "base_url": "https://offline.local/v1",
                    "api_key": "",
                },
                {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
            )
        else:
            rag._rag_config_resolver = lambda: (
                {"enabled": False, "model_name": "", "base_url": "", "api_key": ""},
                {"enabled": False, "model_name": "", "base_url": "", "api_key": "", "top_n": 4},
            )

        scope = AuthScope("", "", "local")
        t1 = runtime_auth_scope.set(scope)
        t2 = runtime_user_id.set("local")
        try:
            bot = manager.create_bot(
                "rag_eval_bot",
                "RAG 评测智能体",
                avatar="📊",
                description="eval",
                base_prompt="eval",
                service_scope="all",
            )
            for doc in corpus.get("private_docs") or []:
                rag.add_document(
                    bot.id,
                    str(doc["filename"]),
                    str(doc["content"]).encode("utf-8"),
                )
            if corpus.get("private_faqs"):
                rag.add_faq_entries(bot.id, list(corpus["private_faqs"]))
            for kb_spec in corpus.get("shared_kbs") or []:
                kb = shared.create_kb(
                    str(kb_spec["name"]),
                    description=str(kb_spec.get("description") or ""),
                    owner_subject="local",
                )
                for doc in kb_spec.get("docs") or []:
                    shared.add_document(
                        kb["kb_id"],
                        str(doc["filename"]),
                        str(doc["content"]).encode("utf-8"),
                        owner_subject="local",
                    )
                shared.link_kb_to_bot(
                    bot.id,
                    kb["kb_id"],
                    issuer="",
                    tenant_id="",
                    owner_subject="",
                )

            results: list[dict[str, Any]] = []
            latencies_ms: list[float] = []
            recall_scores: list[float] = []
            hit1_scores: list[float] = []
            rr_scores: list[float] = []
            neg_checks: list[bool] = []
            ood_checks: list[bool] = []
            by_cat: dict[str, dict[str, Any]] = {}

            for case in queries:
                cid = str(case.get("id") or "")
                cat = str(case.get("category") or "general")
                q = str(case.get("query") or "")
                top_k = int(case.get("top_k") or 4)
                expected_docs = list(case.get("expected_docs") or [])
                expected_keywords = list(case.get("expected_keywords") or [])
                excluded_docs = list(case.get("excluded_docs") or [])
                expect_empty = bool(case.get("expect_empty", False))

                t0 = time.perf_counter()
                hits = rag.search(bot.id, q, top_k=top_k)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(elapsed_ms)

                returned_docs = [str(h.get("doc_name") or "") for h in hits]
                joined_content = "\n".join(str(h.get("content") or "") for h in hits)

                detail_parts: list[str] = []
                passed = True

                if expect_empty:
                    ood_ok = len(hits) == 0
                    ood_checks.append(ood_ok)
                    if not ood_ok:
                        passed = False
                        detail_parts.append(f"期望空召回，实际命中 {returned_docs}")

                if excluded_docs:
                    neg_ok = all(d not in returned_docs for d in excluded_docs)
                    neg_checks.append(neg_ok)
                    if not neg_ok:
                        passed = False
                        detail_parts.append(f"负例未剔除: {excluded_docs} 出现在 {returned_docs}")

                if expected_docs:
                    hit_expected = [d for d in expected_docs if d in returned_docs]
                    rec = len(hit_expected) / len(expected_docs)
                    recall_scores.append(rec)
                    hit1 = 1.0 if (returned_docs and returned_docs[0] in expected_docs) else 0.0
                    hit1_scores.append(hit1)
                    rr = 0.0
                    for rank_idx, doc_name in enumerate(returned_docs, start=1):
                        if doc_name in expected_docs:
                            rr = 1.0 / rank_idx
                            break
                    rr_scores.append(rr)
                    if rec < 1.0:
                        passed = False
                        detail_parts.append(f"缺失预期文档 {set(expected_docs) - set(hit_expected)}（实际: {returned_docs}）")

                if expected_keywords:
                    missing_kw = [kw for kw in expected_keywords if kw not in joined_content]
                    if missing_kw:
                        passed = False
                        detail_parts.append(f"缺失关键词 {missing_kw}")

                bucket = by_cat.setdefault(cat, {"total": 0, "passed": 0})
                bucket["total"] += 1
                if passed:
                    bucket["passed"] += 1

                results.append(
                    {
                        "id": cid,
                        "category": cat,
                        "query": q,
                        "passed": passed,
                        "returned_docs": returned_docs,
                        "latency_ms": round(elapsed_ms, 3),
                        "detail": "; ".join(detail_parts),
                    }
                )
        finally:
            runtime_user_id.reset(t2)
            runtime_auth_scope.reset(t1)

    total = len(results)
    passed_cnt = sum(1 for r in results if r["passed"])
    return {
        "mode": norm_mode,
        "dataset": str(ds_file.name),
        "total": total,
        "passed": passed_cnt,
        "pass_rate": round(passed_cnt / total, 4) if total else 1.0,
        "recall_at_k": round(sum(recall_scores) / len(recall_scores), 4) if recall_scores else 1.0,
        "hit_rate_at_1": round(sum(hit1_scores) / len(hit1_scores), 4) if hit1_scores else 1.0,
        "mrr": round(sum(rr_scores) / len(rr_scores), 4) if rr_scores else 1.0,
        "negative_exclusion_pass_rate": (
            round(sum(1 for x in neg_checks if x) / len(neg_checks), 4) if neg_checks else 1.0
        ),
        "out_of_domain_pass_rate": (
            round(sum(1 for x in ood_checks if x) / len(ood_checks), 4) if ood_checks else 1.0
        ),
        "p50_ms": _percentile(latencies_ms, 50),
        "p95_ms": _percentile(latencies_ms, 95),
        "by_category": by_cat,
        "results": results,
    }


def format_rag_eval_summary(report: dict[str, Any]) -> str:
    lines = [
        f"RAG Evals (mode={report['mode']}, dataset={report['dataset']}):",
        f"  Passed: {report['passed']}/{report['total']} ({report['pass_rate'] * 100:.1f}%)",
        f"  Recall@K: {report['recall_at_k']:.4f} | Hit@1: {report['hit_rate_at_1']:.4f} | MRR: {report['mrr']:.4f}",
        (
            f"  Negative Exclusion: {report['negative_exclusion_pass_rate'] * 100:.1f}% | "
            f"Out-of-Domain Empty: {report['out_of_domain_pass_rate'] * 100:.1f}%"
        ),
        f"  Latency: P50={report['p50_ms']}ms | P95={report['p95_ms']}ms",
    ]
    for cat, stats in sorted((report.get("by_category") or {}).items()):
        lines.append(f"    - {cat}: {stats['passed']}/{stats['total']}")
    for item in report.get("results") or []:
        if not item.get("passed"):
            lines.append(f"  [RAG FAIL] {item['id']} ({item['category']}): {item['query']} -> {item['detail']}")
    return "\n".join(lines)


__all__ = ["DEFAULT_RAG_DATASET_PATH", "format_rag_eval_summary", "run_rag_evals"]
