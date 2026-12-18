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
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_ENV_STORE", "vault")
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "legacy_config.json"))
    monkeypatch.setenv(
        "TC_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"w" * 32).decode("ascii"),
    )
    monkeypatch.setenv("TC_STUDIO_AUTH_ENABLED", "false")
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
    monkeypatch.setenv("TC_STUDIO_OPENAPI_PRIVATE_ORIGINS", f"http://127.0.0.1:{port}")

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
