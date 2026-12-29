"""Tests for Stage 2 Batch 2C: Coding sandbox allowlisted HTTPS egress proxy."""

from __future__ import annotations

import socket
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from core.agent.sandbox import (
    CODING_EGRESS_PRESETS,
    SandboxConfig,
    SandboxUnavailableError,
    build_coding_egress_policy,
    build_coding_egress_proxy,
    effective_sandbox_config,
    load_sandbox_runtime_settings,
    normalize_coding_egress_domains,
    prepare_coding_egress_network,
    probe_sandbox_status,
    resolve_sandbox_config_for_template,
    sandbox_config_fingerprint,
    save_sandbox_runtime_settings,
    validate_coding_egress_max_mb,
    validate_docker_runtime_policy,
)
from core.agent.sandbox import egress_proxy as sb_egress
from core.agent.sandbox import worker as sb_worker
from core.agent.sandbox.docker_backend import build_docker_run_command


class _MemSettingsStore:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def get(self, key: str):
        return self._data.get(key)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value


def _recv_http_response(sock: socket.socket) -> bytes:
    buf = bytearray()
    header_end = -1
    while header_end == -1:
        chunk = sock.recv(4096)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        header_end = buf.find(b"\r\n\r\n")
    head_bytes = bytes(buf[: header_end + 4])
    body_start = header_end + 4
    content_length: int | None = None
    for line in head_bytes.decode("latin1").split("\r\n")[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip().lower() == "content-length":
            try:
                content_length = max(0, int(v.strip()))
            except ValueError:
                content_length = None
            break
    if content_length is not None:
        target_len = body_start + content_length
        while len(buf) < target_len:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
    return bytes(buf)


def _raw_http_exchange(host: str, port: int, request_bytes: bytes, *, payload: bytes = b"") -> bytes:
    with socket.create_connection((host, port), timeout=5.0) as sock:
        sock.settimeout(5.0)
        sock.sendall(request_bytes)
        if not payload:
            return _recv_http_response(sock)
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                return bytes(head)
            head.extend(chunk)
        status_line = bytes(head).split(b"\r\n", 1)[0]
        if b"200 Connection Established" in status_line:
            sock.sendall(payload)
            echo = sock.recv(4096)
            return bytes(head) + echo
        header_end = head.find(b"\r\n\r\n")
        head_bytes = bytes(head[: header_end + 4])
        content_length: int | None = None
        for line in head_bytes.decode("latin1").split("\r\n")[1:]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            if k.strip().lower() == "content-length":
                try:
                    content_length = max(0, int(v.strip()))
                except ValueError:
                    content_length = None
                break
        if content_length is not None:
            target_len = header_end + 4 + content_length
            while len(head) < target_len:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                head.extend(chunk)
        return bytes(head)


# ---------------------------------------------------------------------------
# 1. Domain validation & policy fail-closed
# ---------------------------------------------------------------------------


def test_normalize_domains_and_policy_fail_closed():
    assert normalize_coding_egress_domains(None) == ()
    assert normalize_coding_egress_domains("") == ()
    assert normalize_coding_egress_domains("PyPI.org, files.pythonhosted.org\n*.GITHUBUSERCONTENT.com pypi.org") == (
        "pypi.org",
        "files.pythonhosted.org",
        "*.githubusercontent.com",
    )
    assert "pypi" in CODING_EGRESS_PRESETS and "npm" in CODING_EGRESS_PRESETS

    for bad in (
        ["*"],
        "*",
        ["*.*"],
        ["https://pypi.org"],
        ["pypi.org:443"],
        ["1.2.3.4"],
        ["127.0.0.1"],
        ["localhost"],
        ["svc.local"],
        ["svc.internal"],
        [f"d{i}.example.com" for i in range(65)],
    ):
        with pytest.raises(ValueError):
            normalize_coding_egress_domains(bad)

    with pytest.raises(ValueError):
        build_coding_egress_policy([])

    policy = build_coding_egress_policy(["pypi.org"], denied_domains=["evil.example.com"], max_egress_mb=128)
    assert policy.mode == "allowlist"
    assert policy.allow_http is False
    assert policy.allowed_domains == ("pypi.org",)
    assert policy.denied_domains == ("evil.example.com",)
    assert policy.max_egress_mb == 128

    with pytest.raises(ValueError):
        validate_coding_egress_max_mb(True)
    with pytest.raises(ValueError):
        validate_coding_egress_max_mb(8)
    with pytest.raises(ValueError):
        validate_coding_egress_max_mb(8192)


# ---------------------------------------------------------------------------
# 2. Live proxy enforcement (allowlist, HTTPS-only, DNS rebinding / SSRF block)
# ---------------------------------------------------------------------------


def test_coding_egress_proxy_runtime_enforcement(monkeypatch: pytest.MonkeyPatch):
    # Bind a tiny local echo server; we monkeypatch socket.socket only inside connect?
    # Better: verify CONNECT allowlist/private-IP/HTTP denials directly, and for allowlisted
    # public IP verify authorize succeeds and upstream connection uses pinned IP.
    resolved_map = {
        "pypi.org": [(socket.AF_INET, ("93.184.216.34", 443))],
        "rebind-loopback.org": [(socket.AF_INET, ("127.0.0.1", 443))],
        "rebind-private.org": [(socket.AF_INET, ("10.0.0.1", 443))],
        "rebind-meta.org": [(socket.AF_INET, ("169.254.169.254", 443))],
    }

    def _stub_resolver(host: str, port: int):
        return resolved_map.get(host, [(socket.AF_INET, ("93.184.216.34", port))])

    cfg = SandboxConfig(
        template="coding",
        egress_allowed_domains=("pypi.org", "rebind-loopback.org", "rebind-private.org", "rebind-meta.org"),
        egress_max_mb=64,
    )
    proxy = build_coding_egress_proxy(cfg, resolver=_stub_resolver)
    proxy.start()
    try:
        # Non-allowlisted domain -> 403
        r_deny = _raw_http_exchange(
            "127.0.0.1",
            proxy.bound_port,
            b"CONNECT evil.example.com:443 HTTP/1.1\r\nHost: evil.example.com:443\r\n\r\n",
        )
        assert b"403" in r_deny.splitlines()[0]

        # Plaintext HTTP GET -> 403 (allow_http=False)
        r_http = _raw_http_exchange(
            "127.0.0.1",
            proxy.bound_port,
            b"GET http://pypi.org/simple/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n",
        )
        assert b"403" in r_http.splitlines()[0]

        # CONNECT port 80 -> 403 (label customized to Coding 沙箱)
        r_p80 = _raw_http_exchange(
            "127.0.0.1",
            proxy.bound_port,
            b"CONNECT pypi.org:80 HTTP/1.1\r\nHost: pypi.org:80\r\n\r\n",
        )
        assert b"403" in r_p80.splitlines()[0]
        assert "Coding 沙箱".encode("utf-8") in r_p80

        # DNS rebinding / SSRF to loopback, RFC1918, metadata -> 403 even on allowlisted domain
        for host in ("rebind-loopback.org", "rebind-private.org", "rebind-meta.org"):
            resp = _raw_http_exchange(
                "127.0.0.1",
                proxy.bound_port,
                f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii"),
            )
            assert b"403" in resp.splitlines()[0], f"{host} should be blocked, got {resp!r}"

        # Allowlisted public IP -> redirect actual TCP connect to local echo server while preserving pinned IP check
        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(1)
        echo_port = echo_srv.getsockname()[1]

        def _echo_once():
            conn, _ = echo_srv.accept()
            with conn:
                data = conn.recv(1024)
                conn.sendall(b"ECHO:" + data)

        t = threading.Thread(target=_echo_once, daemon=True)
        t.start()

        real_socket = socket.socket

        class _RedirectSocket(real_socket):
            def connect(self, address):
                if isinstance(address, tuple) and address[0] == "93.184.216.34" and address[1] == 443:
                    return super().connect(("127.0.0.1", echo_port))
                return super().connect(address)

        with patch("core.agent.browser.egress_proxy.socket.socket", _RedirectSocket):
            r_ok = _raw_http_exchange(
                "127.0.0.1",
                proxy.bound_port,
                b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n",
                payload=b"hello",
            )
        t.join(timeout=2.0)
        echo_srv.close()
        assert b"200 Connection Established" in r_ok
        assert b"ECHO:hello" in r_ok

        audit = proxy.snapshot_audit_log()
        assert any(e["host"] == "pypi.org" and e["allowed"] is True and e["pinned_ip"] == "93.184.216.34" for e in audit)
        assert any(e["host"] == "rebind-meta.org" and e["allowed"] is False for e in audit)
    finally:
        proxy.stop()


# ---------------------------------------------------------------------------
# 3. Command builder, template air-gap & Linux production fail-closed
# ---------------------------------------------------------------------------


def test_command_builder_and_template_isolation():
    # Analytics ALWAYS stays --network=none even if proxy_url / egress domains are passed
    analytics_cfg = resolve_sandbox_config_for_template(
        SandboxConfig(egress_allowed_domains=("pypi.org",), egress_external_proxy_url="http://p:8080"),
        "analytics",
    )
    assert analytics_cfg.egress_allowed_domains == ()
    assert analytics_cfg.egress_external_proxy_url == ""

    cmd_a = build_docker_run_command(
        "docker",
        SandboxConfig(template="analytics", egress_allowed_domains=("pypi.org",)),
        "c-analytics",
        proxy_url="http://host.docker.internal:12345",
        extra_hosts=("host.docker.internal:host-gateway",),
    )
    assert "--network=none" in cmd_a
    assert "nova-studio.sandbox.egress=none" in cmd_a
    assert not any("HTTPS_PROXY=" in item for item in cmd_a)

    # Coding with empty allowlist defaults to --network=none
    coding_airgap = SandboxConfig(template="coding", allow_exec_in_work=True)
    cmd_c0 = build_docker_run_command("docker", coding_airgap, "c-coding-0")
    assert "--network=none" in cmd_c0
    assert "nova-studio.sandbox.egress=none" in cmd_c0

    # Coding with allowlist + proxy_url switches to internal net + all 6 proxy env vars
    coding_egress = SandboxConfig(
        template="coding",
        allow_exec_in_work=True,
        egress_allowed_domains=("pypi.org",),
        egress_docker_network="nova-coding-internal",
    )
    cmd_c1 = build_docker_run_command(
        "docker",
        coding_egress,
        "c-coding-1",
        proxy_url="http://host.docker.internal:54321",
        extra_hosts=("host.docker.internal:host-gateway",),
    )
    assert "--network=none" not in cmd_c1
    assert "--network=nova-coding-internal" in cmd_c1
    assert "nova-studio.sandbox.egress=allowlist" in cmd_c1
    assert "--add-host" in cmd_c1 and "host.docker.internal:host-gateway" in cmd_c1
    for var in ("HTTPS_PROXY=", "https_proxy=", "HTTP_PROXY=", "http_proxy=", "NO_PROXY=", "no_proxy="):
        assert any(item.startswith(var) for item in cmd_c1), f"missing {var}"


def test_linux_prod_internal_network_fail_closed(monkeypatch: pytest.MonkeyPatch):
    cfg_airgap = SandboxConfig(template="coding", docker_runtime="runsc")
    # Air-gapped coding needs no internal bridge even in Linux prod
    validate_docker_runtime_policy(cfg_airgap, platform_name="linux", app_env="production")

    cfg_bridge = SandboxConfig(
        template="coding",
        docker_runtime="runsc",
        egress_allowed_domains=("pypi.org",),
        egress_docker_network="",
        egress_allow_bridge_in_production=False,
    )
    with pytest.raises(SandboxUnavailableError, match="--internal"):
        validate_docker_runtime_policy(cfg_bridge, platform_name="linux", app_env="production")

    with pytest.raises(SandboxUnavailableError, match="--internal"):
        prepare_coding_egress_network("docker", cfg_bridge, {}, platform_name="linux", app_env="production")

    cfg_non_internal = SandboxConfig(
        template="coding",
        docker_runtime="runsc",
        egress_allowed_domains=("pypi.org",),
        egress_docker_network="plain-bridge",
    )
    monkeypatch.setattr(sb_egress, "verify_internal_docker_network", lambda *args: False)
    with pytest.raises(SandboxUnavailableError, match="--internal"):
        prepare_coding_egress_network("docker", cfg_non_internal, {}, platform_name="linux", app_env="production")

    # Passes when internal network is verified and external proxy URL is set
    monkeypatch.setattr(sb_egress, "verify_internal_docker_network", lambda *args: True)
    cfg_ext = SandboxConfig(
        template="coding",
        docker_runtime="runsc",
        egress_allowed_domains=("pypi.org",),
        egress_docker_network="nova-internal",
        egress_external_proxy_url="http://egress.internal:3128",
    )
    validate_docker_runtime_policy(cfg_ext, platform_name="linux", app_env="production")
    proxy, url, extra = prepare_coding_egress_network("docker", cfg_ext, {}, platform_name="linux", app_env="production")
    assert proxy is None
    assert url == "http://egress.internal:3128"
    assert extra == ()


# ---------------------------------------------------------------------------
# 4. Worker _shell_env forwards ONLY proxy env vars
# ---------------------------------------------------------------------------


def test_worker_shell_env_forwards_only_proxy_vars(monkeypatch: pytest.MonkeyPatch):
    class _DummyChan:
        def send(self, msg):
            del msg

        def recv(self):
            raise EOFError

    session = sb_worker._SandboxSession(_DummyChan())
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(k, raising=False)
    env_clean = session._shell_env("/work")
    assert "OPENAI_API_KEY" not in env_clean
    assert "HTTPS_PROXY" not in env_clean

    monkeypatch.setenv("HTTPS_PROXY", "http://host.docker.internal:9999")
    monkeypatch.setenv("https_proxy", "http://host.docker.internal:9999")
    monkeypatch.setenv("HTTP_PROXY", "http://host.docker.internal:9999")
    monkeypatch.setenv("http_proxy", "http://host.docker.internal:9999")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    env_proxy = session._shell_env("/work")
    assert env_proxy["HTTPS_PROXY"] == "http://host.docker.internal:9999"
    assert env_proxy["no_proxy"] == "localhost,127.0.0.1"
    assert "OPENAI_API_KEY" not in env_proxy


# ---------------------------------------------------------------------------
# 5. Settings persistence, legacy preservation, fingerprint, probe & API
# ---------------------------------------------------------------------------


def test_settings_persistence_legacy_preservation_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = _MemSettingsStore()
    saved = save_sandbox_runtime_settings(
        store,
        code_timeout_seconds=30,
        skill_timeout_seconds=25,
        coding_egress_domains=["pypi.org", "files.pythonhosted.org"],
        coding_egress_max_mb=256,
    )
    assert saved.coding_egress_domains == ("pypi.org", "files.pythonhosted.org")
    assert saved.coding_egress_max_mb == 256

    # Omitting coding_egress_* preserves existing stored values
    saved_legacy = save_sandbox_runtime_settings(
        store,
        code_timeout_seconds=40,
        skill_timeout_seconds=25,
    )
    assert saved_legacy.coding_egress_domains == ("pypi.org", "files.pythonhosted.org")
    assert saved_legacy.coding_egress_max_mb == 256

    # Effective config applies DB allowlist ONLY to coding, never analytics
    c_coding, _ = effective_sandbox_config(store, template="coding")
    c_analytics, _ = effective_sandbox_config(store, template="analytics")
    assert c_coding.egress_allowed_domains == ("pypi.org", "files.pythonhosted.org")
    assert c_coding.egress_max_mb == 256
    assert c_analytics.egress_allowed_domains == ()

    # Fingerprint changes when allowlist changes
    assert sandbox_config_fingerprint(c_coding) != sandbox_config_fingerprint(
        SandboxConfig(template="coding", image=c_coding.image, allow_exec_in_work=True)
    )

    # Explicit empty list clears allowlist
    cleared = save_sandbox_runtime_settings(
        store,
        code_timeout_seconds=40,
        skill_timeout_seconds=25,
        coding_egress_domains=[],
    )
    assert cleared.coding_egress_domains == ()
    assert load_sandbox_runtime_settings(store).coding_egress_domains == ()

    # Invalid domain rejected
    with pytest.raises(ValueError):
        save_sandbox_runtime_settings(
            store,
            code_timeout_seconds=30,
            skill_timeout_seconds=25,
            coding_egress_domains=["*"],
        )

    # Probe returns coding_sandbox summary
    status = probe_sandbox_status(store, run_smoke_test=False)
    assert "coding_sandbox" in status
    assert "egress_presets" in status["coding_sandbox"]

    # HTTP API round-trip: save -> legacy PUT preserves -> "*" returns 422 -> [] clears
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from apis import agent_dependencies, agent_runtime_routes
    from core.agent.bot_manager import BotManager
    from core.auth import CurrentUser, current_user

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser("admin", frozenset({"admin"}))

    with TestClient(app) as client:
        r1 = client.put(
            "/api/agent/sandbox/settings",
            json={
                "code_timeout_seconds": 30,
                "skill_timeout_seconds": 25,
                "coding_egress_domains": ["pypi.org"],
                "coding_egress_max_mb": 256,
            },
        )
        assert r1.status_code == 200
        assert r1.json()["settings"]["coding_egress_domains"] == ["pypi.org"]
        assert r1.json()["settings"]["coding_egress_max_mb"] == 256
        assert r1.json()["coding_sandbox"]["egress_enabled"] is True

        # Legacy payload omitting coding_egress_* MUST preserve them
        r2 = client.put(
            "/api/agent/sandbox/settings",
            json={"code_timeout_seconds": 35, "skill_timeout_seconds": 25, "timezone": "UTC"},
        )
        assert r2.status_code == 200
        assert r2.json()["settings"]["coding_egress_domains"] == ["pypi.org"]
        assert r2.json()["settings"]["coding_egress_max_mb"] == 256

        # Wildcard rejected with 422
        r_bad = client.put(
            "/api/agent/sandbox/settings",
            json={
                "code_timeout_seconds": 35,
                "skill_timeout_seconds": 25,
                "coding_egress_domains": ["*"],
            },
        )
        assert r_bad.status_code == 422

        # Explicit [] clears
        r3 = client.put(
            "/api/agent/sandbox/settings",
            json={
                "code_timeout_seconds": 35,
                "skill_timeout_seconds": 25,
                "coding_egress_domains": [],
            },
        )
        assert r3.status_code == 200
        assert r3.json()["settings"]["coding_egress_domains"] == []
        assert r3.json()["coding_sandbox"]["egress_enabled"] is False


# ---------------------------------------------------------------------------
# 6. Gateway /healthz & container proxy teardown on dispose
# ---------------------------------------------------------------------------


def test_gateway_healthz_and_proxy_cleanup_on_dispose(monkeypatch: pytest.MonkeyPatch):
    import asyncio
    from fastapi.testclient import TestClient
    from core.agent.sandbox import gateway as sb_gateway

    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_EGRESS_DOMAINS", "pypi.org,registry.npmjs.org")
    stopped: list[str] = []

    class _FakeProxy:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def stop(self) -> None:
            stopped.append(self.tag)

    class _FakeProc:
        def __init__(self) -> None:
            self.returncode = None
            self.stdin = None
            self.stdout = None
            self.stderr = None

        def poll(self):
            return self.returncode

    def _fake_prepare(docker_bin, config, env, **kwargs):
        return _FakeProxy("coding-proxy-1"), "http://host.docker.internal:45678", ("host.docker.internal:host-gateway",)

    spawned_cmds: list[list[str]] = []

    async def _fake_exec(*cmd, **kwargs):
        spawned_cmds.append(list(cmd))
        raise RuntimeError("abort after capture")

    app = sb_gateway.create_sandbox_gateway_app(
        auth_token="tok",
        config=SandboxConfig(backend="docker"),
    )

    with TestClient(app) as client:
        hz = client.get("/healthz")
        assert hz.status_code == 200
        body = hz.json()
        assert body["coding_egress_enabled"] is True
        assert body["coding_egress_domains"] == ["pypi.org", "registry.npmjs.org"]

    # Also verify _spawn_container_with_ready stops proxy cleanly on spawn error
    monkeypatch.setattr(sb_egress, "prepare_coding_egress_network", _fake_prepare)
    monkeypatch.setattr(sb_gateway.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(sb_gateway.shutil, "which", lambda name: "/usr/local/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(sb_gateway, "validate_docker_runtime_policy", lambda *args, **kwargs: None)
    monkeypatch.setattr(sb_gateway, "verify_docker_image", lambda *args, **kwargs: None)

    app2 = sb_gateway.create_sandbox_gateway_app(
        auth_token="tok",
        config=SandboxConfig(backend="docker"),
    )
    with TestClient(app2, raise_server_exceptions=False) as client:
        r = client.post(
            "/v1/sandbox/terminal/ensure",
            headers={"Authorization": "Bearer tok"},
            json={"session_key": "sess-egress-1", "template": "coding"},
        )
        assert r.status_code == 429
    assert "coding-proxy-1" in stopped
    assert spawned_cmds and "--network=none" not in spawned_cmds[0]
    assert any(item == "HTTPS_PROXY=http://host.docker.internal:45678" for item in spawned_cmds[0])
