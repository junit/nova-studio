"""Batch 20: large MCP Hub limits (SSE/tools/schema/catalog) and safe diagnostics."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
import json

import httpx2
import pytest

from apis.extensions import BotToolScopePayload, McpSetupPayload
from core.extensions import mcp_runtime as mcp_runtime_mod
from core.extensions.bot_tool_scopes import BotToolScopes
from core.extensions.contracts import MAX_SCHEMA_BYTES, validate_schema
from core.extensions.mcp_runtime import (
    CatalogValidationError,
    McpRuntime,
    UpstreamError,
    definition_digest,
)
from core.extensions.network import GuardedTransport, NetworkPolicy, TransportGuardError
from core.extensions.store import (
    ExtensionStore,
    MCP_MAX_CATALOG_ENTRIES,
    MCP_MAX_SSE_EVENT_BYTES,
    encode,
)
from core.runtime_context import AuthScope


def _make_store_and_asset(tmp_path, monkeypatch, url="http://127.0.0.1:3425/mcp/hub"):
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS", "http://127.0.0.1:3425")
    store = ExtensionStore(str(tmp_path / "ext.sqlite3"))
    scope = AuthScope(issuer="", tenant_id="", subject="user-1")
    asset = store.save_asset(
        scope,
        kind="mcp",
        name="large-hub",
        visibility="personal",
        config={
            "transport": "streamable-http",
            "url": url,
            "mode": "auto",
            "auth_type": "none",
        },
    )
    return store, scope, asset


def _make_tool(index: int, *, padding_len: int = 0) -> dict:
    props = {"query": {"type": "string", "description": "q" * padding_len}}
    return {
        "name": f"tool_{index}",
        "description": f"Synthetic tool {index}",
        "inputSchema": {"type": "object", "properties": props},
    }


class _FakePage:
    def __init__(self, field: str, items: list[dict], next_cursor: str | None = None):
        self.next_cursor = next_cursor
        setattr(self, field, [SimpleNamespace(model_dump=lambda _item=item, **_: _item) for item in items])


class _FakeServerInfo:
    def model_dump(self, mode="json"):
        return {"name": "fake-hub", "version": "1.0"}


class _FakeClient:
    def __init__(self, tools_pages: list[list[dict]], protocol_version: str = "2025-06-18"):
        self.tools_pages = tools_pages
        self.protocol_version = protocol_version
        self.server_info = _FakeServerInfo()
        self.server_capabilities = SimpleNamespace(tools=True, resources=False, prompts=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def list_tools(self, cursor=None):
        idx = int(cursor) if cursor is not None else 0
        items = self.tools_pages[idx]
        nxt = str(idx + 1) if idx + 1 < len(self.tools_pages) else None
        return _FakePage("tools", items, next_cursor=nxt)


def _health_failures(store: ExtensionStore, asset_id: str) -> int:
    with store.connection() as conn:
        row = conn.execute(
            "SELECT failures FROM extension_mcp_health WHERE asset_id=?",
            (asset_id,),
        ).fetchone()
    return int(row[0]) if row else 0


def test_validate_schema_accepts_45kb_and_rejects_over_128kb():
    # ~45 KiB valid Draft-2020-12 schema (like Linear's automation tool)
    props = {f"field_{i}": {"type": "string", "description": "x" * 200} for i in range(190)}
    schema_45k = {"type": "object", "properties": props}
    size_45k = len(encode(schema_45k, limit=MAX_SCHEMA_BYTES).encode("utf-8"))
    assert 40 * 1024 <= size_45k <= 60 * 1024
    validate_schema(schema_45k, "json-schema-2020-12")

    # >128 KiB schema rejected with clear Chinese message
    big_props = {f"field_{i}": {"type": "string", "description": "x" * 500} for i in range(280)}
    schema_over = {"type": "object", "properties": big_props}
    assert len(json.dumps(schema_over).encode("utf-8")) > MAX_SCHEMA_BYTES
    with pytest.raises(ValueError, match="128 KiB"):
        validate_schema(schema_over, "json-schema-2020-12")


@pytest.mark.asyncio
async def test_discover_and_policies_accept_600_tools_and_large_catalog(tmp_path, monkeypatch):
    store, scope, asset = _make_store_and_asset(tmp_path, monkeypatch)
    runtime = McpRuntime(store, None)

    tools = [_make_tool(i, padding_len=2100) for i in range(600)]
    catalog_bytes = len(encode({"tools": tools}, limit=8 * 1024 * 1024).encode("utf-8"))
    assert catalog_bytes > 1_200_000

    pages = [tools[i : i + 200] for i in range(0, 600, 200)]

    @asynccontextmanager
    async def fake_connect(sc, aid, **kwargs):
        yield _FakeClient(pages), None, None, asset, SimpleNamespace(call_timeout=30.0)

    monkeypatch.setattr(runtime, "connect", fake_connect)
    catalog = await runtime.discover(scope, asset["id"], persist=True)
    assert len(catalog["tools"]) == 600

    # Tool policies, API payload schemas, and BotToolScopes all accept 600 tools
    policy_map = {
        t["name"]: {
            "schema_digest": definition_digest(t),
            "enabled": True,
            "require_approval": False,
            "risk": "read",
        }
        for t in catalog["tools"]
    }
    setup_payload = McpSetupPayload(expected_version=asset["version"], tools=policy_map)
    assert len(setup_payload.tools) == 600

    store.set_tool_policies(scope, asset["id"], policy_map, expected_version=asset["version"])
    store.add_binding(scope, "bot-large", asset["id"])

    selected = {t["name"]: definition_digest(t) for t in catalog["tools"]}
    scope_payload = BotToolScopePayload(
        expected_generation=0,
        expected_version=asset["version"],
        mode="selected",
        tools=selected,
    )
    assert len(scope_payload.tools) == 600
    saved_scope = BotToolScopes(store).save(
        scope,
        "bot-large",
        asset["id"],
        expected_generation=0,
        expected_version=asset["version"],
        mode="selected",
        tools=selected,
    )
    assert len(saved_scope["effective"]) == 600


@pytest.mark.asyncio
async def test_discover_catalog_errors_preserve_reason_and_do_not_trip_health(tmp_path, monkeypatch):
    store, scope, asset = _make_store_and_asset(tmp_path, monkeypatch)
    runtime = McpRuntime(store, None)

    captured_sse_limits: list[int | None] = []

    def fake_streamable(url, *, http_client=None, terminate_on_close=True, max_sse_event_size=None):
        captured_sse_limits.append(max_sse_event_size)
        return SimpleNamespace()

    # Run discover through real connect() with stubbed transport & Client to verify
    # CatalogValidationError bypasses feedback.record() and keeps exact message.
    class _OverLimitClient(_FakeClient):
        def __init__(self, *args, **kwargs):
            too_many = [_make_tool(i) for i in range(MCP_MAX_CATALOG_ENTRIES + 1)]
            pages = [too_many[i : i + 250] for i in range(0, len(too_many), 250)]
            super().__init__(pages)

    monkeypatch.setattr(mcp_runtime_mod, "streamable_http_client", fake_streamable)
    monkeypatch.setattr(mcp_runtime_mod, "Client", _OverLimitClient)

    with pytest.raises(CatalogValidationError, match=str(MCP_MAX_CATALOG_ENTRIES)) as exc_info:
        await runtime.discover(scope, asset["id"], persist=False)
    assert isinstance(exc_info.value, UpstreamError)
    assert captured_sse_limits == [4 * 1024 * 1024]
    assert MCP_MAX_SSE_EVENT_BYTES == 4 * 1024 * 1024
    assert _health_failures(store, asset["id"]) == 0

    # Invalid/oversized tool schema preserves sanitized tool name & exact reason
    class _BadSchemaClient(_FakeClient):
        def __init__(self, *args, **kwargs):
            bad_tool = {
                "name": "linear__Huge\x00Tool",
                "description": "bad",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        f"p{i}": {"type": "string", "description": "z" * 500} for i in range(280)
                    },
                },
            }
            super().__init__([[bad_tool]])

    monkeypatch.setattr(mcp_runtime_mod, "Client", _BadSchemaClient)
    with pytest.raises(CatalogValidationError, match="linear__HugeTool") as schema_exc:
        await runtime.discover(scope, asset["id"], persist=False)
    assert "128 KiB" in str(schema_exc.value)
    assert "\x00" not in str(schema_exc.value)
    assert _health_failures(store, asset["id"]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_fragment"),
    [
        (401, "HTTP 401"),
        (404, "HTTP 404"),
        (405, "HTTP 405"),
        (307, "HTTP 307"),
    ],
)
async def test_connect_surfaces_safe_http_status_without_leaking_body(
    tmp_path, monkeypatch, status_code, expected_fragment
):
    store, scope, asset = _make_store_and_asset(tmp_path, monkeypatch)
    runtime = McpRuntime(store, None)

    async def fake_resolve(self, url):
        return ("http", "127.0.0.1", 3425), "127.0.0.1"

    class _StatusTransport(httpx2.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            return httpx2.Response(
                status_code,
                headers={"Location": "http://127.0.0.1:3425/mcp/hub/"} if status_code == 307 else {},
                content=b'{"error":"TOP_SECRET_UPSTREAM_BODY"}',
            )

        async def aclose(self):
            return None

    monkeypatch.setattr(NetworkPolicy, "resolve", fake_resolve)
    monkeypatch.setattr(mcp_runtime_mod, "GuardedTransport", _StatusTransport)

    with pytest.raises(UpstreamError, match=expected_fragment) as exc_info:
        await runtime.discover(scope, asset["id"], persist=False)
    assert "TOP_SECRET_UPSTREAM_BODY" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_connect_clears_initial_404_after_200_response(tmp_path, monkeypatch):
    store, scope, asset = _make_store_and_asset(tmp_path, monkeypatch)
    runtime = McpRuntime(store, None)
    calls = {"n": 0}

    async def fake_resolve(self, url):
        return ("http", "127.0.0.1", 3425), "127.0.0.1"

    class _AutoProbeTransport(httpx2.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, request):
            calls["n"] += 1
            if calls["n"] == 1:
                # Simulate mode="auto" server/discover probe returning 404
                return httpx2.Response(404, content=b"not found")
            # Subsequent initialize returns 200 with malformed body (no JSON-RPC result)
            return httpx2.Response(
                200,
                headers={"content-type": "application/json"},
                content=b'{"not_jsonrpc":true}',
            )

        async def aclose(self):
            return None

    monkeypatch.setattr(NetworkPolicy, "resolve", fake_resolve)
    monkeypatch.setattr(mcp_runtime_mod, "GuardedTransport", _AutoProbeTransport)

    with pytest.raises(UpstreamError) as exc_info:
        await runtime.discover(scope, asset["id"], persist=False)
    # Initial 404 must be cleared once the 200 response arrived
    assert "HTTP 404" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_fragment"),
    [
        ("gzip", "压缩响应"),
        ("oversize", "超过大小限制"),
    ],
)
async def test_connect_surfaces_transport_guard_errors(
    tmp_path, monkeypatch, mode, expected_fragment
):
    store, scope, asset = _make_store_and_asset(tmp_path, monkeypatch)
    runtime = McpRuntime(store, None)

    async def fake_resolve(self, url):
        return ("http", "127.0.0.1", 3425), "127.0.0.1"

    class _BytesStream(httpx2.AsyncByteStream):
        def __init__(self, data: bytes):
            self._data = data

        async def __aiter__(self):
            yield self._data

        async def aclose(self):
            return None

    class _MockUpstream(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if mode == "gzip":
                return httpx2.Response(
                    200,
                    headers={"content-encoding": "gzip", "content-type": "application/json"},
                    stream=_BytesStream(b"compressed-secret-bytes"),
                )
            return httpx2.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_BytesStream(b"x" * 1024),
            )

        async def aclose(self):
            return None

    def _guarded_factory(*args, **kwargs):
        if mode == "oversize":
            kwargs["max_response_bytes"] = 128
        transport = GuardedTransport(*args, **kwargs)
        transport._transports[("http", "127.0.0.1", 3425, "127.0.0.1")] = _MockUpstream()
        return transport

    monkeypatch.setattr(NetworkPolicy, "resolve", fake_resolve)
    monkeypatch.setattr(NetworkPolicy, "check_resolved", lambda self, url, addr=None: ("http", "127.0.0.1", 3425))
    monkeypatch.setattr(mcp_runtime_mod, "GuardedTransport", _guarded_factory)

    with pytest.raises(UpstreamError, match=expected_fragment) as exc_info:
        await runtime.discover(scope, asset["id"], persist=False)
    assert "compressed-secret-bytes" not in str(exc_info.value)


def test_guarded_transport_default_limit_and_error_type():
    policy = NetworkPolicy(approved_origins=["http://127.0.0.1:3425"])
    transport = GuardedTransport(policy, resource_url="http://127.0.0.1:3425/mcp/hub")
    assert transport.max_response_bytes == 8 * 1024 * 1024
    assert issubclass(TransportGuardError, ValueError)
