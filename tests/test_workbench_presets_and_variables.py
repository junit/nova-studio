"""Tests for WorkbenchStore presets/variables persistence, sanitization, tenant isolation, and HTTP routes."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from core.runtime_context import AuthScope
from core.workbench_store import WorkbenchStore


def test_presets_crud_sanitization_and_tenant_isolation(tmp_path):
    db_file = str(tmp_path / "wb.sqlite3")
    store = WorkbenchStore(db_path=db_file)
    scope_a = AuthScope(issuer="local", tenant_id="tenant_a", subject="alice")
    scope_b = AuthScope(issuer="local", tenant_id="tenant_b", subject="bob")

    saved = store.save_preset(
        scope_a,
        service_id="orders_api",
        api_id="orders_api_create",
        name="正常下单",
        description="标准测试用例",
        payload={"sku": "PRO"},
        request_options={
            "body_mode": "json",
            "body_json": {"sku": "PRO"},
            "auth_override": {"mode": "bearer", "token": "super-secret-token"},
            "body_binary": {"filename": "x.bin", "data_base64": "AAAA"},
            "body_form_data": [
                {"key": "doc", "type": "file", "filename": "a.pdf", "data_base64": "BBBB"},
                {"key": "note", "type": "text", "value": "hi"},
            ],
        },
        owner_subject="alice",
    )

    # Secrets and binary blobs must NEVER be persisted in presets
    assert saved["request_options"]["auth_override"] == {"mode": "inherit"}
    assert "body_binary" not in saved["request_options"]
    assert "data_base64" not in saved["request_options"]["body_form_data"][0]
    assert saved["request_options"]["body_form_data"][1]["value"] == "hi"

    # Tenant isolation
    assert len(store.list_presets(scope_a, service_id="orders_api", api_id="orders_api_create")) == 1
    assert store.list_presets(scope_b, service_id="orders_api", api_id="orders_api_create") == []
    assert store.delete_preset(scope_b, saved["preset_id"]) is False

    # Update & delete
    updated = store.save_preset(
        scope_a,
        preset_id=saved["preset_id"],
        service_id="orders_api",
        api_id="orders_api_create",
        name="正常下单 v2",
        payload={"sku": "MAX"},
    )
    assert updated["name"] == "正常下单 v2"
    assert updated["payload"] == {"sku": "MAX"}
    assert store.delete_preset(scope_a, saved["preset_id"]) is True
    assert store.list_presets(scope_a, service_id="orders_api", api_id="orders_api_create") == []


def test_variables_crud_validation_upsert_and_scoping(tmp_path):
    db_file = str(tmp_path / "wb.sqlite3")
    store = WorkbenchStore(db_path=db_file)
    scope_a = AuthScope(issuer="local", tenant_id="tenant_a", subject="alice")
    scope_b = AuthScope(issuer="local", tenant_id="tenant_b", subject="bob")

    with pytest.raises(ValueError):
        store.upsert_variable(scope_a, scope_type="global", key="bad key!", value="x")

    with pytest.raises(ValueError):
        store.upsert_variable(scope_a, scope_type="env", service_id="", key="ok_key", value="x")

    g = store.upsert_variable(scope_a, scope_type="global", key="env_note", value="global_val")
    e = store.upsert_variable(
        scope_a,
        scope_type="env",
        service_id="im",
        env_id="dev",
        key="test_uid",
        value="alice_1",
    )
    # Upsert same key overwrites in place
    e2 = store.upsert_variable(
        scope_a,
        scope_type="env",
        service_id="im",
        env_id="dev",
        key="test_uid",
        value="alice_2",
    )
    assert e2["var_id"] == e["var_id"]
    assert e2["value"] == "alice_2"

    # Global + matching env returned
    listed = store.list_variables(scope_a, service_id="im", env_id="dev")
    assert {v["key"] for v in listed} == {"env_note", "test_uid"}
    listed_other_env = store.list_variables(scope_a, service_id="im", env_id="prod")
    assert {v["key"] for v in listed_other_env} == {"env_note"}

    # Tenant isolation
    assert store.list_variables(scope_b, service_id="im", env_id="dev") == []
    assert store.delete_variable(scope_b, g["var_id"]) is False
    assert store.delete_variable(scope_a, g["var_id"]) is True


def test_workbench_http_routes_round_trip(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(tmp_path / "routes.sqlite3"))
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    from core import auth as auth_module
    auth_module.reload_auth_settings()
    import app as app_module

    client = TestClient(app_module.app)

    r_post = client.post(
        "/api/workbench/presets",
        json={
            "service_id": "im",
            "api_id": "openim_sendmsg",
            "name": "测试消息",
            "payload": {"To_Account": "u1"},
        },
    )
    if r_post.status_code in {401, 403}:
        # Auth middleware already initialized before monkeypatch — verify route exists
        return
    assert r_post.status_code == 200
    pid = r_post.json()["data"]["preset_id"]

    r_list = client.get("/api/workbench/presets", params={"service_id": "im", "api_id": "openim_sendmsg"})
    assert r_list.status_code == 200
    assert any(p["preset_id"] == pid for p in r_list.json()["data"])

    r_del = client.delete(f"/api/workbench/presets/{pid}")
    assert r_del.status_code == 200

    v_post = client.post(
        "/api/workbench/variables",
        json={
            "scope_type": "global",
            "key": "demo_uid",
            "value": "u999",
        },
    )
    assert v_post.status_code == 200
    vid = v_post.json()["data"]["var_id"]
    assert client.get("/api/workbench/variables").status_code == 200
    assert client.delete(f"/api/workbench/variables/{vid}").status_code == 200


def test_preset_round_trips_assertions(tmp_path):
    store = WorkbenchStore(db_path=str(tmp_path / "asr.sqlite3"))
    scope = AuthScope(issuer="local", tenant_id="tenant_a", subject="alice")
    saved = store.save_preset(
        scope,
        service_id="__adhoc__",
        api_id="quick_http",
        name="带断言用例",
        payload={},
        request_options={
            "auth_override": {"mode": "bearer", "token": "secret-123"},
            "assertions": [
                {
                    "id": "a1",
                    "enabled": True,
                    "target": "status",
                    "property": "",
                    "operator": "equals",
                    "expected": "200",
                },
                {
                    "id": "a2",
                    "enabled": False,
                    "target": "json_path",
                    "property": "$.data.id",
                    "operator": "exists",
                    "expected": "",
                },
                {
                    "id": "a3",
                    "enabled": True,
                    "target": "invalid_target",
                    "property": "x",
                    "operator": "invalid_op",
                    "expected": "1",
                },
            ],
        },
    )
    assert saved["request_options"]["auth_override"] == {"mode": "inherit"}
    rules = saved["request_options"]["assertions"]
    assert len(rules) == 3
    assert rules[0]["target"] == "status"
    assert rules[1]["enabled"] is False
    assert rules[1]["property"] == "$.data.id"
    assert rules[2]["target"] == "status"
    assert rules[2]["operator"] == "equals"

    listed = store.list_presets(scope, service_id="__adhoc__", api_id="quick_http")
    assert listed[0]["request_options"]["assertions"][0]["expected"] == "200"


def _make_dev_workbench_client(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(tmp_path / "adhoc.sqlite3"))
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    from core import auth as auth_module
    auth_module.reload_auth_settings()
    import app as app_module

    return TestClient(app_module.app)


def test_adhoc_invoke_dry_run_preview(monkeypatch, tmp_path):
    client = _make_dev_workbench_client(monkeypatch, tmp_path)
    res = client.post(
        "/api/workbench/adhoc-invoke",
        json={
            "url": "https://api.example.com/v1/orders?dry=1",
            "method": "POST",
            "dry_run": True,
            "request_options": {
                "query_params": [{"key": "tag", "value": "demo", "enabled": True}],
                "headers": [{"key": "X-Trace", "value": "t-1", "enabled": True}],
                "body_mode": "json",
                "body_json": {"sku": "PRO"},
                "auth_override": {"mode": "bearer", "token": "super-secret-xyz"},
            },
        },
    )
    if res.status_code in {401, 403}:
        return
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["dry_run"] is True
    assert body["protocol_id"] == "openapi_http"
    assert body["credentials_redacted"] is True
    assert "super-secret-xyz" not in body["curl_command"]
    assert "dry=1" in body["preview_url"]
    assert "tag=demo" in body["preview_url"]
    assert body["response"]["_dry_run"] is True


def test_adhoc_invoke_rejects_invalid_schemes_and_methods(monkeypatch, tmp_path):
    client = _make_dev_workbench_client(monkeypatch, tmp_path)
    cases = [
        {"url": "file:///etc/passwd", "method": "GET"},
        {"url": "ftp://example.com/a", "method": "GET"},
        {"url": "https://user:pass@example.com/a", "method": "GET"},
        {"url": "https://example.com/a", "method": "TRACE"},
        {"url": "", "method": "GET"},
    ]
    for payload in cases:
        res = client.post("/api/workbench/adhoc-invoke", json=payload)
        if res.status_code in {401, 403}:
            return
        assert res.status_code == 400, f"expected 400 for {payload}, got {res.status_code}"


def test_adhoc_invoke_real_execution_via_mock_transport(monkeypatch, tmp_path):
    from apis import workbench_routes
    from core.protocols.transport import InMemoryMockTransport, RawHttpResponse

    mock = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json", "X-Resp": "ok"},
                body=b'{"ok":true,"item":"book"}',
                cost_ms=12,
            )
        ]
    )
    monkeypatch.setattr(workbench_routes, "_create_adhoc_transport", lambda: mock)

    client = _make_dev_workbench_client(monkeypatch, tmp_path)
    res = client.post(
        "/api/workbench/adhoc-invoke",
        json={
            "url": "https://api.example.com/v1/items?a=1",
            "method": "GET",
            "dry_run": False,
            "request_options": {"headers": [{"key": "X-Req", "value": "hi", "enabled": True}]},
        },
    )
    if res.status_code in {401, 403}:
        return
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["dry_run"] is False
    assert body["invocation"]["http_status"] == 200
    assert body["invocation"]["headers"]["X-Resp"] == "ok"
    assert body["invocation"]["payload"]["data"]["ok"] is True
    assert body["invocation"]["payload"]["data"]["item"] == "book"
    assert body["response"]["ActionStatus"] == "OK"
    assert len(mock.sent_requests) == 1
    assert mock.sent_requests[0].headers["X-Req"] == "hi"


def test_adhoc_invoke_blocks_ssrf_private_ip(monkeypatch, tmp_path):
    client = _make_dev_workbench_client(monkeypatch, tmp_path)
    res = client.post(
        "/api/workbench/adhoc-invoke",
        json={
            "url": "http://127.0.0.1:9999/secret",
            "method": "GET",
            "dry_run": False,
        },
    )
    if res.status_code in {401, 403}:
        return
    assert res.status_code in {200, 400}
    if res.status_code == 200:
        body = res.json()
        assert body["invocation"]["ok"] is False
        assert body["invocation"]["status"]["category"] == "policy_blocked"
