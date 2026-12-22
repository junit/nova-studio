# -*- coding: utf-8 -*-
"""Tests for the universal multi-protocol batch calling refactor."""

from __future__ import annotations

import csv
import io
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apis.base import Field
from core.batch_presets import get_api_batch_guidance
from core.batch_protocol import (
    extract_response_fields,
    generate_dynamic_csv_template,
    merge_row_into_request,
    preflight_batch_items,
    sanitize_base_request_options,
)
import core.task_runner as tr
from core.task_runner import BatchTask, TaskRunner, batch_request_fingerprint


class _FakeOpenApiMeta:
    def __init__(self, *, method: str = "POST", service_type: str = "orders_oa", protocol: str = "openapi_http"):
        self.api_id = "update_order"
        self.name = "Update Order"
        self.service_type = service_type
        self.service_name = service_type
        self.protocol = protocol
        self.command = "/orders/{order_id}"
        self.action = "update_order"
        self.http_method = method
        self.path_template = "/orders/{order_id}"
        self.doc_id = 0
        self.param_locations = {
            "order_id": "path",
            "region": "query",
            "X-Trace-Id": "header",
            "status": "body",
            "amount": "body",
        }
        self.fields = [
            Field(name="order_id", label="Order ID", type="string", required=True, location="path"),
            Field(name="region", label="Region", type="string", required=True, location="query", enum=["cn-hz", "us-east"]),
            Field(name="X-Trace-Id", label="Trace ID", type="string", required=False, location="header"),
            Field(name="status", label="Status", type="string", required=True, location="body"),
            Field(name="amount", label="Amount", type="integer", required=False, location="body"),
            Field(name="server_only", label="Server Only", type="string", required=True, location="body", read_only=True),
        ]

    def build_payload(self, row: dict) -> dict:
        return dict(row)


class _FakeLegacyImMeta:
    def __init__(self):
        self.api_id = "fake_im_send"
        self.name = "Fake IM Send"
        self.service_type = "im"
        self.service_name = "openim"
        self.protocol = ""
        self.command = "sendmsg"
        self.action = "sendmsg"
        self.http_method = "POST"
        self.doc_id = 0
        self.fields = [
            Field(name="to_account", label="To Account", type="string", required=True, aliases=["To_Account"]),
            Field(name="msg_body", label="Message", type="string", required=True),
        ]

    def build_payload(self, row: dict) -> dict:
        out = {}
        if row.get("to_account") or row.get("To_Account"):
            out["To_Account"] = row.get("to_account") or row.get("To_Account")
        if row.get("msg_body"):
            out["MsgBody"] = [{"MsgType": "TIMTextElem", "MsgContent": {"Text": row["msg_body"]}}]
        return out


class _FakeAcs3Meta:
    def __init__(self, method: str = "POST"):
        self.api_id = "ecs_DescribeInstances"
        self.name = "Describe Instances"
        self.service_type = "aliyun_ecs"
        self.service_name = "ecs"
        self.protocol = "aliyun_acs3"
        self.command = "DescribeInstances"
        self.action = "DescribeInstances"
        self.http_method = method
        self.doc_id = 0
        self.param_locations = {"RegionId": "query"}
        self.fields = [
            Field(name="RegionId", label="RegionId", type="string", required=True, location="query"),
        ]

    def build_payload(self, row: dict) -> dict:
        return dict(row)


class _FakeCustomRpcMeta:
    def __init__(self):
        self.api_id = "rpc_echo"
        self.name = "RPC Echo"
        self.service_type = "internal_rpc"
        self.service_name = "internal_rpc"
        self.protocol = "custom_http_rpc"
        self.command = "echo"
        self.action = "echo"
        self.http_method = "POST"
        self.doc_id = 0
        self.fields = [
            Field(name="message", label="Message", type="string", required=True, location="body"),
        ]

    def build_payload(self, row: dict) -> dict:
        return dict(row)


def test_sanitize_base_request_options_strips_secrets():
    dirty = {
        "auth_override": {"type": "bearer", "token": "super-secret"},
        "headers": [
            {"key": "Authorization", "value": "Bearer secret", "enabled": True},
            {"key": "Cookie", "value": "sid=abc", "enabled": True},
            {"key": "Proxy-Authorization", "value": "Basic x", "enabled": True},
            {"key": "X-Api-Key", "value": "k1", "enabled": True},
            {"key": "X-Amz-Security-Token", "value": "tok", "enabled": True},
            {"key": "X-TC-Token", "value": "tc", "enabled": True},
            {"key": "X-Custom-Tenant", "value": "{{tenant}}", "enabled": True},
        ],
        "query_params": [{"key": "dry", "value": "true", "enabled": True}],
        "body_json": {"source": "workbench"},
    }
    cleaned = sanitize_base_request_options(dirty)
    assert cleaned is not None
    assert "auth_override" not in cleaned
    header_keys = [h["key"] for h in cleaned["headers"]]
    assert header_keys == ["X-Custom-Tenant"]
    assert cleaned["query_params"] == [{"key": "dry", "value": "true", "enabled": True}]
    assert cleaned["body_json"] == {"source": "workbench"}

    # Dict-style headers too
    cleaned_dict = sanitize_base_request_options(
        {"headers": {"authorization": "Bearer x", "X-Env": "prod"}}
    )
    assert cleaned_dict == {"headers": {"X-Env": "prod"}}


def test_merge_row_into_request_openapi_mapping_interpolation_and_validation():
    meta = _FakeOpenApiMeta()
    payload, opts, errors = merge_row_into_request(
        meta,
        {"oid": "ORD-1", "trace": "t-9", "amt": "42", "tenant_col": "acme"},
        base_request_options={
            "auth_override": {"token": "should-drop"},
            "headers": [
                {"key": "Authorization", "value": "Bearer drop", "enabled": True},
                {"key": "X-Tenant", "value": "{{tenant_col}}", "enabled": True},
            ],
            "body_json": {"meta": {"operator": "bot", "order_ref": "{{oid}}"}},
        },
        field_mapping={
            "order_id": "oid",
            "region": {"__const__": "cn-hz"},
            "X-Trace-Id": "trace",
            "status": {"__const__": "paid"},
            "amount": "amt",
        },
    )
    assert errors == []
    assert opts is not None
    assert "auth_override" not in opts
    assert opts["path_params"] == {"order_id": "ORD-1"}
    assert opts["query_params"] == {"region": "cn-hz"}
    headers_map = {h["key"]: h["value"] for h in opts["headers"]}
    assert headers_map == {"X-Tenant": "acme", "X-Trace-Id": "t-9"}
    assert opts["body_json"]["status"] == "paid"
    assert opts["body_json"]["amount"] == 42
    assert opts["body_json"]["meta"] == {"operator": "bot", "order_ref": "ORD-1"}
    assert payload == opts["body_json"]

    # Missing required params across path / query / body
    _, _, missing_errors = merge_row_into_request(meta, {"amount": "10"})
    assert any("order_id" in e for e in missing_errors)
    assert any("region" in e for e in missing_errors)
    assert any("status" in e for e in missing_errors)
    assert not any("server_only" in e for e in missing_errors)


def test_merge_row_into_request_legacy_im_and_acs3_and_rpc():
    im_meta = _FakeLegacyImMeta()
    payload, _, errors = merge_row_into_request(
        im_meta,
        {"to_account": "u_01", "msg_body": "hello"},
        base_request_options={"body_json": {"SyncOtherMachine": 2, "MsgLifeTime": 60}},
    )
    assert errors == []
    assert payload["SyncOtherMachine"] == 2
    assert payload["MsgLifeTime"] == 60
    assert payload["To_Account"] == "u_01"

    acs3_meta = _FakeAcs3Meta()
    _, acs_opts, acs_err = merge_row_into_request(acs3_meta, {"RegionId": "cn-hangzhou"})
    assert acs_err == []
    assert acs_opts["query_params"] == {"RegionId": "cn-hangzhou"}

    rpc_meta = _FakeCustomRpcMeta()
    rpc_payload, rpc_opts, rpc_err = merge_row_into_request(rpc_meta, {"message": "ping"})
    assert rpc_err == []
    assert rpc_payload == {"message": "ping"}
    assert rpc_opts["body_json"] == {"message": "ping"}


def test_extract_response_fields_dot_bracket_limit_and_truncate():
    resp = {
        "Response": {"RequestId": "req-123"},
        "data": {
            "items": [{"id": "a1", "long": "x" * 400}, {"id": "b2"}],
        },
    }
    rules = [
        {"alias": "req_id", "path": "$.Response.RequestId"},
        {"alias": "first_id", "path": "$.data.items.0.id"},
        {"alias": "second_id", "path": "data.items[1].id"},
        {"alias": "missing", "path": "$.nope.field"},
        {"alias": "long_val", "path": "$.data.items[0].long"},
    ] + [{"alias": f"extra_{i}", "path": "$.Response.RequestId"} for i in range(10)]
    extracted = extract_response_fields(resp, rules)
    assert len(extracted) == 10
    assert extracted["_ext_req_id"] == "req-123"
    assert extracted["_ext_first_id"] == "a1"
    assert extracted["_ext_second_id"] == "b2"
    assert extracted["_ext_missing"] == ""
    assert len(extracted["_ext_long_val"]) == 256


def test_generate_dynamic_csv_template_bom_and_required_first():
    meta = _FakeOpenApiMeta()
    filename, content = generate_dynamic_csv_template(meta)
    assert filename.endswith("_template.csv")
    assert content.startswith("\ufeff")
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
    assert reader.fieldnames is not None
    # Required non-read_only fields come first
    assert reader.fieldnames[:3] == ["order_id", "region", "status"]
    assert "server_only" not in reader.fieldnames
    rows = list(reader)
    assert len(rows) == 2
    assert rows[0]["region"] == "cn-hz"
    assert rows[1]["region"] == "us-east"


def test_preflight_batch_items_with_redacted_preview():
    meta = _FakeOpenApiMeta()

    class _StubClient:
        def generate_preview(self, api_meta, payload, *, request_options=None, redact_secrets=None):
            assert redact_secrets is True
            return {
                "protocol": "openapi_http",
                "method": "POST",
                "preview_url": "https://api.example.com/orders/ORD-1?region=cn-hz",
                "curl_command": "curl -X POST https://api.example.com/orders/ORD-1",
                "headers": {"Authorization": "<redacted>"},
                "payload": payload,
            }

    res = preflight_batch_items(
        meta,
        [
            {"order_id": "", "region": "", "status": ""},
            {"order_id": "ORD-1", "region": "cn-hz", "status": "paid"},
        ],
        client=_StubClient(),
    )
    assert res["total"] == 2
    assert res["valid_count"] == 1
    assert res["invalid_count"] == 1
    assert res["issues"][0]["row_index"] == 1
    assert res["first_preview"]["headers"]["Authorization"] == "<redacted>"
    assert res["protocol_id"] == "openapi_http"


def test_fingerprint_and_bundle_backward_compatibility():
    items = [{"to_account": "u1"}]
    fp_legacy = batch_request_fingerprint("c2c_send_msg", items, 0.05, False, False)
    fp_default_new = batch_request_fingerprint(
        "c2c_send_msg",
        items,
        0.05,
        False,
        False,
        service_id=None,
        environment_id=None,
        base_request_options=None,
        field_mapping=None,
        concurrency=1,
        extract_fields=None,
    )
    assert fp_legacy == fp_default_new

    fp_with_service = batch_request_fingerprint(
        "c2c_send_msg", items, 0.05, False, False, service_id="orders_oa"
    )
    assert fp_with_service != fp_legacy

    # Plain JSON list when options empty
    serialized_plain = TaskRunner._serialize_task_bundle(items, {})
    assert json.loads(serialized_plain) == items
    decoded_items, decoded_opts = TaskRunner._decode_task_bundle(serialized_plain)
    assert decoded_items == items
    assert decoded_opts == {}

    # Envelope v2 with secret stripping
    serialized_v2 = TaskRunner._serialize_task_bundle(
        items,
        {
            "service_id": "orders_oa",
            "base_request_options": {"auth_override": {"token": "secret"}, "body_json": {"a": 1}},
            "concurrency": 3,
            "extract_fields": [{"alias": "id", "path": "$.data.id"}],
        },
    )
    raw_v2 = json.loads(serialized_v2)
    assert raw_v2["_v"] == 2
    assert "auth_override" not in raw_v2["options"]["base_request_options"]
    d_items, d_opts = TaskRunner._decode_task_bundle(serialized_v2)
    assert d_items == items
    assert d_opts["concurrency"] == 3


def test_guidance_scoped_and_delete_high_risk(monkeypatch):
    del_meta = _FakeOpenApiMeta(method="DELETE")
    monkeypatch.setattr(
        "core.registry.registry.get_api",
        lambda api_id, service_type=None: del_meta if service_type == "orders_oa" else None,
    )
    g = get_api_batch_guidance("update_order", service_id="orders_oa")
    assert g["risk_level"] == "HIGH_RISK"
    assert g["max_concurrency"] == 1
    assert g["http_method"] == "DELETE"
    assert g["protocol_id"] == "openapi_http"
    assert "order_id" in g["required_fields"]


def test_task_runner_concurrent_execution_and_dry_run_validation(monkeypatch, tmp_path):
    meta = _FakeOpenApiMeta(method="POST")
    monkeypatch.setattr(tr, "RESULTS_DIR", str(tmp_path / "results"))
    monkeypatch.setattr(
        tr.registry,
        "get_api",
        lambda api_id, service_type=None: meta,
    )
    monkeypatch.setattr(tr, "append_task_result", lambda task_id, item: None)
    monkeypatch.setattr(tr, "save_history_item", lambda record: None)

    active = 0
    max_active = 0
    lock = threading.Lock()

    class _MockClient:
        def __init__(self, config=None):
            self.execution_context = None

        def invoke_api(self, api_meta, payload, timeout=15, *, request_options=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            oid = (request_options or {}).get("path_params", {}).get("order_id", "")
            return {
                "ActionStatus": "OK",
                "ErrorCode": 0,
                "ErrorInfo": "",
                "HttpStatus": 200,
                "_protocol": "openapi_http",
                "_cost_ms": 30,
                "Response": {"RequestId": f"req-{oid}"},
            }

    monkeypatch.setattr(tr, "UniversalCloudClient", _MockClient)

    runner = TaskRunner()
    rows = [
        {"order_id": f"ORD-{i}", "region": "cn-hz", "status": "paid"}
        for i in range(6)
    ]
    task = BatchTask(
        task_id="conc-test",
        api_id="update_order",
        items=rows,
        delay_sec=0.0,
        dry_run=False,
        persistent=False,
        service_id="orders_oa",
        concurrency=3,
        extract_fields=[{"alias": "req_id", "path": "$.Response.RequestId"}],
    )
    runner._worker(task)
    assert task.status == "COMPLETED"
    assert task.success == 6
    assert task.failed == 0
    assert max_active >= 2
    assert all(r["_http_status"] == 200 for r in task.results)
    assert all(r["_protocol"] == "openapi_http" for r in task.results)
    assert all(r["_ext_req_id"].startswith("req-ORD-") for r in task.results)

    # Dry-run catches missing required parameters
    dry_task = BatchTask(
        task_id="dry-test",
        api_id="update_order",
        items=[
            {"order_id": "ORD-OK", "region": "cn-hz", "status": "paid"},
            {"order_id": "", "region": "cn-hz", "status": ""},
        ],
        delay_sec=0.0,
        dry_run=True,
        persistent=False,
        service_id="orders_oa",
        concurrency=1,
    )
    runner._worker(dry_task)
    assert dry_task.success == 1
    assert dry_task.failed == 1
    assert any(r["_err_code"] == -422 for r in dry_task.results)

    # High-risk DELETE API with concurrency=5 must be forced strictly serial
    del_meta = _FakeOpenApiMeta(method="DELETE")
    monkeypatch.setattr(
        tr.registry,
        "get_api",
        lambda api_id, service_type=None: del_meta,
    )
    active = 0
    max_active = 0
    del_task = BatchTask(
        task_id="del-serial-test",
        api_id="update_order",
        items=rows[:4],
        delay_sec=0.0,
        dry_run=False,
        persistent=False,
        service_id="orders_oa",
        concurrency=5,
    )
    runner._worker(del_task)
    assert del_task.status == "COMPLETED"
    assert del_task.success == 4
    assert max_active == 1


def test_batch_routes_template_guidance_and_preflight(monkeypatch):
    import app as app_mod

    meta = _FakeOpenApiMeta(method="POST")
    monkeypatch.setattr(
        app_mod.registry,
        "get_api",
        lambda api_id, service_type=None: meta if api_id == "update_order" else None,
    )
    app_mod.app.dependency_overrides[app_mod.require_operator] = lambda: None
    app_mod.app.dependency_overrides[app_mod.current_user] = lambda: SimpleNamespace(
        subject="tester", issuer="local", tenant_id="t1"
    )
    try:
        client = TestClient(app_mod.app)
        g_res = client.get("/api/batch/guidance/update_order?service_id=orders_oa")
        assert g_res.status_code == 200
        assert g_res.json()["data"]["protocol_id"] == "openapi_http"

        t_res = client.get("/api/batch/template/orders_oa/update_order")
        assert t_res.status_code == 200
        assert "text/csv" in t_res.headers["content-type"]
        assert t_res.content.startswith(b"\xef\xbb\xbf")

        p_res = client.post(
            "/api/batch/preflight",
            json={
                "api_id": "update_order",
                "service_id": "orders_oa",
                "items": [{"order_id": "ORD-1", "region": "cn-hz", "status": "paid"}],
            },
        )
        assert p_res.status_code == 200
        assert p_res.json()["data"]["valid_count"] == 1
    finally:
        app_mod.app.dependency_overrides.clear()


def test_extract_response_fields_unwraps_openapi_response_envelope():
    wrapped = {
        "ActionStatus": "OK",
        "HttpStatus": 200,
        "Response": {"data": {"id": "ord-77", "items": [{"name": "alpha"}]}, "RequestId": "req-9"},
    }
    ext = extract_response_fields(
        wrapped,
        [
            {"alias": "order_id", "path": "$.data.id"},
            {"alias": "req_id", "path": "$.Response.RequestId"},
            {"alias": "item_name", "path": "data.items[0].name"},
        ],
    )
    assert ext["_ext_order_id"] == "ord-77"
    assert ext["_ext_req_id"] == "req-9"
    assert ext["_ext_item_name"] == "alpha"


def test_sanitize_drops_cookies_acs_headers_and_sensitive_query_params():
    dirty = {
        "auth_override": {"mode": "bearer", "token": "t"},
        "cookies": [{"key": "sid", "value": "secret", "enabled": True}],
        "headers": [
            {"key": "X-ACS-Security-Token", "value": "sts", "enabled": True},
            {"key": "X-Signature", "value": "sig", "enabled": True},
            {"key": "X-Tenant", "value": "acme", "enabled": True},
        ],
        "query_params": [
            {"key": "api_key", "value": "k1", "enabled": True},
            {"key": "access_token", "value": "t2", "enabled": True},
            {"key": "region", "value": "cn-hz", "enabled": True},
        ],
    }
    cleaned = sanitize_base_request_options(dirty)
    assert cleaned is not None
    assert "auth_override" not in cleaned
    assert "cookies" not in cleaned
    assert [h["key"] for h in cleaned["headers"]] == ["X-Tenant"]
    assert [q["key"] for q in cleaned["query_params"]] == ["region"]


def test_merge_row_supports_urlencoded_and_env_default_params():
    meta = _FakeOpenApiMeta()
    meta.request_body_mode = "urlencoded"
    payload, opts, errors = merge_row_into_request(
        meta,
        {"order_id": "ORD-2", "status": "shipped"},
        base_request_options={"body_mode": "urlencoded"},
        default_params={"region": "cn-hz"},
    )
    assert errors == []
    assert opts is not None
    assert opts["body_mode"] == "urlencoded"
    assert opts["body_form_fields"] == [
        {"key": "status", "value": "shipped", "type": "text", "enabled": True}
    ]
    assert payload == {"status": "shipped"}


def test_is_high_risk_api_handles_delete_and_respects_explicit_opt_out():
    from core.agent.risk import is_high_risk_api

    del_meta = _FakeOpenApiMeta(method="DELETE")
    del_meta.api_id = "remove_temp"
    del_meta.command = "/temp/{id}"
    assert is_high_risk_api("remove_temp", del_meta) is True

    safe_del = _FakeOpenApiMeta(method="DELETE")
    safe_del.api_id = "clear_local_preview_cache"
    safe_del.command = "/cache/{id}"
    safe_del.is_destructive = False
    safe_del.risk_level = "safe"
    assert is_high_risk_api("clear_local_preview_cache", safe_del) is False


def test_routes_strict_service_lookup_json_template_and_preflight_env_validation(monkeypatch):
    import app as app_mod

    meta = _FakeOpenApiMeta(method="POST")
    monkeypatch.setattr(
        app_mod.registry,
        "get_api",
        lambda api_id, service_type=None: meta if (api_id == "update_order" and service_type == "orders_oa") else None,
    )
    app_mod.app.dependency_overrides[app_mod.require_operator] = lambda: None
    app_mod.app.dependency_overrides[app_mod.current_user] = lambda: SimpleNamespace(
        subject="tester", issuer="local", tenant_id="t1"
    )
    try:
        client = TestClient(app_mod.app)
        # Strict service_id must NOT fall back to another service
        miss_res = client.get("/api/batch/template/other_svc/update_order")
        assert miss_res.status_code == 404

        # JSON sample format for 1-click UI population
        json_res = client.get("/api/batch/template/orders_oa/update_order?format=json")
        assert json_res.status_code == 200
        body = json_res.json()
        assert body["status"] == "success"
        assert len(body["rows"]) == 2
        assert body["columns"][:3] == ["order_id", "region", "status"]

        # Invalid explicit environment_id in preflight must return 400 (no silent fallback)
        bad_env_res = client.post(
            "/api/batch/preflight",
            json={
                "api_id": "update_order",
                "service_id": "orders_oa",
                "environment_id": "non-existent-env-xyz",
                "items": [{"order_id": "ORD-1", "region": "cn-hz", "status": "paid"}],
            },
        )
        assert bad_env_res.status_code == 400
    finally:
        app_mod.app.dependency_overrides.clear()


def test_history_detail_includes_protocol_and_environment_metadata(monkeypatch):
    import app as app_mod

    monkeypatch.setattr(
        app_mod.task_runner,
        "get_task_record",
        lambda tid: {
            "task_id": tid,
            "api_id": "update_order",
            "owner_subject": "tester",
            "issuer": "local",
            "tenant_id": "t1",
            "status": "COMPLETED",
            "total": 1,
            "success_count": 1,
            "failed_count": 0,
            "environment_id": "prod-eu",
            "created_at": 1700000000.0,
            "started_at": 1700000000.0,
            "finished_at": 1700000002.0,
            "result_location": None,
        },
    )
    monkeypatch.setattr(
        app_mod,
        "task_result_consistency",
        lambda tid: {"indexed_count": 0, "file_exists": False, "consistent": True},
    )
    meta = _FakeOpenApiMeta(method="POST")
    monkeypatch.setattr(
        tr.registry,
        "get_api",
        lambda api_id, service_type=None: meta if api_id == "update_order" else None,
    )
    app_mod.app.dependency_overrides[app_mod.require_batch_task] = lambda: None
    try:
        client = TestClient(app_mod.app)
        res = client.get("/api/history/t-meta-1")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["environment_id"] == "prod-eu"
        assert data["service_type"] == "orders_oa"
        assert data["protocol_id"] == "openapi_http"
        assert data["duration_sec"] == 2.0
    finally:
        app_mod.app.dependency_overrides.clear()


def test_task_runner_sliding_window_progress_monotonic(monkeypatch, tmp_path):
    meta = _FakeOpenApiMeta(method="POST")
    monkeypatch.setattr(tr, "RESULTS_DIR", str(tmp_path / "results"))
    monkeypatch.setattr(tr.registry, "get_api", lambda api_id, service_type=None: meta)
    monkeypatch.setattr(tr, "append_task_result", lambda task_id, item: None)
    monkeypatch.setattr(tr, "save_history_item", lambda record: None)

    class _JitterClient:
        def __init__(self, config=None):
            self.execution_context = None

        def invoke_api(self, api_meta, payload, timeout=15, *, request_options=None):
            time.sleep(0.01)
            return {
                "ActionStatus": "OK",
                "ErrorCode": 0,
                "HttpStatus": 200,
                "_protocol": "openapi_http",
                "_cost_ms": 10,
                "Response": {"data": {"id": "ok"}},
            }

    monkeypatch.setattr(tr, "UniversalCloudClient", _JitterClient)
    runner = TaskRunner()
    rows = [{"order_id": f"ORD-{i}", "region": "cn-hz", "status": "paid"} for i in range(12)]
    task = BatchTask(
        task_id="win-test",
        api_id="update_order",
        items=rows,
        delay_sec=0.0,
        dry_run=False,
        persistent=False,
        service_id="orders_oa",
        concurrency=3,
        extract_fields=[{"alias": "oid", "path": "$.data.id"}],
    )
    seen_progress: list[int] = []
    q, _ = task.register_subscriber()
    runner._worker(task)
    while not q.empty():
        evt = q.get_nowait()
        if evt.get("type") == "progress":
            seen_progress.append(int(evt["data"]["current"]))
    assert task.status == "COMPLETED"
    assert task.success == 12
    assert seen_progress == list(range(1, 13))
    assert all(r["_ext_oid"] == "ok" for r in task.results)
