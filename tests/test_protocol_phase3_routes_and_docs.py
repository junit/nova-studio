"""Phase 3 tests: OpenAPI response docs, Aliyun doc skeleton, scoped resolution, redaction, and /api/protocols/* routes."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from apis.base import BaseTimApi, Field
from app import app
from core import config as config_module
from core.agent.tool_cloud import CloudCallTool
from core.cloud_policy import redact_cloud_preview, resolve_cloud_api
from core.doc_syncer import doc_sync_manager
from core.openapi_importer import build_openapi_catalog, parse_spec_text
from core.openapi_store import OpenApiServiceStore, reset_openapi_schema_cache
from core.protocols import UnifiedCredentialVault, reset_unified_vault_schema_cache
from core.registry import DynamicTimApi, registry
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
    db_file = tmp_path / "phase3.sqlite3"
    legacy_cfg = tmp_path / "legacy_config.json"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("TC_STUDIO_ENV_STORE", "vault")
    encoded_key = base64.urlsafe_b64encode(b"Q" * 32).decode("ascii")
    monkeypatch.setenv("TC_STUDIO_CREDENTIAL_MASTER_KEY", encoded_key)
    monkeypatch.delenv("TC_STUDIO_CREDENTIAL_PREVIOUS_KEYS", raising=False)
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(legacy_cfg))
    reset_unified_vault_schema_cache()
    reset_openapi_schema_cache()
    return db_file


def _import_service(db_file: Path, scope: AuthScope, service_id: str, url: str) -> None:
    spec = {
        "openapi": "3.0.3",
        "info": {"title": f"Service {service_id}", "version": "1.0.0"},
        "servers": [{"url": url}],
        "paths": {
            "/users/{userId}": {
                "get": {
                    "operationId": "getUser",
                    "summary": f"{service_id} 获取用户",
                    "parameters": [
                        {
                            "name": "userId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                            "description": "用户 ID",
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "查询成功",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["id", "status"],
                                        "properties": {
                                            "id": {"type": "string", "description": "用户唯一标识"},
                                            "status": {"type": "string", "description": "账号状态"},
                                            "items": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                                "description": "权限标签",
                                            },
                                        },
                                    },
                                    "example": {"id": "u-100", "status": "ACTIVE", "items": ["admin"]},
                                }
                            },
                        },
                        "404": {
                            "description": "用户不存在",
                            "content": {
                                "application/json": {
                                    "example": {"code": "NOT_FOUND", "message": "User not found"}
                                }
                            },
                        },
                        "422": {"description": "参数格式错误"},
                    },
                }
            }
        },
    }
    doc = parse_spec_text(json.dumps(spec))
    built = build_openapi_catalog(
        doc,
        service_id=service_id,
        service_name=f"服务 {service_id}",
        base_url=url,
    )
    store = OpenApiServiceStore(db_path=str(db_file))
    store.upsert_service(
        service_id=service_id,
        name=f"服务 {service_id}",
        short_name=service_id,
        description="Test service",
        base_url=url,
        auth_type="bearer",
        auth_config={},
        auth_secrets={"token": f"tok-{service_id}-prod"},
        catalog=built["endpoints"],
        spec_hash=built["spec_hash"],
        env_name="生产环境",
        env_tag="PROD",
        scope=scope,
    )
    store.upsert_environment(
        service_id,
        env_id="staging",
        name="预发环境",
        tag="STAGING",
        base_url=url.replace("prod.", "staging."),
        auth_type="bearer",
        auth_config={},
        auth_secrets={"token": f"tok-{service_id}-staging"},
        activate=False,
        scope=scope,
    )


def test_openapi_response_specs_extraction_and_doc_rendering(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="t-docs", subject="u1")
    _import_service(db_file, scope, "users_oa", "https://prod.users.internal")

    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        api_inst = registry.get_api("getUser", service_type="users_oa")
        assert isinstance(api_inst, DynamicTimApi)
        meta = api_inst.to_metadata()
        assert meta["protocol_id"] == "openapi_http"
        assert len(meta["response_specs"]) == 3

        doc = doc_sync_manager.get_doc_for_api(meta)
        assert doc["source_mode"] == "openapi"
        field_names = [f["name"] for f in doc["response_body_fields"]]
        assert field_names == ["id", "status", "items"]
        assert len(doc["response_examples"]) == 2
        assert "HTTP 200" in doc["response_examples"][0]["title"]
        assert '"status": "ACTIVE"' in doc["response_examples"][0]["clean_json"]

        err_codes = {item["code"]: item["description"] for item in doc["error_codes"]}
        assert err_codes["404"] == "用户不存在"
        assert err_codes["422"] == "参数格式错误"


def test_aliyun_acs3_doc_skeleton_and_redaction():
    meta = {
        "api_id": "cs_DescribeClusterDetail",
        "service_type": "cs",
        "protocol": "aliyun_acs3",
        "protocol_id": "aliyun_acs3",
        "name": "查询 ACK 集群详情",
        "http_method": "GET",
        "path_template": "/clusters/{ClusterId}",
        "param_locations": {"ClusterId": "path"},
        "endpoint": "cs.cn-hangzhou.aliyuncs.com",
        "action": "DescribeClusterDetail",
        "version": "2015-12-15",
        "description": "获取集群配置详情",
        "fields": [
            {"name": "ClusterId", "type": "string", "required": True, "location": "path", "help_text": "集群 ID"}
        ],
    }
    doc = doc_sync_manager.get_doc_for_api(meta)
    assert doc["source_mode"] == "aliyun_acs3"
    assert doc["request_url_sample"] == "GET https://cs.cn-hangzhou.aliyuncs.com/clusters/{ClusterId}"
    param_names = [p["name"] for p in doc["url_params"]]
    assert "x-acs-action" in param_names
    assert "Authorization" in param_names
    assert "ClusterId" in param_names
    assert any("Throttling" in item["code"] for item in doc["error_codes"])

    # Redaction strips ACS3 Authorization & x-acs-security-token
    raw_preview = {
        "preview_url": "https://ecs.cn-hangzhou.aliyuncs.com/",
        "headers": {
            "Authorization": "ACS3-HMAC-SHA256 Credential=LTAI_SECRET_ID,SignedHeaders=host,Signature=deadbeef999",
            "x-acs-security-token": "STS.SecretValueXYZ",
        },
        "curl_command": (
            'curl -X POST "https://ecs.cn-hangzhou.aliyuncs.com/" '
            '-H "Authorization: ACS3-HMAC-SHA256 Credential=LTAI_SECRET_ID,SignedHeaders=host,Signature=deadbeef999" '
            '-H "x-acs-security-token: STS.SecretValueXYZ"'
        ),
    }
    redacted = redact_cloud_preview(raw_preview)
    assert "LTAI_SECRET_ID" not in redacted["headers"]["Authorization"]
    assert "deadbeef999" not in redacted["headers"]["Authorization"]
    assert redacted["headers"]["x-acs-security-token"] == "<redacted>"
    assert "LTAI_SECRET_ID" not in redacted["curl_command"]
    assert "deadbeef999" not in redacted["curl_command"]
    assert "STS.SecretValueXYZ" not in redacted["curl_command"]


def test_service_scoped_registry_and_policy_prevent_cross_service_collision(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="t-col", subject="u1")
    _import_service(db_file, scope, "svc_alpha", "https://prod.alpha.internal")
    _import_service(db_file, scope, "svc_beta", "https://prod.beta.internal")

    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        alpha = registry.get_api("getUser", service_type="svc_alpha")
        beta = registry.get_api("getUser", service_type="svc_beta")
        missing = registry.get_api("getUser", service_type="svc_nonexistent")
        assert alpha is not None and alpha.service_type == "svc_alpha"
        assert beta is not None and beta.service_type == "svc_beta"
        assert missing is None

        resolved_alpha = resolve_cloud_api("getUser", service="svc_alpha")
        resolved_beta = resolve_cloud_api("svc_beta/getUser")
        assert resolved_alpha is not None and resolved_alpha.service_type == "svc_alpha"
        assert resolved_beta is not None and resolved_beta.service_type == "svc_beta"


def test_cloud_call_tool_locks_env_via_unified_vault_for_aliyun(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="t-tool", subject="op1")

    vault = UnifiedCredentialVault(db_path=str(db_file))
    vault.upsert_provider_profile(
        profile_id="ali-staging",
        provider="alibaba_cloud",
        name="阿里云预发",
        tag="STAGING",
        region="cn-hangzhou",
        auth_scheme="aliyun_acs3",
        auth_secrets={"access_key_id": "LTAI_T", "access_key_secret": "SEC_T"},
        activate=True,
        scope=scope,
    )

    class _AliyunDeleteClusterApi(BaseTimApi):
        api_id = "cs_DeleteCluster"
        name = "删除集群"
        service_type = "cs"
        protocol = "aliyun_acs3"
        http_method = "DELETE"
        path_template = "/clusters/{ClusterId}"
        service_name = "cs"
        command = "DeleteCluster"
        action = "DeleteCluster"
        version = "2015-12-15"
        is_destructive = True
        access_level = "high_risk"
        fields = [Field(name="ClusterId", label="集群ID", location="path", required=True)]

    monkeypatch.setattr("core.agent.tool_cloud.resolve_cloud_api", lambda target, service=None: _AliyunDeleteClusterApi())
    captured_approvals: list[dict] = []

    def _approval_requester(req_data: dict) -> str:
        captured_approvals.append(req_data)
        return "reject"

    tool = CloudCallTool(approval_requester=_approval_requester)
    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        out = tool.forward("cs_DeleteCluster", {"ClusterId": "c-del-1"}, service="cs")

    assert out["ActionStatus"] == "CANCELLED"
    assert len(captured_approvals) == 1
    assert captured_approvals[0]["environment_id"] == "ali-staging"
    assert "目标环境: [STAGING] 阿里云预发" in captured_approvals[0]["target_summary"]


def test_protocol_routes_and_scoped_invoke_and_capabilities(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    scope = AuthScope()  # local dev default
    _import_service(db_file, scope, "scoped_oa", "https://prod.scoped.internal")

    client = TestClient(app)

    # 1. GET /api/protocols/capabilities
    caps_res = client.get("/api/protocols/capabilities")
    assert caps_res.status_code == 200
    caps = {c["protocol_id"]: c for c in caps_res.json()["data"]}
    assert {"tc_im_v4", "tc_api3", "openapi_http", "aliyun_acs3"}.issubset(caps.keys())
    assert caps["aliyun_acs3"]["provider"] == "alibaba_cloud"

    # 2. GET /api/services includes protocol_id and capabilities
    svcs_res = client.get("/api/services")
    assert svcs_res.status_code == 200
    svcs = {s["id"]: s for s in svcs_res.json()["data"]}
    assert svcs["im"]["protocol_id"] == "tc_im_v4"
    assert svcs["im"]["capabilities"]["credential_scope_mode"] == "service_scoped"
    assert svcs["scoped_oa"]["protocol_id"] == "openapi_http"
    assert svcs["scoped_oa"]["capabilities"]["supports_path_params"] is True

    # 3. Tier 1 + Tier 2 Vault HTTP CRUD + migration
    up_prof = client.post(
        "/api/protocols/provider-profiles",
        json={
            "profile_id": "ali-dev",
            "provider": "alibaba_cloud",
            "name": "阿里云测试账号",
            "tag": "TEST",
            "region": "cn-hangzhou",
            "auth_scheme": "aliyun_acs3",
            "auth_secrets": {"access_key_id": "LTAI_ROUTE", "access_key_secret": "SEC_ROUTE"},
            "activate": True,
        },
    )
    assert up_prof.status_code == 200
    assert up_prof.json()["data"]["has_credentials"] is True

    up_svc_env = client.post(
        "/api/protocols/services/ecs/environments",
        json={
            "env_id": "ecs-hz",
            "protocol_id": "aliyun_acs3",
            "name": "ECS 杭州内网",
            "tag": "TEST",
            "provider_profile_id": "ali-dev",
            "endpoint": "ecs-vpc.cn-hangzhou.aliyuncs.com",
            "activate": True,
        },
    )
    assert up_svc_env.status_code == 200

    envs_res = client.get("/api/protocols/environments")
    assert envs_res.status_code == 200
    env_data = envs_res.json()["data"]
    assert any(p["profile_id"] == "ali-dev" for p in env_data["provider_profiles"])
    assert any(
        e["service_id"] == "ecs" and e["env_id"] == "ecs-hz"
        for e in env_data["service_environments"]
    )
    assert any(
        e["service_id"] == "scoped_oa" and e["env_id"] == "staging"
        for e in env_data["service_environments"]
    )

    mig_res = client.post("/api/protocols/vault/migrate")
    assert mig_res.status_code == 200
    mig_data = mig_res.json()["data"]
    assert mig_data["service_environments"] + mig_data["skipped"] >= 2

    del_svc = client.delete("/api/protocols/services/ecs/environments/ecs-hz")
    assert del_svc.status_code == 200
    del_prof = client.delete("/api/protocols/provider-profiles/ali-dev")
    assert del_prof.status_code == 200

    # 4. Canonical scoped invoke route /api/apis/{service_id}/{operation_id}/invoke with env_id pinning
    dry_res = client.post(
        "/api/apis/scoped_oa/getUser/invoke",
        json={
            "dry_run": True,
            "env_id": "staging",
            "request_options": {"path_params": {"userId": "u-42"}},
        },
    )
    assert dry_res.status_code == 200
    body = dry_res.json()
    assert body["protocol"] == "openapi"
    assert body["protocol_id"] == "openapi_http"
    assert body["service_type"] == "scoped_oa"
    assert body["preview_url"] == "https://staging.scoped.internal/users/u-42"

    # Legacy route still matches identically
    legacy_res = client.post(
        "/api/apis/scoped_oa_getUser/invoke",
        json={
            "dry_run": True,
            "env_id": "staging",
            "request_options": {"path_params": {"userId": "u-42"}},
        },
    )
    assert legacy_res.status_code == 200
    assert legacy_res.json()["preview_url"] == "https://staging.scoped.internal/users/u-42"
