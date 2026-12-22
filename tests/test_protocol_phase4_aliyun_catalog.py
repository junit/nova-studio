"""Phase 4 tests: Alibaba Cloud metadata catalog parser, store tenant isolation, registry overlay & invoke flow."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import app
from core import config as config_module
from core.openapi_store import reset_openapi_schema_cache
from core.protocols import RawHttpResponse, reset_unified_vault_schema_cache
from core.protocols.catalogs import (
    ProtocolCatalogStore,
    parse_aliyun_metadata_catalog,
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
    db_file = tmp_path / "phase4.sqlite3"
    legacy_cfg = tmp_path / "legacy_config.json"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_ENV_STORE", "vault")
    encoded_key = base64.urlsafe_b64encode(b"A" * 32).decode("ascii")
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", encoded_key)
    monkeypatch.delenv("NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS", raising=False)
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(legacy_cfg))
    reset_unified_vault_schema_cache()
    reset_openapi_schema_cache()
    reset_protocol_catalog_schema_cache()
    registry.reload()
    return db_file


def _build_ecs_rpc_meta() -> dict:
    return {
        "info": {
            "product": "Ecs",
            "version": "2014-05-26",
            "style": "RPC",
            "title": "阿里云 ECS 测试",
            "endpoint": "ecs.cn-hangzhou.aliyuncs.com",
        },
        "directories": [
            {
                "title": "实例管理",
                "children": [
                    {"title": "查询实例", "apis": ["DescribeInstances"]},
                    {"title": "销毁实例", "apis": ["DeleteInstance"]},
                ],
            }
        ],
        "components": {
            "schemas": {
                "RegionIdSchema": {
                    "type": "string",
                    "description": "地域 ID",
                    "example": "cn-hangzhou",
                    "required": True,
                },
                "InstanceSummary": {
                    "type": "object",
                    "required": ["InstanceId"],
                    "properties": {
                        "InstanceId": {"type": "string", "description": "实例 ID"},
                        "Status": {"type": "string", "description": "实例状态"},
                    },
                },
            }
        },
        "apis": {
            "DescribeInstances": {
                "name": "DescribeInstances",
                "title": "查询 ECS 实例列表",
                "summary": "分页查询当前地域下的 ECS 实例",
                "methods": ["POST"],
                "style": "rpc",
                "parameters": [
                    {
                        "name": "RegionId",
                        "in": "query",
                        "schema": {"$ref": "#/components/schemas/RegionIdSchema"},
                    },
                    {
                        "name": "PageSize",
                        "in": "query",
                        "schema": {"type": "integer", "default": 10, "description": "每页数量"},
                    },
                ],
                "responses": {
                    "200": {
                        "description": "查询成功",
                        "schema": {
                            "type": "object",
                            "properties": {
                                "RequestId": {"type": "string", "description": "请求 ID"},
                                "Instances": {
                                    "type": "object",
                                    "properties": {
                                        "Instance": {
                                            "type": "array",
                                            "items": {"$ref": "#/components/schemas/InstanceSummary"},
                                        }
                                    },
                                },
                            },
                        },
                    }
                },
            },
            "DeleteInstance": {
                "name": "DeleteInstance",
                "title": "释放 ECS 实例",
                "methods": ["POST"],
                "style": "rpc",
                "parameters": [
                    {
                        "name": "InstanceId",
                        "in": "query",
                        "schema": {"type": "string", "required": True, "description": "实例 ID"},
                    }
                ],
            },
        },
    }


def _build_cs_roa_meta() -> dict:
    return {
        "info": {
            "product": "Cs",
            "version": "2015-12-15",
            "style": "ROA",
            "title": "阿里云 ACK 容器服务",
            "endpoint": "cs.cn-hangzhou.aliyuncs.com",
        },
        "apis": {
            "DescribeClusterDetail": {
                "name": "DescribeClusterDetail",
                "title": "查询集群详情",
                "style": "roa",
                "methods": ["GET"],
                "path": "/clusters/{ClusterId}",
                "parameters": [
                    {
                        "name": "ClusterId",
                        "in": "path",
                        "schema": {"type": "string", "required": True, "description": "集群 ID"},
                    }
                ],
            },
            "ScaleCluster": {
                "name": "ScaleCluster",
                "title": "扩容集群节点池",
                "style": "roa",
                "methods": ["PUT"],
                "path": "/clusters/{ClusterId}",
                "parameters": [
                    {
                        "name": "ClusterId",
                        "in": "path",
                        "schema": {"type": "string", "required": True},
                    },
                    {
                        "name": "body",
                        "in": "body",
                        "schema": {
                            "type": "object",
                            "required": ["count"],
                            "properties": {
                                "count": {"type": "integer", "description": "目标节点数", "example": 3}
                            },
                        },
                    },
                ],
            },
        },
    }


def test_parse_aliyun_metadata_catalog_rpc_and_roa():
    rpc_built = parse_aliyun_metadata_catalog(_build_ecs_rpc_meta(), product="Ecs", version="2014-05-26")
    assert rpc_built["service_id"] == "ecs"
    assert rpc_built["high_risk_count"] == 1
    by_id = {ep["api_id"]: ep for ep in rpc_built["endpoints"]}

    desc = by_id["ecs_DescribeInstances"]
    assert desc["protocol"] == "aliyun_acs3"
    assert desc["style"] == "rpc"
    assert desc["path"] == ["实例管理", "查询实例"]
    assert desc["category"] == "实例管理"
    assert desc["subcategory"] == "查询实例"
    assert desc["is_destructive"] is False
    assert desc["access_level"] == "read"
    assert desc["param_locations"]["RegionId"] == "query"
    assert desc["sample_payload"]["RegionId"] == "cn-hangzhou"
    assert len(desc["response_specs"]) >= 1

    dele = by_id["ecs_DeleteInstance"]
    assert dele["is_destructive"] is True
    assert dele["access_level"] == "high_risk"

    roa_built = parse_aliyun_metadata_catalog(_build_cs_roa_meta(), product="Cs", version="2015-12-15")
    roa_by_id = {ep["api_id"]: ep for ep in roa_built["endpoints"]}
    detail = roa_by_id["cs_DescribeClusterDetail"]
    assert detail["style"] == "roa"
    assert detail["http_method"] == "GET"
    assert detail["path_template"] == "/clusters/{ClusterId}"
    assert detail["param_locations"]["ClusterId"] == "path"

    scale = roa_by_id["cs_ScaleCluster"]
    assert scale["http_method"] == "PUT"
    assert scale["param_locations"]["ClusterId"] == "path"
    assert scale["param_locations"]["count"] == "body"


def test_protocol_catalog_store_tenant_isolation(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    store = ProtocolCatalogStore(db_path=str(db_file))
    built = parse_aliyun_metadata_catalog(_build_ecs_rpc_meta(), product="Ecs", version="2014-05-26")

    scope_a = AuthScope(issuer="https://idp.test", tenant_id="tenant_a", subject="alice")
    scope_b = AuthScope(issuer="https://idp.test", tenant_id="tenant_b", subject="bob")

    store.upsert_service(
        service_id="ecs",
        protocol_id="aliyun_acs3",
        provider="alibaba_cloud",
        product="Ecs",
        name=built["name"],
        short_name=built["short_name"],
        description=built["description"],
        default_version=built["version"],
        endpoint=built["endpoint"],
        doc_url=built["doc_url"],
        spec_hash=built["spec_hash"],
        catalog=built["endpoints"],
        high_risk_count=built["high_risk_count"],
        scope=scope_a,
    )

    assert len(store.list_services(scope=scope_a)) == 1
    assert store.list_services(scope=scope_b) == []
    assert store.get_service("ecs", scope=scope_b) is None
    assert store.delete_service("ecs", scope=scope_b) is False
    assert store.delete_service("ecs", scope=scope_a) is True
    assert store.list_services(scope=scope_a) == []


def test_end_to_end_aliyun_import_catalog_dry_run_and_cleanup(tmp_path, monkeypatch):
    _setup_isolated_db(monkeypatch, tmp_path)
    client = TestClient(app)

    # 1. 配置并激活阿里云 Tier 1 共享凭据
    prof_res = client.post(
        "/api/protocols/provider-profiles",
        json={
            "profile_id": "ali-prod-e2e",
            "provider": "alibaba_cloud",
            "name": "阿里云生产测试账号",
            "tag": "PROD",
            "visibility": "tenant",
            "region": "cn-hangzhou",
            "auth_scheme": "acs3_hmac_sha256",
            "auth_config": {"access_key_id": "LTAI_PHASE4_AK"},
            "auth_secrets": {"access_key_secret": "PHASE4_SECRET_KEY"},
            "activate": True,
        },
    )
    assert prof_res.status_code == 200
    assert prof_res.json()["data"]["has_credentials"] is True

    # 2. 通过离线 JSON 导入阿里云 ECS 目录
    imp_res = client.post(
        "/api/protocols/aliyun/products/import",
        json={
            "product": "Ecs",
            "version": "2014-05-26",
            "service_id": "ecs",
            "name": "阿里云 ECS 测试",
            "endpoint": "ecs.cn-hangzhou.aliyuncs.com",
            "meta_content": json.dumps(_build_ecs_rpc_meta()),
        },
    )
    assert imp_res.status_code == 200
    assert imp_res.json()["data"]["api_count"] == 2

    # 3. 校验 /api/protocols/catalog-services 与 /api/services
    cat_res = client.get("/api/protocols/catalog-services")
    assert cat_res.status_code == 200
    cat_by_id = {s["service_id"]: s for s in cat_res.json()["data"]}
    assert "ecs" in cat_by_id
    assert cat_by_id["ecs"]["protocol_id"] == "aliyun_acs3"

    svcs_res = client.get("/api/services")
    assert svcs_res.status_code == 200
    svcs_by_id = {s["id"]: s for s in svcs_res.json()["data"]}
    assert "ecs" in svcs_by_id
    assert svcs_by_id["ecs"]["protocol"] == "aliyun_acs3"
    assert svcs_by_id["ecs"]["protocol_id"] == "aliyun_acs3"
    assert svcs_by_id["ecs"]["provider"] == "alibaba_cloud"
    assert svcs_by_id["ecs"]["capabilities"]["credential_scope_mode"] == "provider_shared"

    # 4. 校验 /api/apis?service=ecs 元数据
    apis_res = client.get("/api/apis?service=ecs")
    assert apis_res.status_code == 200
    ecs_apis = {a["api_id"]: a for a in apis_res.json()["data"]}
    assert "ecs_DescribeInstances" in ecs_apis
    desc_meta = ecs_apis["ecs_DescribeInstances"]
    assert desc_meta["protocol"] == "aliyun_acs3"
    assert desc_meta["style"] == "rpc"
    assert desc_meta["http_method"] == "POST"
    assert desc_meta["path_template"] == "/"
    assert desc_meta["param_locations"]["RegionId"] == "query"
    assert len(desc_meta["response_specs"]) >= 1

    # 5. 执行干跑预览，验证 ACS3-HMAC-SHA256 签名头与 Action/Version 注入
    inv_res = client.post(
        "/api/apis/ecs/ecs_DescribeInstances/invoke",
        json={
            "payload": {},
            "dry_run": True,
            "request_options": {
                "query_params": [
                    {"key": "RegionId", "value": "cn-hangzhou", "enabled": True},
                    {"key": "PageSize", "value": "10", "enabled": True},
                ]
            },
        },
    )
    assert inv_res.status_code == 200
    inv_json = inv_res.json()
    assert inv_json["dry_run"] is True
    assert inv_json["protocol"] == "aliyun_acs3"
    assert "RegionId=cn-hangzhou" in inv_json["preview_url"]
    lower_headers = {k.lower(): v for k, v in (inv_json.get("headers") or {}).items()}
    assert lower_headers.get("x-acs-action") == "DescribeInstances"
    assert lower_headers.get("x-acs-version") == "2014-05-26"
    assert str(lower_headers.get("authorization", "")).startswith("ACS3-HMAC-SHA256 Credential=LTAI_PHASE4_AK")

    # 6. 校验 /api/protocols/services/ecs/test 返回顶层 is_ok（离线 mock 阿里云 STS GetCallerIdentity）
    monkeypatch.setattr(
        "core.protocols.transport.GuardedHttpTransport.send",
        lambda self, compiled, **kwargs: RawHttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=b'{"AccountId":"123456","Arn":"acs:ram::123456:user/dev","RequestId":"req-sts-1"}',
            cost_ms=5,
        ),
    )
    test_res = client.post("/api/protocols/services/ecs/test", json={"protocol_id": "aliyun_acs3"})
    assert test_res.status_code == 200
    assert test_res.json()["is_ok"] is True

    # 7. 删除并验证从 /api/services 移除
    del_res = client.delete("/api/protocols/catalog-services/ecs")
    assert del_res.status_code == 200
    svcs_after = {s["id"]: s for s in client.get("/api/services").json()["data"]}
    assert "ecs" not in svcs_after
