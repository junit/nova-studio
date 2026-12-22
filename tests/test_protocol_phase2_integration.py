"""Phase 2 integration tests: UnifiedCredentialVault, UniversalCloudClient, TaskRunner, MCP, and DurableApprovals."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path
import time

import pytest

from apis.base import BaseApi, Field
from core import config as config_module
from core import task_runner as task_runner_mod
from core.agent.durable_approvals import (
    SqliteDurableApprovalStore,
    compute_action_digest,
    execute_approved_cloud_action,
)
from core.cloud_client import UniversalCloudClient
from core.cloud_policy import CloudAccessPolicy
from core.mcp_server.policy import CloudMcpPolicy
from core.mcp_server.server import CloudMcpGateway
from core.openapi_importer import build_openapi_catalog, parse_spec_text
from core.openapi_store import OpenApiServiceStore, reset_openapi_schema_cache
from core.protocols import (
    CanonicalRequest,
    InMemoryMockTransport,
    OperationRef,
    OperationSpec,
    RawHttpResponse,
    UnifiedCredentialVault,
    reset_unified_vault_schema_cache,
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


def _setup_isolated_env(monkeypatch, tmp_path: Path) -> Path:
    db_file = tmp_path / "phase2.sqlite3"
    legacy_cfg = tmp_path / "legacy_config.json"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_ENV_STORE", "vault")
    encoded_key = base64.urlsafe_b64encode(b"P" * 32).decode("ascii")
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", encoded_key)
    monkeypatch.delenv("NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS", raising=False)
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(legacy_cfg))
    monkeypatch.setattr(task_runner_mod, "IDEMPOTENCY_DB_PATH", str(db_file))
    monkeypatch.setattr(task_runner_mod, "RESULTS_DIR", str(tmp_path / "batch_results"))
    reset_unified_vault_schema_cache()
    reset_openapi_schema_cache()
    return db_file


def _import_pet_openapi_service(db_file: Path, scope: AuthScope, service_id: str = "pet_oa") -> None:
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Pet Service", "version": "1.0.0"},
        "servers": [{"url": "https://prod.pets.internal"}],
        "paths": {
            "/pets": {
                "post": {
                    "operationId": "createPet",
                    "summary": "创建宠物",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string"}},
                                    "required": ["name"],
                                }
                            }
                        },
                    },
                }
            },
            "/pets/{petId}": {
                "delete": {
                    "operationId": "deletePet",
                    "summary": "删除宠物",
                    "parameters": [
                        {"name": "petId", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                }
            },
        },
    }
    doc = parse_spec_text(json.dumps(spec))
    built = build_openapi_catalog(
        doc,
        service_id=service_id,
        service_name="宠物服务",
        base_url="https://prod.pets.internal",
    )
    store = OpenApiServiceStore(db_path=str(db_file))
    store.upsert_service(
        service_id=service_id,
        name="宠物服务",
        short_name="PetOA",
        description="Test OpenAPI service",
        base_url="https://prod.pets.internal",
        auth_type="bearer",
        auth_config={},
        auth_secrets={"token": "prod-secret-token-xyz"},
        catalog=built["endpoints"],
        spec_hash=built["spec_hash"],
        env_name="生产环境",
        env_tag="PROD",
        scope=scope,
    )
    # Add an explicit `prod` env and a second `test` environment (active)
    store.upsert_environment(
        service_id,
        env_id="prod",
        name="生产环境",
        tag="PROD",
        base_url="https://prod.pets.internal",
        auth_type="bearer",
        auth_config={},
        auth_secrets={"token": "prod-secret-token-xyz"},
        activate=False,
        scope=scope,
    )
    store.upsert_environment(
        service_id,
        env_id="test",
        name="测试环境",
        tag="TEST",
        base_url="https://test.pets.internal",
        auth_type="bearer",
        auth_config={},
        auth_secrets={"token": "test-secret-token-123"},
        activate=True,
        scope=scope,
    )


def test_unified_vault_two_tier_resolution_and_tenant_isolation(tmp_path, monkeypatch):
    db_file = _setup_isolated_env(monkeypatch, tmp_path)
    vault = UnifiedCredentialVault(db_path=str(db_file))
    scope_a = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-a", subject="alice")
    scope_b = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-b", subject="bob")

    # Tier 1: Alibaba Cloud provider-shared profile
    vault.upsert_provider_profile(
        profile_id="ali-prod",
        provider="alibaba_cloud",
        name="阿里云生产账号",
        tag="PROD",
        region="cn-hangzhou",
        auth_scheme="aliyun_acs3",
        auth_secrets={
            "access_key_id": "LTAI_TENANT_A",
            "access_key_secret": "SECRET_TENANT_A",
            "security_token": "STS_TOKEN_A",
        },
        activate=True,
        scope=scope_a,
    )

    # Masked update preserves existing secrets
    vault.upsert_provider_profile(
        profile_id="ali-prod",
        provider="alibaba_cloud",
        name="阿里云生产账号(改名)",
        tag="PROD",
        region="cn-shanghai",
        auth_scheme="aliyun_acs3",
        auth_secrets={
            "access_key_id": "LTAI_******",
            "access_key_secret": "******",
            "security_token": "STS_******",
        },
        scope=scope_a,
    )

    # Tier 2: Service environment inheriting Tier 1 with custom endpoint override
    vault.upsert_service_environment(
        service_id="ecs",
        env_id="ecs-vpc",
        protocol_id="aliyun_acs3",
        name="ECS 内网端点",
        tag="PROD",
        provider_profile_id="ali-prod",
        endpoint="ecs-vpc.cn-shanghai.aliyuncs.com",
        activate=True,
        scope=scope_a,
    )

    resolved = vault.resolve_credential_profile(
        "ecs", "aliyun_acs3", scope=scope_a, include_secrets=True
    )
    assert resolved.env_id == "ecs-vpc"
    assert resolved.endpoint == "ecs-vpc.cn-shanghai.aliyuncs.com"
    assert resolved.region == "cn-shanghai"
    assert resolved.auth_scheme == "aliyun_acs3"
    assert resolved.auth_secrets["access_key_id"] == "LTAI_TENANT_A"
    assert resolved.auth_secrets["access_key_secret"] == "SECRET_TENANT_A"
    assert resolved.auth_secrets["security_token"] == "STS_TOKEN_A"

    # Provider-shared fallback for another Aliyun service (`rds`) without Tier 2 override
    resolved_rds = vault.resolve_credential_profile(
        "rds", "aliyun_acs3", scope=scope_a, include_secrets=True
    )
    assert resolved_rds.env_id == "ali-prod"
    assert resolved_rds.region == "cn-shanghai"
    assert resolved_rds.auth_secrets["access_key_secret"] == "SECRET_TENANT_A"

    # Raw SQLite bytes must not contain plaintext secret
    assert b"SECRET_TENANT_A" not in db_file.read_bytes()

    # Tenant B is completely isolated from Tenant A
    assert vault.list_provider_profiles(scope=scope_b) == []
    with pytest.raises(KeyError):
        vault.resolve_credential_profile("ecs", "aliyun_acs3", scope=scope_b)


def test_unified_vault_idempotent_legacy_migration(tmp_path, monkeypatch):
    db_file = _setup_isolated_env(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-mig", subject="admin1")

    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        config_module.save_environment(
            {
                "id": "env_tc_prod",
                "name": "腾讯云生产",
                "tag": "PROD",
                "sdkappid": 1400001234,
                "secret_key": "im-legacy-secret-xyz",
                "admin_user": "administrator",
                "domain": "console.tim.qq.com",
                "tc_secret_id": "AKID_LEGACY_TC3",
                "tc_secret_key": "TC3_LEGACY_SECRET",
                "tc_region": "ap-beijing",
            }
        )
        config_module.switch_environment("env_tc_prod")
        _import_pet_openapi_service(db_file, scope, service_id="mig_oa")

    vault = UnifiedCredentialVault(db_path=str(db_file))
    first = vault.migrate_legacy_stores(scope=scope)
    assert first["provider_profiles"] == 1
    assert first["service_environments"] == 6  # 2 IM (default + tc_prod) + 1 live (tc_prod) + 3 OpenAPI (default, prod, test)
    assert first["skipped"] == 0

    # Verify migrated decrypted secrets
    tc3_prof = vault.resolve_credential_profile("live", "tc_api3", scope=scope, include_secrets=True)
    assert tc3_prof.auth_secrets["secret_id"] == "AKID_LEGACY_TC3"
    assert tc3_prof.auth_secrets["secret_key"] == "TC3_LEGACY_SECRET"
    assert tc3_prof.region == "ap-beijing"

    im_prof = vault.resolve_credential_profile("im", "tc_im_v4", scope=scope, include_secrets=True)
    assert im_prof.auth_secrets["secret_key"] == "im-legacy-secret-xyz"
    assert im_prof.auth_config["sdkappid"] == 1400001234

    oa_prof = vault.resolve_credential_profile("mig_oa", "openapi_http", scope=scope, include_secrets=True)
    assert oa_prof.env_id == "test"
    assert oa_prof.auth_secrets["token"] == "test-secret-token-123"

    # Second run is 100% idempotent
    second = vault.migrate_legacy_stores(scope=scope)
    assert second["provider_profiles"] == 0
    assert second["service_environments"] == 0
    assert second["skipped"] == 6


def test_universal_cloud_client_executes_aliyun_rpc_and_roa(tmp_path, monkeypatch):
    db_file = _setup_isolated_env(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-ali", subject="u1")
    vault = UnifiedCredentialVault(db_path=str(db_file))
    vault.upsert_provider_profile(
        profile_id="ali-main",
        provider="alibaba_cloud",
        name="阿里云主账号",
        region="cn-hangzhou",
        auth_scheme="aliyun_acs3",
        auth_secrets={"access_key_id": "LTAI_EXEC", "access_key_secret": "SEC_EXEC"},
        activate=True,
        scope=scope,
    )
    exec_ctx = vault.build_execution_context(
        service_id="ecs",
        protocol_id="aliyun_acs3",
        auth_scope=scope,
    )
    transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"RequestId": "REQ-1", "Instances": []}).encode(),
                cost_ms=11,
            ),
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"cluster_id": "c-99", "RequestId": "REQ-2"}).encode(),
                cost_ms=12,
            ),
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"AccountId": "998877", "RequestId": "REQ-STS"}).encode(),
                cost_ms=8,
            ),
        ]
    )
    client = UniversalCloudClient(execution_context=exec_ctx, transport=transport, vault=vault)

    # 1. RPC OperationSpec
    rpc_op = OperationSpec(
        ref=OperationRef("ecs", "DescribeInstances"),
        protocol_id="aliyun_acs3",
        name="查实例",
        http_method="POST",
        path_template="/",
        protocol_meta={"product": "ecs", "action": "DescribeInstances", "version": "2014-05-26", "style": "rpc"},
    )
    res_rpc = client.execute_operation(
        rpc_op,
        CanonicalRequest(query_params=[("RegionId", "cn-hangzhou")], body_mode="none"),
    )
    assert res_rpc.ok is True
    assert res_rpc.protocol_meta["request_id"] == "REQ-1"
    assert transport.sent_requests[0].headers["Authorization"].startswith("ACS3-HMAC-SHA256 ")

    # 2. ROA Legacy-adapted object via invoke_api()
    class _RoaMockApi(BaseApi):
        api_id = "cs_DescribeClusterDetail"
        service_type = "cs"
        protocol = "aliyun_acs3"
        http_method = "GET"
        path_template = "/clusters/{ClusterId}"
        service_name = "cs"
        command = "DescribeClusterDetail"
        action = "DescribeClusterDetail"
        version = "2015-12-15"
        style = "roa"
        fields = [Field(name="ClusterId", label="集群ID", location="path", required=True)]

    res_roa = client.invoke_api(_RoaMockApi(), {"ClusterId": "c-99"})
    assert res_roa["ActionStatus"] == "OK"
    assert transport.sent_requests[1].base_and_path == "https://cs.cn-hangzhou.aliyuncs.com/clusters/c-99"

    # 3. test_connection routed via protocol_id="aliyun_acs3"
    hc = client.test_connection("ecs", protocol_id="aliyun_acs3")
    assert hc["ActionStatus"] == "OK"
    assert hc["_protocol"] == "aliyun_acs3"
    assert hc["endpoint"] == "sts.aliyuncs.com"


def test_task_runner_openapi_batch_preserves_tenant_and_locked_env(tmp_path, monkeypatch):
    db_file = _setup_isolated_env(monkeypatch, tmp_path)
    scope_a = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-batch-a", subject="alice")
    _import_pet_openapi_service(db_file, scope_a, service_id="batch_pet")

    runner = task_runner_mod.TaskRunner()
    observed_calls: list[dict[str, object]] = []

    def _fake_guarded_http(self_transport, compiled, **kwargs):
        observed_calls.append(
            {
                "url": compiled.full_url(redact=False),
                "auth_header": compiled.headers.get("Authorization"),
                "thread_scope": runtime_auth_scope.get(),
            }
        )
        return RawHttpResponse(status_code=200, headers={"Content-Type": "application/json"}, body=b'{"created": true}')

    monkeypatch.setattr("core.protocols.transport.GuardedHttpTransport.send", _fake_guarded_http)

    with _scoped(scope_a.issuer, scope_a.tenant_id, scope_a.subject):
        # Active env at creation time is `test`
        task = runner.create_task(
            "batch_pet_createPet",
            [{"name": "milo"}, {"name": "luna"}],
            delay_sec=0.0,
            owner_id=scope_a.subject,
            issuer=scope_a.issuer,
            tenant_id=scope_a.tenant_id,
        )
        assert task.environment_id == "test"

        # Immediately flip OpenAPI active env to `prod` BEFORE starting the worker!
        OpenApiServiceStore(db_path=str(db_file)).switch_environment(
            "batch_pet", "prod", scope=scope_a
        )

    # Start worker from outside tenant scope (simulating detached background execution)
    assert runner.start_task(task.task_id) is True
    deadline = time.time() + 5.0
    while task.status not in {"COMPLETED", "FAILED", "CANCELLED"} and time.time() < deadline:
        time.sleep(0.02)

    assert task.status == "COMPLETED"
    assert task.success == 2
    assert task.failed == 0
    assert len(observed_calls) == 2
    for call in observed_calls:
        assert str(call["url"]).startswith("https://test.pets.internal/pets")
        assert call["auth_header"] == "Bearer test-secret-token-123"
        assert call["thread_scope"].tenant_id == "tenant-batch-a"

    # Rate-limit helper recognizes Aliyun Throttling and _retryable flag
    assert task_runner_mod._is_rate_limited_response({"ErrorCode": "Throttling.User"}) is True
    assert task_runner_mod._is_rate_limited_response({"_retryable": True, "ErrorCode": "X"}) is True


def test_mcp_gateway_enforces_env_policy_on_openapi_and_exposes_all_envs(tmp_path, monkeypatch):
    db_file = _setup_isolated_env(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-mcp", subject="op1")
    _import_pet_openapi_service(db_file, scope, service_id="mcp_pet")

    vault = UnifiedCredentialVault(db_path=str(db_file))
    vault.upsert_provider_profile(
        profile_id="ali-prod",
        provider="alibaba_cloud",
        name="阿里云生产",
        region="cn-hangzhou",
        auth_scheme="aliyun_acs3",
        auth_secrets={"access_key_id": "LTAI_M", "access_key_secret": "SEC_M"},
        activate=True,
        scope=scope,
    )

    # Active env for `mcp_pet` is currently `test`; switch active to `prod`
    OpenApiServiceStore(db_path=str(db_file)).switch_environment("mcp_pet", "prod", scope=scope)

    policy = CloudMcpPolicy(
        enabled=True,
        mode="standard",
        allowed_env_ids=["test"],
    )
    gateway = CloudMcpGateway(lambda: policy)
    observed_urls: list[str] = []

    def _fake_guarded_http(self_transport, compiled, **kwargs):
        observed_urls.append(compiled.full_url(redact=False))
        return RawHttpResponse(status_code=200, headers={"Content-Type": "application/json"}, body=b'{"ok": true}')

    monkeypatch.setattr("core.protocols.transport.GuardedHttpTransport.send", _fake_guarded_http)

    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        envs_res = gateway.list_cloud_environments()
        assert envs_res["ok"] is True
        svc_envs = {
            (e["service_id"], e["env_id"]): e["selectable"]
            for e in envs_res["service_environments"]
        }
        assert svc_envs[("mcp_pet", "test")] is True
        assert svc_envs[("mcp_pet", "prod")] is False
        ali_profs = {p["profile_id"]: p["selectable"] for p in envs_res["provider_profiles"]}
        assert ali_profs["ali-prod"] is False

        # 1. Calling without env_id while active env is `prod` (disallowed) MUST be blocked fail-closed!
        blocked_active = gateway.invoke_cloud_api(
            "mcp_pet_createPet",
            {"name": "bolt"},
            service="mcp_pet",
        )
        assert blocked_active["ok"] is False
        assert blocked_active.get("blocked") is True
        assert observed_urls == []

        # 2. Explicitly requesting disallowed `prod` MUST be blocked fail-closed!
        blocked_prod = gateway.invoke_cloud_api(
            "mcp_pet_createPet",
            {"name": "bolt"},
            service="mcp_pet",
            env_id="prod",
        )
        assert blocked_prod["ok"] is False
        assert blocked_prod.get("blocked") is True

        # 3. Previewing or calling with allowed `test` env succeeds & pins `test`!
        prev_ok = gateway.preview_cloud_api(
            "mcp_pet_createPet",
            {"name": "bolt"},
            service="mcp_pet",
            env_id="test",
        )
        assert prev_ok["ok"] is True
        assert "https://test.pets.internal/pets" in prev_ok["preview"]["preview_url"]

        inv_ok = gateway.invoke_cloud_api(
            "mcp_pet_createPet",
            {"name": "bolt"},
            service="mcp_pet",
            env_id="test",
        )
        assert inv_ok["ok"] is True
        assert observed_urls == ["https://test.pets.internal/pets"]

        # 4. Nonexistent env_id fails closed
        policy_open = CloudMcpPolicy(enabled=True, mode="standard")
        gateway_open = CloudMcpGateway(lambda: policy_open)
        missing_res = gateway_open.invoke_cloud_api(
            "mcp_pet_createPet",
            {"name": "bolt"},
            service="mcp_pet",
            env_id="does-not-exist",
        )
        assert missing_res["ok"] is False
        assert missing_res.get("blocked") is True


def test_durable_approval_execution_locks_env_via_execution_context(tmp_path, monkeypatch):
    db_file = _setup_isolated_env(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.example.com", tenant_id="tenant-appr", subject="alice")
    _import_pet_openapi_service(db_file, scope, service_id="appr_pet")

    store = SqliteDurableApprovalStore(str(db_file))
    payload = {"petId": "p-77"}
    record = store.create_pending(
        approval_id="appr_oa_locked_001",
        run_id="run_oa_001",
        bot_id="default_assistant",
        owner_subject="alice",
        issuer=scope.issuer,
        tenant_id=scope.tenant_id,
        api_id="appr_pet_deletePet",
        api_path="appr_pet_deletePet",
        canonical_action="deletePet",
        service="appr_pet",
        payload=payload,
        environment_id="test",
    )

    observed: list[tuple[str, str]] = []

    def _fake_guarded_http(self_transport, compiled, **kwargs):
        observed.append((compiled.method, compiled.full_url(redact=False)))
        return RawHttpResponse(status_code=200, headers={"Content-Type": "application/json"}, body=b'{"deleted": true}')

    monkeypatch.setattr("core.protocols.transport.GuardedHttpTransport.send", _fake_guarded_http)

    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        # Flip active env to `prod` before executing the approved record locked to `test`
        OpenApiServiceStore(db_path=str(db_file)).switch_environment("appr_pet", "prod", scope=scope)
        res = execute_approved_cloud_action(
            record,
            cloud_policy=CloudAccessPolicy(enabled=True, mode="full"),
            db_path=str(db_file),
        )

    assert res["ok"] is True
    assert observed == [("DELETE", "https://test.pets.internal/pets/p-77")]
