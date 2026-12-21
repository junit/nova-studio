"""Regression tests aligning AI Agent prompts, doc tools, and approval cards with unified multi-protocol layer."""

from types import SimpleNamespace

from core.agent.tool_cloud import CloudGetDocTool, _build_target_summary
from core.protocols.vault import UnifiedCredentialVault
from core.registry import DynamicTimApi, registry
from core.runtime_context import runtime_auth_scope


def test_cloud_get_doc_exposes_http_and_location_metadata(monkeypatch):
    fake_api = DynamicTimApi(
        {
            "api_id": "demo_update_order",
            "service_type": "orders",
            "service_name": "orders",
            "protocol": "openapi",
            "name": "更新订单",
            "command": "updateOrder",
            "http_method": "PATCH",
            "path_template": "/v1/orders/{order_id}",
            "param_locations": {"order_id": "path", "dryRun": "query", "amount": "body"},
            "request_content_type": "application/json",
            "request_body_mode": "json",
            "fields": [
                {"name": "order_id", "type": "string", "required": True},
                {"name": "dryRun", "type": "boolean", "required": False},
                {"name": "amount", "type": "number", "required": True},
            ],
            "sample_payload": {"order_id": "O-1", "amount": 99},
        }
    )

    monkeypatch.setattr("core.agent.tool_cloud.resolve_cloud_api", lambda target, service=None: fake_api)

    tool = CloudGetDocTool(allowed_services=["orders"])
    doc = tool.forward("demo_update_order", service="orders")

    assert doc["http_method"] == "PATCH"
    assert doc["path_template"] == "/v1/orders/{order_id}"
    assert doc["param_locations"] == {"order_id": "path", "dryRun": "query", "amount": "body"}
    assert doc["request_content_type"] == "application/json"
    assert doc["request_body_mode"] == "json"


def test_build_target_summary_reads_vault_service_ui_metadata_summary_fields(tmp_path, monkeypatch):
    db_file = tmp_path / "vault_meta.sqlite3"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    scope = runtime_auth_scope.get()
    UnifiedCredentialVault(db_path=str(db_file)).upsert_service_ui_metadata(
        "orders",
        scope=scope,
        summary_fields=[["OrderId", "订单号"], ["CustomerId", "客户ID"]],
    )
    fake_api = SimpleNamespace(service_type="orders", fields=[], summary_fields=())
    summary = _build_target_summary(
        {"OrderId": "ORD-2026", "CustomerId": "C-88"},
        api_meta=fake_api,
        explicit_service="orders",
    )
    assert "订单号: ORD-2026" in summary
    assert "客户ID: C-88" in summary


def test_protocol_catalog_overlay_inherits_service_summary_fields(tmp_path, monkeypatch):
    from core.protocols.catalogs import ProtocolCatalogStore

    db_file = tmp_path / "catalog_sum.sqlite3"
    monkeypatch.setenv("TC_STUDIO_SQLITE_PATH", str(db_file))
    scope = runtime_auth_scope.get()
    store = ProtocolCatalogStore(db_path=str(db_file))
    store.upsert_service(
        service_id="ali_ecs",
        protocol_id="aliyun_acs3",
        provider="alibaba_cloud",
        product="ecs",
        name="阿里云 ECS",
        short_name="ECS",
        description="Aliyun ECS test",
        default_version="2014-05-26",
        endpoint="ecs.aliyuncs.com",
        doc_url="",
        spec_hash="hash1",
        scope=scope,
        catalog=[
            {
                "api_id": "ali_ecs_delete_instance",
                "name": "删除实例",
                "command": "DeleteInstance",
                "action": "DeleteInstance",
                "http_method": "POST",
                "path_template": "/",
                "fields": [],
            }
        ],
    )
    store.update_service_metadata(
        "ali_ecs",
        summary_fields=[["InstanceId", "实例ID"]],
        scope=scope,
    )
    api = registry.get_api("ali_ecs_delete_instance", service_type="ali_ecs")
    assert api is not None
    assert api.summary_fields == (("InstanceId", "实例ID"),)
    summary = _build_target_summary({"InstanceId": "i-bp12345"}, api_meta=api, explicit_service="ali_ecs")
    assert "实例ID: i-bp12345" in summary


def test_engine_prompt_labels_all_protocols_and_scopes_common_specs(monkeypatch):
    from core.agent.engine import AgentEngine

    mock_services = [
        {"id": "ali_ecs", "name": "阿里云 ECS", "protocol": "aliyun_acs3", "api_count": 3},
        {"id": "crm_rpc", "name": "自研 CRM", "protocol": "custom_http_rpc", "api_count": 2},
        {"id": "petstore", "name": "Petstore", "protocol": "openapi", "api_count": 5},
    ]
    monkeypatch.setattr(
        registry,
        "get_services_summary",
        lambda allowed_services=None: {
            "services": mock_services,
            "prompt_text": "3 个动态服务",
        },
    )

    class _FakeManager:
        def list_memories(self, bot_id):
            return []

        def list_extensions(self, *args, **kwargs):
            return []

        def list_script_skills(self, *args, **kwargs):
            return []

    class _FakeCapSnapshot:
        def validate_scope(self, manager):
            return None

        def enabled(self, key, kind="agent"):
            return key == "cloud"

    monkeypatch.setattr("core.agent.engine.load_capability_snapshot", lambda manager: _FakeCapSnapshot())
    monkeypatch.setattr("core.agent.engine._scope_capability_snapshot_for_bot", lambda snap, bot: snap)
    monkeypatch.setattr("core.agent.context_assembly.build_persistent_context", lambda **kwargs: "")

    bot = SimpleNamespace(
        id="bot_multi",
        name="多云助手",
        avatar="🤖",
        base_prompt="你是多云运维助手。",
        learned_guidelines=[],
        service_scope="all",
        can_create_bots=False,
        is_builtin=False,
    )
    engine = AgentEngine.__new__(AgentEngine)
    engine.manager = _FakeManager()
    prompt = engine.assemble_system_prompt(bot)

    assert "阿里云 ACS3 服务" in prompt
    assert "自定义 HTTP RPC 服务" in prompt
    assert "OpenAPI 服务" in prompt
    assert "腾讯云原生服务" not in prompt
    assert "cloud_get_common_specs" not in prompt
    assert "动态接入服务自适应调用" in prompt


def test_dynamic_multi_protocol_preserves_lowercase_fields_and_subcategory():
    for proto in ("custom_http_rpc", "aliyun_acs3"):
        api = DynamicTimApi(
            {
                "api_id": f"{proto}_list",
                "service_type": f"svc_{proto}",
                "service_name": f"svc_{proto}",
                "protocol": proto,
                "name": "列表查询",
                "command": "ListItems",
                "subcategory": "",
                "fields": [{"name": "region", "type": "string", "required": False}],
            }
        )
        built = api.build_payload({"region": "cn-hangzhou", "pageSize": 20, "cursor": "abc"})
        assert built["pageSize"] == 20
        assert built["cursor"] == "abc"
        meta = api.to_metadata()
        assert meta["subcategory"] == ""
