"""Unified /api/config/* routes & runtime Vault resolution tests across all protocols."""

from __future__ import annotations

import base64

from fastapi.testclient import TestClient

import app as app_module
from apis.protocol_routes import (
    CustomServiceCreateRequest,
    CustomServiceEndpointInput,
    upsert_custom_http_rpc_service,
)
from core import config as config_module
from core.auth import CurrentUser
from core.cloud_client import UniversalCloudClient
from core.openapi_store import OpenApiServiceStore
from core.persistence import initialize_database
from core.protocols import UnifiedCredentialVault, reset_unified_vault_schema_cache
from core.protocols.catalogs import reset_protocol_catalog_schema_cache
from core.runtime_context import runtime_auth_scope


def _setup_env(tmp_path, monkeypatch):
    db_file = tmp_path / "unified_config.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"k" * 32).decode("ascii"),
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    initialize_database(str(db_file))
    reset_unified_vault_schema_cache()
    reset_protocol_catalog_schema_cache()
    return db_file


def test_unified_config_crud_across_builtin_openapi_and_custom(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    scope = runtime_auth_scope.get()
    admin = CurrentUser("alice", frozenset({"admin", "operator"}), {"iss": scope.issuer, "tenant_id": scope.tenant_id})

    # Seed one OpenAPI service
    OpenApiServiceStore().upsert_service(
        service_id="order_api",
        name="订单中心",
        short_name="Orders",
        description="demo",
        base_url="https://orders.example.com",
        spec_url="",
        auth_type="none",
        auth_config={},
        auth_secrets={},
        spec_hash="abc",
        catalog=[
            {
                "api_id": "order_api_list",
                "name": "列出订单",
                "command": "GET /orders",
                "http_method": "GET",
                "path_template": "/orders",
                "category": "orders",
                "access_level": "read",
                "is_destructive": False,
                "fields": [],
            }
        ],
        scope=scope,
    )

    # Seed one Custom HTTP/RPC service
    upsert_custom_http_rpc_service(
        CustomServiceCreateRequest(
            service_id="wecom_uni",
            name="企微网关",
            base_url="https://qyapi.weixin.qq.com",
            auth_scheme="bearer",
            auth_secrets={"token": "initial-secret-token"},
            endpoints=[
                CustomServiceEndpointInput(
                    name="读取成员",
                    action="get_user",
                    http_method="GET",
                    path_template="/cgi-bin/user/get",
                )
            ],
        ),
        user=admin,
    )

    client = TestClient(app_module.app)

    # 1. GET /api/config/services returns uniform schema for ALL service types
    resp = client.get("/api/config/services")
    assert resp.status_code == 200
    items = {s["service_id"]: s for s in resp.json()["data"]}
    for expected_sid in ("im", "live", "order_api", "wecom_uni"):
        assert expected_sid in items
        row = items[expected_sid]
        assert "environments" in row and isinstance(row["environments"], list)
        assert "active_env_id" in row and "business_group" in row and "tags" in row and "summary_fields" in row

    # 2. Create a shared Tencent Cloud account and bind it to `live`
    prof_res = client.post(
        "/api/protocols/provider-profiles",
        json={
            "profile_id": "tc_shared_1",
            "provider": "tencent_cloud",
            "name": "腾讯云主账号",
            "tag": "DEV",
            "region": "ap-shanghai",
            "auth_scheme": "tc3_hmac_sha256",
            "auth_secrets": {"secret_id": "AKID_SHARED", "secret_key": "SK_SHARED"},
            "activate": True,
        },
    )
    assert prof_res.status_code == 200

    save_live = client.post(
        "/api/config/services/live/environments",
        json={
            "env_id": "live_dev_bound",
            "name": "直播联调",
            "tag": "DEV",
            "endpoint": "live.ap-shanghai.tencentcloudapi.com",
            "region": "ap-shanghai",
            "provider_profile_id": "tc_shared_1",
            "auth_scheme": "none",
            "extra": {"live_push_domain": "push.demo.local"},
            "activate": True,
        },
    )
    assert save_live.status_code == 200
    assert save_live.json()["data"]["provider_profile_id"] == "tc_shared_1"

    # UniversalCloudClient resolves the bound shared TC3 profile for `live`
    eff_live_cfg = UniversalCloudClient()._legacy_config_for("live", "tc_api3")
    assert eff_live_cfg["tc_secret_id"] == "AKID_SHARED"
    assert eff_live_cfg["tc_secret_key"] == "SK_SHARED"
    assert eff_live_cfg["tc_region"] == "ap-shanghai"
    assert eff_live_cfg["live_push_domain"] == "push.demo.local"

    # 3. Save IM env & verify UniversalCloudClient resolves it
    save_im = client.post(
        "/api/config/services/im/environments",
        json={
            "env_id": "im_staging",
            "name": "IM 预发",
            "tag": "STAGE",
            "endpoint": "adminapisgp.im.qcloud.com",
            "auth_scheme": "tc_im_usersig",
            "auth_config": {"sdkappid": 1400999888, "admin_user": "ops_admin"},
            "auth_secrets": {"secret_key": "im-secret-key-xyz"},
            "extra": {"delay_sec": 0.2},
            "activate": True,
        },
    )
    assert save_im.status_code == 200
    eff_im_cfg = UniversalCloudClient()._legacy_config_for("im", "tc_im_v4")
    assert eff_im_cfg["sdkappid"] == 1400999888
    assert eff_im_cfg["domain"] == "adminapisgp.im.qcloud.com"
    assert eff_im_cfg["secret_key"] == "im-secret-key-xyz"

    # 4. OpenAPI env supports rich unified auth (oauth2_client_credentials)
    save_oa = client.post(
        "/api/config/services/order_api/environments",
        json={
            "env_id": "oauth_env",
            "name": "OAuth2 环境",
            "tag": "TEST",
            "endpoint": "https://test-orders.example.com",
            "auth_scheme": "oauth2_client_credentials",
            "auth_config": {"token_preset": "feishu", "token_url": "https://open.feishu.cn/token"},
            "auth_secrets": {"client_id": "cli_1", "client_secret": "sec_1"},
            "activate": True,
        },
    )
    assert save_oa.status_code == 200
    assert save_oa.json()["data"]["auth_scheme"] == "oauth2_client_credentials"

    # 5. Editing Custom service env with blank/masked secret preserves existing secret
    edit_wecom = client.post(
        "/api/config/services/wecom_uni/environments",
        json={
            "env_id": "default",
            "name": "企微默认（已改名）",
            "tag": "PROD",
            "endpoint": "https://qyapi.weixin.qq.com",
            "auth_scheme": "bearer",
            "auth_secrets": {"token": "init****oken"},
            "activate": True,
        },
    )
    assert edit_wecom.status_code == 200
    stored_wecom = UnifiedCredentialVault().get_service_environment(
        "wecom_uni", env_id="default", scope=scope, include_secrets=True
    )
    assert stored_wecom is not None
    assert stored_wecom["auth_secrets"]["token"] == "initial-secret-token"

    # 6. PATCH metadata (business_group, tags, summary_fields) works uniformly on IM, OpenAPI & Custom
    for sid in ("im", "order_api", "wecom_uni"):
        pr = client.patch(
            f"/api/config/services/{sid}",
            json={
                "business_group": "核心组",
                "tags": ["unified", sid],
                "summary_fields": [["OrderId", "订单号"]],
            },
        )
        assert pr.status_code == 200
        d = pr.json()["data"]
        assert d["business_group"] == "核心组"
        assert "unified" in d["tags"]
        assert d["summary_fields"] == [["OrderId", "订单号"]]

    # 7. Endpoint risk override works on BOTH OpenAPI and Custom services
    oa_risk = client.patch(
        "/api/config/services/order_api/risk",
        json={"api_id": "order_api_list", "access_level": "high_risk"},
    )
    assert oa_risk.status_code == 200
    assert oa_risk.json()["data"]["endpoints"][0]["access_level"] == "high_risk"

    wc_risk = client.patch(
        "/api/config/services/wecom_uni/risk",
        json={"api_id": "wecom_uni_get_user", "access_level": "high_risk"},
    )
    assert wc_risk.status_code == 200
    assert wc_risk.json()["data"]["endpoints"][0]["access_level"] == "high_risk"
    assert wc_risk.json()["data"]["high_risk_count"] == 1


def test_vault_only_im_env_works_across_invoke_batch_mcp_and_approvals(tmp_path, monkeypatch):
    import pytest

    from core.agent.durable_approvals import compute_action_digest, execute_approved_cloud_action
    from core.cloud_client import resolve_legacy_config_for_service
    from core.mcp_server.policy import CloudMcpPolicy
    from core.mcp_server.server import CloudMcpGateway
    from core.registry import registry
    from core.task_runner import _resolve_batch_env_binding

    db_file = _setup_env(tmp_path, monkeypatch)
    scope = runtime_auth_scope.get()
    client = TestClient(app_module.app)

    # Create a brand-new IM environment ONLY inside UnifiedCredentialVault
    resp = client.post(
        "/api/config/services/im/environments",
        json={
            "env_id": "im_vault_only",
            "name": "IM 独立新环境",
            "tag": "TEST",
            "endpoint": "adminapijpn.im.qcloud.com",
            "auth_scheme": "tc_im_usersig",
            "auth_config": {"sdkappid": 1400888777, "admin_user": "vault_admin"},
            "auth_secrets": {"secret_key": "vault-only-im-secret"},
            "extra": {"delay_sec": 0.35},
            "activate": True,
        },
    )
    assert resp.status_code == 200

    # 1. Direct helper resolves Vault-only env and stays fail-closed for bogus explicit env_id
    cfg = resolve_legacy_config_for_service(
        "im", "tc_im_v4", env_id="im_vault_only", scope=scope, db_path=str(db_file)
    )
    assert cfg["active_env_id"] == "im_vault_only"
    assert cfg["sdkappid"] == 1400888777
    assert cfg["admin_user"] == "vault_admin"
    assert cfg["domain"] == "adminapijpn.im.qcloud.com"
    assert cfg["secret_key"] == "vault-only-im-secret"
    assert cfg["delay_sec"] == 0.35

    with pytest.raises((KeyError, RuntimeError, ValueError)):
        resolve_legacy_config_for_service(
            "im", "tc_im_v4", env_id="nonexistent_env_999", scope=scope, db_path=str(db_file)
        )

    # 2. /api/apis/{api_id}/invoke dry-run with explicit Vault-only env_id succeeds; bogus env_id fails 400
    registry.discover()
    im_api = next(a for a in registry.list_apis(service_type="im") if a.get("api_id"))
    inv_ok = client.post(
        f"/api/apis/{im_api['api_id']}/invoke",
        json={
            "payload": {},
            "dry_run": True,
            "env_id": "im_vault_only",
        },
    )
    assert inv_ok.status_code == 200

    inv_bad = client.post(
        f"/api/apis/{im_api['api_id']}/invoke",
        json={
            "payload": {},
            "dry_run": True,
            "env_id": "nonexistent_env_999",
        },
    )
    assert inv_bad.status_code == 400

    # 3. Batch binding resolves active Vault-only IM env
    api_meta = registry.get_api(im_api["api_id"], service_type="im")
    assert api_meta is not None
    import core.task_runner as tr_mod

    monkeypatch.setattr(tr_mod, "IDEMPOTENCY_DB_PATH", str(db_file))
    locked_eid, bindings = _resolve_batch_env_binding(api_meta, {}, scope)
    assert locked_eid == "im_vault_only"
    assert bindings == {"im": "im_vault_only"}

    # 4. MCP gateway resolves Vault-only IM env under allowed_env_ids and rejects unlisted env
    seen_cfgs: list[dict] = []

    class _DummyClient:
        def __init__(self, c):
            seen_cfgs.append(c or {})

    policy = CloudMcpPolicy(enabled=True, allowed_env_ids=["im_vault_only"])
    gateway = CloudMcpGateway(lambda: policy, cloud_client_factory=_DummyClient)
    gateway._resolve_execution_for_api(policy, api_meta, env_id="im_vault_only")
    assert seen_cfgs[-1]["active_env_id"] == "im_vault_only"
    assert seen_cfgs[-1]["sdkappid"] == 1400888777

    with pytest.raises(PermissionError):
        gateway._resolve_execution_for_api(
            CloudMcpPolicy(enabled=True, allowed_env_ids=["other_env"]),
            api_meta,
            env_id="im_vault_only",
        )

    # 5. Durable approval replay resolves Vault-only IM env
    replay_cfgs: list[dict] = []

    class _ReplayClient:
        def __init__(self, c):
            replay_cfgs.append(c or {})

        def invoke_api(self, _api_meta, _payload):
            return {"ActionStatus": "OK", "ErrorCode": 0}

    digest = compute_action_digest(
        api_id=api_meta.api_id,
        canonical_action=api_meta.command,
        service="im",
        payload={},
        environment_id="im_vault_only",
    )
    res = execute_approved_cloud_action(
        {
            "approval_id": "appr_vault_1",
            "kind": "cloud_api",
            "api_id": api_meta.api_id,
            "canonical_action": api_meta.command,
            "api_path": api_meta.command,
            "service": "im",
            "payload": {},
            "environment_id": "im_vault_only",
            "action_digest": digest,
        },
        cloud_client_factory=_ReplayClient,
        db_path=str(db_file),
    )
    assert res["ok"] is True
    assert replay_cfgs[-1]["active_env_id"] == "im_vault_only"
    assert replay_cfgs[-1]["sdkappid"] == 1400888777


def test_audit_fixes_secret_id_clone_live_keys_audit_and_aliyun_probe(tmp_path, monkeypatch):
    import sqlite3

    from core.cloud_client import resolve_legacy_config_for_service
    from core.protocols.adapters import test_auth_configuration

    db_file = _setup_env(tmp_path, monkeypatch)
    scope = runtime_auth_scope.get()
    client = TestClient(app_module.app)

    # 1. Shared Tencent Cloud profile created via UI payload (secret_id in auth_config, secret_key in auth_secrets)
    prof_res = client.post(
        "/api/protocols/provider-profiles",
        json={
            "profile_id": "tc_ui_shape",
            "provider": "tencent_cloud",
            "name": "腾讯云 UI 凭据",
            "tag": "PROD",
            "region": "ap-shanghai",
            "auth_scheme": "tc3_hmac_sha256",
            "auth_config": {"secret_id": "AKID_IN_CONFIG"},
            "auth_secrets": {"secret_key": "SK_IN_SECRETS"},
            "activate": True,
        },
    )
    assert prof_res.status_code == 200

    # Bind live env with encrypted live_push_key / live_play_key passed via extra
    save_live_bound = client.post(
        "/api/config/services/live/environments",
        json={
            "env_id": "live_bound_ui",
            "name": "直播共享环境",
            "tag": "PROD",
            "endpoint": "live.ap-shanghai.tencentcloudapi.com",
            "region": "ap-shanghai",
            "provider_profile_id": "tc_ui_shape",
            "auth_scheme": "none",
            "extra": {
                "live_push_domain": "push.ui.example.com",
                "live_play_domain": "play.ui.example.com",
                "live_push_key": "push-secret-xyz",
                "live_play_key": "play-secret-abc",
            },
            "activate": True,
        },
    )
    assert save_live_bound.status_code == 200
    saved_extra = save_live_bound.json()["data"]["extra"]
    assert "live_push_key" not in saved_extra
    assert "live_play_key" not in saved_extra
    assert saved_extra["has_live_push_key"] is True
    assert saved_extra["has_live_play_key"] is True

    # GET never leaks plaintext live keys
    get_live = client.get("/api/config/services/live")
    assert get_live.status_code == 200
    assert "push-secret-xyz" not in get_live.text
    assert "play-secret-abc" not in get_live.text

    # resolve_legacy_config_for_service reads secret_id from auth_config & live keys from auth_secrets
    eff = resolve_legacy_config_for_service(
        "live", "tc_api3", env_id="live_bound_ui", scope=scope, db_path=str(db_file)
    )
    assert eff["tc_secret_id"] == "AKID_IN_CONFIG"
    assert eff["tc_secret_key"] == "SK_IN_SECRETS"
    assert eff["live_push_key"] == "push-secret-xyz"
    assert eff["live_play_key"] == "play-secret-abc"

    # Re-saving without live keys preserves encrypted live keys
    resave = client.post(
        "/api/config/services/live/environments",
        json={
            "env_id": "live_bound_ui",
            "name": "直播共享环境（改名）",
            "tag": "PROD",
            "endpoint": "live.ap-shanghai.tencentcloudapi.com",
            "region": "ap-shanghai",
            "provider_profile_id": "tc_ui_shape",
            "auth_scheme": "none",
            "extra": {"live_push_domain": "push.ui.example.com", "live_play_domain": "play.ui.example.com"},
            "activate": True,
        },
    )
    assert resave.status_code == 200
    eff2 = resolve_legacy_config_for_service(
        "live", "tc_api3", env_id="live_bound_ui", scope=scope, db_path=str(db_file)
    )
    assert eff2["live_push_key"] == "push-secret-xyz"
    assert eff2["live_play_key"] == "play-secret-abc"

    # /api/live/sign-url reads encrypted keys from Vault
    sign_res = client.post("/api/live/sign-url", json={"stream_name": "demo_stream"})
    assert sign_res.status_code == 200
    assert "txSecret=" in str(sign_res.json()["data"]["push"])

    # 2. Standalone env cloned from active bound env MUST NOT inherit provider_profile_id
    save_standalone = client.post(
        "/api/config/services/live/environments",
        json={
            "env_id": "live_standalone",
            "name": "直播独立环境",
            "tag": "DEV",
            "endpoint": "live.ap-guangzhou.tencentcloudapi.com",
            "region": "ap-guangzhou",
            "provider_profile_id": "",
            "auth_scheme": "tc3_hmac_sha256",
            "auth_config": {"secret_id": "AKID_STANDALONE"},
            "auth_secrets": {"secret_key": "SK_STANDALONE"},
            "clone_from_env_id": "live_bound_ui",
            "activate": False,
        },
    )
    assert save_standalone.status_code == 200
    assert save_standalone.json()["data"]["provider_profile_id"] == ""
    eff_standalone = resolve_legacy_config_for_service(
        "live", "tc_api3", env_id="live_standalone", scope=scope, db_path=str(db_file)
    )
    assert eff_standalone["tc_secret_id"] == "AKID_STANDALONE"
    assert eff_standalone["tc_secret_key"] == "SK_STANDALONE"

    # 3. Audit event was genuinely persisted via SqliteAuditStore.append
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute(
            "SELECT action, resource_id FROM audit_events WHERE action='config.service_env.save'"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) >= 3

    # 4. test_auth_configuration accepts auth_scheme='aliyun_acs3' without throwing unknown scheme
    probe = test_auth_configuration(
        auth_scheme="aliyun_acs3",
        auth_config={"access_key_id": ""},
        auth_secrets={"access_key_secret": ""},
        provider="alibaba_cloud",
        region="cn-hangzhou",
    )
    assert probe["ok"] is False
    assert probe["auth_scheme"] == "aliyun_acs3"
    assert "不支持" not in probe["message"]


def test_openapi_vault_env_activation_syncs_to_services_list(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    scope = runtime_auth_scope.get()

    OpenApiServiceStore().upsert_service(
        service_id="sync_oa",
        name="同步测试服务",
        short_name="SyncOA",
        description="demo",
        base_url="https://prod.sync-oa.example.com",
        spec_url="",
        auth_type="none",
        auth_config={},
        auth_secrets={},
        spec_hash="hash-1",
        catalog=[
            {
                "api_id": "sync_oa_ping",
                "name": "Ping",
                "command": "GET /ping",
                "http_method": "GET",
                "path_template": "/ping",
                "category": "system",
                "access_level": "read",
                "is_destructive": False,
                "fields": [],
            }
        ],
        scope=scope,
    )

    client = TestClient(app_module.app)

    # First ensure vault envs exist via /api/config/services/sync_oa
    detail_init = client.get("/api/config/services/sync_oa")
    assert detail_init.status_code == 200

    # Create a non-legacy auth scheme env (endpoint_login is NOT mirrored to OpenApiServiceStore)
    save_env = client.post(
        "/api/config/services/sync_oa/environments",
        json={
            "env_id": "test_login",
            "name": "测试环境",
            "tag": "TEST",
            "endpoint": "https://test.sync-oa.example.com",
            "auth_scheme": "endpoint_login",
            "auth_config": {"login_url": "https://test.sync-oa.example.com/auth/login"},
            "activate": False,
        },
    )
    assert save_env.status_code == 200

    act_resp = client.post("/api/config/services/sync_oa/environments/test_login/activate")
    assert act_resp.status_code == 200

    detail_after = client.get("/api/config/services/sync_oa")
    assert detail_after.status_code == 200
    detail_data = detail_after.json()["data"]

    services_resp = client.get("/api/services")
    assert services_resp.status_code == 200
    services_data = services_resp.json()["data"]
    oa_entry = next((s for s in services_data if s["id"] == "sync_oa"), None)
    assert oa_entry is not None

    assert oa_entry["active_env_id"] == detail_data["active_env_id"] == "test_login"
    assert oa_entry["active_env_tag"] == detail_data["active_env_tag"] == "TEST"
    assert oa_entry["base_url"] == detail_data["base_url"] == "https://test.sync-oa.example.com"
    assert [e["id"] for e in oa_entry["environments"]] == [e["env_id"] for e in detail_data["environments"]]
    active_summary = next(e for e in oa_entry["environments"] if e["is_active"])
    assert active_summary["id"] == "test_login"
    assert active_summary["tag"] == "TEST"
    assert active_summary["base_url"] == "https://test.sync-oa.example.com"
    assert active_summary["auth_type"] == "endpoint_login"


def test_activating_env_or_profile_preserves_stable_list_order(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    scope = runtime_auth_scope.get()
    vault = UnifiedCredentialVault()
    client = TestClient(app_module.app)

    # 1. Service environments keep creation order regardless of activation switches
    for eid, name, tag, endpoint, activate in (
        ("env_a", "环境A", "PROD", "https://a.example.com", True),
        ("env_b", "环境B", "TEST", "https://b.example.com", False),
        ("env_c", "环境C", "DEV", "https://c.example.com", False),
    ):
        resp = client.post(
            "/api/config/services/im/environments",
            json={
                "env_id": eid,
                "name": name,
                "tag": tag,
                "endpoint": endpoint,
                "auth_scheme": "tc_im_usersig",
                "auth_config": {"sdkappid": "1400000001", "admin_user": "admin"},
                "auth_secrets": {"secret_key": "dummy-secret"},
                "activate": activate,
            },
        )
        assert resp.status_code == 200

    init_detail = client.get("/api/config/services/im").json()["data"]
    expected_env_order = [e["env_id"] for e in init_detail["environments"]]
    assert expected_env_order[-3:] == ["env_a", "env_b", "env_c"]

    for target_env in ("env_c", "env_b", "env_a"):
        act = client.post(f"/api/config/services/im/environments/{target_env}/activate")
        assert act.status_code == 200

        detail = client.get("/api/config/services/im").json()["data"]
        assert [e["env_id"] for e in detail["environments"]] == expected_env_order
        assert detail["active_env_id"] == target_env
        assert [e["env_id"] for e in detail["environments"] if e["is_active"]] == [target_env]

        services_list = client.get("/api/services").json()["data"]
        im_svc = next(s for s in services_list if s["id"] == "im")
        assert [e["id"] for e in im_svc["environments"]] == expected_env_order
        assert im_svc["active_env_id"] == target_env

    # 2. Provider profiles keep creation order regardless of activation switches
    for pid, name, activate in (
        ("prof_1", "凭据1", True),
        ("prof_2", "凭据2", False),
        ("prof_3", "凭据3", False),
    ):
        vault.upsert_provider_profile(
            profile_id=pid,
            provider="tencent_cloud",
            name=name,
            auth_scheme="tc3_hmac_sha256",
            auth_config={"secret_id": f"AK_{pid}"},
            auth_secrets={"secret_key": f"SK_{pid}"},
            activate=activate,
            scope=scope,
        )

    expected_prof_order = ["prof_1", "prof_2", "prof_3"]
    assert [p["profile_id"] for p in vault.list_provider_profiles(provider="tencent_cloud", scope=scope)] == expected_prof_order

    for target_prof in ("prof_3", "prof_2", "prof_1"):
        vault.activate_provider_profile(target_prof, scope=scope)
        by_provider = vault.list_provider_profiles(provider="tencent_cloud", scope=scope)
        assert [p["profile_id"] for p in by_provider] == expected_prof_order
        assert [p["profile_id"] for p in by_provider if p["is_active"]] == [target_prof]

        all_profiles = [
            p for p in vault.list_provider_profiles(scope=scope) if p["provider"] == "tencent_cloud"
        ]
        assert [p["profile_id"] for p in all_profiles] == expected_prof_order
        assert [p["profile_id"] for p in all_profiles if p["is_active"]] == [target_prof]
