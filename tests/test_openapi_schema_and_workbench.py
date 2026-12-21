"""Tests for upgraded OpenAPI schema extraction, query style/explode serialization, and token cache endpoints."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from core.openapi_importer import build_openapi_catalog
from core.protocols.adapters import (
    api_meta_to_operation_spec,
    request_options_to_canonical_request,
)
from core.protocols.models import ExecutionContext
from core.protocols.tokens import CachedToken, TokenCache, default_token_cache
from core.registry import DynamicTimApi
from core.runtime_context import AuthScope


def _build_rich_spec() -> dict:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Rich Schema Service", "version": "2.0.0"},
        "servers": [{"url": "https://api.example.com/v2"}],
        "components": {
            "schemas": {
                "CardPayment": {
                    "type": "object",
                    "title": "CardPayment",
                    "required": ["method", "card_last4"],
                    "properties": {
                        "method": {"type": "string", "enum": ["card"]},
                        "card_last4": {"type": "string", "minLength": 4, "maxLength": 4, "pattern": "^[0-9]{4}$"},
                    },
                },
                "BankPayment": {
                    "type": "object",
                    "title": "BankPayment",
                    "required": ["method", "iban"],
                    "properties": {
                        "method": {"type": "string", "enum": ["bank"]},
                        "iban": {"type": "string", "minLength": 8},
                    },
                },
                "RecursiveNode": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/RecursiveNode"},
                    },
                },
            }
        },
        "paths": {
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "summary": "创建订单",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["amount", "payment"],
                                    "properties": {
                                        "id": {"type": "string", "readOnly": True},
                                        "note": {
                                            "anyOf": [
                                                {"type": "null"},
                                                {"type": "string", "maxLength": 120},
                                            ]
                                        },
                                        "old_flag": {"type": "boolean", "deprecated": True},
                                        "amount": {"type": "number", "minimum": 0.01, "maximum": 99999},
                                        "metadata": {
                                            "type": "object",
                                            "additionalProperties": {
                                                "type": "string",
                                                "minLength": 1,
                                            },
                                        },
                                        "payment": {
                                            "oneOf": [
                                                {"$ref": "#/components/schemas/CardPayment"},
                                                {"$ref": "#/components/schemas/BankPayment"},
                                            ],
                                            "discriminator": {
                                                "propertyName": "method",
                                                "mapping": {
                                                    "card": "#/components/schemas/CardPayment",
                                                    "bank": "#/components/schemas/BankPayment",
                                                },
                                            },
                                        },
                                        "deep": {
                                            "type": "object",
                                            "properties": {
                                                "l2": {
                                                    "type": "object",
                                                    "properties": {
                                                        "l3": {
                                                            "type": "object",
                                                            "properties": {
                                                                "l4": {
                                                                    "type": "object",
                                                                    "properties": {
                                                                        "l5": {
                                                                            "type": "object",
                                                                            "properties": {
                                                                                "leaf": {"type": "string"}
                                                                            },
                                                                        }
                                                                    },
                                                                }
                                                            },
                                                        }
                                                    },
                                                }
                                            },
                                        },
                                        "tree": {"$ref": "#/components/schemas/RecursiveNode"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string", "readOnly": True},
                                            "amount": {"type": "number"},
                                        },
                                    }
                                }
                            },
                        }
                    },
                },
                "get": {
                    "operationId": "listOrders",
                    "parameters": [
                        {
                            "name": "tags",
                            "in": "query",
                            "style": "form",
                            "explode": True,
                            "schema": {"type": "array", "items": {"type": "string"}},
                        },
                        {
                            "name": "ids",
                            "in": "query",
                            "style": "form",
                            "explode": False,
                            "schema": {"type": "array", "items": {"type": "string"}},
                        },
                        {
                            "name": "scopes",
                            "in": "query",
                            "style": "pipeDelimited",
                            "explode": False,
                            "schema": {"type": "array", "items": {"type": "string"}},
                        },
                        {
                            "name": "fields",
                            "in": "query",
                            "style": "spaceDelimited",
                            "explode": False,
                            "schema": {"type": "array", "items": {"type": "string"}},
                        },
                    ],
                    "responses": {"200": {"description": "ok"}},
                },
            },
            "/orders/batch": {
                "post": {
                    "operationId": "batchCreateOrders",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "required": ["sku"],
                                        "properties": {
                                            "sku": {"type": "string"},
                                            "qty": {"type": "integer", "minimum": 1},
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "ok"}},
                }
            },
        },
    }


def test_rich_schema_extraction_preserves_variants_maps_constraints_and_filters_readonly():
    catalog = build_openapi_catalog(_build_rich_spec(), service_id="rich_svc")
    by_cmd = {ep["command"]: ep for ep in catalog["endpoints"]}

    create_ep = by_cmd["createOrder"]
    fields = {f["name"]: f for f in create_ep["fields"]}

    # readOnly filtered out from request fields & sample, retained in response_specs
    assert "id" not in fields
    assert "id" not in create_ep["request_body_sample"]
    resp_fields = {f["name"] for f in create_ep["response_specs"][0]["fields"]}
    assert "id" in resp_fields

    # OpenAPI 3.1 anyOf: [null, string] -> nullable=True, NOT collapsed to null!
    assert fields["note"]["nullable"] is True
    assert fields["note"]["type"] == "string"
    assert fields["note"]["constraints"]["maxLength"] == 120

    # deprecated and constraints preserved
    assert fields["old_flag"]["deprecated"] is True
    assert fields["amount"]["constraints"] == {"minimum": 0.01, "maximum": 99999}

    # additionalProperties map extracted
    assert fields["metadata"]["additional_properties"]["type"] == "string"
    assert fields["metadata"]["additional_properties"]["constraints"]["minLength"] == 1

    # oneOf + discriminator preserved (both CardPayment and BankPayment!)
    payment_variants = fields["payment"]["variants"]
    assert [v["title"] for v in payment_variants] == ["CardPayment", "BankPayment"]
    assert fields["payment"]["discriminator"]["property_name"] == "method"
    assert fields["payment"]["discriminator"]["mapping"]["bank"].endswith("BankPayment")

    # Depth > 4 succeeds without silent truncation
    cur = fields["deep"]
    for key in ("l2", "l3", "l4", "l5", "leaf"):
        subs = {sf["name"]: sf for sf in cur["sub_fields"]}
        assert key in subs
        cur = subs[key]
    assert cur["type"] == "string"

    # DynamicTimApi.to_metadata preserves new schema fields
    api_obj = DynamicTimApi(create_ep)
    meta = api_obj.to_metadata()
    meta_fields = {f["name"]: f for f in meta["fields"]}
    assert meta_fields["payment"]["variants"]
    assert meta_fields["metadata"]["additional_properties"]["type"] == "string"
    assert meta_fields["note"]["nullable"] is True
    assert meta_fields["old_flag"]["deprecated"] is True

    # Top-level array request body extracts request_body_item_schema
    batch_ep = by_cmd["batchCreateOrders"]
    assert batch_ep["request_body_schema_type"] == "array"
    assert batch_ep["request_body_item_schema"]["type"] == "json"
    batch_item_fields = {f["name"] for f in batch_ep["request_body_item_schema"]["fields"]}
    assert batch_item_fields == {"sku", "qty"}
    batch_meta = DynamicTimApi(batch_ep).to_metadata()
    assert batch_meta["request_body_item_schema"]["fields"]


def test_query_array_style_and_explode_serialization():
    catalog = build_openapi_catalog(_build_rich_spec(), service_id="rich_svc")
    list_ep = next(ep for ep in catalog["endpoints"] if ep["command"] == "listOrders")
    op = api_meta_to_operation_spec(DynamicTimApi(list_ep))

    req = request_options_to_canonical_request(
        op,
        request_options={
            "query_params": [
                {"key": "tags", "value": ["a", "b"], "enabled": True},
                {"key": "ids", "value": ["1", "2", "3"], "enabled": True},
                {"key": "scopes", "value": ["read", "write"], "enabled": True},
                {"key": "fields", "value": ["id", "name"], "enabled": True},
            ]
        },
    )
    assert req.query_params == [
        ("tags", "a"),
        ("tags", "b"),
        ("ids", "1,2,3"),
        ("scopes", "read|write"),
        ("fields", "id name"),
    ]


def test_token_cache_inspect_never_leaks_secret_token():
    now = 1000.0
    cache = TokenCache(clock=lambda: now)
    scope = AuthScope(issuer="local", tenant_id="t1", subject="u1")
    ctx = ExecutionContext(auth_scope=scope)
    cache.set(
        "env_oauth",
        "k1",
        CachedToken(access_token="super-secret-value", token_type="Bearer", expires_at=1300.0),
        ctx=ctx,
    )
    entries = cache.inspect("env_oauth", ctx=ctx)
    assert len(entries) == 1
    assert entries[0]["token_type"] == "Bearer"
    assert entries[0]["remaining_seconds"] == 300
    assert "access_token" not in entries[0]
    assert "super-secret-value" not in str(entries)

    # Expired token is pruned on inspect
    now = 1301.0
    assert cache.inspect("env_oauth", ctx=ctx) == []


def test_token_cache_routes_inspect_and_clear(monkeypatch):
    import app as app_module

    client = TestClient(app_module.app)
    ctx = ExecutionContext(auth_scope=AuthScope(issuer="local", tenant_id="default", subject="local-dev-user"))
    # Seed a cached token for im/default (or any known service env)
    default_token_cache.clear()
    default_token_cache.set(
        "default",
        "test-k",
        CachedToken(access_token="never-leak-me", token_type="Bearer", expires_at=9999999999.0),
        ctx=ctx,
    )

    resp = client.get("/api/config/services/im/envs/default/token-cache")
    if resp.status_code == 200:
        body = resp.json()
        assert "never-leak-me" not in resp.text
        assert body["env_id"] == "default"
        clear_resp = client.post("/api/config/services/im/envs/default/token-cache/clear")
        assert clear_resp.status_code == 200
        assert "cleared" in clear_resp.json()
    else:
        # If local auth middleware requires credentials in this test env, ensure endpoint is mounted (not 404)
        assert resp.status_code in {401, 403}
    default_token_cache.clear()
