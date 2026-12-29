"""Dual-backend sandbox conformance test suite (docker & remote gateway).

Runs the EXACT same capability, state, RPC, resource-limit, and security tests
against both the local hardened Docker backend and the remote WebSocket gateway
backend so local dev and production sandboxes share one verified contract.
"""

from __future__ import annotations

import socket
import threading
import time
import uvicorn
import pytest

from core.agent.sandbox import (
    DockerSandboxExecutor,
    ExecutionTimeoutError,
    InterpreterError,
    RemoteSandboxExecutor,
    SandboxConfig,
    SandboxUnavailableError,
    create_sandbox_executor,
    load_sandbox_config,
)
from core.agent.sandbox.gateway import create_sandbox_gateway_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def remote_gateway_url() -> str:
    port = _free_port()
    token = "test-sandbox-conformance-token"
    app = create_sandbox_gateway_app(auth_token=token)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Sandbox gateway failed to start"
    try:
        yield f"ws://127.0.0.1:{port}/v1/sandbox/sessions"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.fixture(params=["docker", "remote"])
def sandbox_factory(request, remote_gateway_url):
    backend = request.param

    def _make(*, timeout_seconds: float | None = 15.0):
        if backend == "docker":
            return DockerSandboxExecutor(
                config=SandboxConfig(backend="docker"),
                timeout_seconds=timeout_seconds,
            )
        return RemoteSandboxExecutor(
            config=SandboxConfig(
                backend="remote",
                remote_url=remote_gateway_url,
                remote_token="test-sandbox-conformance-token",
            ),
            timeout_seconds=timeout_seconds,
        )

    return _make


def test_full_native_cpython_and_data_suite(sandbox_factory):
    ex = sandbox_factory(timeout_seconds=20.0)
    try:
        ex.send_tools({})
        out = ex(
            """
import collections
import datetime
import io
import time
import docx
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import openpyxl
import pandas as pd
import pypdf
from PIL import Image
from reportlab.pdfgen import canvas

# 1. Previously broken stdlib internals work natively
u = str(datetime.datetime.utcnow())
dt = datetime.datetime.strptime("2026-12-22 17:00:00", "%Y-%m-%d %H:%M:%S")
tm = time.strptime("2026-12-22", "%Y-%m-%d")
gbk = "中文".encode("gbk").decode("gbk")
Point = collections.namedtuple("Point", ["x", "y"])

# 2. Modern Python 3.13 syntax
class Box:
    def __init__(self, v):
        self.v = v

match Box({"a": 1, "b": 2}):
    case Box(v=data):
        merged = {**data, "c": 3}

# 3. Data science & office document stack inside /work
df = pd.DataFrame({"city": ["SH", "BJ"], "score": np.array([10, 20])})
df.to_excel("/work/out.xlsx", index=False)
wb = openpyxl.load_workbook("/work/out.xlsx")
rows = list(wb.active.iter_rows(values_only=True))

fig, ax = plt.subplots(figsize=(2, 1))
ax.plot([1, 2], [3, 4])
buf = io.BytesIO()
fig.savefig(buf, format="png")
plt.close(fig)
img_size = Image.open(io.BytesIO(buf.getvalue())).size

pdf_buf = io.BytesIO()
c = canvas.Canvas(pdf_buf)
c.drawString(20, 20, "hello")
c.save()
reader = pypdf.PdfReader(io.BytesIO(pdf_buf.getvalue()))

doc = docx.Document()
doc.add_paragraph("ok")
doc.save("/work/test.docx")

result = {
    "has_utcnow": bool(u),
    "year": dt.year,
    "tm_year": tm.tm_year,
    "gbk": gbk,
    "point_x": Point(7, 8).x,
    "merged": merged,
    "excel_rows": rows,
    "img_ok": img_size[0] > 0,
    "pdf_pages": len(reader.pages),
}
result
"""
        )
        res = out.output
        assert res["has_utcnow"] is True
        assert res["year"] == 2026
        assert res["tm_year"] == 2026
        assert res["gbk"] == "中文"
        assert res["point_x"] == 7
        assert res["merged"] == {"a": 1, "b": 2, "c": 3}
        assert res["excel_rows"] == [["city", "score"], ["SH", 10], ["BJ", 20]]
        assert res["img_ok"] is True
        assert res["pdf_pages"] == 1
    finally:
        ex.close()


def test_state_persistence_del_and_live_stdout(sandbox_factory):
    ex = sandbox_factory(timeout_seconds=10.0)
    chunks: list[str] = []
    try:
        ex.send_tools({})
        with ex.stream_stdout(chunks.append):
            out = ex("temp_val = 41\nprint('hello', end=' ')\nprint('world')")
        assert "hello world" in out.logs
        assert "hello world" in "".join(chunks)
        assert ex("temp_val + 1").output == 42
        ex("del temp_val")
        assert "temp_val" not in ex.state
        with pytest.raises(InterpreterError, match="NameError"):
            ex("temp_val")
    finally:
        ex.close()


def test_host_rpc_tool_workspace_open_and_final_answer(sandbox_factory, tmp_path):
    ex = sandbox_factory(timeout_seconds=10.0)
    host_file = tmp_path / "report.txt"
    host_file.write_text("host-secret-report", encoding="utf-8")
    calls: list[tuple[str, dict]] = []

    def fake_cloud_call(action: str, payload: dict | None = None):
        calls.append((action, payload or {}))
        return {"ok": True, "action": action, "echo": payload}

    def fake_open(path: str, mode: str = "r", **_kwargs):
        assert path == "report.txt" and mode == "r"
        return open(host_file, "r", encoding="utf-8")

    try:
        ex.additional_functions["cloud_call"] = fake_cloud_call
        ex.additional_functions["open"] = fake_open
        ex.send_tools({"final_answer": lambda value: value})

        out = ex(
            """
with open("/work/local.txt", "w") as f:
    f.write("local-container-file")
with open("/work/local.txt", "r") as f:
    local_text = f.read()
with open("report.txt", "r") as f:
    host_text = f.read()
resp = cloud_call("DescribeLiveDomains", {"limit": 5})
final_answer({"local": local_text, "host": host_text, "resp": resp})
"""
        )
        assert out.is_final_answer is True
        assert out.output["local"] == "local-container-file"
        assert out.output["host"] == "host-secret-report"
        assert out.output["resp"]["action"] == "DescribeLiveDomains"
        assert calls == [("DescribeLiveDomains", {"limit": 5})]
    finally:
        ex.close()


def test_security_and_resource_isolation(sandbox_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_TEST_SECRET", "ultra-secret-value")
    sentinel = tmp_path / "host_sentinel.txt"
    sentinel.write_text("do-not-leak", encoding="utf-8")

    ex = sandbox_factory(timeout_seconds=10.0)
    try:
        ex.send_tools({})
        probe = ex(
            f"""
import os, socket
uid = os.getuid()
has_secret = "NOVA_STUDIO_TEST_SECRET" in os.environ
try:
    open({str(sentinel)!r}, "r").read()
    host_readable = True
except OSError:
    host_readable = False

try:
    open("/ro_root_check", "w").write("nope")
    root_writable = True
except OSError:
    root_writable = False

try:
    socket.create_connection(("1.1.1.1", 53), timeout=1)
    net_ok = True
except OSError:
    net_ok = False

{{"uid": uid, "has_secret": has_secret, "host_readable": host_readable, "root_writable": root_writable, "net_ok": net_ok}}
"""
        )
        data = probe.output
        assert data["uid"] == 65534
        assert data["has_secret"] is False
        assert data["host_readable"] is False
        assert data["root_writable"] is False
        assert data["net_ok"] is False
    finally:
        ex.close()

    # Timeout kills container cleanly
    ex_timeout = sandbox_factory(timeout_seconds=0.8)
    try:
        ex_timeout.send_tools({})
        with pytest.raises(ExecutionTimeoutError):
            ex_timeout("import time\nwhile True:\n    time.sleep(0.1)")
    finally:
        ex_timeout.close()

    # OOM memory bomb is terminated by cgroup without crashing host
    ex_oom = sandbox_factory(timeout_seconds=10.0)
    try:
        ex_oom.send_tools({})
        with pytest.raises(RuntimeError):
            ex_oom("buf = bytearray(700 * 1024 * 1024)\nfor i in range(0, len(buf), 4096): buf[i] = 1")
    finally:
        ex_oom.close()


def test_execute_skill_contract_and_rpc(sandbox_factory):
    ex = sandbox_factory(timeout_seconds=10.0)
    try:
        ex.additional_functions["double"] = lambda x: x * 2
        ex.send_tools({})
        ok = ex.execute_skill(
            "def execute(value):\n    return {'doubled': double(value)}\n",
            {"value": 21},
            strict_json_result=True,
        )
        assert ok["ok"] is True
        assert ok["value_json"] == '{"doubled":42}'

        bad_args = ex.execute_skill(
            "def execute(value):\n    return value\n",
            {"wrong": 1},
            strict_json_result=True,
        )
        assert bad_args["ok"] is False
        assert bad_args["error_code"] == "invalid_arguments"

        bad_json = ex.execute_skill(
            "def execute():\n    return float('nan')\n",
            {},
            strict_json_result=True,
        )
        assert bad_json["ok"] is False
        assert bad_json["error_code"] == "unsupported_result"
    finally:
        ex.close()


def test_legacy_modes_rejected_and_remote_auth_enforced(monkeypatch, remote_gateway_url):
    for legacy in ("fork", "spawn", "nsjail"):
        monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", legacy)
        with pytest.raises(SandboxUnavailableError, match="已移除"):
            load_sandbox_config()
    monkeypatch.delenv("NOVA_STUDIO_SANDBOX_BACKEND", raising=False)

    bad_remote = create_sandbox_executor(
        config=SandboxConfig(
            backend="remote",
            remote_url=remote_gateway_url,
            remote_token="wrong-token",
        ),
        timeout_seconds=5.0,
    )
    try:
        with pytest.raises(SandboxUnavailableError):
            bad_remote.send_tools({})
    finally:
        bad_remote.close()


def test_native_fd_capture_and_non_inheritable_protocol_fds(sandbox_factory):
    ex = sandbox_factory(timeout_seconds=15.0)
    try:
        ex.send_tools({})
        out1 = ex(
            """
import os, subprocess
os.write(1, b"C_STDOUT_LINE\\n")
os.write(2, b"C_STDERR_LINE\\n")
subprocess.run(["python3", "-c", "print('SUBPROC_OK')"], check=True)
print("PY_PRINT_OK")
fd_probe = subprocess.run(
    ["python3", "-c", "import os; print(','.join(str(x) for x in sorted(int(f) for f in os.listdir('/proc/self/fd'))))"],
    close_fds=False,
    capture_output=True,
    text=True,
    check=True,
)
[int(x) for x in fd_probe.stdout.strip().split(",") if x]
"""
        )
        assert "C_STDOUT_LINE" in out1.logs
        assert "C_STDERR_LINE" in out1.logs
        assert "SUBPROC_OK" in out1.logs
        assert "PY_PRINT_OK" in out1.logs
        child_fds = out1.output
        assert {0, 1, 2}.issubset(set(child_fds))
        # No parent proto_in_fd / proto_out_fd / cap_read_fd leaked even with close_fds=False
        # (only 0, 1, 2 plus the temporary /proc/self/fd directory descriptor).
        assert len(child_fds) <= 4, f"Unexpected inherited fds: {child_fds}"

        # Protocol must remain completely intact for subsequent turns.
        out2 = ex("123 + 456")
        assert out2.output == 579
    finally:
        ex.close()


def test_linux_production_blocks_bare_runc_unless_explicitly_allowed():
    from core.agent.sandbox import validate_docker_runtime_policy

    with pytest.raises(SandboxUnavailableError, match=r"runsc|kata"):
        validate_docker_runtime_policy(
            SandboxConfig(backend="docker", docker_runtime=""),
            platform_name="linux",
            app_env="production",
        )
    with pytest.raises(SandboxUnavailableError, match=r"runsc|kata"):
        validate_docker_runtime_policy(
            SandboxConfig(backend="docker", docker_runtime="runc"),
            platform_name="linux",
            app_env="production",
        )

    # Allowed isolation runtimes, explicit override, macOS, and dev all pass.
    validate_docker_runtime_policy(
        SandboxConfig(backend="docker", docker_runtime="runsc"),
        platform_name="linux",
        app_env="production",
    )
    validate_docker_runtime_policy(
        SandboxConfig(backend="docker", docker_runtime="", allow_runc_in_production=True),
        platform_name="linux",
        app_env="production",
    )
    validate_docker_runtime_policy(
        SandboxConfig(backend="docker", docker_runtime=""),
        platform_name="darwin",
        app_env="production",
    )
    validate_docker_runtime_policy(
        SandboxConfig(backend="docker", docker_runtime=""),
        platform_name="linux",
        app_env="development",
    )


def test_remote_gateway_warm_pool_preimport_and_zero_leak(monkeypatch: pytest.MonkeyPatch):
    import json
    import subprocess
    import urllib.request

    from core.agent.sandbox import gateway as sb_gateway

    spawned_lock = threading.Lock()
    spawned_names: set[str] = set()
    orig_build_cmd = sb_gateway.build_docker_run_command

    def _tracking_build_cmd(docker_bin, config, container_name, **kwargs):
        with spawned_lock:
            spawned_names.add(str(container_name))
        return orig_build_cmd(docker_bin, config, container_name, **kwargs)

    monkeypatch.setattr(sb_gateway, "build_docker_run_command", _tracking_build_cmd)

    def _leaked_owned_containers() -> list[str]:
        proc = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        existing = {line.strip() for line in (proc.stdout or "").splitlines() if line.strip()}
        with spawned_lock:
            owned = set(spawned_names)
        return sorted(n for n in existing if n in owned)

    port = _free_port()
    token = "test-warm-pool-token"
    app = create_sandbox_gateway_app(
        auth_token=token,
        warm_pool_size=2,
        preimport_modules=("numpy", "pandas"),
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    health_url = f"http://127.0.0.1:{port}/healthz"
    ws_url = f"ws://127.0.0.1:{port}/v1/sandbox/sessions"

    def _get_health() -> dict:
        with urllib.request.urlopen(health_url, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        deadline = time.monotonic() + 30.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started

        while time.monotonic() < deadline:
            health = _get_health()
            if health.get("warm_pool_ready") == 2:
                break
            time.sleep(0.2)
        else:
            pytest.fail(f"Warm pool did not reach ready=2 in time: {_get_health()}")

        ex = RemoteSandboxExecutor(
            config=SandboxConfig(
                backend="remote",
                remote_url=ws_url,
                remote_token=token,
            ),
            timeout_seconds=15.0,
        )
        try:
            ex.send_tools({})
            out = ex(
                """
import sys
preimported = ("pandas" in sys.modules) and ("numpy" in sys.modules)
import pandas as pd
total = int(pd.DataFrame({"v": [10, 20, 30]})["v"].sum())
{"preimported": preimported, "total": total}
"""
            )
            assert out.output == {"preimported": True, "total": 60}
        finally:
            ex.close()

        # Pool replenishes back to 2 after the claimed container is destroyed.
        replenish_deadline = time.monotonic() + 30.0
        while time.monotonic() < replenish_deadline:
            if _get_health().get("warm_pool_ready") == 2:
                break
            time.sleep(0.2)
        else:
            pytest.fail(f"Warm pool did not replenish back to 2: {_get_health()}")
    finally:
        server.should_exit = True
        thread.join(timeout=15.0)

    with spawned_lock:
        total_spawned = len(spawned_names)
    assert total_spawned >= 3, f"Expected >= 3 spawned containers, got {total_spawned}"

    cleanup_deadline = time.monotonic() + 10.0
    while _leaked_owned_containers() and time.monotonic() < cleanup_deadline:
        time.sleep(0.2)
    leaked = _leaked_owned_containers()
    assert leaked == [], f"Leaked sandbox containers: {leaked}"


def test_default_timezone_is_utc_plus_8(sandbox_factory):
    ex = sandbox_factory(timeout_seconds=10.0)
    try:
        ex.send_tools({})
        out = ex("import datetime; int(datetime.datetime.now().astimezone().utcoffset().total_seconds())")
        assert out.output == 8 * 3600
    finally:
        ex.close()


def test_sandbox_runtime_settings_and_status_api(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apis import agent_dependencies, agent_runtime_routes
    from core.agent.bot_manager import BotManager
    from core.auth import CurrentUser, current_user

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_REMOTE_TOKEN", "super-secret-token")

    app = FastAPI()
    app.include_router(agent_runtime_routes.router, prefix="/api/agent")
    active_user = {"user": CurrentUser("alice", frozenset({"admin"}))}
    app.dependency_overrides[current_user] = lambda: active_user["user"]

    with TestClient(app) as client:
        # Non-admin rejected
        active_user["user"] = CurrentUser("bob", frozenset({"operator"}))
        assert client.get("/api/agent/sandbox/status").status_code == 403
        assert client.post("/api/agent/sandbox/probe").status_code == 403
        assert client.put(
            "/api/agent/sandbox/settings",
            json={"code_timeout_seconds": 40, "skill_timeout_seconds": 30, "timezone": "UTC"},
        ).status_code == 403

        # Admin reads status (never leaks remote_token)
        active_user["user"] = CurrentUser("alice", frozenset({"admin"}))
        status_resp = client.get("/api/agent/sandbox/status")
        assert status_resp.status_code == 200
        assert "super-secret-token" not in status_resp.text
        body = status_resp.json()
        assert body["health"]["status"] == "healthy"
        assert body["deployment"]["backend"] == "docker"
        assert body["settings"]["code_timeout_seconds"] == 30.0

        # Bounds validation
        assert client.put(
            "/api/agent/sandbox/settings",
            json={"code_timeout_seconds": 1, "skill_timeout_seconds": 25, "timezone": ""},
        ).status_code == 422
        assert client.put(
            "/api/agent/sandbox/settings",
            json={"code_timeout_seconds": 999, "skill_timeout_seconds": 25, "timezone": ""},
        ).status_code == 422

        # Save valid settings & persist
        save_resp = client.put(
            "/api/agent/sandbox/settings",
            json={"code_timeout_seconds": 45, "skill_timeout_seconds": 35, "timezone": "UTC"},
        )
        assert save_resp.status_code == 200
        saved = save_resp.json()
        assert saved["settings"] == {
            "code_timeout_seconds": 45.0,
            "skill_timeout_seconds": 35.0,
            "timezone": "UTC",
            "browser_display_mode": "auto",
            "browser_idle_ttl_seconds": -1,
            "browser_warm_pool_size": -1,
            "coding_egress_domains": [],
            "coding_egress_max_mb": 512,
        }
        assert saved["deployment"]["timezone"] == "UTC"

        # Real smoke test inside isolated container respects DB timezone override
        probe_resp = client.post("/api/agent/sandbox/probe")
        assert probe_resp.status_code == 200
        smoke = probe_resp.json()["smoke_test"]
        assert smoke["ok"] is True
        assert smoke["uid"] == 65534
        assert smoke["tz_offset_hours"] == 0
        assert smoke["has_pandas"] is True
