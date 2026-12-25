import asyncio
import multiprocessing
import socket

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.auth import CurrentUser
from core.network_rules import CAPABILITY_POLICY_KEY, WebsiteRules
from core.network_settings import (
    ENV_FIELDS, NetworkConfigurationError, NetworkSettingsConflict, PrivateOrigins,
    deployment_network, deployment_view, save_deployment_network,
)
from core.persistence import SqliteAppSettingsStore
from core.runtime_context import AuthScope
from core.extensions.network import GuardedTransport, NetworkPolicy, NetworkPolicyError


@pytest.fixture
def store(tmp_path, monkeypatch):
    for variable in (*ENV_FIELDS.values(), "NOVA_STUDIO_NETWORK_CONFIG"):
        monkeypatch.delenv(variable, raising=False)
    return SqliteAppSettingsStore(str(tmp_path / "network.sqlite3"))


def scoped_rules(store, scope, rules):
    old = store.get(CAPABILITY_POLICY_KEY, issuer=scope.issuer, tenant_id=scope.tenant_id)
    store.set(CAPABILITY_POLICY_KEY, {"schema_version": 6, "disabled_ids": [], "enabled_ids": [],
              "web_fetch": {}, "extension_network": rules, "browser": {}}, issuer=scope.issuer, tenant_id=scope.tenant_id,
              expected_version=old["version"] if old else 0)


@pytest.mark.parametrize(("mode", "allowed", "denied", "host", "expected"), [
    ("disabled", ["good.example"], [], "good.example", False),
    ("all_public", [], [], "any.example", True),
    ("all_public", [], ["bad.example"], "bad.example", False),
    ("allowlist", ["good.example"], [], "good.example", True),
    ("allowlist", ["good.example"], ["good.example"], "good.example", False),
    ("allowlist", ["*.example.com"], [], "a.example.com", True),
    ("allowlist", ["*.example.com"], [], "a.b.example.com", True),
    ("allowlist", ["*.example.com"], [], "example.com", False),
    ("allowlist", ["*.example.com"], [], "evil-example.com", False),
    ("allowlist", ["*.example.com"], [], "example.com.evil.test", False),
    ("all_public", [], ["*.example.com"], "a.example.com", False),
    ("allowlist", ["EXAMPLE.com."], [], "example.COM", True),
    ("allowlist", ["例子.测试"], [], "xn--fsqu00a.xn--0zwm56d", True),
    ("all_public", [], ["faß.example"], "xn--fa-hia.example", False),
    ("allowlist", ["faß.example"], [], "xn--fa-hia.example", True),
])
def test_website_modes_patterns_and_deny_precedence(mode, allowed, denied, host, expected):
    assert WebsiteRules(mode=mode, allowed_domains=allowed, denied_domains=denied).allows(host) is expected


@pytest.mark.parametrize("bad", ["https://example.com", "good.example/evil", "*bad.example", "example.*", "a..example", "127.0.0.1", 1])
def test_domain_patterns_reject_ambiguous_input(bad):
    with pytest.raises(ValidationError):
        WebsiteRules(denied_domains=[bad])


def test_star_is_an_explicit_public_mode_and_keeps_denials():
    rules = WebsiteRules(allowed_domains=["*"], denied_domains=["bad.example"])
    assert rules.mode == "all_public" and rules.allowed_domains == ()
    assert not rules.allows("bad.example")
    with pytest.raises(ValidationError):
        WebsiteRules(allowed_domains=["*", "example.com"])


def test_config_precedence_explicit_empty_and_field_locks(store, tmp_path, monkeypatch):
    saved = save_deployment_network(store, PrivateOrigins(extension_private_origins=["https://database.example"]),
                                    expected_version=0, updated_by="test")
    assert saved["version"] == 1
    config = tmp_path / "network.toml"
    config.write_text('[network]\nextension_private_origins = ["https://file.example"]\n')
    monkeypatch.setenv("NOVA_STUDIO_NETWORK_CONFIG", str(config))
    assert deployment_view(store)["values"]["extension_private_origins"] == ["https://file.example"]
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS", "")
    view = deployment_view(store)
    assert view["values"]["extension_private_origins"] == []
    assert view["sources"]["extension_private_origins"] == "environment"
    with pytest.raises(NetworkSettingsConflict):
        save_deployment_network(store, PrivateOrigins(extension_private_origins=["https://other.example"]),
                                expected_version=1, updated_by="test")
    assert deployment_view(store)["version"] == 1
    monkeypatch.delenv("NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS")
    assert deployment_view(store)["sources"]["extension_private_origins"] == "file"
    # A replacement file is read on the next operation; no process reload.
    config.write_text('[network]\nweb_private_origins = ["https://web.example"]\n')
    view = deployment_view(store)
    assert view["values"]["extension_private_origins"] == ["https://database.example"]
    assert view["values"]["web_private_origins"] == ["https://web.example"]


@pytest.mark.parametrize("body", ["broken = [", "[unknown]\na = 1", "[network]\nunknown = true", "[network]\nextension_private_origins = [1]", "x" * 65537])
def test_invalid_config_fails_closed_without_paths_or_contents(store, tmp_path, monkeypatch, body):
    config = tmp_path / "private-config.toml"
    config.write_text(body)
    monkeypatch.setenv("NOVA_STUDIO_NETWORK_CONFIG", str(config))
    with pytest.raises(NetworkConfigurationError) as error:
        deployment_network(store)
    assert str(config) not in str(error.value) and body not in str(error.value)


def test_proxy_credentials_do_not_appear_in_administrator_payload(store, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_EXTENSION_PROXY_URL", "http://synthetic-user:synthetic-password@proxy.example:8080")
    view = deployment_view(store)
    assert view["proxy"] == "http://proxy.example:8080"
    assert "synthetic-password" not in str(view)


@pytest.mark.parametrize("entry", ["*", "https://*.example", "https://example/a", "https://example?q=1", "https://u:p@example", 42])
def test_private_origins_are_exact_and_strict(entry):
    with pytest.raises(ValidationError):
        PrivateOrigins(extension_private_origins=[entry])


@pytest.mark.parametrize("entry", ["http://web.example", "https://web.example:444"])
def test_web_private_exceptions_do_not_expand_the_transport(entry):
    with pytest.raises(ValidationError):
        PrivateOrigins(web_private_origins=[entry])


@pytest.mark.asyncio
async def test_live_extension_policy_isolated_by_issuer_and_tenant(store, monkeypatch):
    owner = AuthScope("issuer-a", "tenant-a", "alice")
    scoped_rules(store, owner, {"mode": "all_public", "denied_domains": ["blocked.example"]})
    calls = []
    async def resolve(*args, **kwargs):
        calls.append(True)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    policy = NetworkPolicy(scope=owner, database_path=store.path)
    with pytest.raises(NetworkPolicyError):
        await policy.resolve("https://blocked.example")
    assert not calls
    for other in (AuthScope("issuer-b", "tenant-a", "alice"), AuthScope("issuer-a", "tenant-b", "alice")):
        assert (await NetworkPolicy(scope=other, database_path=store.path).resolve("https://blocked.example"))[1] == "8.8.8.8"
    scoped_rules(store, owner, {"mode": "all_public"})
    assert (await policy.resolve("https://blocked.example"))[1] == "8.8.8.8"


@pytest.mark.asyncio
async def test_dns_completion_cannot_send_after_policy_revocation(store, monkeypatch):
    scope = AuthScope("issuer", "tenant", "alice")
    sent = []
    async def resolve(*args, **kwargs):
        scoped_rules(store, scope, {"mode": "disabled"})
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs): pass
        async def handle_async_request(self, request):
            sent.append(True)
            return httpx2.Response(200)
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(scope=scope, database_path=store.path), resource_url="https://good.example", verify=False)) as client:
        with pytest.raises(NetworkPolicyError):
            await client.get("https://good.example")
    assert not sent


@pytest.mark.asyncio
async def test_live_stream_revocation_closes_source(store, monkeypatch):
    scope = AuthScope("issuer", "tenant", "alice")
    closed = []
    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b"first"
            scoped_rules(store, scope, {"mode": "disabled"})
            yield b"must not be delivered"
        async def aclose(self): closed.append(True)
    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs): pass
        async def handle_async_request(self, request): return httpx2.Response(200, stream=Stream())
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(scope=scope, database_path=store.path), resource_url="https://good.example", verify=False)) as client:
        with pytest.raises(NetworkPolicyError):
            await client.get("https://good.example")
    assert closed


@pytest.mark.asyncio
async def test_idle_stream_revocation_closes_without_another_remote_event(store, monkeypatch):
    scope = AuthScope("issuer", "tenant", "alice")
    reading, closed = asyncio.Event(), []
    async def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Future()
            yield b"unreachable"
        async def aclose(self): closed.append(True)
    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs): pass
        async def handle_async_request(self, request): return httpx2.Response(200, stream=Stream())
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(scope=scope, database_path=store.path), resource_url="https://good.example", verify=False)) as client:
        task = asyncio.create_task(client.get("https://good.example"))
        await asyncio.wait_for(reading.wait(), 2)
        scoped_rules(store, scope, {"mode": "disabled"})
        with pytest.raises(NetworkPolicyError):
            await asyncio.wait_for(task, 2)
    assert closed


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::ffff:a9fe:a9fe", "fd00:ec2::254"])
async def test_all_public_and_star_do_not_grant_private_access(store, monkeypatch, address):
    scope = AuthScope("issuer", "tenant", "alice")
    scoped_rules(store, scope, {"allowed_domains": ["*"]})
    async def resolve(*args, **kwargs):
        return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    with pytest.raises(NetworkPolicyError):
        await NetworkPolicy(scope=scope, database_path=store.path).resolve("https://good.example")


def _deployment_contender(path, gate, connection):
    gate.wait(5)
    try:
        result = save_deployment_network(SqliteAppSettingsStore(path), PrivateOrigins(), expected_version=0, updated_by="child")
        connection.send(("saved", result["version"]))
    except NetworkSettingsConflict:
        connection.send(("conflict", None))
    finally:
        connection.close()


def test_two_process_deployment_writes_have_one_cas_winner(store):
    deployment_view(store)
    context = multiprocessing.get_context("spawn")
    gate = context.Event()
    pipes = [context.Pipe(duplex=False) for _ in range(2)]
    processes = [context.Process(target=_deployment_contender, args=(store.path, gate, pipes[i][1])) for i in range(2)]
    try:
        for process in processes: process.start()
        gate.set()
        assert all(pipe[0].poll(10) for pipe in pipes)
        assert sorted(pipe[0].recv()[0] for pipe in pipes) == ["conflict", "saved"]
    finally:
        for process in processes:
            process.join(2)
            if process.is_alive(): process.kill(); process.join(2)
        for left, right in pipes: left.close(); right.close()
    assert all(process.exitcode == 0 for process in processes)


def _policy_reader(path, connection):
    policy = NetworkPolicy(scope=AuthScope("issuer", "tenant", "alice"), database_path=path)
    policy.check_resolved("https://good.example", "8.8.8.8")
    connection.send("ready")
    connection.recv()
    try:
        policy.check_resolved("https://good.example", "8.8.8.8")
        connection.send("allowed")
    except NetworkPolicyError:
        connection.send("denied")
    finally:
        connection.close()


def test_running_process_reads_latest_policy_without_restart(store):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_policy_reader, args=(store.path, child))
    try:
        process.start()
        assert parent.poll(10) and parent.recv() == "ready"
        scoped_rules(store, AuthScope("issuer", "tenant", "alice"), {"mode": "disabled"})
        parent.send("continue")
        assert parent.poll(10) and parent.recv() == "denied"
    finally:
        process.join(2)
        if process.is_alive(): process.kill(); process.join(2)
        parent.close(); child.close()
    assert process.exitcode == 0


def test_http_deployment_permission_cas_and_tenant_settings(tmp_path, monkeypatch):
    import app as app_module
    from apis import agent_dependencies
    import core.auth as auth
    from core.agent.bot_manager import BotManager
    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    user = CurrentUser("alice", frozenset({"admin"}), {"iss": "issuer", "tenant_id": "tenant"})
    monkeypatch.setattr(auth, "authenticate_request", lambda request: user)
    http = TestClient(app_module.app)
    payload = {"expected_version": 0, "extension_private_origins": ["https://internal.example"], "web_private_origins": []}
    assert http.get("/api/agent/capabilities").json()["deployment_network"] is None
    assert http.put("/api/agent/network/deployment", json=payload).status_code == 403
    user = CurrentUser("alice", frozenset({"admin", "network_admin"}), {"iss": "issuer", "tenant_id": "tenant"})
    first = http.get("/api/agent/capabilities")
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json()["deployment_network"]["version"] == 0
    assert http.put("/api/agent/network/deployment", json=payload).status_code == 200
    assert http.put("/api/agent/network/deployment", json=payload).status_code == 409
    capabilities = first.json()
    response = http.put("/api/agent/capabilities", json={"expected_version": capabilities["version"],
        "catalog_version": capabilities["catalog_version"], "disabled_ids": [], "enabled_ids": ["web_fetch"],
        "web_fetch": {"mode": "all_public", "denied_domains": ["*.blocked.example"]},
        "extension_network": {"mode": "allowlist", "allowed_domains": ["*.example.com"]}})
    assert response.status_code == 200, response.text
    assert response.json()["web_fetch"]["mode"] == "all_public"
    user = CurrentUser("alice", frozenset({"admin"}), {"iss": "other", "tenant_id": "tenant"})
    other = http.get("/api/agent/capabilities").json()
    assert other["extension_network"]["mode"] == "all_public" and other["enabled_ids"] == []
    assert other["deployment_network"] is None


@pytest.mark.asyncio
async def test_allow_proxy_fake_ip_setting_and_network_guard(store, tmp_path, monkeypatch):
    from core.agent.web_policy import WebAccessError, public_address
    from core.protocols.transport import build_guarded_network_policy

    # 1. Defaults to False, persists via database, and respects file > env precedence.
    assert deployment_view(store)["values"]["allow_proxy_fake_ip"] is False
    saved = save_deployment_network(
        store,
        PrivateOrigins(allow_proxy_fake_ip=True),
        expected_version=0,
        updated_by="admin",
    )
    assert saved["values"]["allow_proxy_fake_ip"] is True
    assert saved["sources"]["allow_proxy_fake_ip"] == "database"

    config = tmp_path / "network.toml"
    config.write_text("[network]\nallow_proxy_fake_ip = false\n")
    monkeypatch.setenv("NOVA_STUDIO_NETWORK_CONFIG", str(config))
    assert deployment_view(store)["values"]["allow_proxy_fake_ip"] is False
    assert deployment_view(store)["sources"]["allow_proxy_fake_ip"] == "file"

    monkeypatch.setenv("NOVA_STUDIO_ALLOW_PROXY_FAKE_IP", "true")
    assert deployment_view(store)["values"]["allow_proxy_fake_ip"] is True
    assert deployment_view(store)["sources"]["allow_proxy_fake_ip"] == "environment"
    with pytest.raises(NetworkSettingsConflict):
        save_deployment_network(
            store,
            PrivateOrigins(allow_proxy_fake_ip=False),
            expected_version=1,
            updated_by="admin",
        )

    monkeypatch.setenv("NOVA_STUDIO_ALLOW_PROXY_FAKE_IP", "maybe")
    with pytest.raises(NetworkConfigurationError):
        deployment_network(store)
    monkeypatch.delenv("NOVA_STUDIO_ALLOW_PROXY_FAKE_IP")
    monkeypatch.delenv("NOVA_STUDIO_NETWORK_CONFIG")

    # 2. Disabled by default rejects 198.18.3.29 with actionable Fake-IP message.
    strict_policy = NetworkPolicy(approved_origins=[], allow_proxy_fake_ip=False, database_path=store.path)
    with pytest.raises(NetworkPolicyError, match=r"198\.18\.0\.0/15|Fake-IP"):
        strict_policy.check_resolved("https://petstore3.swagger.io/api/v3/openapi.json", "198.18.3.29")

    # 3. Enabled permits domain HTTPS resolving to 198.18.x.x, while still rejecting raw IPs, HTTP, localhost, RFC1918 & metadata.
    fake_ip_policy = NetworkPolicy(approved_origins=[], allow_proxy_fake_ip=True, database_path=store.path)
    fake_ip_policy.check_resolved("https://petstore3.swagger.io/api/v3/openapi.json", "198.18.3.29")

    async def _fake_getaddrinfo(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.3.29", port))]

    monkeypatch.setattr("core.extensions.network.anyio.getaddrinfo", _fake_getaddrinfo)
    resolved_origin, resolved_ip = await fake_ip_policy.resolve("https://petstore3.swagger.io/api/v3/openapi.json")
    assert resolved_origin == ("https", "petstore3.swagger.io", 443)
    assert resolved_ip == "198.18.3.29"

    with pytest.raises(NetworkPolicyError, match="Fake-IP"):
        fake_ip_policy.check_resolved("https://198.18.3.29/openapi.json", "198.18.3.29")
    with pytest.raises(NetworkPolicyError):
        fake_ip_policy.check_resolved("http://petstore3.swagger.io/api/v3/openapi.json", "198.18.3.29")
    for blocked_ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254"):
        with pytest.raises(NetworkPolicyError):
            fake_ip_policy.check_resolved("https://petstore3.swagger.io/api/v3/openapi.json", blocked_ip)

    # 4. OpenAPI network policy inherits allow_proxy_fake_ip from deployment store; web public_address obeys flag.
    openapi_policy = build_guarded_network_policy(db_path=store.path)
    assert openapi_policy.allow_proxy_fake_ip is True
    openapi_policy.check_resolved("https://petstore3.swagger.io/api/v3/openapi.json", "198.18.3.29")

    with pytest.raises(WebAccessError, match="Fake-IP"):
        public_address("198.18.3.29", allow_proxy_fake_ip=False)
    assert str(public_address("198.18.3.29", allow_proxy_fake_ip=True)) == "198.18.3.29"
    with pytest.raises(WebAccessError):
        public_address("127.0.0.1", allow_proxy_fake_ip=True)


def test_local_model_allowed_ports_setting_validation_and_precedence(store, tmp_path, monkeypatch):
    # Defaults to empty string (delegate to env-based default policy).
    assert deployment_view(store)["values"]["local_model_allowed_ports"] == ""
    assert deployment_view(store)["sources"]["local_model_allowed_ports"] == "default"

    # Canonicalizes deduplicated sorted ports and supports wildcard "*".
    saved = save_deployment_network(
        store,
        PrivateOrigins(local_model_allowed_ports="8317, 3245, 8317"),
        expected_version=0,
        updated_by="admin",
    )
    assert saved["values"]["local_model_allowed_ports"] == "3245,8317"
    assert saved["sources"]["local_model_allowed_ports"] == "database"

    saved_star = save_deployment_network(
        store,
        PrivateOrigins(local_model_allowed_ports=" ALL "),
        expected_version=1,
        updated_by="admin",
    )
    assert saved_star["values"]["local_model_allowed_ports"] == "*"

    for invalid in ("0", "70000", "abc", "*,8080", True, [True]):
        with pytest.raises(ValidationError):
            PrivateOrigins(local_model_allowed_ports=invalid)  # type: ignore[arg-type]

    # File overrides database; environment overrides and locks file.
    config = tmp_path / "network.toml"
    config.write_text('[network]\nlocal_model_allowed_ports = "11434, 8080"\n')
    monkeypatch.setenv("NOVA_STUDIO_NETWORK_CONFIG", str(config))
    assert deployment_view(store)["values"]["local_model_allowed_ports"] == "8080,11434"
    assert deployment_view(store)["sources"]["local_model_allowed_ports"] == "file"

    monkeypatch.setenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", "3245")
    assert deployment_view(store)["values"]["local_model_allowed_ports"] == "3245"
    assert deployment_view(store)["sources"]["local_model_allowed_ports"] == "environment"
    with pytest.raises(NetworkSettingsConflict):
        save_deployment_network(
            store,
            PrivateOrigins(local_model_allowed_ports="8080"),
            expected_version=2,
            updated_by="admin",
        )


def test_legacy_deployment_issuer_migrates_seamlessly(store):
    store.set(
        "network.deployment.v1",
        {
            "extension_private_origins": ["https://legacy.example"],
            "web_private_origins": [],
            "allow_proxy_fake_ip": True,
        },
        issuer="tc-studio:deployment",
        tenant_id="network",
        updated_by="legacy-admin",
        expected_version=0,
    )
    view = deployment_view(store)
    assert view["values"]["extension_private_origins"] == ["https://legacy.example"]
    assert view["values"]["allow_proxy_fake_ip"] is True
    assert view["version"] == 1

    saved = save_deployment_network(
        store,
        PrivateOrigins(
            extension_private_origins=["https://legacy.example"],
            web_private_origins=[],
            allow_proxy_fake_ip=True,
            local_model_allowed_ports="3245",
        ),
        expected_version=view["version"],
        updated_by="admin",
    )
    assert saved["version"] == 2
    assert saved["values"]["local_model_allowed_ports"] == "3245"
