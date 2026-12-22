"""Step 2 & Step 3 regression tests: auth token probes, SaaS/cloud presets, summary_fields, and openapi_client removal."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

from apis.protocol_routes import (
    AuthTestTokenRequest,
    CustomServiceCreateRequest,
    CustomServiceEndpointInput,
    get_custom_http_rpc_service,
    list_service_preset_templates,
    test_auth_configuration_route as _route_test_auth,
    upsert_custom_http_rpc_service,
)
from core import config as config_module
from core.agent.tool_cloud import CloudCallTool
from core.auth import CurrentUser
from core.cloud_policy import CloudAccessPolicy
from core.persistence import SqliteAuditStore, initialize_database
from core.protocols import (
    InMemoryMockTransport,
    RawHttpResponse,
    reset_unified_vault_schema_cache,
    test_auth_configuration as _probe_auth_cfg,
)
from core.protocols.catalogs import (
    build_custom_rpc_catalog,
    reset_protocol_catalog_schema_cache,
)
from core.registry import registry
from core.runtime_context import runtime_auth_scope, runtime_is_operator


def test_auth_test_token_endpoint_and_redaction(tmp_path, monkeypatch):
    """Verify immediate login/OAuth2/HMAC verification with clear Chinese feedback and zero secret leakage."""
    # 1. endpoint_login success + zero leakage
    login_ok_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=b'{"data":{"token":"super-secret-login-jwt"},"expires_in":7200}',
            )
        ]
    )
    res_login = _probe_auth_cfg(
        auth_scheme="endpoint_login",
        auth_config={
            "token_url": "https://erp.internal/auth/login",
            "token_source": "json",
            "token_response_path": "data.token",
        },
        auth_secrets={"username": "ops", "password": "very-secret-password"},
        transport=login_ok_tp,
    )
    assert res_login["ok"] is True
    assert "登录成功，已拿到 Token（有效" in res_login["message"]
    assert "super-secret-login-jwt" not in json.dumps(res_login)
    assert "very-secret-password" not in json.dumps(res_login)

    # 2. endpoint_login 401 failure
    login_401_tp = InMemoryMockTransport(
        responses=[RawHttpResponse(status_code=401, body=b'{"msg":"bad credentials"}')]
    )
    res_login_err = _probe_auth_cfg(
        auth_scheme="endpoint_login",
        auth_config={"token_url": "https://erp.internal/auth/login"},
        auth_secrets={"username": "ops", "password": "wrong-password"},
        transport=login_401_tp,
    )
    assert res_login_err["ok"] is False
    assert "wrong-password" not in json.dumps(res_login_err)

    # 3. OAuth2 WeCom & Feishu presets
    wecom_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=b'{"errcode":0,"access_token":"wc-secret-tok","expires_in":7200}',
            )
        ]
    )
    res_wecom = _probe_auth_cfg(
        auth_scheme="oauth2_client_credentials",
        auth_config={"token_preset": "wecom", "token_url": "https://qyapi.weixin.qq.com/cgi-bin/gettoken"},
        auth_secrets={"client_id": "ww123", "client_secret": "wc-sec"},
        transport=wecom_tp,
    )
    assert res_wecom["ok"] is True
    assert "换票成功，已拿到 Token（有效" in res_wecom["message"]
    assert "wc-secret-tok" not in json.dumps(res_wecom)

    feishu_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=b'{"code":0,"tenant_access_token":"fs-secret-tok","expire":7200}',
            )
        ]
    )
    res_feishu = _probe_auth_cfg(
        auth_scheme="oauth2_client_credentials",
        auth_config={"token_preset": "feishu", "token_url": "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"},
        auth_secrets={"client_id": "cli_123", "client_secret": "fs-sec"},
        transport=feishu_tp,
    )
    assert res_feishu["ok"] is True
    assert "换票成功，已拿到 Token（有效" in res_feishu["message"]
    assert "fs-secret-tok" not in json.dumps(res_feishu)

    # 4. hmac_template dry-run verification
    res_hmac = _probe_auth_cfg(
        auth_scheme="hmac_template",
        auth_config={
            "key_id_header": "X-App-Key",
            "key_id": "ak_demo",
            "signature_header": "X-Sig",
            "timestamp_header": "X-Ts",
            "nonce_header": "X-Nonce",
            "string_to_sign": "{method}\n{path}\n{timestamp}\n{nonce}\n{body_sha256}",
        },
        auth_secrets={"secret_key": "hmac-very-secret"},
        endpoint="https://gw.internal",
    )
    assert res_hmac["ok"] is True
    assert "签名模板验签通过" in res_hmac["message"]
    assert "X-Sig" in res_hmac["details"]["signed_headers"]
    assert "hmac-very-secret" not in json.dumps(res_hmac)

    # 5. Route merges saved vault secrets when editing existing service without retyping password
    db_file = tmp_path / "auth_test_route.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"a" * 32).decode("ascii"),
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    initialize_database(str(db_file))
    reset_unified_vault_schema_cache()
    reset_protocol_catalog_schema_cache()

    admin_user = CurrentUser("alice", frozenset({"admin", "operator"}), {"iss": "https://idp", "tenant_id": "t-auth"})
    upsert_custom_http_rpc_service(
        CustomServiceCreateRequest(
            service_id="erp_login_svc",
            name="ERP 网关",
            base_url="https://erp.internal",
            auth_scheme="endpoint_login",
            auth_config={"token_url": "https://erp.internal/login", "token_response_path": "data.token"},
            auth_secrets={"username": "svc_user", "password": "stored-vault-password"},
            endpoints=[CustomServiceEndpointInput(name="查询", action="Query", http_method="POST", path_template="/q")],
        ),
        user=admin_user,
    )

    seen_secret: dict[str, str] = {}

    def _fake_probe(**kwargs):
        seen_secret.update(kwargs.get("auth_secrets") or {})
        return {
            "ok": True,
            "auth_scheme": kwargs["auth_scheme"],
            "http_status": 200,
            "cost_ms": 15,
            "message": "登录成功，已拿到 Token（有效 3600 秒）",
            "error_code": "",
            "details": {"expires_in": 3600},
        }

    monkeypatch.setattr("apis.protocol_routes.test_auth_configuration", _fake_probe)
    route_res = _route_test_auth(
        AuthTestTokenRequest(
            auth_scheme="endpoint_login",
            service_id="erp_login_svc",
            env_id="default",
            auth_secrets={},
        ),
        user=admin_user,
    )
    assert route_res["is_ok"] is True
    assert seen_secret.get("password") == "stored-vault-password"
    events = SqliteAuditStore(str(db_file)).list_recent(issuer="https://idp", tenant_id="t-auth", limit=10)
    assert any(ev["action"] == "protocol.auth.test_token" for ev in events)


def test_service_presets_catalog_and_route():
    """Verify all 6 curated SaaS & Multi-Cloud presets are served and build valid catalogs."""
    resp = list_service_preset_templates(_user=CurrentUser("op", frozenset({"operator"}), {}))
    assert resp["status"] == "success"
    presets = resp["data"]
    preset_ids = {p["preset_id"] for p in presets}
    assert {
        "wecom",
        "feishu",
        "dingtalk",
        "aws_sts_s3",
        "gcp_resourcemanager",
        "azure_arm",
    }.issubset(preset_ids)

    for tpl in presets:
        for ep in tpl["endpoints"]:
            assert ep.get("operation_id") and ep.get("action"), (
                f"Preset {tpl['preset_id']} endpoint missing operation_id or action: {ep}"
            )
        built = build_custom_rpc_catalog(
            service_id=tpl["service_id"],
            name=tpl["name"],
            short_name=tpl["short_name"],
            description=tpl["description"],
            base_url=tpl["base_url"],
            rpc_profile=tpl.get("rpc_profile"),
            summary_fields=tpl.get("summary_fields"),
            endpoints=tpl["endpoints"],
        )
        assert built["api_count"] == len(tpl["endpoints"])
        assert built["endpoints"]
        if tpl.get("summary_fields"):
            assert built["summary_fields"] == tpl["summary_fields"]


def test_custom_service_fields_and_summary_fields_in_approval_card(tmp_path, monkeypatch):
    """Verify custom fields & summary_fields roundtrip on edit and appear in AI Agent approval cards."""
    db_file = tmp_path / "summary_fields.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"s" * 32).decode("ascii"),
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    initialize_database(str(db_file))
    reset_unified_vault_schema_cache()
    reset_protocol_catalog_schema_cache()

    admin_user = CurrentUser("alice", frozenset({"admin", "operator"}), {"iss": "https://idp", "tenant_id": "t-sum"})
    upsert_custom_http_rpc_service(
        CustomServiceCreateRequest(
            service_id="finance_gw",
            name="财务结算网关",
            base_url="https://finance.internal",
            summary_fields=[["OrderId", "订单号"], ["Amount", "金额"]],
            auth_scheme="none",
            endpoints=[
                CustomServiceEndpointInput(
                    name="撤销结算单",
                    action="CancelSettlement",
                    http_method="POST",
                    path_template="/settlement/cancel",
                    is_destructive=True,
                    access_level="high_risk",
                    fields=[
                        {"name": "OrderId", "type": "string", "location": "body", "required": True, "help_text": "结算单号"},
                        {"name": "Amount", "type": "number", "location": "body", "required": True, "help_text": "金额"},
                        {"name": "Reason", "type": "string", "location": "query", "required": False, "help_text": "撤销原因"},
                    ],
                )
            ],
        ),
        user=admin_user,
    )

    detail = get_custom_http_rpc_service("finance_gw", user=admin_user)["data"]
    assert detail["summary_fields"] == [["OrderId", "订单号"], ["Amount", "金额"]]
    assert len(detail["catalog"][0]["fields"]) == 3
    assert detail["catalog"][0]["param_locations"]["Reason"] == "query"

    captured_reqs: list[dict] = []
    t1 = runtime_auth_scope.set(admin_user.auth_scope)
    t2 = runtime_is_operator.set(True)
    try:
        tool = CloudCallTool(
            cloud_policy=CloudAccessPolicy(enabled=True, mode="full"),
            approval_requester=lambda req: (captured_reqs.append(req) or "suspended"),
        )
        res = tool.forward(
            "finance_gw_CancelSettlement",
            {"OrderId": "ORD-888", "Amount": 1200, "Reason": "duplicate"},
            service="finance_gw",
        )
        assert res["ActionStatus"] == "SUSPENDED"
        assert len(captured_reqs) == 1
        summary = str(captured_reqs[0].get("target_summary") or "")
        assert "订单号: ORD-888" in summary
        assert "金额: 1200" in summary
    finally:
        runtime_is_operator.reset(t2)
        runtime_auth_scope.reset(t1)


def test_legacy_openapi_client_removed():
    """Verify legacy core/openapi_client.py has been completely deleted."""
    legacy_path = Path(__file__).resolve().parent.parent / "core" / "openapi_client.py"
    assert not legacy_path.exists()
    assert importlib.util.find_spec("core.openapi_client") is None


def test_custom_service_dry_run_preview_is_offline_redacted_and_tracks_active_env(tmp_path, monkeypatch):
    """Dry-run preview must never exchange OAuth2 tokens online, never leak secrets, and follow active env."""
    from core.cloud_client import UniversalCloudClient
    from core.protocols.vault import UnifiedCredentialVault

    db_file = tmp_path / "wecom_preview_env.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"w" * 32).decode("ascii"),
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    initialize_database(str(db_file))
    reset_unified_vault_schema_cache()
    reset_protocol_catalog_schema_cache()

    admin_user = CurrentUser("alice", frozenset({"admin", "operator"}), {"iss": "https://idp", "tenant_id": "t-wecom"})
    upsert_custom_http_rpc_service(
        CustomServiceCreateRequest(
            service_id="wecom_app",
            name="企业微信 (WeCom)",
            base_url="https://qyapi.weixin.qq.com",
            auth_scheme="oauth2_client_credentials",
            auth_config={
                "token_preset": "wecom",
                "token_url": "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                "token_in": "query",
                "token_param": "access_token",
            },
            auth_secrets={"client_id": "ww_test", "client_secret": "sec_e2e_never_leak"},
            endpoints=[
                CustomServiceEndpointInput(
                    name="读取成员信息",
                    action="get_user",
                    http_method="GET",
                    path_template="/cgi-bin/user/get",
                    fields=[
                        {"name": "userid", "type": "string", "location": "query", "required": True},
                        {"name": "extra_tag", "type": "string", "location": "query", "required": False},
                    ],
                )
            ],
        ),
        user=admin_user,
    )

    def _forbid_network(*args, **kwargs):
        raise AssertionError("Dry-run preview must not perform outbound HTTP requests")

    monkeypatch.setattr("core.protocols.tokens.OAuth2ClientCredentialsTokenProvider.acquire", _forbid_network)

    t1 = runtime_auth_scope.set(admin_user.auth_scope)
    t2 = runtime_is_operator.set(True)
    try:
        vault = UnifiedCredentialVault()
        vault.upsert_service_environment(
            service_id="wecom_app",
            env_id="dev_env",
            protocol_id="custom_http_rpc",
            name="开发环境",
            tag="DEV",
            endpoint="https://dev-qyapi.weixin.qq.com",
            auth_scheme="oauth2_client_credentials",
            auth_config={
                "token_preset": "wecom",
                "token_url": "https://dev-qyapi.weixin.qq.com/cgi-bin/gettoken",
                "token_in": "query",
                "token_param": "access_token",
            },
            auth_secrets={"client_id": "ww_test", "client_secret": "sec_e2e_never_leak"},
            activate=True,
            scope=admin_user.auth_scope,
        )

        services = registry.list_services()
        wecom_svc = next(s for s in services if s["id"] == "wecom_app")
        assert wecom_svc["base_url"] == "https://dev-qyapi.weixin.qq.com"
        assert wecom_svc["active_env_tag"] == "DEV"
        assert len(wecom_svc["environments"]) == 2

        api_meta = registry.get_api("wecom_app_get_user", service_type="wecom_app")
        assert api_meta is not None
        preview = UniversalCloudClient().generate_preview(
            api_meta,
            {"userid": "zhangsan", "extra_tag": "vip"},
        )
        preview_url = preview["preview_url"]
        curl_cmd = preview["curl_command"]
        assert preview_url.startswith("https://dev-qyapi.weixin.qq.com/cgi-bin/user/get")
        assert "userid=zhangsan" in preview_url
        assert "extra_tag=vip" in preview_url
        assert ("access_token=<redacted>" in preview_url) or ("access_token=%3Credacted%3E" in preview_url)
        assert "sec_e2e_never_leak" not in preview_url
        assert "sec_e2e_never_leak" not in curl_cmd
    finally:
        runtime_is_operator.reset(t2)
        runtime_auth_scope.reset(t1)
