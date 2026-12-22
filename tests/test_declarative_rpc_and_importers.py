"""Tests for CustomHttpRpcDriver, query OAuth2 signer, multi-format importers, and onboarding routes."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import app
from core import config as config_module
from core.openapi_importer import parse_spec_text
from core.openapi_store import reset_openapi_schema_cache
from core.protocols import (
    CanonicalRequest,
    CompiledHttpRequest,
    CustomHttpRpcDriver,
    EndpointLoginSigner,
    ExecutionContext,
    HmacTemplateSigner,
    InMemoryMockTransport,
    OAuth2ClientCredentialsSigner,
    OpenApiHttpDriver,
    OperationRef,
    OperationSpec,
    REDACTED_VALUE,
    RawHttpResponse,
    ResolvedCredentialProfile,
    UnifiedCredentialVault,
    reset_unified_vault_schema_cache,
)
from core.protocols.catalogs import (
    build_custom_rpc_catalog,
    detect_and_convert_to_openapi_spec,
    reset_protocol_catalog_schema_cache,
)
from core.registry import registry
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator


@contextmanager
def _scoped(issuer: str, tenant_id: str, subject: str):
    t1 = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id, subject=subject))
    t2 = runtime_is_operator.set(True)
    try:
        yield
    finally:
        runtime_is_operator.reset(t2)
        runtime_auth_scope.reset(t1)


def _setup_isolated_db(monkeypatch, tmp_path: Path) -> Path:
    db_file = tmp_path / "declarative_rpc_importers.sqlite3"
    legacy_cfg = tmp_path / "legacy_config.json"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_ENV_STORE", "vault")
    encoded_key = base64.urlsafe_b64encode(b"N" * 32).decode("ascii")
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", encoded_key)
    monkeypatch.delenv("NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS", raising=False)
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(legacy_cfg))
    reset_unified_vault_schema_cache()
    reset_openapi_schema_cache()
    reset_protocol_catalog_schema_cache()
    registry.reload()
    return db_file


def test_custom_http_rpc_driver_gateway_envelope_and_json_business_error():
    driver = CustomHttpRpcDriver()
    op = OperationSpec(
        ref=OperationRef(service_id="erp_gw", operation_id="createOrder"),
        protocol_id="custom_http_rpc",
        name="创建订单",
        http_method="POST",
        path_template="/legacy/ignored",
        protocol_meta={
            "action": "erp.order.create",
            "version": "2026-01",
            "rpc_profile": {
                "dispatch_mode": "rpc",
                "rpc_path": "/gateway/rpc",
                "action_in": "body",
                "action_param": "method",
                "version_in": "header",
                "version_param": "X-Rpc-Version",
                "body_envelope": {
                    "wrapper_key": "data",
                    "static_fields": {"format": "json"},
                },
                "response_rule": {
                    "mode": "json_field",
                    "success_field": "code",
                    "success_values": [0, "0"],
                    "error_code_field": "code",
                    "error_message_field": "msg",
                    "retryable_codes": [42900],
                },
            },
        },
    )
    profile = ResolvedCredentialProfile(
        env_id="erp_default",
        env_name="ERP Default",
        endpoint="https://gw.internal.local",
        auth_scheme="bearer",
        auth_secrets={"token": "erp-secret-1"},
    )
    req = CanonicalRequest(body_mode="json", body_json={"sku": "SKU-9", "qty": 2})

    calls: list[dict] = []

    def _ok_then_err_transport(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        calls.append(
            {
                "url": compiled.full_url(redact=False),
                "headers": dict(compiled.headers),
                "body": json.loads((compiled.body_bytes or b"{}").decode("utf-8")),
            }
        )
        if len(calls) == 1:
            return RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=b'{"code": 0, "msg": "ok", "data": {"order_id": "ORD-100"}}',
                cost_ms=5,
            )
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"code": 42900, "msg": "rate limit exceeded"}',
            cost_ms=6,
        )

    transport = InMemoryMockTransport(_ok_then_err_transport)

    # 1. Success on business code == 0
    ok_res = driver.execute(op, req, profile, transport, ctx=ExecutionContext())
    assert ok_res.ok is True
    assert ok_res.http_status == 200
    assert ok_res.payload.data["data"]["order_id"] == "ORD-100"
    assert calls[0]["url"] == "https://gw.internal.local/gateway/rpc"
    assert calls[0]["headers"]["X-Rpc-Version"] == "2026-01"
    assert calls[0]["headers"]["Authorization"] == "Bearer erp-secret-1"
    assert calls[0]["body"] == {
        "format": "json",
        "method": "erp.order.create",
        "data": {"sku": "SKU-9", "qty": 2},
    }

    # 2. HTTP 200 with non-zero JSON business error converts to ok=False & retryable=True
    err_res = driver.execute(op, req, profile, transport, ctx=ExecutionContext())
    assert err_res.ok is False
    assert err_res.http_status == 200
    assert err_res.status.category == "rate_limited"
    assert err_res.error is not None
    assert err_res.error.code == 42900
    assert err_res.error.message == "rate limit exceeded"
    assert err_res.error.retryable is True


def test_oauth2_client_credentials_query_token_preview_and_cache():
    signer = OAuth2ClientCredentialsSigner()
    profile = ResolvedCredentialProfile(
        env_id="wecom_prod",
        env_name="WeCom Prod",
        endpoint="https://qyapi.weixin.qq.com",
        auth_scheme="oauth2_client_credentials",
        auth_config={
            "token_url": "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
            "token_in": "query",
            "token_param": "access_token",
            "grant_type": "client_credentials",
            "send_as": "json",
        },
        auth_secrets={"client_id": "corp-1", "client_secret": "corp-secret"},
    )
    token_fetches: list[CompiledHttpRequest] = []

    def _token_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        token_fetches.append(compiled)
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"access_token": "wx-live-token-xyz", "expires_in": 7200}',
        )

    transport = InMemoryMockTransport(_token_handler)
    ctx = ExecutionContext(auth_scope=AuthScope(issuer="local", tenant_id="t1", subject="u1"))

    # Preview mode must NOT fetch network token and must redact query param
    preview_compiled = CompiledHttpRequest(
        method="POST",
        base_and_path="https://qyapi.weixin.qq.com/cgi-bin/message/send",
        query_params=[("debug", "1")],
    )
    signer.apply(preview_compiled, profile, include_secrets=False, transport=transport, ctx=ctx)
    assert len(token_fetches) == 0
    assert ("access_token", REDACTED_VALUE) in preview_compiled.query_params
    assert "access_token" in preview_compiled.secret_query_names

    # Live call fetches once and caches subsequent calls
    live1 = CompiledHttpRequest(method="POST", base_and_path="https://qyapi.weixin.qq.com/cgi-bin/message/send")
    signer.apply(live1, profile, include_secrets=True, transport=transport, ctx=ctx)
    assert len(token_fetches) == 1
    assert ("access_token", "wx-live-token-xyz") in live1.query_params
    assert "Authorization" not in live1.headers

    live2 = CompiledHttpRequest(method="POST", base_and_path="https://qyapi.weixin.qq.com/cgi-bin/message/send")
    signer.apply(live2, profile, include_secrets=True, transport=transport, ctx=ctx)
    assert len(token_fetches) == 1
    assert ("access_token", "wx-live-token-xyz") in live2.query_params


def test_detect_and_convert_swagger2_postman_and_curl():
    # 1. Swagger 2.0 JSON + YAML with #/definitions/ refs & in:body / in:formData
    swagger2_yaml = """
swagger: "2.0"
info:
  title: Legacy Order Service
  version: "1.0.0"
host: orders.example.com
basePath: /v2
schemes:
  - https
definitions:
  OrderInput:
    type: object
    properties:
      item:
        type: string
paths:
  /orders:
    post:
      operationId: submitOrder
      tags:
        - Orders
      parameters:
        - name: body
          in: body
          required: true
          schema:
            $ref: "#/definitions/OrderInput"
      responses:
        "200":
          description: OK
  /orders/upload:
    post:
      operationId: uploadSlip
      consumes:
        - multipart/form-data
      parameters:
        - name: file
          in: formData
          type: file
          required: true
      responses:
        "200":
          description: Uploaded
"""
    # Ensure core.openapi_importer.parse_spec_text still rejects Swagger 2.0 directly
    try:
        parse_spec_text(swagger2_yaml)
        raise AssertionError("parse_spec_text must continue rejecting raw Swagger 2.0")
    except ValueError:
        pass

    sw2_res = detect_and_convert_to_openapi_spec(swagger2_yaml)
    assert sw2_res["detected_format"] == "swagger2"
    assert sw2_res["base_url"] == "https://orders.example.com/v2"
    sw2_doc = sw2_res["openapi_doc"]
    assert sw2_doc["openapi"] == "3.0.3"
    assert sw2_doc["components"]["schemas"]["OrderInput"]["properties"]["item"]["type"] == "string"
    submit_op = sw2_doc["paths"]["/orders"]["post"]
    assert submit_op["requestBody"]["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/OrderInput"
    upload_op = sw2_doc["paths"]["/orders/upload"]["post"]
    assert "multipart/form-data" in upload_op["requestBody"]["content"]

    # 2. Postman Collection v2.1 (nested folder -> tag, :id & {{id}} -> {id}, Bearer auth)
    postman_collection = {
        "info": {
            "name": "CRM Gateway",
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "pm-secret"}]},
        "item": [
            {
                "name": "Customers",
                "item": [
                    {
                        "name": "Update Customer",
                        "request": {
                            "method": "PATCH",
                            "header": [{"key": "X-Tenant", "value": "t1"}],
                            "url": {
                                "raw": "https://crm.example.com/api/customers/:customerId?include=orders",
                                "protocol": "https",
                                "host": ["crm", "example", "com"],
                                "path": ["api", "customers", ":customerId"],
                                "query": [{"key": "include", "value": "orders"}],
                            },
                            "body": {"mode": "raw", "raw": '{"status": "active", "tier": 2}'},
                        },
                    }
                ],
            }
        ],
    }
    pm_res = detect_and_convert_to_openapi_spec(json.dumps(postman_collection))
    assert pm_res["detected_format"] == "postman"
    assert pm_res["base_url"] == "https://crm.example.com"
    assert pm_res["suggested_auth"]["auth_type"] == "bearer"
    assert "/api/customers/{customerId}" in pm_res["openapi_doc"]["paths"]
    patch_op = pm_res["openapi_doc"]["paths"]["/api/customers/{customerId}"]["patch"]
    assert patch_op["tags"] == ["Customers"]
    assert any(p["in"] == "path" and p["name"] == "customerId" for p in patch_op["parameters"])
    assert any(p["in"] == "query" and p["name"] == "include" for p in patch_op["parameters"])
    assert patch_op["requestBody"]["content"]["application/json"]["example"]["tier"] == 2

    # 3. Multi-line cURL command
    curl_cmd = """
    curl -X POST 'https://hooks.internal.local/v1/alerts/dispatch?channel=ops' \\
      -H 'Authorization: Bearer curl-token-123' \\
      -H 'X-App-Id: 42' \\
      -d '{"severity":"high","title":"CPU 95%"}'
    """
    curl_res = detect_and_convert_to_openapi_spec(curl_cmd)
    assert curl_res["detected_format"] == "curl"
    assert curl_res["base_url"] == "https://hooks.internal.local"
    assert curl_res["suggested_auth"]["auth_type"] == "bearer"
    post_op = curl_res["openapi_doc"]["paths"]["/v1/alerts/dispatch"]["post"]
    assert post_op["requestBody"]["content"]["application/json"]["example"]["severity"] == "high"


def test_onboarding_routes_preview_import_custom_rpc_invoke_and_cleanup(tmp_path, monkeypatch):
    _setup_isolated_db(monkeypatch, tmp_path)
    http_client = TestClient(app)

    # 1. Aliyun presets endpoint
    presets_resp = http_client.get("/api/protocols/aliyun/presets")
    assert presets_resp.status_code == 200
    presets = presets_resp.json()["data"]
    assert any(p["product"] == "Ecs" for p in presets)

    # 2. Multi-format import preview (Swagger 2.0)
    swagger2_json = json.dumps(
        {
            "swagger": "2.0",
            "info": {"title": "Billing Bridge", "version": "1.0.0"},
            "host": "billing.internal.local",
            "schemes": ["https"],
            "paths": {
                "/invoices/{invoiceId}": {
                    "get": {
                        "operationId": "getInvoice",
                        "summary": "获取账单",
                        "parameters": [{"name": "invoiceId", "in": "path", "required": True, "type": "string"}],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
    )
    prev_resp = http_client.post("/api/protocols/import/preview", json={"raw_content": swagger2_json})
    assert prev_resp.status_code == 200
    prev_data = prev_resp.json()["data"]
    assert prev_data["detected_format"] == "swagger2"
    assert prev_data["api_count"] == 1
    assert prev_data["base_url"] == "https://billing.internal.local"

    # 3. Commit Swagger 2.0 service with extended oauth2_client_credentials auth scheme
    import_resp = http_client.post(
        "/api/protocols/import/services",
        json={
            "raw_content": swagger2_json,
            "service_id": "billing_bridge",
            "name": "账单桥接服务",
            "auth_type": "oauth2_client_credentials",
            "auth_config": {
                "token_url": "https://billing.internal.local/oauth/token",
                "token_in": "header",
            },
            "auth_secrets": {"client_id": "c1", "client_secret": "s1"},
        },
    )
    assert import_resp.status_code == 200
    assert import_resp.json()["detected_format"] == "swagger2"

    # Extended auth should persist cleanly in UnifiedCredentialVault
    vault_env = UnifiedCredentialVault().get_service_environment("billing_bridge", "default", scope=AuthScope())
    assert vault_env is not None
    assert vault_env["auth_scheme"] == "oauth2_client_credentials"

    # 4. Create declarative custom HTTP/RPC service & invoke dry-run + mocked live business error
    custom_resp = http_client.post(
        "/api/protocols/custom/services",
        json={
            "service_id": "wecom_custom",
            "name": "企微消息网关",
            "base_url": "https://qyapi.weixin.qq.com",
            "rpc_profile": {
                "dispatch_mode": "rpc",
                "rpc_path": "/cgi-bin/message/send",
                "action_in": "query",
                "action_param": "method",
                "response_rule": {
                    "mode": "json_field",
                    "success_field": "errcode",
                    "success_values": [0],
                    "error_code_field": "errcode",
                    "error_message_field": "errmsg",
                    "retryable_codes": [45009],
                },
            },
            "auth_scheme": "bearer",
            "auth_secrets": {"token": "gw-token-1"},
            "endpoints": [
                {
                    "operation_id": "sendText",
                    "action": "message.send",
                    "name": "发送文本消息",
                    "http_method": "POST",
                    "fields": [
                        {"name": "touser", "type": "string", "required": True, "in": "body"},
                    ],
                }
            ],
        },
    )
    assert custom_resp.status_code == 200
    assert custom_resp.json()["data"]["protocol_id"] == "custom_http_rpc"

    # Dry-run preview returns redacted preview_url cleanly
    dry_resp = http_client.post(
        "/api/apis/wecom_custom/wecom_custom_sendText/invoke",
        json={"payload": {"touser": "zhangsan"}, "dry_run": True},
    )
    assert dry_resp.status_code == 200
    dry_body = dry_resp.json()
    assert dry_body["dry_run"] is True
    assert "method=message.send" in dry_body["preview_url"]

    # Live call returns HTTP 200 with business errcode=45009 -> normalized failure + retryable
    def _mock_wecom(self_transport, compiled, **kwargs):
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"errcode": 45009, "errmsg": "api freq out of limit"}',
            cost_ms=8,
        )

    monkeypatch.setattr("core.protocols.transport.GuardedHttpTransport.send", _mock_wecom)
    live_resp = http_client.post(
        "/api/apis/wecom_custom/wecom_custom_sendText/invoke",
        json={"payload": {"touser": "zhangsan"}, "dry_run": False},
    )
    assert live_resp.status_code == 200
    live_body = live_resp.json()
    assert live_body["invocation"]["ok"] is False
    assert live_body["invocation"]["error"]["code"] == 45009
    assert live_body["invocation"]["error"]["message"] == "api freq out of limit"
    assert live_body["invocation"]["error"]["retryable"] is True

    # 5. Delete custom service also removes Vault service environment
    del_resp = http_client.delete("/api/protocols/catalog-services/wecom_custom")
    assert del_resp.status_code == 200
    assert UnifiedCredentialVault().list_service_environments("wecom_custom", scope=AuthScope()) == []


def test_saas_oauth2_token_presets_wecom_feishu_dingtalk():
    import base64 as _b64  # keep test self-contained
    assert _b64 is not None
    signer = OAuth2ClientCredentialsSigner()
    ctx = ExecutionContext(auth_scope=AuthScope(issuer="local", tenant_id="saas_t1", subject="u1"))

    # 1. WeCom preset: GET + query corpid/corpsecret -> token injected into ?access_token=...
    observed_wecom: list[dict] = []

    def _wecom_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        observed_wecom.append({"method": compiled.method, "url": compiled.full_url(redact=False)})
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"errcode": 0, "errmsg": "ok", "access_token": "wx-preset-tok", "expires_in": 7200}',
        )

    wecom_prof = ResolvedCredentialProfile(
        env_id="wecom_p",
        env_name="WeCom",
        auth_scheme="oauth2_client_credentials",
        auth_config={"token_preset": "wecom", "token_url": "https://qyapi.weixin.qq.com/cgi-bin/gettoken"},
        auth_secrets={"client_id": "ww123", "client_secret": "wxsec"},
    )
    req_wecom = CompiledHttpRequest(method="POST", base_and_path="https://qyapi.weixin.qq.com/cgi-bin/message/send")
    signer.apply(req_wecom, wecom_prof, include_secrets=True, transport=InMemoryMockTransport(_wecom_handler), ctx=ctx)
    assert observed_wecom[0]["method"] == "GET"
    assert "corpid=ww123" in observed_wecom[0]["url"]
    assert "corpsecret=wxsec" in observed_wecom[0]["url"]
    assert ("access_token", "wx-preset-tok") in req_wecom.query_params

    # 2. Feishu preset: POST JSON app_id/app_secret -> extracts tenant_access_token
    observed_feishu: list[dict] = []

    def _feishu_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        observed_feishu.append({
            "method": compiled.method,
            "body": json.loads((compiled.body_bytes or b"{}").decode("utf-8")),
        })
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"code": 0, "tenant_access_token": "t-feishu-999", "expire": 7200}',
        )

    feishu_prof = ResolvedCredentialProfile(
        env_id="feishu_p",
        env_name="Feishu",
        auth_scheme="oauth2_client_credentials",
        auth_config={
            "token_preset": "feishu",
            "token_url": "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        },
        auth_secrets={"client_id": "cli_a1", "client_secret": "sec_f1"},
    )
    req_feishu = CompiledHttpRequest(method="POST", base_and_path="https://open.feishu.cn/open-apis/im/v1/messages")
    signer.apply(req_feishu, feishu_prof, include_secrets=True, transport=InMemoryMockTransport(_feishu_handler), ctx=ctx)
    assert observed_feishu[0]["method"] == "POST"
    assert observed_feishu[0]["body"] == {"app_id": "cli_a1", "app_secret": "sec_f1"}
    assert req_feishu.headers["Authorization"] == "Bearer t-feishu-999"

    # 3. DingTalk preset: POST JSON appKey/appSecret -> extracts accessToken
    observed_dd: list[dict] = []

    def _dd_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        observed_dd.append(json.loads((compiled.body_bytes or b"{}").decode("utf-8")))
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"accessToken": "dt-tok-888", "expireIn": 7200}',
        )

    dd_prof = ResolvedCredentialProfile(
        env_id="dd_p",
        env_name="DingTalk",
        auth_scheme="oauth2_client_credentials",
        auth_config={"token_preset": "dingtalk", "token_url": "https://api.dingtalk.com/v1.0/oauth2/accessToken"},
        auth_secrets={"client_id": "ding_k1", "client_secret": "ding_s1"},
    )
    req_dd = CompiledHttpRequest(method="POST", base_and_path="https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend")
    signer.apply(req_dd, dd_prof, include_secrets=True, transport=InMemoryMockTransport(_dd_handler), ctx=ctx)
    assert observed_dd[0] == {"appKey": "ding_k1", "appSecret": "ding_s1"}
    assert req_dd.headers["Authorization"] == "Bearer dt-tok-888"


def test_hmac_template_signer_hex_base64_and_redaction():
    import hashlib
    import hmac

    signer = HmacTemplateSigner(clock=lambda: 1700000000.0, nonce_fn=lambda: "nonce123")
    profile = ResolvedCredentialProfile(
        env_id="hmac_gw",
        env_name="HMAC GW",
        auth_scheme="hmac_template",
        auth_config={
            "algorithm": "sha256",
            "encoding": "hex",
            "key_id_header": "X-App-Key",
            "key_id": "app-01",
            "signature_header": "X-Signature",
            "signature_prefix": "HMAC ",
            "timestamp_header": "X-Timestamp",
            "nonce_header": "X-Nonce",
            "string_to_sign": "{method}\n{path}\n{query}\n{timestamp}\n{nonce}\n{body_sha256}",
        },
        auth_secrets={"secret_key": "super-hmac-secret"},
    )

    preview_req = CompiledHttpRequest(
        method="POST",
        base_and_path="https://gw.internal.local/v1/orders",
        query_params=[("b", "2"), ("a", "1")],
        body_bytes=b'{"sku":"S1"}',
    )
    signer.apply(preview_req, profile, include_secrets=False)
    assert preview_req.headers["X-App-Key"] == "app-01"
    assert preview_req.headers["X-Timestamp"] == "1700000000"
    assert preview_req.headers["X-Nonce"] == "nonce123"
    assert preview_req.headers["X-Signature"] == f"HMAC {REDACTED_VALUE}"

    live_req = CompiledHttpRequest(
        method="POST",
        base_and_path="https://gw.internal.local/v1/orders",
        query_params=[("b", "2"), ("a", "1")],
        body_bytes=b'{"sku":"S1"}',
    )
    signer.apply(live_req, profile, include_secrets=True)
    expected_body_hash = hashlib.sha256(b'{"sku":"S1"}').hexdigest()
    expected_sts = f"POST\n/v1/orders\na=1&b=2\n1700000000\nnonce123\n{expected_body_hash}"
    expected_sig = hmac.new(b"super-hmac-secret", expected_sts.encode("utf-8"), hashlib.sha256).hexdigest()
    assert live_req.headers["X-Signature"] == f"HMAC {expected_sig}"


def test_tier2_inherits_tier1_provider_scheme_and_lifecycle_routes(tmp_path, monkeypatch):
    _setup_isolated_db(monkeypatch, tmp_path)
    http_client = TestClient(app)

    # 1. Create a Tier 1 AWS SigV4 profile with default_params
    prof_resp = http_client.post(
        "/api/protocols/provider-profiles",
        json={
            "profile_id": "aws_prod_1",
            "provider": "aws",
            "name": "AWS 主账号",
            "auth_scheme": "aws_sigv4",
            "tag": "PROD",
            "region": "us-east-1",
            "auth_config": {"access_key_id": "AKIA_TEST_123", "service": "sts"},
            "auth_secrets": {"secret_access_key": "aws-secret-xyz"},
            "extra": {"default_params": {"Version": "2011-06-15"}},
            "activate": True,
        },
    )
    assert prof_resp.status_code == 200

    # 2. Import an OpenAPI service linked to provider_profile_id="aws_prod_1" (with auth_type="none")
    oa_spec = json.dumps(
        {
            "openapi": "3.0.3",
            "info": {"title": "AWS STS Proxy", "version": "1.0.0"},
            "servers": [{"url": "https://sts.us-east-1.amazonaws.com"}],
            "paths": {
                "/": {
                    "get": {
                        "operationId": "getCallerIdentity",
                        "summary": "获取 AWS 身份",
                        "parameters": [
                            {"name": "Action", "in": "query", "required": True, "schema": {"type": "string", "default": "GetCallerIdentity"}},
                            {"name": "Version", "in": "query", "required": True, "schema": {"type": "string"}},
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
    )
    imp_resp = http_client.post(
        "/api/protocols/import/services",
        json={
            "raw_content": oa_spec,
            "service_id": "aws_sts_oa",
            "provider_profile_id": "aws_prod_1",
            "auth_type": "none",
        },
    )
    assert imp_resp.status_code == 200

    # Verify resolve_credential_profile inherits aws_sigv4 + secrets + default_params
    resolved = UnifiedCredentialVault().resolve_credential_profile("aws_sts_oa", "openapi_http", scope=AuthScope())
    assert resolved.auth_scheme == "aws_sigv4"
    assert resolved.auth_secrets["secret_access_key"] == "aws-secret-xyz"
    assert resolved.default_params["Version"] == "2011-06-15"

    # Append a cURL endpoint directly into this existing OpenAPI service
    append_oa_resp = http_client.post(
        "/api/protocols/services/aws_sts_oa/endpoints/append",
        json={"raw_content": "curl -X POST https://sts.us-east-1.amazonaws.com/v2/assume -d '{\"RoleArn\":\"arn:aws:iam::1:role/demo\"}'"},
    )
    assert append_oa_resp.status_code == 200
    assert append_oa_resp.json()["data"]["api_count"] == 2

    # 3. Create custom service, inspect via GET, edit it, append cURL endpoint, and add/activate multi-env
    create_custom = http_client.post(
        "/api/protocols/custom/services",
        json={
            "service_id": "erp_bridge",
            "name": "ERP 网关",
            "base_url": "https://erp-prod.internal.local",
            "rpc_profile": {
                "dispatch_mode": "rpc",
                "rpc_path": "/gateway",
                "action_in": "body",
                "action_param": "method",
            },
            "endpoints": [{"operation_id": "getOrder", "action": "order.get", "http_method": "POST"}],
        },
    )
    assert create_custom.status_code == 200

    get_custom = http_client.get("/api/protocols/custom/services/erp_bridge")
    assert get_custom.status_code == 200
    custom_detail = get_custom.json()["data"]
    assert custom_detail["rpc_profile"]["rpc_path"] == "/gateway"
    assert len(custom_detail["environments"]) == 1

    # Verify /api/apis exposes rpc_profile on metadata
    apis_resp = http_client.get("/api/apis?service=erp_bridge")
    assert apis_resp.status_code == 200
    erp_apis = apis_resp.json()["data"]
    assert erp_apis[0]["rpc_profile"]["rpc_path"] == "/gateway"

    # Append another endpoint via cURL into custom_http_rpc service
    append_custom = http_client.post(
        "/api/protocols/services/erp_bridge/endpoints/append",
        json={"raw_content": "curl -X POST https://erp-prod.internal.local/v1/cancel -d '{\"id\":1}'"},
    )
    assert append_custom.status_code == 200
    assert append_custom.json()["data"]["api_count"] == 2

    # Add & activate staging environment on custom_http_rpc service
    add_env = http_client.post(
        "/api/protocols/services/erp_bridge/environments",
        json={
            "env_id": "staging",
            "protocol_id": "custom_http_rpc",
            "name": "预发环境",
            "tag": "STAGE",
            "endpoint": "https://erp-stage.internal.local",
            "activate": True,
        },
    )
    assert add_env.status_code == 200
    dry_stage = http_client.post(
        "/api/apis/erp_bridge/erp_bridge_getOrder/invoke",
        json={"payload": {}, "dry_run": True},
    )
    assert dry_stage.status_code == 200
    assert dry_stage.json()["preview_url"].startswith("https://erp-stage.internal.local/gateway")

    # Unified snapshot_active_env_pins covers BOTH openapi_http and custom_http_rpc services
    pins = UnifiedCredentialVault().snapshot_active_env_pins(AuthScope())
    assert pins["aws_sts_oa"] == "default"
    assert pins["erp_bridge"] == "staging"


def test_endpoint_login_signer_json_cookie_and_response_header_extraction():
    signer = EndpointLoginSigner()
    ctx = ExecutionContext(auth_scope=AuthScope(issuer="local", tenant_id="login_t1", subject="u1"))

    # 1. Custom JSON login ({account, pwd, tenantCode}) -> data.token -> X-Token (no prefix)
    login_bodies: list[dict] = []

    def _json_login_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        login_bodies.append(json.loads((compiled.body_bytes or b"{}").decode("utf-8")))
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"code": 0, "data": {"token": "erp-jwt-111", "expires_in": 3600}}',
        )

    json_profile = ResolvedCredentialProfile(
        env_id="erp_login_json",
        env_name="ERP Login",
        auth_scheme="endpoint_login",
        auth_config={
            "token_url": "https://erp.internal.local/api/auth/login",
            "client_id_param": "account",
            "client_secret_param": "pwd",
            "extra_token_params": {"tenantCode": "t1"},
            "token_source": "json",
            "token_response_path": "data.token",
            "token_in": "header",
            "token_header": "X-Token",
            "token_prefix": "",
        },
        auth_secrets={"username": "admin", "password": "secret-pw"},
    )
    transport_json = InMemoryMockTransport(_json_login_handler)

    preview_req = CompiledHttpRequest(method="GET", base_and_path="https://erp.internal.local/api/orders")
    signer.apply(preview_req, json_profile, include_secrets=False, transport=transport_json, ctx=ctx)
    assert len(login_bodies) == 0
    assert preview_req.headers["X-Token"] == REDACTED_VALUE

    live_req = CompiledHttpRequest(method="GET", base_and_path="https://erp.internal.local/api/orders")
    signer.apply(live_req, json_profile, include_secrets=True, transport=transport_json, ctx=ctx)
    assert login_bodies[0] == {"tenantCode": "t1", "account": "admin", "pwd": "secret-pw"}
    assert live_req.headers["X-Token"] == "erp-jwt-111"

    # 2. Cookie Session login (Set-Cookie: JSESSIONID=...) -> Cookie: JSESSIONID=...
    cookie_profile = ResolvedCredentialProfile(
        env_id="oa_login_cookie",
        env_name="OA Cookie Login",
        auth_scheme="endpoint_login",
        auth_config={
            "token_url": "https://oa.internal.local/login",
            "token_source": "cookie",
            "token_response_cookie": "JSESSIONID",
            "token_in": "cookie",
            "cookie_name": "JSESSIONID",
        },
        auth_secrets={"username": "u1", "password": "p1"},
    )

    def _cookie_login_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        return RawHttpResponse(
            status_code=200,
            headers={"Set-Cookie": "JSESSIONID=sid-999-abc; Path=/; HttpOnly"},
            body=b"OK",
        )

    cookie_req = CompiledHttpRequest(
        method="POST",
        base_and_path="https://oa.internal.local/workflow/start",
        headers={"Cookie": "lang=zh-CN"},
    )
    signer.apply(cookie_req, cookie_profile, include_secrets=True, transport=InMemoryMockTransport(_cookie_login_handler), ctx=ctx)
    assert cookie_req.headers["Cookie"] == "lang=zh-CN; JSESSIONID=sid-999-abc"

    # 3. Response-Header login (X-Auth-Token -> Authorization: Bearer ...)
    hdr_profile = ResolvedCredentialProfile(
        env_id="hdr_login",
        env_name="Header Login",
        auth_scheme="endpoint_login",
        auth_config={
            "token_url": "https://sso.internal.local/login",
            "token_source": "header",
            "token_response_header": "X-Auth-Token",
            "token_in": "header",
            "token_header": "Authorization",
        },
        auth_secrets={"username": "u2", "password": "p2"},
    )

    def _hdr_login_handler(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        return RawHttpResponse(
            status_code=200,
            headers={"X-Auth-Token": "Bearer hdr-tok-777"},
            body=b"",
        )

    hdr_req = CompiledHttpRequest(method="GET", base_and_path="https://sso.internal.local/me")
    signer.apply(hdr_req, hdr_profile, include_secrets=True, transport=InMemoryMockTransport(_hdr_login_handler), ctx=ctx)
    assert hdr_req.headers["Authorization"] == "Bearer hdr-tok-777"


def test_driver_bounded_401_auto_reauth_and_no_infinite_loop():
    driver = OpenApiHttpDriver()
    ctx = ExecutionContext(auth_scope=AuthScope(issuer="local", tenant_id="reauth_t1", subject="u1"))
    op = OperationSpec(
        ref=OperationRef(service_id="oa_reauth", operation_id="getProfile"),
        protocol_id="openapi_http",
        name="获取用户信息",
        http_method="GET",
        path_template="/me",
    )
    profile = ResolvedCredentialProfile(
        env_id="reauth_env_1",
        env_name="Prod",
        endpoint="https://app.internal.local",
        auth_scheme="endpoint_login",
        auth_config={"token_url": "https://app.internal.local/login"},
        auth_secrets={"username": "alice", "password": "pw"},
    )

    # Scenario A: 1st token goes stale -> business gets 401 -> driver invalidates, re-logins once, retries -> 200 OK
    login_count = 0
    biz_tokens_seen: list[str] = []

    def _recover_transport(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        nonlocal login_count
        if compiled.base_and_path.endswith("/login"):
            login_count += 1
            return RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"data": {"token": f"tok-v{login_count}"}}).encode("utf-8"),
            )
        auth_val = compiled.headers.get("Authorization", "")
        biz_tokens_seen.append(auth_val)
        if auth_val == "Bearer tok-v1":
            return RawHttpResponse(status_code=401, headers={"Content-Type": "application/json"}, body=b'{"error":"expired"}')
        return RawHttpResponse(status_code=200, headers={"Content-Type": "application/json"}, body=b'{"user":"alice"}')

    res_ok = driver.execute(op, CanonicalRequest(), profile, InMemoryMockTransport(_recover_transport), ctx=ctx)
    assert res_ok.ok is True
    assert res_ok.payload.data == {"user": "alice"}
    assert login_count == 2
    assert biz_tokens_seen == ["Bearer tok-v1", "Bearer tok-v2"]

    # Scenario B: Persistent 401 stops after at most 1 retry (no infinite loop)
    login_count_b = 0
    biz_count_b = 0
    profile_b = ResolvedCredentialProfile(
        env_id="reauth_env_2",
        env_name="Prod2",
        endpoint="https://app.internal.local",
        auth_scheme="endpoint_login",
        auth_config={"token_url": "https://app.internal.local/login"},
        auth_secrets={"username": "bob", "password": "pw"},
    )

    def _always_401_transport(compiled: CompiledHttpRequest, timeout: float = 15.0) -> RawHttpResponse:
        nonlocal login_count_b, biz_count_b
        if compiled.base_and_path.endswith("/login"):
            login_count_b += 1
            return RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"data": {"token": f"bad-tok-{login_count_b}"}}).encode("utf-8"),
            )
        biz_count_b += 1
        return RawHttpResponse(status_code=401, headers={"Content-Type": "application/json"}, body=b'{"error":"denied"}')

    res_fail = driver.execute(op, CanonicalRequest(), profile_b, InMemoryMockTransport(_always_401_transport), ctx=ctx)
    assert res_fail.ok is False
    assert res_fail.http_status == 401
    assert login_count_b == 2
    assert biz_count_b == 2


def test_preview_redacts_secrets_health_probe_flags_401_403_and_env_clone(tmp_path, monkeypatch):
    _setup_isolated_db(monkeypatch, tmp_path)
    http_client = TestClient(app)

    # 1. /api/protocols/import/preview MUST strip plaintext auth_secrets from suggested_auth
    curl_with_secret = "curl -X POST https://api.secret-test.local/v1/items -H 'Authorization: Bearer top-secret-curl-tok' -d '{\"a\":1}'"
    prev_resp = http_client.post("/api/protocols/import/preview", json={"raw_content": curl_with_secret})
    assert prev_resp.status_code == 200
    s_auth = prev_resp.json()["data"]["suggested_auth"]
    assert s_auth["auth_type"] == "bearer"
    assert s_auth["has_secret"] is True
    assert "auth_secrets" not in s_auth
    assert "top-secret-curl-tok" not in prev_resp.text

    # 2. OpenApiHttpDriver.test_connection: 401/403 -> ok=False; 200/404 -> ok=True; failed token login -> graceful ok=False
    driver = OpenApiHttpDriver()
    bearer_prof = ResolvedCredentialProfile(
        env_id="probe_e",
        env_name="Probe",
        endpoint="https://probe.internal.local",
        auth_scheme="bearer",
        auth_secrets={"token": "bad-tok"},
    )
    hc_401 = driver.test_connection("probe_svc", bearer_prof, InMemoryMockTransport(responses=[RawHttpResponse(status_code=401)]))
    assert hc_401.ok is False
    assert hc_401.http_status == 401
    assert "鉴权被拒绝" in hc_401.error_message

    hc_403 = driver.test_connection("probe_svc", bearer_prof, InMemoryMockTransport(responses=[RawHttpResponse(status_code=403)]))
    assert hc_403.ok is False
    assert hc_403.http_status == 403

    hc_404 = driver.test_connection("probe_svc", bearer_prof, InMemoryMockTransport(responses=[RawHttpResponse(status_code=404)]))
    assert hc_404.ok is True

    login_fail_prof = ResolvedCredentialProfile(
        env_id="probe_login_fail",
        env_name="Probe Login Fail",
        endpoint="https://probe.internal.local",
        auth_scheme="endpoint_login",
        auth_config={"token_url": "https://probe.internal.local/login"},
        auth_secrets={"username": "u", "password": "wrong"},
    )
    hc_login_err = driver.test_connection(
        "probe_login_svc",
        login_fail_prof,
        InMemoryMockTransport(responses=[RawHttpResponse(status_code=401, body=b'{"msg":"invalid password"}')]),
    )
    assert hc_login_err.ok is False
    assert "令牌获取失败" in hc_login_err.error_message

    # 3. POST /api/protocols/services/{id}/environments with clone_from_env_id preserves auth + rpc_profile
    create_resp = http_client.post(
        "/api/protocols/custom/services",
        json={
            "service_id": "clone_gw",
            "name": "克隆环境测试网关",
            "base_url": "https://prod.clone.internal",
            "rpc_profile": {"dispatch_mode": "rpc", "rpc_path": "/gw", "action_in": "header", "action_param": "X-Op"},
            "auth_scheme": "bearer",
            "auth_secrets": {"token": "prod-tok-1"},
            "default_params": {"tenant": "main"},
            "endpoints": [{"operation_id": "ping", "action": "sys.ping", "http_method": "POST"}],
        },
    )
    assert create_resp.status_code == 200

    # Clone into staging without respecifying auth_scheme or rpc_profile (uses staging secret override)
    clone_resp = http_client.post(
        "/api/protocols/services/clone_gw/environments",
        json={
            "env_id": "staging",
            "protocol_id": "custom_http_rpc",
            "name": "预发环境",
            "tag": "STAGE",
            "endpoint": "https://stage.clone.internal",
            "clone_from_env_id": "default",
            "auth_secrets": {"token": "stage-tok-2"},
            "activate": True,
        },
    )
    assert clone_resp.status_code == 200
    cloned_resolved = UnifiedCredentialVault().resolve_credential_profile(
        "clone_gw", "custom_http_rpc", env_id="staging", scope=AuthScope(), include_secrets=True
    )
    assert cloned_resolved.auth_scheme == "bearer"
    assert cloned_resolved.auth_secrets["token"] == "stage-tok-2"
    assert cloned_resolved.extra["rpc_profile"]["rpc_path"] == "/gw"
    assert cloned_resolved.default_params["tenant"] == "main"
