"""Backend tests for OpenAPI workbench invoke contract and OpenAPI doc formatting."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

from fastapi.testclient import TestClient

from core import auth
from core import config as config_module
from core.openapi_store import reset_openapi_schema_cache

_WORKBENCH_OPENAPI_SPEC = json.dumps(
    {
        "openapi": "3.0.3",
        "info": {"title": "库存服务", "version": "1.2.0"},
        "servers": [{"url": "https://inventory.internal.example.com/v1"}],
        "paths": {
            "/items/{itemId}": {
                "get": {
                    "operationId": "getItem",
                    "summary": "查询库存条目",
                    "parameters": [
                        {
                            "name": "itemId",
                            "in": "path",
                            "required": True,
                            "description": "条目 ID",
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "expand",
                            "in": "query",
                            "required": False,
                            "description": "关联扩展字段",
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "X-Trace-Id",
                            "in": "header",
                            "required": False,
                            "description": "链路追踪标识",
                            "schema": {"type": "string"},
                        },
                    ],
                }
            },
            "/items": {
                "post": {
                    "operationId": "createItem",
                    "summary": "新增库存条目",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["sku"],
                                    "properties": {
                                        "sku": {"type": "string", "description": "SKU 编码"},
                                        "qty": {"type": "integer", "description": "数量"},
                                    },
                                }
                            }
                        },
                    },
                }
            },
        },
    }
)


def _setup_test_env(monkeypatch, tmp_path: Path) -> None:
    db_file = tmp_path / "workbench.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_ENV_STORE", "vault")
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "legacy_config.json"))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"w" * 32).decode("ascii"),
    )
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    auth.reload_auth_settings()
    reset_openapi_schema_cache()


def test_openapi_workbench_docs_and_invoke_contract(tmp_path, monkeypatch):
    _setup_test_env(monkeypatch, tmp_path)
    seen_requests: list[dict[str, str]] = []

    class _MockInventoryHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            seen_requests.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "trace": self.headers.get("X-Trace-Id", ""),
                    "auth": self.headers.get("Authorization", ""),
                }
            )
            if "/items/missing" in self.path:
                body = json.dumps({"message": "Item not found"}).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Mock-Source", "inventory")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = json.dumps({"id": "sku-100", "stock": 42}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Mock-Source", "inventory")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length).decode("utf-8") if length else "{}"
            seen_requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "body": raw_body,
                    "auth": self.headers.get("Authorization", ""),
                }
            )
            body = json.dumps({"created": True, "payload": json.loads(raw_body)}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Created-Id", "item-999")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockInventoryHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("NOVA_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")

    try:
        import app as app_module

        with TestClient(app_module.app) as client:
            create_res = client.post(
                "/api/openapi/services",
                json={
                    "service_id": "inv_oa",
                    "name": "库存服务",
                    "base_url": f"http://127.0.0.1:{port}/api",
                    "spec_content": _WORKBENCH_OPENAPI_SPEC,
                    "auth_type": "bearer",
                    "auth_secrets": {"token": "inv-secret-bearer-token-xyz"},
                },
            )
            assert create_res.status_code == 200

            apis_res = client.get("/api/apis", params={"service": "inv_oa"})
            assert apis_res.status_code == 200
            apis = apis_res.json()["data"]
            get_api = next(a for a in apis if a["http_method"] == "GET")
            post_api = next(a for a in apis if a["http_method"] == "POST")

            assert get_api["protocol"] == "openapi"
            assert get_api["path_template"] == "/items/{itemId}"
            assert get_api["param_locations"] == {
                "itemId": "path",
                "expand": "query",
                "X-Trace-Id": "header",
            }

            # 1. Docs endpoint returns native OpenAPI schema without Tencent Cloud defaults
            get_doc = client.get(f"/api/docs/{get_api['api_id']}")
            assert get_doc.status_code == 200
            doc_data = get_doc.json()["data"]
            assert doc_data["status"] == "synced"
            assert doc_data["source_mode"] == "openapi"
            assert doc_data["request_url_sample"] == f"GET http://127.0.0.1:{port}/api/items/{{itemId}}"
            url_param_names = [p["name"] for p in doc_data["url_params"]]
            assert url_param_names == ["itemId", "expand", "X-Trace-Id"]
            assert "[PATH · 必填]" in doc_data["url_params"][0]["description"]
            assert doc_data["request_body_fields"] == []
            assert doc_data["response_body_fields"] == []
            serialized_doc = json.dumps(doc_data, ensure_ascii=False)
            assert "X-TC-Action" not in serialized_doc
            assert "AuthFailure.SignatureFailure" not in serialized_doc
            assert "Response.RequestId" not in serialized_doc

            post_doc = client.get(f"/api/docs/{post_api['api_id']}")
            assert post_doc.status_code == 200
            post_doc_data = post_doc.json()["data"]
            assert [f["name"] for f in post_doc_data["request_body_fields"]] == ["sku", "qty"]

            # 2. Dry-run preview returns protocol/http_method & non-Tencent preview wording
            dry_res = client.post(
                f"/api/apis/{get_api['api_id']}/invoke",
                json={
                    "payload": {"itemId": "sku-100", "expand": "detail", "X-Trace-Id": "tr-1"},
                    "dry_run": True,
                },
            )
            assert dry_res.status_code == 200
            dry_json = dry_res.json()
            assert dry_json["protocol"] == "openapi"
            assert dry_json["http_method"] == "GET"
            assert "腾讯云" not in dry_json["response"]["_message"]
            assert "/api/items/sku-100?expand=detail" in dry_json["preview_url"]
            assert "inv-secret-bearer-token-xyz" not in json.dumps(dry_json)

            # 3. Live POST returns HTTP 201 + ResponseHeaders cleanly
            live_post = client.post(
                f"/api/apis/{post_api['api_id']}/invoke",
                json={"payload": {"sku": "SKU-9", "qty": 3}, "dry_run": False},
            )
            assert live_post.status_code == 200
            lp = live_post.json()
            assert lp["protocol"] == "openapi"
            assert lp["http_method"] == "POST"
            assert lp["response"]["ActionStatus"] == "OK"
            assert lp["response"]["HttpStatus"] == 201
            assert lp["response"]["Response"]["created"] is True
            headers_lower = {k.lower(): v for k, v in lp["response"]["ResponseHeaders"].items()}
            assert headers_lower.get("x-created-id") == "item-999"

            # 4. Live GET 404 reports HttpStatus=404 and ActionStatus=FAIL
            live_404 = client.post(
                f"/api/apis/{get_api['api_id']}/invoke",
                json={"payload": {"itemId": "missing"}, "dry_run": False},
            )
            assert live_404.status_code == 200
            l4 = live_404.json()
            assert l4["response"]["ActionStatus"] == "FAIL"
            assert l4["response"]["ErrorCode"] == 404
            assert l4["response"]["HttpStatus"] == 404
            assert l4["response"]["Response"] == {"message": "Item not found"}

            # Cleanup service
            client.delete("/api/openapi/services/inv_oa")
    finally:
        server.shutdown()
        server.server_close()


def test_openapi_relative_server_url_resolution_and_local_preview(tmp_path, monkeypatch):
    _setup_test_env(monkeypatch, tmp_path)
    from core.openapi_importer import build_openapi_catalog

    petstore_style_doc = {
        "openapi": "3.0.3",
        "info": {"title": "Swagger Petstore - OpenAPI 3.0", "version": "1.0.27"},
        "servers": [{"url": "/api/v3"}],
        "paths": {
            "/pet/findByStatus": {
                "get": {
                    "operationId": "findPetsByStatus",
                    "summary": "Finds Pets by status",
                    "parameters": [
                        {
                            "name": "status",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "default": "available",
                                "enum": ["available", "pending", "sold"],
                            },
                        },
                        {
                            "name": "optionalTag",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                    ],
                }
            },
            "/pet/{petId}": {
                "get": {
                    "operationId": "getPetById",
                    "summary": "Find pet by ID",
                    "parameters": [
                        {
                            "name": "petId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                }
            },
        },
    }

    built = build_openapi_catalog(
        petstore_style_doc,
        service_id="petstore",
        spec_url="https://petstore3.swagger.io/api/v3/openapi.json",
    )
    assert built["base_url"] == "https://petstore3.swagger.io/api/v3"
    assert built["server_url_hint"] == ""

    find_ep = next(ep for ep in built["endpoints"] if ep["command"] == "findPetsByStatus")
    assert find_ep["sample_payload"] == {"status": "available"}
    assert "optionalTag" not in find_ep["sample_payload"]
    assert [f["label"] for f in find_ep["fields"]] == ["status", "optionalTag"]

    # Omitted servers defaults to spec origin per OpenAPI 3.0
    no_servers_doc = {k: v for k, v in petstore_style_doc.items() if k != "servers"}
    built_no_servers = build_openapi_catalog(
        no_servers_doc,
        service_id="noservers",
        spec_url="https://api.example.com/docs/openapi.json",
    )
    assert built_no_servers["base_url"] == "https://api.example.com"

    import app as app_module

    with TestClient(app_module.app) as client:
        # Local file preview with relative server URL succeeds and prompts for Base URL
        preview_res = client.post(
            "/api/openapi/preview",
            json={"spec_content": json.dumps(petstore_style_doc)},
        )
        assert preview_res.status_code == 200
        pdata = preview_res.json()["data"]
        assert pdata["base_url"] == ""
        assert pdata["server_url_hint"] == "/api/v3"
        assert pdata["base_url_required"] is True

        # Actual import without Base URL and without spec_url still fails cleanly with 400
        import_fail = client.post(
            "/api/openapi/services",
            json={
                "service_id": "petstore_local",
                "spec_content": json.dumps(petstore_style_doc),
            },
        )
        assert import_fail.status_code == 400
        assert "Base URL" in import_fail.json()["detail"]


def test_openapi_env_switch_endpoint_sync_form_body_and_param_edge_cases(tmp_path, monkeypatch):
    _setup_test_env(monkeypatch, tmp_path)
    seen_requests: list[dict[str, str]] = []

    class _MockEdgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            seen_requests.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "trace": self.headers.get("X-Trace-Id", ""),
                }
            )
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length).decode("utf-8") if length else ""
            seen_requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "body": raw_body,
                }
            )
            body = json.dumps({"received": raw_body}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    edge_spec = json.dumps(
        {
            "openapi": "3.0.3",
            "info": {"title": "边界测试服务", "version": "1.0.0"},
            "servers": [{"url": "https://placeholder.example.com"}],
            "paths": {
                "/items/{itemId}": {
                    "get": {
                        "operationId": "getEdgeItem",
                        "summary": "边界查询",
                        "parameters": [
                            {"name": "itemId", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "verbose", "in": "query", "required": False, "schema": {"type": "boolean"}},
                            {"name": "note", "in": "query", "required": False, "schema": {"type": "string"}},
                            {"name": "X-Trace-Id", "in": "header", "required": False, "schema": {"type": "string"}},
                        ],
                    }
                },
                "/oauth/token": {
                    "post": {
                        "operationId": "issueToken",
                        "summary": "表单换取 Token",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/x-www-form-urlencoded": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["grant_type"],
                                        "properties": {
                                            "grant_type": {"type": "string"},
                                            "scope": {"type": "string"},
                                        },
                                    }
                                }
                            },
                        },
                    }
                },
            },
        }
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockEdgeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("NOVA_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")

    try:
        import app as app_module

        with TestClient(app_module.app) as client:
            res = client.post(
                "/api/openapi/services",
                json={
                    "service_id": "edge_oa",
                    "name": "边界测试",
                    "base_url": f"http://127.0.0.1:{port}/v1",
                    "spec_content": edge_spec,
                    "auth_type": "none",
                },
            )
            assert res.status_code == 200

            # Add staging env (/v2) and activate it
            add_env = client.post(
                "/api/openapi/services/edge_oa/environments",
                json={
                    "env_id": "stg",
                    "name": "预发环境",
                    "tag": "STG",
                    "base_url": f"http://127.0.0.1:{port}/v2",
                    "auth_type": "none",
                    "activate": True,
                },
            )
            assert add_env.status_code == 200

            # /api/apis endpoint & /api/docs request_url_sample must reflect active env /v2 immediately
            apis = client.get("/api/apis", params={"service": "edge_oa"}).json()["data"]
            get_api = next(a for a in apis if a["command"] == "getEdgeItem")
            form_api = next(a for a in apis if a["command"] == "issueToken")
            assert get_api["endpoint"] == f"http://127.0.0.1:{port}/v2"

            doc_data = client.get(f"/api/docs/{get_api['api_id']}").json()["data"]
            assert doc_data["request_url_sample"] == f"GET http://127.0.0.1:{port}/v2/items/{{itemId}}"

            # Empty query/header omitted, boolean lowercased
            invoke_res = client.post(
                f"/api/apis/{get_api['api_id']}/invoke",
                json={
                    "payload": {
                        "itemId": "abc",
                        "verbose": True,
                        "note": "",
                        "X-Trace-Id": "   ",
                    },
                    "dry_run": False,
                },
            )
            assert invoke_res.status_code == 200
            assert invoke_res.json()["response"]["ActionStatus"] == "OK"
            assert seen_requests[-1]["path"] == "/v2/items/abc?verbose=true"
            assert seen_requests[-1]["trace"] == ""

            # Empty path param returns HTTP 400
            missing_path_res = client.post(
                f"/api/apis/{get_api['api_id']}/invoke",
                json={"payload": {"itemId": "   "}, "dry_run": False},
            )
            assert missing_path_res.status_code == 400
            assert "缺少必填路径参数" in missing_path_res.json()["detail"]

            # application/x-www-form-urlencoded requestBody sends form-encoded payload
            form_res = client.post(
                f"/api/apis/{form_api['api_id']}/invoke",
                json={
                    "payload": {"grant_type": "client_credentials", "scope": "read write"},
                    "dry_run": False,
                },
            )
            assert form_res.status_code == 200
            assert form_res.json()["response"]["ActionStatus"] == "OK"
            assert "application/x-www-form-urlencoded" in seen_requests[-1]["content_type"]
            assert "grant_type=client_credentials" in seen_requests[-1]["body"]
            assert "scope=read+write" in seen_requests[-1]["body"]

            client.delete("/api/openapi/services/edge_oa")
    finally:
        server.shutdown()
        server.server_close()


def test_openapi_missing_auth_secret_and_ssrf_failure_contract(tmp_path, monkeypatch):
    _setup_test_env(monkeypatch, tmp_path)
    import pytest
    from core.protocols import (
        CanonicalRequest,
        OpenApiHttpDriver,
        OperationRef,
        OperationSpec,
        ParameterSpec,
        ResolvedCredentialProfile,
    )
    import app as app_module

    op = OperationSpec(
        ref=OperationRef(service_id="oa_contract", operation_id="get_item"),
        protocol_id="openapi_http",
        name="get_item",
        http_method="GET",
        path_template="/items/{itemId}",
        path_params=(ParameterSpec(name="itemId", location="path", required=True),),
    )
    req = CanonicalRequest(path_params={"itemId": "1"})
    driver = OpenApiHttpDriver()

    # Direct compile_request with include_secrets=False uses <redacted> placeholder
    preview_req = driver.compile_request(
        op,
        req,
        ResolvedCredentialProfile(
            env_id="e1",
            env_name="e1",
            endpoint="https://api.example.com",
            auth_scheme="bearer",
            auth_secrets={},
        ),
        include_secrets=False,
    )
    assert preview_req.headers["Authorization"] == "Bearer <redacted>"

    # Direct compile_request with include_secrets=True refuses missing credentials cleanly
    with pytest.raises(ValueError, match="Token"):
        driver.compile_request(
            op,
            req,
            ResolvedCredentialProfile(
                env_id="e1",
                env_name="e1",
                endpoint="https://api.example.com",
                auth_scheme="bearer",
                auth_secrets={},
            ),
            include_secrets=True,
        )
    with pytest.raises(ValueError, match="API Key"):
        driver.compile_request(
            op,
            req,
            ResolvedCredentialProfile(
                env_id="e1",
                env_name="e1",
                endpoint="https://api.example.com",
                auth_scheme="api_key",
                auth_config={"in": "header", "name": "X-Key"},
                auth_secrets={},
            ),
            include_secrets=True,
        )
    with pytest.raises(ValueError, match="Basic"):
        driver.compile_request(
            op,
            req,
            ResolvedCredentialProfile(
                env_id="e1",
                env_name="e1",
                endpoint="https://api.example.com",
                auth_scheme="basic",
                auth_config={},
                auth_secrets={},
            ),
            include_secrets=True,
        )
    with pytest.raises(ValueError, match="自定义请求头"):
        driver.compile_request(
            op,
            req,
            ResolvedCredentialProfile(
                env_id="e1",
                env_name="e1",
                endpoint="https://api.example.com",
                auth_scheme="headers",
                auth_secrets={},
            ),
            include_secrets=True,
        )

    with TestClient(app_module.app) as client:
        # 1. Creating a service with bearer auth but empty secret is rejected with 400
        res = client.post(
            "/api/openapi/services",
            json={
                "service_id": "auth_empty_oa",
                "name": "缺凭据服务",
                "base_url": "http://127.0.0.1:9",
                "spec_content": _WORKBENCH_OPENAPI_SPEC,
                "auth_type": "bearer",
                "auth_secrets": {},
            },
        )
        assert res.status_code == 400

        # /test returns 404 for unknown service
        test_missing = client.post("/api/openapi/services/nonexistent_svc/test", json={})
        assert test_missing.status_code == 404

        # 2. SSRF-blocked target returns structured FAIL (ErrorCode=-3) rather than HTTP 500
        res2 = client.post(
            "/api/openapi/services",
            json={
                "service_id": "ssrf_oa",
                "name": "内网拦截服务",
                "base_url": "http://127.0.0.1:9",
                "spec_content": _WORKBENCH_OPENAPI_SPEC,
                "auth_type": "none",
            },
        )
        assert res2.status_code == 200
        ssrf_apis = client.get("/api/apis", params={"service": "ssrf_oa"}).json()["data"]
        ssrf_get = next(a for a in ssrf_apis if a["http_method"] == "GET")

        blocked = client.post(
            f"/api/apis/{ssrf_get['api_id']}/invoke",
            json={"payload": {"itemId": "1"}, "dry_run": False},
        )
        assert blocked.status_code == 200
        b_resp = blocked.json()["response"]
        assert b_resp["ActionStatus"] == "FAIL"
        assert b_resp["ErrorCode"] == -3
        assert "安全策略" in b_resp["ErrorInfo"]

        client.delete("/api/openapi/services/ssrf_oa")


def test_openapi_parser_rich_metadata_tree_preview_and_batch_risk(tmp_path, monkeypatch):
    _setup_test_env(monkeypatch, tmp_path)
    from core.openapi_importer import build_openapi_catalog

    rich_spec = {
        "openapi": "3.0.3",
        "info": {"title": "Rich Petstore Suite", "version": "2.0.0"},
        "servers": [{"url": "https://petstore.example.com/api/v3"}],
        "tags": [
            {"name": "pet", "description": "Everything about your Pets"},
            {"name": "user", "description": "Operations about user"},
        ],
        "components": {
            "securitySchemes": {
                "api_key": {"type": "apiKey", "name": "api_key", "in": "header"},
                "petstore_auth": {"type": "http", "scheme": "bearer"},
            }
        },
        "paths": {
            "/pet/findByStatus": {
                "get": {
                    "tags": ["pet"],
                    "operationId": "findPetsByStatus",
                    "summary": "Finds Pets by status",
                    "security": [{"petstore_auth": ["read:pets"]}],
                    "parameters": [
                        {
                            "name": "status",
                            "in": "query",
                            "required": True,
                            "schema": {
                                "type": "string",
                                "default": "available",
                                "enum": ["available", "pending", "sold"],
                            },
                        },
                        {
                            "name": "session_id",
                            "in": "cookie",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {}, "application/xml": {}},
                        }
                    },
                }
            },
            "/pet/{petId}/uploadImage": {
                "post": {
                    "tags": ["pet"],
                    "operationId": "uploadFile",
                    "summary": "Uploads an image",
                    "parameters": [
                        {"name": "petId", "in": "path", "required": True, "schema": {"type": "integer", "format": "int64"}},
                        {"name": "additionalMetadata", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "requestBody": {
                        "content": {
                            "application/octet-stream": {
                                "schema": {"type": "string", "format": "binary"}
                            }
                        }
                    },
                }
            },
            "/files/upload": {
                "post": {
                    "tags": ["files/media"],
                    "operationId": "uploadMultipart",
                    "summary": "Multipart file upload",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "required": ["file"],
                                    "properties": {
                                        "title": {"type": "string"},
                                        "file": {"type": "string", "format": "binary"},
                                    },
                                }
                            }
                        },
                    },
                }
            },
            "/user/createWithList": {
                "post": {
                    "tags": ["user"],
                    "operationId": "createUsersWithListInput",
                    "summary": "Creates list of users",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "integer"},
                                            "username": {"type": "string"},
                                        },
                                    },
                                }
                            },
                            "application/xml": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"username": {"type": "string"}},
                                }
                            },
                        },
                    },
                }
            },
        },
    }

    built = build_openapi_catalog(rich_spec, service_id="rich_pet")
    eps = {ep["command"]: ep for ep in built["endpoints"]}

    # No synthetic "常规" folder
    find_ep = eps["findPetsByStatus"]
    assert find_ep["path"] == ["pet"]
    assert find_ep["subcategory"] == ""
    assert find_ep["param_locations"]["session_id"] == "cookie"
    status_field = next(f for f in find_ep["fields"] if f["name"] == "status")
    assert status_field["enum"] == ["available", "pending", "sold"]
    assert status_field["location"] == "query"
    assert len(find_ep["security_requirements"]) == 1
    assert find_ep["security_requirements"][0]["name"] == "petstore_auth"
    assert find_ep["security_requirements"][0]["scheme"] == "bearer"
    assert find_ep["security_requirements"][0]["scopes"] == ["read:pets"]
    assert "application/json" in find_ep["response_media_types"]
    assert "application/xml" in find_ep["response_media_types"]

    # Binary upload endpoint
    bin_ep = eps["uploadFile"]
    assert bin_ep["request_body_mode"] == "binary"
    assert bin_ep["request_content_type"] == "application/octet-stream"
    assert bin_ep["path"] == ["pet"]

    # Multipart upload endpoint + nested tag path
    mp_ep = eps["uploadMultipart"]
    assert mp_ep["request_body_mode"] == "form-data"
    assert mp_ep["request_content_type"] == "multipart/form-data"
    assert mp_ep["path"] == ["files", "media"]
    file_field = next(f for f in mp_ep["fields"] if f["name"] == "file")
    assert file_field["type"] == "file"
    assert file_field["format"] == "binary"

    # Top-level JSON array + multi-media-type
    arr_ep = eps["createUsersWithListInput"]
    assert arr_ep["request_body_mode"] == "json"
    assert arr_ep["request_body_schema_type"] == "array"
    assert isinstance(arr_ep["request_body_sample"], list)
    assert len(arr_ep["request_media_types"]) == 2
    assert {m["media_type"] for m in arr_ep["request_media_types"]} == {"application/json", "application/xml"}

    # Preview returns full endpoint list + security_schemes, and batch risk PATCH updates multiple endpoints
    import app as app_module

    with TestClient(app_module.app) as client:
        preview_res = client.post("/api/openapi/preview", json={"spec_content": json.dumps(rich_spec)})
        assert preview_res.status_code == 200
        pdata = preview_res.json()["data"]
        assert pdata["stats"]["api_count"] == 4
        assert len(pdata["endpoints"]) == 4
        assert {s["name"] for s in pdata["security_schemes"]} == {"api_key", "petstore_auth"}
        preview_bin = next(e for e in pdata["endpoints"] if e["command"] == "uploadFile")
        assert preview_bin["request_body_mode"] == "binary"
        assert preview_bin["path"] == ["pet"]

        create_res = client.post(
            "/api/openapi/services",
            json={
                "service_id": "rich_pet",
                "name": "Rich Petstore",
                "base_url": "https://petstore.example.com/api/v3",
                "spec_content": json.dumps(rich_spec),
                "auth_type": "none",
            },
        )
        assert create_res.status_code == 200
        service_apis = client.get("/api/apis", params={"service": "rich_pet"}).json()["data"]
        target_ids = [a["api_id"] for a in service_apis if a["command"] in {"uploadFile", "createUsersWithListInput"}]
        assert len(target_ids) == 2

        batch_res = client.patch(
            "/api/openapi/services/rich_pet/risk/batch",
            json={"api_ids": target_ids, "access_level": "high_risk"},
        )
        assert batch_res.status_code == 200
        assert batch_res.json()["data"]["high_risk_count"] == 2

        refreshed = client.get("/api/apis", params={"service": "rich_pet"}).json()["data"]
        for api in refreshed:
            if api["api_id"] in target_ids:
                assert api["access_level"] == "high_risk"
                assert api["is_high_risk"] is True

        client.delete("/api/openapi/services/rich_pet")


def test_openapi_postman_request_options_and_multimedia_responses(tmp_path, monkeypatch):
    _setup_test_env(monkeypatch, tmp_path)
    recorded: list[dict[str, object]] = []
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"

    class _MockPostmanHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _capture(self, method: str, raw_body: bytes):
            recorded.append(
                {
                    "method": method,
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "auth": self.headers.get("Authorization", ""),
                    "cookie": self.headers.get("Cookie", ""),
                    "x_custom": self.headers.get("X-Custom", ""),
                    "x_disabled": self.headers.get("X-Disabled", ""),
                    "body": raw_body,
                }
            )

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length) if length else b""
            self._capture("POST", raw_body)

            if "/xml-echo" in self.path:
                resp = b"<pet><status>ok</status></pet>"
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

            if "/form-login" in self.path:
                resp = b"<html><body><h1>Signed In</h1></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "sid=abc123; Path=/; HttpOnly")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

            resp = json.dumps({"ok": True, "size": len(raw_body)}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_GET(self):
            self._capture("GET", b"")
            if "/assets/logo.png" in self.path:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)
                return
            if "/assets/report.pdf" in self.path:
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="q1.pdf"')
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
                return
            resp = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_DELETE(self):
            self._capture("DELETE", b"")
            self.send_response(204)
            self.end_headers()

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Postman Parity Mock", "version": "1.0.0"},
        "servers": [{"url": "https://placeholder.example.com"}],
        "paths": {
            "/pet/{petId}/uploadImage": {
                "post": {
                    "operationId": "uploadBinary",
                    "parameters": [
                        {"name": "petId", "in": "path", "required": True, "schema": {"type": "integer"}},
                        {"name": "additionalMetadata", "in": "query", "schema": {"type": "string"}},
                    ],
                    "requestBody": {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}},
                }
            },
            "/files/upload": {
                "post": {
                    "operationId": "uploadForm",
                    "requestBody": {
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "caption": {"type": "string"},
                                        "attachment": {"type": "string", "format": "binary"},
                                    },
                                }
                            }
                        }
                    },
                }
            },
            "/user/createWithList": {
                "post": {
                    "operationId": "createUserList",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {"type": "object", "properties": {"username": {"type": "string"}}},
                                }
                            }
                        }
                    },
                }
            },
            "/xml-echo": {
                "post": {
                    "operationId": "xmlEcho",
                    "requestBody": {"content": {"application/xml": {"schema": {"type": "string"}}}},
                }
            },
            "/form-login": {
                "post": {
                    "operationId": "formLogin",
                    "requestBody": {
                        "content": {
                            "application/x-www-form-urlencoded": {
                                "schema": {"type": "object", "properties": {"user": {"type": "string"}}}
                            }
                        }
                    },
                }
            },
            "/assets/logo.png": {"get": {"operationId": "getLogo"}},
            "/assets/report.pdf": {"get": {"operationId": "getReport"}},
            "/items/{itemId}": {
                "delete": {
                    "operationId": "deleteItem",
                    "parameters": [{"name": "itemId", "in": "path", "required": True, "schema": {"type": "string"}}],
                }
            },
        },
    }

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockPostmanHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("NOVA_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")

    try:
        import app as app_module

        with TestClient(app_module.app) as client:
            res = client.post(
                "/api/openapi/services",
                json={
                    "service_id": "pm_oa",
                    "name": "Postman Parity",
                    "base_url": f"http://127.0.0.1:{port}/api",
                    "spec_content": json.dumps(spec),
                    "auth_type": "bearer",
                    "auth_secrets": {"token": "vault-default-token"},
                },
            )
            assert res.status_code == 200
            apis = {a["command"]: a for a in client.get("/api/apis", params={"service": "pm_oa"}).json()["data"]}

            # 1. Binary upload + custom headers + disabled header/query + cookies + bearer auth override
            bin_res = client.post(
                f"/api/apis/{apis['uploadBinary']['api_id']}/invoke",
                json={
                    "payload": {},
                    "dry_run": False,
                    "request_options": {
                        "path_params": {"petId": "42"},
                        "query_params": [
                            {"key": "additionalMetadata", "value": "avatar", "enabled": True},
                            {"key": "ignored", "value": "nope", "enabled": False},
                        ],
                        "headers": [
                            {"key": "X-Custom", "value": "hello", "enabled": True},
                            {"key": "X-Disabled", "value": "skip", "enabled": False},
                        ],
                        "cookies": [
                            {"key": "sid", "value": "s1", "enabled": True},
                            {"key": "off", "value": "0", "enabled": False},
                        ],
                        "auth_override": {"mode": "bearer", "token": "override-secret-token"},
                        "body_mode": "binary",
                        "content_type": "application/octet-stream",
                        "body_binary": {
                            "filename": "pixel.png",
                            "content_type": "image/png",
                            "data_base64": base64.b64encode(png_bytes).decode("ascii"),
                        },
                    },
                },
            )
            assert bin_res.status_code == 200
            assert bin_res.json()["response"]["ActionStatus"] == "OK"
            assert bin_res.json()["response"]["Response"]["size"] == len(png_bytes)
            assert "override-secret-token" not in bin_res.json()["curl_command"]
            last = recorded[-1]
            assert last["path"] == "/api/pet/42/uploadImage?additionalMetadata=avatar"
            assert last["body"] == png_bytes
            assert last["x_custom"] == "hello"
            assert last["x_disabled"] == ""
            assert last["cookie"] == "sid=s1"
            assert last["auth"] == "Bearer override-secret-token"

            # 2. Multipart form-data (text + file) with auth_override mode=none
            mp_res = client.post(
                f"/api/apis/{apis['uploadForm']['api_id']}/invoke",
                json={
                    "payload": {},
                    "dry_run": False,
                    "request_options": {
                        "auth_override": {"mode": "none"},
                        "body_mode": "form-data",
                        "body_form_data": [
                            {"key": "caption", "type": "text", "value": "pet photo", "enabled": True},
                            {
                                "key": "attachment",
                                "type": "file",
                                "filename": "pixel.png",
                                "content_type": "image/png",
                                "data_base64": base64.b64encode(png_bytes).decode("ascii"),
                                "enabled": True,
                            },
                        ],
                    },
                },
            )
            assert mp_res.status_code == 200
            assert mp_res.json()["response"]["ActionStatus"] == "OK"
            last = recorded[-1]
            assert last["auth"] == ""
            assert str(last["content_type"]).startswith("multipart/form-data; boundary=")
            assert b'name="caption"' in last["body"]
            assert b"pet photo" in last["body"]
            assert b'filename="pixel.png"' in last["body"]
            assert png_bytes in last["body"]

            # 3. Top-level JSON array body
            arr_res = client.post(
                f"/api/apis/{apis['createUserList']['api_id']}/invoke",
                json={
                    "payload": {},
                    "dry_run": False,
                    "request_options": {
                        "body_mode": "json",
                        "content_type": "application/json",
                        "body_json": [{"username": "alice"}, {"username": "bob"}],
                    },
                },
            )
            assert arr_res.status_code == 200
            assert json.loads(recorded[-1]["body"].decode("utf-8")) == [{"username": "alice"}, {"username": "bob"}]

            # 4. Raw XML request & XML response
            xml_res = client.post(
                f"/api/apis/{apis['xmlEcho']['api_id']}/invoke",
                json={
                    "payload": {},
                    "dry_run": False,
                    "request_options": {
                        "body_mode": "raw",
                        "content_type": "application/xml",
                        "body_raw": "<pet><name>doggie</name></pet>",
                    },
                },
            )
            assert xml_res.status_code == 200
            xml_body = xml_res.json()["response"]
            assert xml_body["ResponseKind"] == "xml"
            assert "<status>ok</status>" in xml_body["Response"]
            assert recorded[-1]["body"] == b"<pet><name>doggie</name></pet>"

            # 5. Urlencoded request + HTML response + Set-Cookie parsing
            form_res = client.post(
                f"/api/apis/{apis['formLogin']['api_id']}/invoke",
                json={
                    "payload": {},
                    "dry_run": False,
                    "request_options": {
                        "body_mode": "urlencoded",
                        "body_urlencoded": [{"key": "user", "value": "alice", "enabled": True}],
                    },
                },
            )
            assert form_res.status_code == 200
            form_body = form_res.json()["response"]
            assert form_body["ResponseKind"] == "html"
            assert "<h1>Signed In</h1>" in form_body["Response"]
            assert form_body["ResponseCookies"]
            assert form_body["ResponseCookies"][0]["name"] == "sid"
            assert form_body["ResponseCookies"][0]["value"] == "abc123"
            assert b"user=alice" in recorded[-1]["body"]

            # 6. Image response -> ResponseKind=image + base64
            img_res = client.post(
                f"/api/apis/{apis['getLogo']['api_id']}/invoke",
                json={"payload": {}, "dry_run": False, "request_options": {"body_mode": "none"}},
            )
            assert img_res.status_code == 200
            img_body = img_res.json()["response"]
            assert img_body["ResponseKind"] == "image"
            assert base64.b64decode(img_body["ResponseBase64"]) == png_bytes
            assert img_body["ResponseSizeBytes"] == len(png_bytes)

            # 7. Binary PDF response -> ResponseKind=binary + Content-Disposition filename
            pdf_res = client.post(
                f"/api/apis/{apis['getReport']['api_id']}/invoke",
                json={"payload": {}, "dry_run": False, "request_options": {"body_mode": "none"}},
            )
            assert pdf_res.status_code == 200
            pdf_body = pdf_res.json()["response"]
            assert pdf_body["ResponseKind"] == "binary"
            assert pdf_body["ResponseFilename"] == "q1.pdf"
            assert base64.b64decode(pdf_body["ResponseBase64"]) == pdf_bytes

            # 8. 204 No Content -> ResponseKind=empty (with high-risk confirmation)
            del_res = client.post(
                f"/api/apis/{apis['deleteItem']['api_id']}/invoke",
                json={
                    "payload": {},
                    "dry_run": False,
                    "confirm_high_risk": True,
                    "approved_high_risk_paths": [apis["deleteItem"]["api_id"]],
                    "request_options": {
                        "path_params": {"itemId": "1"},
                        "body_mode": "none",
                        "auth_override": {"mode": "api_key", "in": "query", "name": "k", "value": "secret-k"},
                    },
                },
            )
            assert del_res.status_code == 200
            del_body = del_res.json()["response"]
            assert del_body["HttpStatus"] == 204
            assert del_body["ResponseKind"] == "empty"
            assert recorded[-1]["path"] == "/api/items/1?k=secret-k"

            client.delete("/api/openapi/services/pm_oa")
    finally:
        server.shutdown()
        server.server_close()
