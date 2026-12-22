# -*- coding: utf-8 -*-
"""Tests for official doc sync error classification, adaptive cooldown, retry-failed & service isolation."""

from __future__ import annotations

import io
import time
import urllib.error
from types import SimpleNamespace

from fastapi.testclient import TestClient

import core.doc_syncer as doc_syncer
from core.doc_syncer import (
    DocFetchError,
    DocSyncManager,
    _AdaptiveDocPacer,
    classify_doc_sync_error,
)
from core.sync_task_manager import SyncTaskManager


def _http_err(code: int, msg: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://cloud.tencent.com/document/api/267/123",
        code=code,
        msg=msg,
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(b""),
    )


def test_classify_doc_sync_error_covers_all_categories():
    c567 = classify_doc_sync_error(_http_err(567, "Unknown Status"))
    assert c567["category"] == "rate_limited"
    assert c567["error_code"] == "HTTP_567"
    assert c567["retryable"] is True

    c429 = classify_doc_sync_error(_http_err(429, "Too Many Requests"))
    assert c429["category"] == "rate_limited"
    assert c429["error_code"] == "HTTP_429"
    assert c429["retryable"] is True

    c404 = classify_doc_sync_error(_http_err(404, "Not Found"))
    assert c404["category"] == "not_found"
    assert c404["retryable"] is False

    c502 = classify_doc_sync_error(_http_err(502, "Bad Gateway"))
    assert c502["category"] == "server_error"
    assert c502["retryable"] is True

    cto = classify_doc_sync_error(TimeoutError("timed out"))
    assert cto["category"] == "timeout"
    assert cto["retryable"] is True

    cnet = classify_doc_sync_error(urllib.error.URLError("connection reset"))
    assert cnet["category"] == "network"
    assert cnet["retryable"] is True

    cparse = classify_doc_sync_error(
        DocFetchError("未返回有效文档正文", category="parse_error", retryable=False)
    )
    assert cparse["category"] == "parse_error"
    assert cparse["retryable"] is False


def test_adaptive_pacer_cooldown_recovery_and_cancel():
    pacer = _AdaptiveDocPacer(base_interval=0.01, max_interval=0.1, cooldown_steps=(0.05, 0.1))
    rem = pacer.trigger_cooldown(0)
    assert rem > 0
    assert pacer.rate_limit_hits == 1
    assert pacer.current_interval == 0.02

    # Cancel during cooldown exits immediately
    assert pacer.wait_turn(lambda: True) is False

    # Normal wait finishes after cooldown
    ticks: list[tuple[bool, float]] = []
    assert pacer.wait_turn(lambda: False, on_cooldown_tick=lambda c, s: ticks.append((c, s))) is True
    assert pacer.cooldown_remaining() == 0.0

    # 10 consecutive successes gently reduce interval back toward base
    for _ in range(10):
        pacer.record_success()
    assert pacer.current_interval < 0.02


def test_doc_sync_auto_retry_preserves_full_failed_ids_and_isolates_services(tmp_path, monkeypatch):
    db_path = tmp_path / "sync.sqlite3"
    mgr = DocSyncManager(task_manager=SyncTaskManager(database_path=str(db_path), persistent=True))

    # Speed up cooldowns and retries for deterministic unit test
    monkeypatch.setattr(_AdaptiveDocPacer, "COOLDOWN_STEPS_SEC", (0.01, 0.01))
    orig_pacer_init = _AdaptiveDocPacer.__init__

    def _fast_pacer_init(self, base_interval=0.35, max_interval=2.0, *, cooldown_steps=None):
        orig_pacer_init(self, base_interval=0.0, max_interval=0.0, cooldown_steps=(0.01, 0.01))

    monkeypatch.setattr(_AdaptiveDocPacer, "__init__", _fast_pacer_init)
    monkeypatch.setattr(doc_syncer, "save_doc", lambda data: str(data["doc_id"]))
    monkeypatch.setattr(doc_syncer, "get_existing_doc_path", lambda doc_id: None)

    attempts: dict[int, int] = {}

    def fake_parse(doc_id, api_id="", doc_url="", mode="auto"):
        attempts[doc_id] = attempts.get(doc_id, 0) + 1
        # Doc 1 fails once with 567, then succeeds on retry!
        if doc_id == 1 and attempts[doc_id] == 1:
            raise _http_err(567, "Unknown Status")
        # Docs 100..159 always fail with 404 (60 items > live progress cap of 40)
        if doc_id >= 100:
            raise _http_err(404, "Not Found")
        return {"doc_id": doc_id, "api_id": api_id, "status": "synced"}

    monkeypatch.setattr(doc_syncer, "parse_official_doc", fake_parse)

    im_apis = [{"doc_id": 1, "api_id": "im_retry_ok", "name": "IM Retry OK", "service_type": "im"}] + [
        {"doc_id": 100 + i, "api_id": f"im_miss_{i}", "name": f"Missing {i}", "service_type": "im"}
        for i in range(60)
    ]
    mgr.start_batch_sync(im_apis, force=True, service="im", concurrency=2, max_item_retries=2, base_interval_sec=0.0)

    # Wait for terminal completion
    deadline = time.time() + 10.0
    status = {}
    while time.time() < deadline:
        status = mgr.get_status(service="im")
        if not status["is_running"] and status["status"] == "COMPLETED":
            break
        time.sleep(0.05)

    assert status["status"] == "COMPLETED"
    assert status["success_count"] == 1
    assert status["retried_count"] == 1
    assert status["rate_limit_hits"] == 1
    assert status["error_count"] == 60
    assert status["error_summary"] == {"not_found": 60}
    # All 60 failed api_ids and error records must be preserved via terminal result!
    assert len(status["failed_api_ids"]) == 60
    assert len(status["errors"]) == 60
    assert status["errors"][0]["error_category"] == "not_found"
    assert status["errors"][0]["error_code"] == "HTTP_404"
    assert status["errors"][0]["api_id"].startswith("im_miss_")

    # Service isolation: live status must stay IDLE and unaffected by IM run
    live_status = mgr.get_status(service="live")
    assert live_status["status"] == "IDLE"
    assert live_status["error_count"] == 0


def test_parse_official_doc_auto_mode_does_not_fall_back_on_567(monkeypatch):
    import core.tree_syncer as tree_syncer
    import pytest

    html_called = False

    def fake_detail(doc_id, max_retries=3, *, raise_on_rate_limit=False):
        assert raise_on_rate_limit is True
        raise _http_err(567, "Unknown Status")

    def fake_urlopen(req, timeout=12):
        nonlocal html_called
        html_called = True
        raise AssertionError("HTML fallback must NOT fire during HTTP 567 rate limit")

    monkeypatch.setattr(tree_syncer, "fetch_doc_detail_api", fake_detail)
    monkeypatch.setattr(doc_syncer.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        doc_syncer.parse_official_doc(12345, api_id="test_api", mode="auto")
    assert exc_info.value.code == 567
    assert html_called is False


def test_retry_failed_docs_route(monkeypatch):
    import app as app_mod

    captured: dict = {}
    monkeypatch.setattr(
        app_mod.doc_sync_manager,
        "get_status",
        lambda **kwargs: {
            "task_id": "prev",
            "status": "COMPLETED",
            "mode": "html",
            "failed_api_ids": ["im_fail_a", "im_fail_b"],
            "errors": [],
        },
    )
    monkeypatch.setattr(
        app_mod.registry,
        "list_apis",
        lambda: [
            {"api_id": "im_fail_a", "doc_id": 11, "name": "A", "service_type": "im"},
            {"api_id": "im_fail_b", "doc_id": 12, "name": "B", "service_type": "im"},
            {"api_id": "live_other", "doc_id": 13, "name": "L", "service_type": "live"},
        ],
    )

    def fake_start(target_apis, **kwargs):
        captured["target_ids"] = [a["api_id"] for a in target_apis]
        captured["kwargs"] = kwargs
        return {"status": "started", "task_id": "retry-1"}

    monkeypatch.setattr(app_mod.doc_sync_manager, "start_batch_sync", fake_start)
    app_mod.app.dependency_overrides[app_mod.require_operator] = lambda: None
    app_mod.app.dependency_overrides[app_mod.current_user] = lambda: SimpleNamespace(
        subject="op", issuer="local", tenant_id="t1", is_admin=False, is_operator=True
    )
    try:
        client = TestClient(app_mod.app)
        res = client.post("/api/docs/sync/retry-failed", json={"service": "im", "concurrency": 1})
        assert res.status_code == 200
        assert captured["target_ids"] == ["im_fail_a", "im_fail_b"]
        assert captured["kwargs"]["force"] is True
        assert captured["kwargs"]["mode"] == "html"
        assert captured["kwargs"]["service"] == "im"
        assert captured["kwargs"]["concurrency"] == 1
    finally:
        app_mod.app.dependency_overrides.clear()
