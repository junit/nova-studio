"""Tests for Stage 4C: read-only Workbench Copilot draft engine and REST endpoint."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import workbench_routes
from core.api_keys import required_scope_for_request
from core.auth import CurrentUser, current_user
from core.persistence import initialize_database
from core.persistence_platform import SqliteAuditStore
from core.workbench_copilot import (
    generate_workbench_copilot_draft,
    sanitize_current_draft,
)


_SAMPLE_API_SPEC = {
    "api_id": "im_send_msg",
    "service_id": "im",
    "protocol": "tc_im_v4",
    "http_method": "POST",
    "path_template": "/v4/openim/sendmsg",
    "name": "单聊发消息",
    "fields": [
        {"name": "To_Account", "type": "string", "required": True, "location": "body"},
        {"name": "MsgRandom", "type": "integer", "required": True, "location": "body", "default": 12345},
        {"name": "org_id", "type": "string", "required": True, "location": "path"},
        {"name": "dry", "type": "integer", "required": False, "location": "query", "default": 1},
    ],
    "sample_payload": {"To_Account": "demo_user"},
}


def test_single_heuristic_splits_locations_parses_overrides_and_diagnoses_errors():
    sanitized = sanitize_current_draft(
        {
            "headers": [
                {"key": "Authorization", "value": "Bearer super-secret"},
                {"key": "X-Trace-Id", "value": "trace-1"},
            ]
        }
    )
    assert [h["key"] for h in sanitized["headers"]] == ["X-Trace-Id"]

    res = generate_workbench_copilot_draft(
        mode="single",
        prompt="帮我构造草稿 To_Account=alice_01 dry=0",
        api_spec=_SAMPLE_API_SPEC,
        last_response={
            "http_status": 400,
            "error_code": "InvalidParameter",
            "error_message": "MsgBody missing",
        },
        model_factory=None,
    )
    assert res["source"] == "heuristic"
    assert res["mode"] == "single"
    draft = res["draft"]
    assert draft["body_json"]["To_Account"] == "alice_01"
    assert draft["body_json"]["MsgRandom"] == 12345
    assert "org_id" in draft["path_params"]
    assert any(q["key"] == "dry" and q["value"] == "0" for q in draft["query_params"])
    assert "HTTP 400" in draft["diagnosis"]
    assert any(a["target"] == "json_path" and a["property"] == "$.ActionStatus" for a in draft["assertions"])


def test_single_llm_path_strips_sensitive_headers_and_invalid_assertions():
    payload = {
        "summary": "AI 已构造草稿",
        "diagnosis": "参数格式已修正",
        "body_json": {"To_Account": "bob", "MsgRandom": 88},
        "path_params": {"org_id": "org_1"},
        "query_params": [{"key": "dry", "value": "1"}],
        "headers": [
            {"key": "Authorization", "value": "Bearer bad"},
            {"key": "X-Api-Key", "value": "secret"},
            {"key": "X-Request-Id", "value": "req-1"},
        ],
        "assertions": [
            {"target": "status", "property": "", "operator": "equals", "expected": "200"},
            {"target": "evil_target", "property": "", "operator": "equals", "expected": "x"},
        ],
    }

    def _fake_factory():
        return SimpleNamespace(
            generate=lambda _msgs: SimpleNamespace(
                content=f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```",
                token_usage=SimpleNamespace(input_tokens=120, output_tokens=60, cached_input_tokens=20),
            )
        )

    res = generate_workbench_copilot_draft(
        mode="single",
        prompt="给 bob 发消息",
        api_spec=_SAMPLE_API_SPEC,
        model_factory=_fake_factory,
    )
    assert res["source"] == "llm"
    assert res["usage"] == {"input_tokens": 120, "output_tokens": 60, "cached_input_tokens": 20}
    assert [h["key"] for h in res["draft"]["headers"]] == ["X-Request-Id"]
    assert any("敏感请求头" in w for w in res["warnings"])
    assert len(res["draft"]["assertions"]) == 1


def test_single_llm_timeout_or_invalid_json_falls_back_to_heuristic():
    def _bad_json_factory():
        return SimpleNamespace(generate=lambda _msgs: "not-valid-json-at-all")

    res_bad = generate_workbench_copilot_draft(
        mode="single",
        prompt="补全参数",
        api_spec=_SAMPLE_API_SPEC,
        model_factory=_bad_json_factory,
    )
    assert res_bad["source"] == "heuristic"
    assert any("自动切换" in w for w in res_bad["warnings"])

    def _slow_factory():
        def _gen(_msgs):
            time.sleep(2.0)
            return "{}"

        return SimpleNamespace(generate=_gen)

    res_timeout = generate_workbench_copilot_draft(
        mode="single",
        prompt="补全参数",
        api_spec=_SAMPLE_API_SPEC,
        model_factory=_slow_factory,
        timeout_seconds=1.0,
    )
    assert res_timeout["source"] == "heuristic"
    assert any("自动切换" in w for w in res_timeout["warnings"])


def test_batch_llm_drops_hallucinated_columns_and_heuristic_generates_samples():
    def _hallucinating_factory():
        raw = {
            "summary": "批量映射草稿",
            "field_mapping": {
                "To_Account": "user_account_col",
                "org_id": "non_existent_col",
                "MsgRandom": {"__const__": 99},
            },
            "extract_fields": [{"alias": f"f{i}", "path": f"$.f{i}"} for i in range(13)],
            "sample_rows": [],
        }
        return SimpleNamespace(generate=lambda _msgs: json.dumps(raw, ensure_ascii=False))

    res_llm = generate_workbench_copilot_draft(
        mode="batch",
        prompt="对齐列",
        api_spec=_SAMPLE_API_SPEC,
        batch_columns=["user_account_col"],
        model_factory=_hallucinating_factory,
    )
    assert res_llm["source"] == "llm"
    assert res_llm["draft"]["field_mapping"] == {
        "To_Account": "user_account_col",
        "MsgRandom": {"__const__": 99},
    }
    assert any("non_existent_col" in w for w in res_llm["warnings"])
    assert len(res_llm["draft"]["extract_fields"]) == 10

    res_h = generate_workbench_copilot_draft(
        mode="batch",
        prompt="生成 3 条测试样例行",
        api_spec=_SAMPLE_API_SPEC,
        batch_columns=[],
        model_factory=None,
    )
    assert res_h["source"] == "heuristic"
    assert len(res_h["draft"]["sample_rows"]) == 3
    assert "To_Account" in res_h["draft"]["field_mapping"]
    assert res_h["draft"]["extract_fields"]


def test_workbench_copilot_route_auth_scope_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "wc_audit.sqlite3"
    initialize_database(str(db_path))
    audit_store = SqliteAuditStore(str(db_path))
    monkeypatch.setattr(workbench_routes, "SqliteAuditStore", lambda: audit_store)
    monkeypatch.setattr(workbench_routes, "_create_copilot_model_factory", lambda: (None, ""))

    assert required_scope_for_request("POST", "/api/workbench/copilot/draft") == "workbench:execute"

    active_user = {
        "user": CurrentUser("viewer", frozenset({"viewer"}), claims={"iss": "iss", "tenant_id": "t1"})
    }
    app = FastAPI()
    app.include_router(workbench_routes.router)
    app.dependency_overrides[current_user] = lambda: active_user["user"]
    client = TestClient(app)

    # Non-operator denied
    assert (
        client.post(
            "/api/workbench/copilot/draft",
            json={"mode": "single", "prompt": "hi", "api_spec": _SAMPLE_API_SPEC},
        ).status_code
        == 403
    )

    active_user["user"] = CurrentUser(
        "alice", frozenset({"operator"}), claims={"iss": "iss", "tenant_id": "t1"}
    )
    resp = client.post(
        "/api/workbench/copilot/draft",
        json={
            "mode": "single",
            "prompt": "补全必填参数 To_Account=charlie",
            "service_id": "im",
            "api_id": "im_send_msg",
            "api_spec": _SAMPLE_API_SPEC,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["source"] == "heuristic"
    assert body["draft"]["body_json"]["To_Account"] == "charlie"

    rows = audit_store.list_recent(issuer="iss", tenant_id="t1", limit=10)
    assert any(r["action"] == "workbench.copilot.draft" for r in rows)
