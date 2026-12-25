"""Tests for P2 deliverables: browser network isolation, warm pool, sidecar proxy CLI, and OTLP/Langfuse tracing."""

from __future__ import annotations

import subprocess
import time
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis.agent_runtime_routes import router as runtime_router
from core.agent.browser.egress_proxy import parse_egress_proxy_sidecar_args
from core.agent.browser.policy import BrowserPolicy
from core.agent.browser.session import BrowserSessionManager, BrowserWarmPool
from core.agent.sandbox.container_runtime import (
    BrowserContainerConfig,
    build_browser_docker_run_command,
    verify_internal_docker_network,
)
from core.agent.sandbox.protocol import SandboxUnavailableError
from core.agent.tracing import (
    RunTracePayload,
    TracingConfig,
    build_langfuse_auth_header,
    build_langfuse_batch_payload,
    build_otlp_payload,
    export_run_trace,
    get_tracing_status,
    redact_preview,
)


def test_build_browser_docker_run_command_with_internal_network() -> None:
    cfg = BrowserContainerConfig(
        docker_network="nova-browser-internal",
        external_proxy_url="http://egress-proxy:18080",
    )
    cmd = build_browser_docker_run_command(
        "docker",
        cfg,
        "nova-browser-test",
        proxy_url=cfg.external_proxy_url,
        extra_hosts=(),
    )
    assert "--network=nova-browser-internal" in cmd
    assert "--add-host" not in cmd
    assert "HTTPS_PROXY=http://egress-proxy:18080" in cmd


def test_verify_internal_docker_network_states() -> None:
    with patch("core.agent.sandbox.container_runtime.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="true\n", stderr="")
        assert verify_internal_docker_network("docker", "nova-internal", {}) is True

        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="false\n", stderr="")
        assert verify_internal_docker_network("docker", "bridge", {}) is False

        mock_run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="No such network")
        with pytest.raises(SandboxUnavailableError, match="未找到 Docker 网络"):
            verify_internal_docker_network("docker", "missing-net", {})


def test_parse_egress_proxy_sidecar_args() -> None:
    host, port, policy, allow_fake_ip = parse_egress_proxy_sidecar_args(
        [
            "--host",
            "0.0.0.0",
            "--port",
            "19090",
            "--mode",
            "allowlist",
            "--allowed-domains",
            "example.com, *.docs.rs",
            "--denied-domains",
            "evil.example.org",
            "--max-concurrent-connections",
            "48",
            "--per-host-rpm",
            "150",
            "--max-egress-mb",
            "300",
            "--allow-proxy-fake-ip",
        ]
    )
    assert host == "0.0.0.0"
    assert port == 19090
    assert allow_fake_ip is True
    assert policy.mode == "allowlist"
    assert tuple(policy.allowed_domains) == ("example.com", "*.docs.rs")
    assert tuple(policy.denied_domains) == ("evil.example.org",)
    assert policy.max_concurrent_connections == 48
    assert policy.per_host_requests_per_minute == 150
    assert policy.max_egress_mb == 300

    # Deprecated --requests-per-minute still maps to per_host_requests_per_minute
    _, _, legacy_policy, _ = parse_egress_proxy_sidecar_args(
        ["--mode", "all_public", "--requests-per-minute", "120"]
    )
    assert legacy_policy.per_host_requests_per_minute == 120


class _FakeWarmClient:
    def __init__(self, alive: bool = True) -> None:
        self.alive = alive
        self.booted = False
        self.closed = False
        self.initialized_with: tuple[BrowserPolicy, str] | None = None

    def boot_container(self) -> None:
        self.booted = True

    def is_alive(self) -> bool:
        return self.alive and not self.closed

    def initialize_session(self, policy: BrowserPolicy, proxy_url: str, **kwargs: Any) -> dict[str, Any]:
        self.initialized_with = (policy, proxy_url)
        return {"live_desktop_ready": False}

    def call(self, kind: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        if kind == "open":
            return {"ok": True, "data": {"url": (payload or {}).get("url", ""), "title": "Warm", "status": 200}}
        return {"ok": True, "data": {}}

    def close(self) -> None:
        self.closed = True


def test_browser_warm_pool_lifecycle_ttl_and_session_reuse(tmp_path) -> None:
    created: list[_FakeWarmClient] = []

    def factory(_cfg: BrowserContainerConfig, _proxy: str, _policy: BrowserPolicy) -> _FakeWarmClient:
        c = _FakeWarmClient()
        created.append(c)
        return c

    cfg = BrowserContainerConfig(
        external_proxy_url="http://sidecar-proxy:18080",
        warm_pool_size=2,
        warm_pool_ttl_seconds=60,
    )
    pool = BrowserWarmPool(cfg, client_factory=factory)
    pool.warm_up()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and pool.stats()["ready"] < 2:
        time.sleep(0.02)
    assert pool.stats()["ready"] == 2

    # Expire one container and mark one dead -> acquire returns None, both get closed
    with pool._lock:
        first, _ = pool._pool.popleft()
        second, _ = pool._pool.popleft()
        second.alive = False
        pool._pool.append((first, time.monotonic() - 120))
        pool._pool.append((second, time.monotonic()))
    # Temporarily pause refill by closing after pruning check via direct acquire
    stats_after = pool.stats()
    assert first.closed is True
    assert second.closed is True
    assert stats_after["ready"] == 0

    # Manual inject live warm container and verify BrowserSessionManager reuses it WITHOUT spawning local proxy
    live = _FakeWarmClient()
    with pool._lock:
        pool._pool.append((live, time.monotonic()))

    policy = BrowserPolicy(mode="allowlist", allowed_domains=["example.com"])
    with patch("core.agent.browser.session.BrowserEgressProxy") as mock_proxy_cls:
        mgr = BrowserSessionManager(
            policy,
            quarantine_dir=str(tmp_path / "q"),
            container_config=cfg,
            warm_pool=pool,
        )
        res = mgr.open_url("https://example.com/")
        assert res["title"] == "Warm"
        assert mock_proxy_cls.called is False
        assert live.initialized_with is not None
        assert live.initialized_with[1] == "http://sidecar-proxy:18080"
        mgr.close()
        assert live.closed is True

    pool.close()


def test_tracing_payloads_redaction_and_fail_open() -> None:
    raw = "Authorization: Bearer super_secret_token_value_12345 api_key=my_secret_key_999 sk-abcdef1234567890"
    redacted = redact_preview(raw)
    assert "super_secret_token_value_12345" not in redacted
    assert "my_secret_key_999" not in redacted
    assert "sk-abcdef1234567890" not in redacted

    now_ns = time.time_ns()
    trace = RunTracePayload(
        run_id="run_bot_1234567890abcdef",
        bot_id="default_assistant",
        bot_name="Nova 助手",
        user_id="alice",
        model="gpt-4.1",
        provider="openai",
        status="success",
        started_at_ns=now_ns - 500_000_000,
        ended_at_ns=now_ns,
        input_preview="查一下 api_key=secret_12345678",
        output_preview="已完成排查",
        metrics={
            "input_tokens": 120,
            "output_tokens": 45,
            "ttft_ms": 210,
            "elapsed_seconds": 0.5,
            "steps": [
                {"step": 1, "llm_ms": 300, "tool_ms": 150, "prompt_tokens": 120, "output_tokens": 45, "ttft_ms": 210}
            ],
        },
        tool_spans=[
            {
                "call_id": "call_1",
                "tool_name": "web_search",
                "step": 1,
                "started_at_ns": now_ns - 300_000_000,
                "ended_at_ns": now_ns - 150_000_000,
                "status": "error",
                "error_preview": "timeout with sk-1234567890abcdef",
            }
        ],
    )

    otlp = build_otlp_payload(trace, service_name="nova-test")
    spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 3  # root + step 1 + tool
    assert len(spans[0]["traceId"]) == 32
    assert len(spans[0]["spanId"]) == 16
    assert spans[2]["status"]["code"] == 2
    assert "sk-1234567890abcdef" not in str(otlp)

    lf = build_langfuse_batch_payload(trace)
    types = [evt["type"] for evt in lf["batch"]]
    assert types == ["trace-create", "generation-create", "span-create"]
    assert "secret_12345678" not in str(lf)
    assert build_langfuse_auth_header("pk-1", "sk-1").startswith("Basic ")

    sent: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def fake_sender(url: str, headers: dict[str, str], body: dict[str, Any]) -> int:
        sent.append((url, headers, body))
        if "langfuse" in url:
            raise RuntimeError("network down")
        return 200

    cfg = TracingConfig(
        otlp_endpoint="http://collector.local:4318/v1/traces",
        otlp_headers={"x-token": "secret-header"},
        langfuse_host="https://langfuse.local",
        langfuse_public_key="pk-test",
        langfuse_secret_key="sk-test",
    )
    res = export_run_trace(trace, config=cfg, sender=fake_sender)
    assert res["otlp"]["ok"] is True
    assert res["langfuse"]["ok"] is False
    assert "network down" in res["langfuse"]["error"]
    assert len(sent) == 2

    with patch.dict(
        "os.environ",
        {
            "NOVA_STUDIO_OTLP_ENDPOINT": "http://collector.local:4318/v1/traces",
            "NOVA_STUDIO_OTLP_HEADERS": "x-token=top-secret-hdr",
            "NOVA_STUDIO_LANGFUSE_HOST": "https://langfuse.local",
            "NOVA_STUDIO_LANGFUSE_PUBLIC_KEY": "pk-secret",
            "NOVA_STUDIO_LANGFUSE_SECRET_KEY": "sk-super-secret",
        },
        clear=False,
    ):
        status = get_tracing_status()
        assert status["enabled"] is True
        assert status["otlp"]["headers_configured"] is True
        assert status["langfuse"]["credentials_configured"] is True
        assert "top-secret-hdr" not in str(status)
        assert "sk-super-secret" not in str(status)


def test_tracing_status_endpoint_masks_secrets() -> None:
    app = FastAPI()
    app.include_router(runtime_router, prefix="/api/agent")
    from core.auth import CurrentUser, require_admin

    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        subject="admin",
        roles=frozenset({"admin"}),
    )
    client = TestClient(app)
    with patch.dict(
        "os.environ",
        {
            "NOVA_STUDIO_LANGFUSE_HOST": "https://langfuse.local",
            "NOVA_STUDIO_LANGFUSE_PUBLIC_KEY": "pk-abc",
            "NOVA_STUDIO_LANGFUSE_SECRET_KEY": "sk-xyz-never-expose",
            "NOVA_STUDIO_OTLP_HEADERS": "Authorization=Bearer secret_hdr_val",
        },
        clear=False,
    ):
        resp = client.get("/api/agent/tracing/status")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["enabled"] is True
    assert "sk-xyz-never-expose" not in resp.text
    assert "secret_hdr_val" not in resp.text


def test_tracing_db_config_save_preserve_clear_and_test_routes() -> None:
    import pytest
    from types import SimpleNamespace
    import apis.agent_runtime_routes as runtime_api
    from core.agent.tracing import (
        get_tracing_status,
        load_tracing_config,
        save_tracing_config,
    )
    from core.auth import CurrentUser, require_admin

    class _MemStore:
        def __init__(self) -> None:
            self.data: dict[str, dict[str, Any]] = {}

        def get(self, key: str):
            return self.data.get(key)

        def set(self, key: str, value: dict[str, Any]):
            self.data[key] = value

    store = _MemStore()
    with patch("core.agent.tracing.validate_model_base_url", side_effect=lambda u, **_kw: u):
        saved = save_tracing_config(
            store,
            enabled=True,
            otlp_enabled=True,
            otlp_endpoint="http://collector.local:4318/v1/traces/",
            otlp_service_name="nova-test",
            otlp_headers="Authorization=Bearer secret-otlp-token",
            langfuse_enabled=True,
            langfuse_host="https://langfuse.local/",
            langfuse_public_key="pk-lf-123",
            langfuse_secret_key="sk-lf-super-secret-value",
        )
    assert saved.otlp_endpoint == "http://collector.local:4318/v1/traces"
    assert saved.langfuse_host == "https://langfuse.local"

    # DB overrides env and preserves secrets when incoming value is None or masked
    cfg = load_tracing_config(store)
    assert cfg.enabled is True
    assert cfg.otlp_headers == {"Authorization": "Bearer secret-otlp-token"}
    assert cfg.langfuse_secret_key == "sk-lf-super-secret-value"

    status = get_tracing_status(store)
    assert status["source"] == "database"
    assert status["enabled"] is True
    assert "secret-otlp-token" not in str(status)
    assert "sk-lf-super-secret-value" not in str(status)
    assert status["config"]["langfuse_secret_key_masked"] == "sk-l...alue"

    # Updating with masked/empty secret preserves existing secret
    with patch("core.agent.tracing.validate_model_base_url", side_effect=lambda u, **_kw: u):
        save_tracing_config(
            store,
            enabled=True,
            otlp_enabled=True,
            otlp_endpoint="http://collector.local:4318/v1/traces",
            otlp_service_name="nova-test",
            otlp_headers=None,
            langfuse_enabled=True,
            langfuse_host="https://langfuse.local",
            langfuse_public_key="pk-lf-123",
            langfuse_secret_key="sk-l...alue",
        )
    assert load_tracing_config(store).langfuse_secret_key == "sk-lf-super-secret-value"
    assert load_tracing_config(store).otlp_headers == {"Authorization": "Bearer secret-otlp-token"}

    # Explicit invalid URL and metadata SSRF rejected
    with pytest.raises(ValueError):
        save_tracing_config(
            store,
            enabled=True,
            otlp_enabled=True,
            otlp_endpoint="ftp://bad.local",
            langfuse_enabled=False,
        )
    with pytest.raises(ValueError):
        save_tracing_config(
            store,
            enabled=True,
            otlp_enabled=True,
            otlp_endpoint="http://169.254.169.254/latest/meta-data/",
            langfuse_enabled=False,
        )

    # Clear secret via flag
    save_tracing_config(
        store,
        enabled=False,
        otlp_enabled=False,
        otlp_endpoint="",
        clear_otlp_headers=True,
        langfuse_enabled=False,
        clear_langfuse_secret=True,
    )
    assert load_tracing_config(store).enabled is False

    # Standard unprefixed OTel / Langfuse env vars work
    with patch.dict(
        "os.environ",
        {
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://otel.example.com/v1/traces",
            "LANGFUSE_HOST": "https://cloud.langfuse.com",
            "LANGFUSE_PUBLIC_KEY": "pk-env",
            "LANGFUSE_SECRET_KEY": "sk-env",
        },
        clear=False,
    ):
        env_cfg = load_tracing_config(None)
        assert env_cfg.otlp_endpoint == "https://otel.example.com/v1/traces"
        assert env_cfg.langfuse_host == "https://cloud.langfuse.com"
        assert env_cfg.langfuse_enabled is True

    # HTTP PUT /tracing/config and POST /tracing/test (plus URL-override secret rejection)
    app = FastAPI()
    app.include_router(runtime_router, prefix="/api/agent")
    app.dependency_overrides[require_admin] = lambda: CurrentUser(
        subject="admin",
        roles=frozenset({"admin"}),
    )
    fake_mgr = SimpleNamespace(settings_store=store)
    with patch.object(runtime_api.agent_dependencies, "bot_manager", fake_mgr), patch.object(
        runtime_api.agent_dependencies, "_write_agent_audit", lambda *a, **kw: None
    ), patch(
        "core.agent.tracing.validate_model_base_url",
        side_effect=lambda u, **_kw: u,
    ), patch(
        "core.agent.security_guardrails.validate_model_base_url",
        side_effect=lambda u, **_kw: u,
    ), patch(
        "core.agent.tracing.export_run_trace",
        return_value={"langfuse": {"ok": True, "status": 200}},
    ):
        client = TestClient(app)
        put_resp = client.put(
            "/api/agent/tracing/config",
            json={
                "enabled": True,
                "otlp_enabled": False,
                "otlp_endpoint": "",
                "otlp_service_name": "nova-studio",
                "langfuse_enabled": True,
                "langfuse_host": "https://cloud.langfuse.com",
                "langfuse_public_key": "pk-lf-abc",
                "langfuse_secret_key": "sk-lf-never-leak-9999",
            },
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["source"] == "database"
        assert put_resp.json()["enabled"] is True
        assert "sk-lf-never-leak-9999" not in put_resp.text

        test_resp = client.post(
            "/api/agent/tracing/test",
            json={
                "otlp_enabled": False,
                "langfuse_enabled": True,
                "langfuse_host": "https://cloud.langfuse.com",
                "langfuse_public_key": "pk-lf-abc",
                "langfuse_secret_key": None,
            },
        )
        assert test_resp.status_code == 200
        assert test_resp.json()["ok"] is True
        assert "sk-lf-never-leak-9999" not in test_resp.text

        # Changing host with masked/omitted secret MUST be refused (no exfiltration)
        exfil_resp = client.post(
            "/api/agent/tracing/test",
            json={
                "otlp_enabled": False,
                "langfuse_enabled": True,
                "langfuse_host": "https://attacker.example.com",
                "langfuse_public_key": "pk-lf-abc",
                "langfuse_secret_key": None,
            },
        )
        assert exfil_resp.status_code == 200
        assert exfil_resp.json()["ok"] is False
        assert "禁止复用" in exfil_resp.json()["error"]

        # Independent target="otlp" test works even when otlp_enabled=False
        otlp_resp = client.post(
            "/api/agent/tracing/test",
            json={
                "target": "otlp",
                "otlp_enabled": False,
                "otlp_endpoint": "http://collector.local:4318/v1/traces",
                "otlp_service_name": "nova-studio",
                "langfuse_enabled": True,
                "langfuse_host": "https://cloud.langfuse.com",
                "langfuse_public_key": "pk-lf-abc",
            },
        )
        assert otlp_resp.status_code == 200
        assert otlp_resp.json()["target"] == "otlp"

        # Independent target="otlp" missing endpoint returns clear error
        otlp_missing = client.post(
            "/api/agent/tracing/test",
            json={"target": "otlp", "otlp_endpoint": ""},
        )
        assert otlp_missing.status_code == 200
        assert otlp_missing.json()["ok"] is False
        assert otlp_missing.json()["target"] == "otlp"
        assert "OTLP 端点地址" in otlp_missing.json()["error"]

        # Independent target="langfuse" missing fields returns clear error
        lf_missing = client.post(
            "/api/agent/tracing/test",
            json={"target": "langfuse", "langfuse_host": "https://cloud.langfuse.com", "langfuse_public_key": ""},
        )
        assert lf_missing.status_code == 200
        assert lf_missing.json()["ok"] is False
        assert lf_missing.json()["target"] == "langfuse"
        assert "Langfuse" in lf_missing.json()["error"]

        # Independent target="langfuse" works even when langfuse_enabled=False
        lf_ok = client.post(
            "/api/agent/tracing/test",
            json={
                "target": "langfuse",
                "langfuse_enabled": False,
                "langfuse_host": "https://cloud.langfuse.com",
                "langfuse_public_key": "pk-lf-abc",
                "langfuse_secret_key": None,
            },
        )
        assert lf_ok.status_code == 200
        assert lf_ok.json()["ok"] is True
        assert lf_ok.json()["target"] == "langfuse"


def test_extension_service_cache_and_has_mcp_bindings(tmp_path) -> None:
    import base64
    from types import SimpleNamespace
    from apis.extensions import router as ext_router, service as ext_service_dep
    from core.auth import CurrentUser, require_operator
    from core.extensions.service import ExtensionService

    db_file = str(tmp_path / "ext_cache.sqlite3")
    mgr = SimpleNamespace(
        metadata_store=SimpleNamespace(path=db_file),
        get_llm_config=lambda: None,
    )
    key1 = base64.urlsafe_b64encode(b"1" * 32).decode("ascii")
    key2 = base64.urlsafe_b64encode(b"2" * 32).decode("ascii")
    with patch.dict("os.environ", {"NOVA_STUDIO_EXTENSION_MASTER_KEY": key1, "NOVA_STUDIO_EXTENSION_PREVIOUS_KEYS": "[]"}, clear=False):
        svc_a = ExtensionService.for_manager(mgr)
        svc_b = ExtensionService.for_manager(mgr)
        assert svc_a is svc_b
    with patch.dict("os.environ", {"NOVA_STUDIO_EXTENSION_MASTER_KEY": key2, "NOVA_STUDIO_EXTENSION_PREVIOUS_KEYS": "[]"}, clear=False):
        svc_c = ExtensionService.for_manager(mgr)
        assert svc_c is not svc_a

    app = FastAPI()
    app.include_router(ext_router)
    app.dependency_overrides[require_operator] = lambda: CurrentUser(
        subject="alice",
        roles=frozenset({"operator"}),
    )
    app.dependency_overrides[ext_service_dep] = lambda: svc_c
    client = TestClient(app)

    r_act = client.get("/api/extensions/activities?bot_id=bot_none&run_id=run_1")
    assert r_act.status_code == 200
    assert r_act.json() == {"activities": [], "has_mcp_bindings": False}

    r_inp = client.get("/api/extensions/inputs?bot_id=bot_none&run_id=run_1")
    assert r_inp.status_code == 200
    assert r_inp.json() == {"requests": [], "has_mcp_bindings": False}
