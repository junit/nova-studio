"""Real PostgreSQL + Docker two-node acceptance probe for Nova Studio.

Starts an isolated PostgreSQL 16 container (unless ``--database-url`` is given),
two independent ``nova_sandbox_gateway.py`` processes (``gw-1``, ``gw-2``), and
two stateless ``app:app`` Uvicorn processes (``node-a``, ``node-b``) with
separate local data/storage directories.  Verifies 7 end-to-end multi-node
contracts without touching the repository's ``data/`` or ``storage/``.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

import httpx2
import psycopg

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _free_ports(count: int) -> list[int]:
    ports: list[int] = []
    sockets: list[socket.socket] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            ports.append(int(sock.getsockname()[1]))
    finally:
        for sock in sockets:
            sock.close()
    return ports


def _python_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    project_path = str(PROJECT_ROOT)
    current = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        project_path if not current else f"{project_path}{os.pathsep}{current}"
    )
    return env


def _request_json_with_headers(
    client: httpx2.Client,
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    resp = client.request(
        method,
        f"{base_url.rstrip('/')}{path}",
        json=payload,
        headers=req_headers,
        timeout=timeout,
    )
    try:
        parsed = resp.json() if resp.content else {}
    except ValueError:
        parsed = {"raw": resp.text}
    if not isinstance(parsed, dict):
        parsed = {"data": parsed}
    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    return int(resp.status_code), parsed, resp_headers


def _request_json(
    client: httpx2.Client,
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    status, parsed, _ = _request_json_with_headers(
        client,
        base_url,
        path,
        method=method,
        payload=payload,
        headers=headers,
        timeout=timeout,
    )
    return status, parsed


def _wait_for_postgres(pg_url: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(pg_url, connect_timeout=2) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    if cur.fetchone() == (1,):
                        return
        except Exception as exc:
            last_error = repr(exc)
        time.sleep(0.25)
    raise RuntimeError(f"PostgreSQL 未在超时时间内就绪: last={last_error}")


def _wait_for_http_ready(
    client: httpx2.Client,
    base_url: str,
    path: str,
    process: subprocess.Popen[str],
    label: str,
    timeout: float,
    predicate: Any,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"{label} 提前退出: returncode={process.returncode}, "
                f"stdout={stdout[-2000:]!r}, stderr={stderr[-4000:]!r}"
            )
        try:
            status, body = _request_json(client, base_url, path, timeout=3.0)
            if status == 200 and predicate(body):
                return body
            last_error = f"status={status}, body={body}"
        except Exception as exc:
            last_error = repr(exc)
        time.sleep(0.2)
    raise RuntimeError(f"{label} 未在超时时间内就绪 ({base_url}{path}): last={last_error}")


def _start_postgres_container(pg_image: str, pg_port: int) -> tuple[str, str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("未找到 docker 命令，无法启动临时 PostgreSQL 容器")
    container_name = f"nova-accept-pg-{os.getpid()}-{secrets.token_hex(4)}"
    password = "nova_accept_pw"
    cmd = [
        docker_bin,
        "run",
        "-d",
        "--rm",
        "--name",
        container_name,
        "-e",
        "POSTGRES_USER=nova",
        "-e",
        f"POSTGRES_PASSWORD={password}",
        "-e",
        "POSTGRES_DB=nova_accept",
        "-p",
        f"127.0.0.1:{pg_port}:5432",
        pg_image,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"启动 PostgreSQL 容器失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}"
        )
    pg_url = f"postgresql://nova:{password}@127.0.0.1:{pg_port}/nova_accept"
    return container_name, pg_url


def _stop_postgres_container(container_name: str) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin or not container_name:
        return
    subprocess.run(
        [docker_bin, "rm", "-f", container_name],
        capture_output=True,
        text=True,
        check=False,
    )


def _start_gateway(
    gateway_id: str,
    port: int,
    pg_url: str,
    shared_token: str,
    sandbox_image: str,
    coding_image: str,
    browser_image: str,
) -> subprocess.Popen[str]:
    env = _python_env()
    env.update(
        {
            "NOVA_STUDIO_DATABASE_URL": pg_url,
            "NOVA_STUDIO_SANDBOX_GATEWAY_HOST": "127.0.0.1",
            "NOVA_STUDIO_SANDBOX_GATEWAY_PORT": str(port),
            "NOVA_STUDIO_SANDBOX_GATEWAY_TOKEN": shared_token,
            "NOVA_STUDIO_SANDBOX_GATEWAY_ID": gateway_id,
            "NOVA_STUDIO_SANDBOX_GATEWAY_ADVERTISE_URL": f"http://127.0.0.1:{port}",
            "NOVA_STUDIO_SANDBOX_WARM_POOL_SIZE": "0",
            "NOVA_STUDIO_SANDBOX_GATEWAY_HEARTBEAT_INTERVAL": "2",
            "NOVA_STUDIO_SANDBOX_IMAGE": sandbox_image,
            "NOVA_STUDIO_SANDBOX_CODING_IMAGE": coding_image,
            "NOVA_STUDIO_BROWSER_IMAGE": browser_image,
            "NOVA_STUDIO_BROWSER_LIVE_DESKTOP": "true",
        }
    )
    return subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "nova_sandbox_gateway.py")],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _start_app_node(
    node_dir: Path,
    port: int,
    pg_url: str,
    shared_token: str,
    coding_image: str,
    browser_image: str,
    master_key_b64: str,
) -> subprocess.Popen[str]:
    storage_dir = node_dir / "storage"
    results_dir = storage_dir / "batch_results"
    data_dir = node_dir / "data"
    config_path = node_dir / "config.json"
    for path in (storage_dir, results_dir, data_dir):
        path.mkdir(parents=True, exist_ok=True)
    env = _python_env()
    env.update(
        {
            "NOVA_STUDIO_APP_ENV": "development",
            "NOVA_STUDIO_AUTH_ENABLED": "false",
            "NOVA_STUDIO_CREDENTIAL_MASTER_KEY": master_key_b64,
            "NOVA_STUDIO_DATABASE_URL": pg_url,
            "NOVA_STUDIO_CONFIG_PATH": str(config_path),
            "NOVA_STUDIO_DATA_DIR": str(data_dir),
            "NOVA_STUDIO_STORAGE_DIR": str(storage_dir),
            "NOVA_STUDIO_RESULTS_DIR": str(results_dir),
            "NOVA_STUDIO_SANDBOX_BACKEND": "remote",
            "NOVA_STUDIO_SANDBOX_REMOTE_URL": "auto",
            "NOVA_STUDIO_SANDBOX_REMOTE_TOKEN": shared_token,
            "NOVA_STUDIO_SANDBOX_CODING_IMAGE": coding_image,
            "NOVA_STUDIO_BROWSER_IMAGE": browser_image,
            "NOVA_STUDIO_BROWSER_LIVE_DESKTOP": "true",
            "NOVA_STUDIO_AUTO_RESUME_ENABLED": "false",
            "NOVA_STUDIO_PATROL_SCHEDULER_ENABLED": "false",
        }
    )
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _terminate_process(proc: subprocess.Popen[str] | None, *, timeout: float = 8.0) -> tuple[str, str]:
    if proc is None:
        return "", ""
    if proc.poll() is None:
        proc.terminate()
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=5.0)
    return out or "", err or ""


def _poll_until(desc: str, timeout: float, fn: Any, interval: float = 0.25) -> Any:
    deadline = time.monotonic() + timeout
    last_error: str = ""
    while time.monotonic() < deadline:
        try:
            result = fn()
            if result is not None:
                return result
        except AssertionError as exc:
            last_error = str(exc)
        except Exception as exc:
            last_error = repr(exc)
        time.sleep(interval)
    raise AssertionError(f"{desc} 超时: last={last_error}")


def _run_acceptance(
    work_dir: Path,
    *,
    pg_image: str,
    database_url: str | None,
    sandbox_image: str,
    coding_image: str,
    browser_image: str,
    skip_browser: bool,
    timeout: float,
    keep_on_error: bool,
) -> dict[str, Any]:
    from core.agent.collab.background import BackgroundSubagentStore
    from core.agent.sandbox.gateway_registry import SandboxGatewayRegistryStore
    from core.agent.sandbox.protocol import SandboxConfig
    from core.agent.sandbox.remote_backend import (
        RemoteSandboxExecutor,
        close_remote_sandbox_session,
    )
    from core.db_backend import close_postgres_pools

    work_dir.mkdir(parents=True, exist_ok=True)
    ports = _free_ports(5 if not database_url else 4)
    pg_port = ports[0] if not database_url else 0
    gw1_port, gw2_port, node_a_port, node_b_port = ports[-4:]
    shared_token = f"accept-tok-{secrets.token_hex(12)}"
    shared_master_key = secrets.token_bytes(32)
    shared_master_key_b64 = base64.urlsafe_b64encode(shared_master_key).decode("ascii")

    pg_container = ""
    pg_url = str(database_url or "").strip()
    gw1_proc: subprocess.Popen[str] | None = None
    gw2_proc: subprocess.Popen[str] | None = None
    node_a_proc: subprocess.Popen[str] | None = None
    node_b_proc: subprocess.Popen[str] | None = None
    failed = False

    gw1_url = f"http://127.0.0.1:{gw1_port}"
    gw2_url = f"http://127.0.0.1:{gw2_port}"
    node_a_url = f"http://127.0.0.1:{node_a_port}"
    node_b_url = f"http://127.0.0.1:{node_b_port}"

    checks: dict[str, bool] = {}
    details: dict[str, Any] = {}

    try:
        if not pg_url:
            pg_container, pg_url = _start_postgres_container(pg_image, pg_port)
        _wait_for_postgres(pg_url, min(timeout, 45.0))

        gw1_proc = _start_gateway("gw-1", gw1_port, pg_url, shared_token, sandbox_image, coding_image, browser_image)
        gw2_proc = _start_gateway("gw-2", gw2_port, pg_url, shared_token, sandbox_image, coding_image, browser_image)

        with httpx2.Client(timeout=10.0, trust_env=False, follow_redirects=False) as client:
            _wait_for_http_ready(
                client,
                gw1_url,
                "/healthz",
                gw1_proc,
                "gw-1",
                min(timeout, 30.0),
                lambda body: body.get("status") == "ok" and body.get("gateway_id") == "gw-1",
            )
            _wait_for_http_ready(
                client,
                gw2_url,
                "/healthz",
                gw2_proc,
                "gw-2",
                min(timeout, 30.0),
                lambda body: body.get("status") == "ok" and body.get("gateway_id") == "gw-2",
            )

            node_a_proc = _start_app_node(
                work_dir / "node_a", node_a_port, pg_url, shared_token, coding_image, browser_image, shared_master_key_b64
            )
            node_b_proc = _start_app_node(
                work_dir / "node_b", node_b_port, pg_url, shared_token, coding_image, browser_image, shared_master_key_b64
            )
            _wait_for_http_ready(
                client,
                node_a_url,
                "/api/services",
                node_a_proc,
                "node-a",
                min(timeout, 45.0),
                lambda body: body.get("status") == "success",
            )
            _wait_for_http_ready(
                client,
                node_b_url,
                "/api/services",
                node_b_proc,
                "node-b",
                min(timeout, 45.0),
                lambda body: body.get("status") == "success",
            )

            # Check 1: PG Gateway Auto-Discovery on both stateless nodes.
            def _assert_discovery(base_url: str) -> dict[str, Any]:
                status, body = _request_json(client, base_url, "/api/agent/sandbox/status", timeout=10.0)
                assert status == 200, f"sandbox/status returned {status}: {body}"
                health = body.get("health") or {}
                browser = body.get("browser_sandbox") or {}
                assert health.get("discovery_mode") == "registry", f"health={health}"
                assert health.get("status") == "healthy", f"health={health}"
                assert health.get("gateway_count") == 2, f"health={health}"
                assert health.get("healthy_gateway_count") == 2, f"health={health}"
                gw_ids = {str(g.get("gateway_id") or "") for g in (health.get("gateways") or [])}
                assert gw_ids == {"gw-1", "gw-2"}, f"gw_ids={gw_ids}"
                assert browser.get("backend") == "remote", f"browser={browser}"
                assert browser.get("discovery_mode") == "registry", f"browser={browser}"
                assert browser.get("gateway_count") == 2, f"browser={browser}"
                assert browser.get("healthy_gateway_count") == 2, f"browser={browser}"
                return {"code_gateways": sorted(gw_ids), "browser_gateway_count": browser.get("gateway_count")}

            disc_a = _poll_until("node-a gateway auto-discovery", 10.0, lambda: _assert_discovery(node_a_url))
            disc_b = _poll_until("node-b gateway auto-discovery", 10.0, lambda: _assert_discovery(node_b_url))
            checks["gateway_auto_discovery"] = True
            details["gateway_auto_discovery"] = {"node_a": disc_a, "node_b": disc_b}

            # Check 2: Real Docker container smoke test via both stateless nodes.
            probes: dict[str, Any] = {}
            for name, url in (("node_a", node_a_url), ("node_b", node_b_url)):
                status, body = _request_json(client, url, "/api/agent/sandbox/probe", method="POST", timeout=35.0)
                assert status == 200, f"{name} probe returned {status}: {body}"
                smoke = body.get("smoke_test") or {}
                assert smoke.get("ok") is True, f"{name} smoke_test failed: {smoke}"
                assert smoke.get("uid") == 65534, f"{name} unexpected uid: {smoke}"
                assert smoke.get("has_pandas") is True, f"{name} missing pandas: {smoke}"
                probes[name] = {
                    "latency_ms": smoke.get("latency_ms"),
                    "uid": smoke.get("uid"),
                    "python_version": smoke.get("python_version"),
                    "has_pandas": smoke.get("has_pandas"),
                }
            checks["remote_sandbox_smoke_test"] = True
            details["remote_sandbox_smoke_test"] = probes

            # Check 3: Cross-node persistent sandbox session + async background shell.
            registry_store = SandboxGatewayRegistryStore(pg_url)
            sandbox_cfg = SandboxConfig(
                backend="remote",
                remote_url="auto",
                remote_token=shared_token,
            )
            session_key = f"accept:sess:{uuid.uuid4().hex[:12]}"
            ex1 = RemoteSandboxExecutor(
                config=sandbox_cfg,
                session_key=session_key,
                persistent_session=True,
                registry_store=registry_store,
                timeout_seconds=30.0,
            )
            try:
                out1 = ex1(
                    "shared_counter = 41\n"
                    "with open('/work/persist_check.txt', 'w', encoding='utf-8') as f:\n"
                    "    f.write('hello-from-node-a')\n"
                    "shared_counter\n"
                )
                assert out1.output == 41, f"unexpected out1: {out1!r}"
                bg = ex1.start_shell_background(
                    "sleep 0.2 && echo BG_OK_MULTINODE > /work/bg_out.txt && echo BG_DONE"
                )
                assert bg.get("ok") is True, f"bg start failed: {bg!r}"
                bg_job_id = str(bg.get("job_id") or "")
                assert bg_job_id, f"missing bg job_id: {bg!r}"
                gw_first = ex1._connected_gateway_id
                assert gw_first in {"gw-1", "gw-2"}, f"unexpected gw_first: {gw_first!r}"
                route = registry_store.get_route("code", session_key)
                assert route is not None and route["gateway_id"] == gw_first, f"bad route: {route!r}"
                assert ex1.detach_remote() is True, "detach_remote() returned False"
            finally:
                with suppress(Exception):
                    if not ex1._closed:
                        ex1.detach_remote()

            ex2 = RemoteSandboxExecutor(
                config=sandbox_cfg,
                session_key=session_key,
                persistent_session=True,
                registry_store=registry_store,
                timeout_seconds=30.0,
            )
            try:
                out2 = ex2("shared_counter + 1")
                assert out2.output == 42, f"unexpected out2: {out2!r}"
                assert ex2._connected_gateway_id == gw_first, (
                    f"session drifted from {gw_first} to {ex2._connected_gateway_id}"
                )
                out_file = ex2("open('/work/persist_check.txt', 'r', encoding='utf-8').read()")
                assert out_file.output == "hello-from-node-a", f"unexpected persist file: {out_file!r}"
                deadline = time.monotonic() + 15.0
                bg_stdout = ""
                bg_status = "running"
                offset = 0
                while time.monotonic() < deadline:
                    polled = ex2.poll_shell_background(bg_job_id, offset=offset, wait_seconds=5.0)
                    assert polled.get("ok") is True, f"bg poll failed: {polled!r}"
                    bg_stdout += str(polled.get("output") or "")
                    offset = int(polled.get("next_offset", offset) or offset)
                    bg_status = str(polled.get("status") or "")
                    if bg_status != "running":
                        break
                assert bg_status == "completed", f"bg status={bg_status!r}, stdout={bg_stdout!r}"
                assert "BG_DONE" in bg_stdout, f"missing BG_DONE in stdout={bg_stdout!r}"
                out_bg_file = ex2("open('/work/bg_out.txt', 'r', encoding='utf-8').read().strip()")
                assert out_bg_file.output == "BG_OK_MULTINODE", f"unexpected bg file: {out_bg_file!r}"
                ex2.detach_remote()
            finally:
                with suppress(Exception):
                    if not ex2._closed:
                        ex2.detach_remote()

            closed_ok = close_remote_sandbox_session(
                sandbox_cfg,
                session_key,
                registry_store=registry_store,
            )
            assert closed_ok is True, "close_remote_sandbox_session returned False"
            assert registry_store.get_route("code", session_key) is None, "route was not deleted"
            checks["persistent_session_and_bg_shell"] = True
            details["persistent_session_and_bg_shell"] = {
                "gateway_id": gw_first,
                "bg_job_id": bg_job_id,
                "bg_status": bg_status,
            }

            # Check 4: Gateway drain, capacity-aware routing & re-activate.
            auth_headers = {"Authorization": f"Bearer {shared_token}"}
            status, body = _request_json(
                client, gw1_url, "/v1/gateway/drain", method="POST", headers=auth_headers
            )
            assert status == 200 and body.get("status") == "draining", f"drain failed: {status} {body}"

            def _assert_gw1_draining() -> bool:
                st, b = _request_json(client, node_b_url, "/api/agent/sandbox/status", timeout=10.0)
                assert st == 200, f"sandbox/status returned {st}: {b}"
                for gw in (b.get("health") or {}).get("gateways") or []:
                    if gw.get("gateway_id") == "gw-1":
                        assert gw.get("gateway_status") == "draining", f"gw-1={gw}"
                        return True
                raise AssertionError("gw-1 not found in node-b sandbox/status")

            _poll_until("node-b sees gw-1 draining", 10.0, _assert_gw1_draining)

            session_key_2 = f"accept:drain:{uuid.uuid4().hex[:12]}"
            ex3 = RemoteSandboxExecutor(
                config=sandbox_cfg,
                session_key=session_key_2,
                persistent_session=True,
                registry_store=registry_store,
                timeout_seconds=30.0,
            )
            try:
                out3 = ex3("1 + 1")
                assert out3.output == 2, f"unexpected out3: {out3!r}"
                assert ex3._connected_gateway_id == "gw-2", (
                    f"expected routing to gw-2 while gw-1 draining, got {ex3._connected_gateway_id!r}"
                )
                ex3.detach_remote()
            finally:
                with suppress(Exception):
                    if not ex3._closed:
                        ex3.detach_remote()
                close_remote_sandbox_session(sandbox_cfg, session_key_2, registry_store=registry_store)

            status, body = _request_json(
                client, gw1_url, "/v1/gateway/activate", method="POST", headers=auth_headers
            )
            assert status == 200 and body.get("status") == "active", f"activate failed: {status} {body}"
            checks["gateway_drain_and_activate"] = True
            details["gateway_drain_and_activate"] = {"routed_while_gw1_draining": "gw-2"}

            # Check 5: Cross-node zero-shared-disk workspace & shadow Git snapshot diff/revert.
            bot_id = f"pg_accept_{uuid.uuid4().hex[:10]}"
            status, body = _request_json(
                client,
                node_a_url,
                "/api/agent/bots",
                method="POST",
                payload={
                    "id": bot_id,
                    "name": "PG 双节点验收助手",
                    "avatar": "🧪",
                    "description": "PG multi-node acceptance bot",
                    "base_prompt": "acceptance test prompt",
                    "suggested_prompts": ["test"],
                    "service_scope": "all",
                },
            )
            assert status == 200, f"create bot failed: {status} {body}"

            status, body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{bot_id}/workspace/file",
                method="PUT",
                payload={"path": "notes/release.md", "content": "v1\n", "area": "notes"},
            )
            assert status == 200, f"node-a write workspace failed: {status} {body}"
            assert (body.get("file") or {}).get("cloud_synced") is True, f"not cloud_synced: {body}"

            status, body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{bot_id}/snapshots",
                method="POST",
                payload={"label": "v1 baseline"},
            )
            assert status == 200, f"node-a create snapshot failed: {status} {body}"
            snap_id = str((body.get("snapshot") or {}).get("snapshot_id") or "")
            assert snap_id, f"missing snapshot_id: {body}"

            status, body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/workspace/file?path=notes/release.md",
            )
            assert status == 200, f"node-b read workspace failed: {status} {body}"
            assert (body.get("file") or {}).get("content") == "v1\n", f"node-b unexpected content: {body}"

            status, body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/workspace/file",
                method="PUT",
                payload={"path": "notes/release.md", "content": "v1\nv2 from node-b\n", "area": "notes"},
            )
            assert status == 200, f"node-b update workspace failed: {status} {body}"

            status, body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/snapshots/{snap_id}/diff",
            )
            assert status == 200, f"node-b diff snapshot failed: {status} {body}"
            diff = body.get("diff") or {}
            assert diff.get("changed") is True, f"expected changed diff: {diff}"
            changed_paths = {str(f.get("path") or "") for f in (diff.get("files") or [])}
            assert "notes/release.md" in changed_paths, f"unexpected changed_paths: {changed_paths}"

            status, body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{bot_id}/snapshots/{snap_id}/revert",
                method="POST",
            )
            assert status == 200, f"node-a revert snapshot failed: {status} {body}"

            status, body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/workspace/file?path=notes/release.md",
            )
            assert status == 200, f"node-b post-revert read failed: {status} {body}"
            assert (body.get("file") or {}).get("content") == "v1\n", (
                f"node-b expected reverted v1 content: {body}"
            )
            checks["cross_node_workspace_and_snapshots"] = True
            details["cross_node_workspace_and_snapshots"] = {
                "bot_id": bot_id,
                "snapshot_id": snap_id,
                "changed_paths": sorted(changed_paths),
            }

            # Check 6: Cross-node background subagents steer & cancel.
            sub_store = BackgroundSubagentStore(pg_url)
            job = sub_store.create_job(
                parent_bot_id=bot_id,
                target_bot_id=bot_id,
                role_name="集群验收子代理",
                task="跨节点验收任务",
                owner_subject="local",
            )
            job_id = str(job["job_id"])
            assert sub_store.mark_running(job_id, worker_id="node-a") is True

            status, body = _request_json(client, node_b_url, f"/api/agent/bots/{bot_id}/subagents")
            assert status == 200, f"node-b list subagents failed: {status} {body}"
            matched = [j for j in (body.get("jobs") or []) if j.get("job_id") == job_id]
            assert len(matched) == 1 and matched[0].get("status") == "running", f"matched={matched}"

            steer_msg = "优先核查主库连接池"
            status, body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/subagents/{job_id}/steer",
                method="POST",
                payload={"message": steer_msg},
            )
            assert status == 200 and body.get("steered") is True, f"node-b steer failed: {status} {body}"
            pending_cmds = sub_store.claim_pending_commands(job_id)
            assert len(pending_cmds) == 1, f"expected 1 steer command, got {pending_cmds!r}"
            assert pending_cmds[0]["command_type"] == "steer"
            assert pending_cmds[0]["payload"] == {"message": steer_msg}

            status, body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{bot_id}/subagents/{job_id}/cancel",
                method="POST",
            )
            assert status == 200 and body.get("cancelled") is True, f"node-a cancel failed: {status} {body}"

            status, body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/subagents/{job_id}",
            )
            assert status == 200 and (body.get("job") or {}).get("status") == "cancelled", f"post-cancel={body}"

            status_steer2, _ = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/subagents/{job_id}/steer",
                method="POST",
                payload={"message": "二次纠偏应失败"},
            )
            status_cancel2, _ = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/subagents/{job_id}/cancel",
                method="POST",
            )
            assert status_steer2 == 409, f"expected 409 on second steer, got {status_steer2}"
            assert status_cancel2 == 409, f"expected 409 on second cancel, got {status_cancel2}"
            checks["cross_node_background_subagents"] = True
            details["cross_node_background_subagents"] = {
                "job_id": job_id,
                "steer_command_verified": True,
                "post_cancel_statuses": {"steer": status_steer2, "cancel": status_cancel2},
            }

            # Check 8 (before gw-2 shutdown): Live remote browser container & cross-node noVNC/RFB tunnel.
            if not skip_browser:
                from websockets.sync.client import connect as ws_connect

                status, cap = _request_json(client, node_a_url, "/api/agent/capabilities", timeout=10.0)
                assert status == 200, f"get capabilities failed: {status} {cap}"
                disabled_ids = [
                    str(item) for item in (cap.get("disabled_ids") or []) if str(item) != "browser"
                ]
                enabled_ids = [str(item) for item in (cap.get("enabled_ids") or [])]
                if "browser" not in enabled_ids:
                    enabled_ids.append("browser")
                existing_browser = dict(cap.get("browser") or {})
                existing_browser.update(
                    {
                        "mode": "allowlist",
                        "allowed_domains": ["example.com"],
                        "allow_http": True,
                    }
                )
                status, cap_updated = _request_json(
                    client,
                    node_a_url,
                    "/api/agent/capabilities",
                    method="PUT",
                    payload={
                        "expected_version": int(cap["version"]),
                        "catalog_version": str(cap["catalog_version"]),
                        "disabled_ids": disabled_ids,
                        "enabled_ids": enabled_ids,
                        "browser": existing_browser,
                    },
                    timeout=10.0,
                )
                assert status == 200, f"enable browser capability failed: {status} {cap_updated}"

                browser_session_id = ""
                try:
                    status, started = _request_json(
                        client,
                        node_a_url,
                        f"/api/agent/bots/{bot_id}/browser/live/start",
                        method="POST",
                        payload={"url": "", "takeover": True},
                        timeout=60.0,
                    )
                    assert status == 200, f"node-a live browser start failed: {status} {started}"
                    assert started.get("active") is True, f"browser not active: {started}"
                    assert started.get("takeover_active") is True, f"takeover not active: {started}"
                    browser_session_id = str(started.get("session_id") or "")
                    assert browser_session_id, f"missing browser session_id: {started}"

                    status, state_b = _request_json(
                        client,
                        node_b_url,
                        f"/api/agent/bots/{bot_id}/browser/live",
                        timeout=15.0,
                    )
                    assert status == 200 and state_b.get("active") is True, f"node-b live state failed: {status} {state_b}"
                    assert state_b.get("session_id") == browser_session_id, f"session mismatch on node-b: {state_b}"
                    assert state_b.get("takeover_active") is True, f"takeover mismatch on node-b: {state_b}"

                    status, ticket_body = _request_json(
                        client,
                        node_b_url,
                        f"/api/agent/bots/{bot_id}/browser/live/{browser_session_id}/ticket",
                        method="POST",
                        timeout=15.0,
                    )
                    assert status == 200, f"node-b ticket failed: {status} {ticket_body}"
                    ticket = str(ticket_body.get("ticket") or "")
                    viewer_url = str(ticket_body.get("viewer_url") or "")
                    assert ticket and "/novnc/vnc_lite.html" in viewer_url, f"bad ticket response: {ticket_body}"

                    html_resp = client.get(f"{node_b_url}{viewer_url}", timeout=15.0)
                    assert html_resp.status_code == 200 and "<html" in html_resp.text.lower(), (
                        f"node-b noVNC HTML failed: {html_resp.status_code}"
                    )

                    ws_url = (
                        f"ws://127.0.0.1:{node_b_port}/api/agent/bots/{bot_id}"
                        f"/browser/live/{browser_session_id}/websockify?ticket={ticket}"
                    )
                    with ws_connect(ws_url, open_timeout=15.0, close_timeout=5.0) as ws:
                        banner_raw = ws.recv(timeout=10.0)
                    banner_bytes = (
                        banner_raw.encode("ascii", errors="replace")
                        if isinstance(banner_raw, str)
                        else bytes(banner_raw)
                    )
                    assert banner_bytes.startswith(b"RFB "), f"unexpected RFB banner: {banner_bytes!r}"

                    status, takeover_off = _request_json(
                        client,
                        node_b_url,
                        f"/api/agent/bots/{bot_id}/browser/live/{browser_session_id}/takeover",
                        method="POST",
                        payload={"active": False},
                        timeout=15.0,
                    )
                    assert status == 200 and takeover_off.get("takeover_active") is False, (
                        f"node-b takeover off failed: {status} {takeover_off}"
                    )

                    status, state_a = _request_json(
                        client,
                        node_a_url,
                        f"/api/agent/bots/{bot_id}/browser/live",
                        timeout=15.0,
                    )
                    assert status == 200 and state_a.get("takeover_active") is False, (
                        f"node-a did not observe takeover off: {status} {state_a}"
                    )

                    status, closed_body = _request_json(
                        client,
                        node_b_url,
                        f"/api/agent/bots/{bot_id}/browser/live/{browser_session_id}",
                        method="DELETE",
                        timeout=20.0,
                    )
                    assert status == 200 and closed_body.get("closed") is True, (
                        f"node-b browser close failed: {status} {closed_body}"
                    )
                    closed_session_id = browser_session_id
                    browser_session_id = ""

                    status, state_after = _request_json(
                        client,
                        node_a_url,
                        f"/api/agent/bots/{bot_id}/browser/live",
                        timeout=15.0,
                    )
                    assert status == 200 and state_after.get("active") is False, (
                        f"node-a still sees closed browser active: {status} {state_after}"
                    )
                    checks["cross_node_remote_browser_novnc"] = True
                    details["cross_node_remote_browser_novnc"] = {
                        "session_id": closed_session_id,
                        "rfb_banner": banner_bytes.decode("ascii", errors="replace").strip(),
                    }
                finally:
                    if browser_session_id:
                        with suppress(Exception):
                            _request_json(
                                client,
                                node_a_url,
                                f"/api/agent/bots/{bot_id}/browser/live/{browser_session_id}",
                                method="DELETE",
                                timeout=15.0,
                            )

            # Check 9: Cross-node scoped API keys, PG rate limit counter, secure_form BYTEA secrets & strict rewind.
            from core.agent.checkpoint_store import StepCheckpointStore
            from core.agent.secure_forms import BotSecretVault
            from core.persistence import SqliteBotMetadataStore
            from core.runtime_context import AuthScope

            status, ak_created = _request_json(
                client,
                node_a_url,
                "/api/auth/api-keys",
                method="POST",
                payload={
                    "name": f"pg-accept-{uuid.uuid4().hex[:6]}",
                    "scopes": ["bots:read"],
                    "rate_limit_rpm": 2,
                },
            )
            assert status == 200 and ak_created.get("api_key"), f"create api key failed: {status} {ak_created}"
            raw_ak = str(ak_created["api_key"])
            ak_id = str((ak_created.get("key") or {}).get("key_id") or "")
            ak_headers = {"X-API-Key": raw_ak}

            st1, b1, h1 = _request_json_with_headers(client, node_b_url, "/api/agent/bots", headers=ak_headers)
            assert st1 == 200 and h1.get("x-ratelimit-remaining") == "1", f"node-b api key GET #1: {st1} {h1} {b1}"

            st_scope, b_scope = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{bot_id}/chat",
                method="POST",
                payload={"message": "should be denied"},
                headers=ak_headers,
            )
            assert st_scope == 403 and b_scope.get("required_scope") == "chat", (
                f"expected 403 chat scope error: {st_scope} {b_scope}"
            )

            st2, b2, h2 = _request_json_with_headers(client, node_a_url, "/api/agent/bots", headers=ak_headers)
            assert st2 == 200 and h2.get("x-ratelimit-remaining") == "0", f"node-a api key GET #2: {st2} {h2} {b2}"

            st3, b3, h3 = _request_json_with_headers(client, node_b_url, "/api/agent/bots", headers=ak_headers)
            assert st3 == 429 and b3.get("bucket") == "api_key" and int(h3.get("retry-after", "0")) >= 1, (
                f"expected 429 cross-node limit: {st3} {h3} {b3}"
            )

            st_rev, b_rev = _request_json(
                client, node_b_url, f"/api/auth/api-keys/{ak_id}", method="DELETE"
            )
            assert st_rev == 200, f"node-b revoke api key failed: {st_rev} {b_rev}"

            st_after, _ = _request_json(client, node_a_url, "/api/agent/bots", headers=ak_headers)
            assert st_after == 401, f"expected 401 after cross-node revoke, got {st_after}"

            # 9b: Cross-node secure_form + BotSecretVault PG BYTEA encryption
            gov_bot_id = f"pg_gov_{uuid.uuid4().hex[:10]}"
            status, body = _request_json(
                client,
                node_a_url,
                "/api/agent/bots",
                method="POST",
                payload={
                    "id": gov_bot_id,
                    "name": "PG 治理验收助手",
                    "avatar": "🔐",
                    "description": "PG governance acceptance bot",
                    "base_prompt": "governance test",
                    "suggested_prompts": ["test"],
                    "service_scope": "all",
                },
            )
            assert status == 200, f"create gov bot failed: {status} {body}"

            form_id = f"sform_pg_{uuid.uuid4().hex[:12]}"
            secret_val = f"PG_BYTEA_SECRET_{uuid.uuid4().hex}"
            StepCheckpointStore(pg_url).save_checkpoint(
                run_id=f"run_pg_sf_{uuid.uuid4().hex[:8]}",
                bot_id=gov_bot_id,
                step_number=1,
                boundary_kind="waiting_secure_form",
                hitl_key=form_id,
                owner_subject="local",
                state={
                    "task": "pg secure form check",
                    "pending_hitl": {
                        "form_id": form_id,
                        "boundary_kind": "waiting_secure_form",
                        "title": "PG 加密凭据表单",
                        "target_kind": "bot_secret",
                        "target_id": gov_bot_id,
                        "fields": [
                            {"name": "PG_DEPLOY_TOKEN", "label": "部署令牌", "required": True, "secret": True}
                        ],
                    },
                },
            )

            st_sf_list, sf_list = _request_json(
                client, node_b_url, f"/api/agent/bots/{gov_bot_id}/secure-forms"
            )
            assert st_sf_list == 200, f"node-b list secure-forms failed: {st_sf_list} {sf_list}"
            assert any(item.get("form_id") == form_id for item in (sf_list.get("secure_forms") or [])), (
                f"node-b did not see {form_id}: {sf_list}"
            )

            st_sf_sub, sf_sub = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/secure-forms/{form_id}",
                method="POST",
                payload={"action": "submit", "values": {"PG_DEPLOY_TOKEN": secret_val}},
            )
            assert st_sf_sub == 200 and sf_sub.get("saved_fields") == ["PG_DEPLOY_TOKEN"], (
                f"node-a submit secure-form failed: {st_sf_sub} {sf_sub}"
            )
            assert secret_val not in json.dumps(sf_sub), "plaintext leaked in submit response"

            with suppress(Exception):
                _request_json(client, node_a_url, f"/api/agent/bots/{gov_bot_id}/stop", method="POST")

            st_sec_list, sec_list = _request_json(
                client, node_b_url, f"/api/agent/bots/{gov_bot_id}/secrets"
            )
            assert st_sec_list == 200, f"node-b list secrets failed: {st_sec_list} {sec_list}"
            assert any(item.get("field_name") == "PG_DEPLOY_TOKEN" for item in (sec_list.get("secrets") or [])), (
                f"node-b missing secret metadata: {sec_list}"
            )
            assert secret_val not in json.dumps(sec_list), "plaintext leaked in secrets listing"

            decrypted = BotSecretVault(pg_url, key=shared_master_key).get_secret(
                AuthScope("", "", "local"), gov_bot_id, "PG_DEPLOY_TOKEN"
            )
            assert decrypted == secret_val, "PG BYTEA secret round-trip mismatch"

            with psycopg.connect(pg_url, connect_timeout=5) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        "SELECT COUNT(*) FROM agent_step_checkpoints WHERE state_json LIKE %s",
                        (f"%{secret_val}%",),
                    )
                    assert cur.fetchone()[0] == 0, "plaintext leaked into agent_step_checkpoints"
                    cur.execute(
                        "SELECT COUNT(*) FROM audit_events WHERE metadata_json LIKE %s",
                        (f"%{secret_val}%",),
                    )
                    assert cur.fetchone()[0] == 0, "plaintext leaked into audit_events"

            st_sec_del, _ = _request_json(
                client, node_a_url, f"/api/agent/bots/{gov_bot_id}/secrets/PG_DEPLOY_TOKEN", method="DELETE"
            )
            assert st_sec_del == 200, f"node-a delete secret failed: {st_sec_del}"
            st_sec_after, sec_after = _request_json(
                client, node_b_url, f"/api/agent/bots/{gov_bot_id}/secrets"
            )
            assert st_sec_after == 200 and (sec_after.get("secrets") or []) == [], (
                f"node-b still sees deleted secret: {sec_after}"
            )

            # 9c: Strict /rewind on PG 16 rejects without deleting conversation when no snapshot exists
            meta_store = SqliteBotMetadataStore(pg_url)
            gov_bot = meta_store.get_bot(gov_bot_id) or {}
            msg_owner = (
                ""
                if str(gov_bot.get("visibility") or "") == "public"
                else str(gov_bot.get("owner_id") or "")
            )
            meta_store.append_message(
                bot_id=gov_bot_id,
                message={"role": "user", "content": "keep-strict-rewind-msg"},
                issuer="",
                tenant_id="",
                owner_subject=msg_owner,
            )
            st_rew, rew_body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{gov_bot_id}/rewind",
                method="POST",
                payload={"turns": 1, "restore_workspace": True},
            )
            assert st_rew == 409, f"expected 409 on strict rewind without snapshot, got {st_rew}: {rew_body}"
            st_hist, hist_body = _request_json(
                client, node_a_url, f"/api/agent/bots/{gov_bot_id}/history"
            )
            assert st_hist == 200 and len(hist_body.get("history") or []) == 1, (
                f"strict rewind mutated history on PG: {st_hist} {hist_body}"
            )

            checks["cross_node_api_keys_rate_limit_secure_secrets_and_strict_rewind"] = True
            details["cross_node_api_keys_rate_limit_secure_secrets_and_strict_rewind"] = {
                "api_key_id": ak_id,
                "gov_bot_id": gov_bot_id,
                "form_id": form_id,
                "strict_rewind_status": st_rew,
            }

            # Check 10: Cross-node interactive PTY terminal (single-use PG ticket, resize,
            # manifest status, WS-disconnect standard-area auto-sync vs root scratch exclusion,
            # manual pull, read-only PTY enforcement, API key scope isolation, and reset).
            from websockets.sync.client import connect as ws_connect

            st_t10, t10_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/sandbox/terminal/ticket",
                method="POST",
                payload={"sync_workspace": True, "read_only": False},
                timeout=30.0,
            )
            assert st_t10 == 200 and t10_body.get("ticket"), f"node-a issue terminal ticket failed: {st_t10} {t10_body}"
            t10_ticket = str(t10_body["ticket"])
            ws_base_b = node_b_url.replace("http://", "ws://").replace("https://", "wss://")
            ws_url_b = (
                f"{ws_base_b}/api/agent/bots/{gov_bot_id}/sandbox/terminal/ws"
                f"?ticket={t10_ticket}&rows=24&cols=80"
            )
            output_buf = bytearray()
            container_name_seen = ""
            with ws_connect(ws_url_b, open_timeout=20.0) as ws_pty:
                ready_frame = json.loads(ws_pty.recv(timeout=10.0))
                assert ready_frame.get("type") == "ready", f"unexpected ready frame: {ready_frame}"
                container_name_seen = str(ready_frame.get("container_name") or "")
                ws_pty.send(json.dumps({"type": "resize", "rows": 40, "cols": 120}))
                time.sleep(0.35)
                cmd = (
                    "mkdir -p /work/scripts && "
                    "printf 'from_pty = 42\\n' > /work/scripts/pty_check.py && "
                    "printf 'scratch\\n' > /work/root_scratch.txt && "
                    "printf 'PTY_OK_%s\\n' \"$(stty size)\"\n"
                )
                ws_pty.send(cmd.encode("utf-8"))
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and b"PTY_OK_40 120" not in output_buf:
                    try:
                        chunk = ws_pty.recv(timeout=1.0)
                    except TimeoutError:
                        continue
                    if isinstance(chunk, (bytes, bytearray)):
                        output_buf.extend(chunk)
                    elif isinstance(chunk, str):
                        output_buf.extend(chunk.encode("utf-8", errors="replace"))

                # Before closing WS, node-a /workspace/status sees container_active and scripts/pty_check.py.
                st_ws_stat, ws_stat_body = _request_json(
                    client,
                    node_a_url,
                    f"/api/agent/bots/{gov_bot_id}/sandbox/workspace/status",
                    timeout=15.0,
                )
                assert st_ws_stat == 200 and ws_stat_body.get("container_active") is True, (
                    f"node-a workspace/status failed: {st_ws_stat} {ws_stat_body}"
                )
                assert "scripts/pty_check.py" in (ws_stat_body.get("unsynced_files") or []), (
                    f"expected scripts/pty_check.py unsynced before WS close: {ws_stat_body}"
                )

            assert b"PTY_OK_40 120" in output_buf, (
                f"PTY output missing PTY_OK_40 120, got: {output_buf.decode('utf-8', errors='replace')[-500:]}"
            )

            # Single-use replay on node-b must be rejected.
            replay_rejected = False
            try:
                with ws_connect(ws_url_b, open_timeout=5.0) as ws_dup:
                    ws_dup.recv(timeout=2.0)
            except Exception:
                replay_rejected = True
            assert replay_rejected, "replayed terminal ticket was not rejected"

            # Writable WS disconnect auto-syncs scripts/pty_check.py to PG workspace (readable from node-b)
            # while root_scratch.txt is NOT auto-pulled.
            def _assert_auto_synced() -> dict[str, Any]:
                st_r, r_body = _request_json(
                    client,
                    node_b_url,
                    f"/api/agent/bots/{gov_bot_id}/workspace/file?path=scripts/pty_check.py",
                    timeout=15.0,
                )
                assert st_r == 200 and (r_body.get("file") or {}).get("content") == "from_pty = 42\n", (
                    f"waiting for auto-sync on node-b: {st_r} {r_body}"
                )
                return r_body

            _poll_until("node-b sees auto-synced scripts/pty_check.py", 12.0, _assert_auto_synced)
            st_scratch_before, _ = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{gov_bot_id}/workspace/file?path=drafts/root_scratch.txt",
                timeout=15.0,
            )
            assert st_scratch_before == 404, (
                f"root_scratch.txt must not be auto-pulled on WS close, got {st_scratch_before}"
            )

            # Manual pull picks up drafts/root_scratch.txt and leaves scripts/pty_check.py unchanged.
            st_pull, pull_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/sandbox/workspace/pull",
                method="POST",
                payload={"read_only": False},
                timeout=30.0,
            )
            assert st_pull == 200, f"node-a workspace/pull failed: {st_pull} {pull_body}"
            assert "drafts/root_scratch.txt" in (pull_body.get("synced_files") or []), (
                f"expected drafts/root_scratch.txt synced by manual pull: {pull_body}"
            )
            assert int(pull_body.get("unchanged_count") or 0) >= 1, (
                f"expected scripts/pty_check.py counted unchanged: {pull_body}"
            )
            assert pull_body.get("snapshot_id"), f"expected snapshot_id after manual pull: {pull_body}"

            st_stat_after, stat_after_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/sandbox/workspace/status",
                timeout=15.0,
            )
            assert st_stat_after == 200 and int(stat_after_body.get("unsynced_count") or 0) == 0, (
                f"expected 0 unsynced files after manual pull: {st_stat_after} {stat_after_body}"
            )

            # Cross-node read-only PTY rejects binary input with code="read_only" and allows ping -> pong.
            st_t_ro, t_ro_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/sandbox/terminal/ticket",
                method="POST",
                payload={"sync_workspace": False, "read_only": True},
                timeout=20.0,
            )
            assert st_t_ro == 200 and t_ro_body.get("read_only") is True, (
                f"node-a read-only ticket failed: {st_t_ro} {t_ro_body}"
            )
            ws_ro_url_b = (
                f"{ws_base_b}/api/agent/bots/{gov_bot_id}/sandbox/terminal/ws"
                f"?ticket={t_ro_body['ticket']}&rows=24&cols=80"
            )
            with ws_connect(ws_ro_url_b, open_timeout=15.0) as ws_ro:
                ro_ready = json.loads(ws_ro.recv(timeout=10.0))
                assert ro_ready.get("read_only") is True, f"expected read_only ready frame: {ro_ready}"
                ws_ro.send(b"echo BLOCKED\n")
                ro_err = None
                ro_deadline = time.monotonic() + 8.0
                while time.monotonic() < ro_deadline:
                    msg = ws_ro.recv(timeout=2.0)
                    if isinstance(msg, str):
                        parsed = json.loads(msg)
                        if parsed.get("type") == "error":
                            ro_err = parsed
                            break
                assert ro_err is not None and ro_err.get("code") == "read_only", (
                    f"expected read_only error frame: {ro_err}"
                )
                ws_ro.send(json.dumps({"type": "ping"}))
                ro_pong = None
                pong_deadline = time.monotonic() + 8.0
                while time.monotonic() < pong_deadline:
                    msg = ws_ro.recv(timeout=2.0)
                    if isinstance(msg, str):
                        parsed = json.loads(msg)
                        if parsed.get("type") == "pong":
                            ro_pong = parsed
                            break
                assert ro_pong is not None, "expected pong on read-only PTY"

            # Live API key scope isolation checks for sandbox routes (roles=["admin"] isolates
            # pure scope enforcement from private bot ownership checks).
            st_k1, k1_body = _request_json(
                client,
                node_a_url,
                "/api/auth/api-keys",
                method="POST",
                payload={
                    "name": f"sb-read-{uuid.uuid4().hex[:6]}",
                    "scopes": ["bots:read"],
                    "roles": ["admin"],
                    "rate_limit_rpm": 20,
                },
            )
            assert st_k1 == 200 and k1_body.get("api_key"), f"create bots:read key failed: {st_k1} {k1_body}"
            k1_hdr = {"X-API-Key": str(k1_body["api_key"])}
            k1_id = str((k1_body.get("key") or {}).get("key_id") or "")

            st_k2, k2_body = _request_json(
                client,
                node_a_url,
                "/api/auth/api-keys",
                method="POST",
                payload={
                    "name": f"sb-chat-{uuid.uuid4().hex[:6]}",
                    "scopes": ["chat"],
                    "roles": ["admin"],
                    "rate_limit_rpm": 20,
                },
            )
            assert st_k2 == 200 and k2_body.get("api_key"), f"create chat key failed: {st_k2} {k2_body}"
            k2_hdr = {"X-API-Key": str(k2_body["api_key"])}
            k2_id = str((k2_body.get("key") or {}).get("key_id") or "")
            try:
                st_br_ticket, br_ticket_body = _request_json(
                    client,
                    node_b_url,
                    f"/api/agent/bots/{gov_bot_id}/sandbox/terminal/ticket",
                    method="POST",
                    payload={"sync_workspace": False},
                    headers=k1_hdr,
                )
                assert st_br_ticket == 403 and br_ticket_body.get("required_scope") == "chat", (
                    f"expected 403 chat scope for bots:read on terminal/ticket, got {st_br_ticket} {br_ticket_body}"
                )
                st_br_sys, br_sys_body = _request_json(
                    client, node_b_url, "/api/agent/sandbox/status", headers=k1_hdr
                )
                assert st_br_sys == 403 and br_sys_body.get("required_scope") == "admin:system", (
                    f"expected 403 admin:system scope for bots:read on sandbox/status, got {st_br_sys} {br_sys_body}"
                )
                st_chat_stat, chat_stat_body = _request_json(
                    client,
                    node_b_url,
                    f"/api/agent/bots/{gov_bot_id}/sandbox/workspace/status",
                    headers=k2_hdr,
                )
                assert st_chat_stat == 200, (
                    f"expected 200 for chat on workspace/status, got {st_chat_stat} {chat_stat_body}"
                )
                st_chat_sys, chat_sys_body = _request_json(
                    client, node_b_url, "/api/agent/sandbox/status", headers=k2_hdr
                )
                assert st_chat_sys == 403 and chat_sys_body.get("required_scope") == "admin:system", (
                    f"expected 403 admin:system scope for chat on sandbox/status, got {st_chat_sys} {chat_sys_body}"
                )
            finally:
                with suppress(Exception):
                    _request_json(client, node_a_url, f"/api/auth/api-keys/{k1_id}", method="DELETE")
                with suppress(Exception):
                    _request_json(client, node_a_url, f"/api/auth/api-keys/{k2_id}", method="DELETE")

            # Reset via node-b so no leftover container remains.
            st_rst, _ = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{gov_bot_id}/sandbox/terminal/reset",
                method="POST",
                timeout=20.0,
            )
            assert st_rst == 200, f"node-b terminal reset failed: {st_rst}"

            checks["cross_node_pty_terminal_and_workspace_sync"] = True
            details["cross_node_pty_terminal_and_workspace_sync"] = {
                "container_name": container_name_seen,
                "replay_rejected": replay_rejected,
                "auto_synced": ["scripts/pty_check.py"],
                "root_scratch_excluded_from_auto_sync": True,
                "manual_pull_synced": pull_body.get("synced_files"),
                "manual_pull_unchanged_count": pull_body.get("unchanged_count"),
                "read_only_enforced": True,
                "api_key_scopes_verified": True,
                "snapshot_id": pull_body.get("snapshot_id"),
            }

            # Check 11: Cross-node local browser persistent pause state & recommended extension version.
            from core.agent.browser.local_hub import RECOMMENDED_EXTENSION_VERSION

            st_lb_me, lb_me_body = _request_json(client, node_a_url, "/api/agent/me/local-browser")
            assert st_lb_me == 200 and lb_me_body.get("recommended_extension_version") == RECOMMENDED_EXTENSION_VERSION, (
                f"unexpected me/local-browser response: {st_lb_me} {lb_me_body}"
            )
            st_pause_a, pause_a_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/local-browser/action",
                method="POST",
                payload={"action": "pause"},
            )
            assert st_pause_a == 200 and pause_a_body.get("paused") is True, (
                f"node-a pause failed: {st_pause_a} {pause_a_body}"
            )
            st_status_b, status_b_body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{gov_bot_id}/local-browser/status",
            )
            assert st_status_b == 200 and status_b_body.get("paused") is True, (
                f"node-b did not observe persistent pause: {st_status_b} {status_b_body}"
            )
            st_resume_b, resume_b_body = _request_json(
                client,
                node_b_url,
                f"/api/agent/bots/{gov_bot_id}/local-browser/action",
                method="POST",
                payload={"action": "resume"},
            )
            assert st_resume_b == 200 and resume_b_body.get("paused") is False, (
                f"node-b resume failed: {st_resume_b} {resume_b_body}"
            )
            st_status_a, status_a_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{gov_bot_id}/local-browser/status",
            )
            assert st_status_a == 200 and status_a_body.get("paused") is False, (
                f"node-a did not observe cleared pause: {st_status_a} {status_a_body}"
            )
            checks["cross_node_local_browser_pause_and_version"] = True
            details["cross_node_local_browser_pause_and_version"] = {
                "recommended_extension_version": lb_me_body.get("recommended_extension_version"),
                "node_b_observed_pause": True,
                "node_a_observed_resume": True,
            }

            # Check 12: Cross-node Coding sandbox (dual-template, /work/repo isolation,
            # diff & patch export, and PG /work/repo snapshot restore).
            from core.agent.sandbox.repo_snapshot import CodingRepoSnapshotStore
            from core.agent.sandbox.templates import resolve_sandbox_config_for_template

            for node_label, node_url in (("node_a", node_a_url), ("node_b", node_b_url)):
                st_sb, sb_body = _request_json(client, node_url, "/api/agent/sandbox/status", timeout=10.0)
                assert st_sb == 200, f"{node_label} sandbox/status failed: {st_sb} {sb_body}"
                csb = sb_body.get("coding_sandbox") or {}
                assert csb.get("image") == coding_image, f"{node_label} coding image mismatch: {csb}"
                assert csb.get("runtime_policy_ok") is True, f"{node_label} coding policy failed: {csb}"

            st_cap_get, cap_get = _request_json(client, node_a_url, "/api/agent/capabilities", timeout=10.0)
            assert st_cap_get == 200, f"GET /capabilities failed: {st_cap_get} {cap_get}"
            cur_enabled = list(cap_get.get("enabled_ids") or [])
            if "sandbox_coding" not in cur_enabled:
                cur_enabled.append("sandbox_coding")
            cur_disabled = [cid for cid in (cap_get.get("disabled_ids") or []) if cid != "sandbox_coding"]
            st_cap_put, cap_put = _request_json(
                client,
                node_a_url,
                "/api/agent/capabilities",
                method="PUT",
                payload={
                    "expected_version": int(cap_get.get("version") or 0),
                    "catalog_version": str(cap_get.get("catalog_version") or ""),
                    "disabled_ids": cur_disabled,
                    "enabled_ids": cur_enabled,
                },
                timeout=10.0,
            )
            assert st_cap_put == 200, f"PUT /capabilities enable sandbox_coding failed: {st_cap_put} {cap_put}"

            coding_bot_id = f"pg_coding_{uuid.uuid4().hex[:10]}"
            st_cb, cb_body = _request_json(
                client,
                node_a_url,
                "/api/agent/bots",
                method="POST",
                payload={
                    "id": coding_bot_id,
                    "name": "PG Coding 验收助手",
                    "avatar": "💻",
                    "description": "PG coding sandbox acceptance bot",
                    "base_prompt": "coding sandbox test",
                    "suggested_prompts": ["check repo"],
                    "service_scope": "all",
                    "capabilities": {"sandbox_coding": True, "sandbox_template": "coding"},
                },
            )
            assert st_cb == 200, f"create coding bot failed: {st_cb} {cb_body}"

            st_t12, t12_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{coding_bot_id}/sandbox/terminal/ticket",
                method="POST",
                payload={"sync_workspace": True, "read_only": False},
                timeout=30.0,
            )
            assert st_t12 == 200 and t12_body.get("ticket"), f"coding terminal ticket failed: {st_t12} {t12_body}"
            ws_url_c = (
                f"{ws_base_b}/api/agent/bots/{coding_bot_id}/sandbox/terminal/ws"
                f"?ticket={t12_body['ticket']}&rows=24&cols=100"
            )
            coding_out = bytearray()
            with ws_connect(ws_url_c, open_timeout=25.0) as ws_coding:
                c_ready = json.loads(ws_coding.recv(timeout=15.0))
                assert c_ready.get("type") == "ready", f"unexpected coding ready frame: {c_ready}"
                c_cmd = (
                    "mkdir -p /work/repo /work/notes && "
                    "printf 'coding note ok\\n' > /work/notes/coding_note.md && "
                    "cd /work/repo && "
                    "git init -b main && "
                    "git config user.email 'accept@nova.local' && "
                    "git config user.name 'NovaAccept' && "
                    "printf 'v1\\n' > app.py && "
                    "git add app.py && git commit -m 'init' && "
                    "printf 'v2\\n' >> app.py && "
                    "python3 -c \"import socket; s=socket.socket(); s.settimeout(1); "
                    "print('NET_BLOCKED' if s.connect_ex(('1.1.1.1', 443))!=0 else 'NET_OPEN')\" && "
                    "printf 'CODING_META:%s|%s|%s|%s\\n' \"$(id -u)\" \"$(node -v)\" \"$(git --version | awk '{print $3}')\" \"$(rg --version | head -n1 | awk '{print $2}')\"\n"
                )
                ws_coding.send(c_cmd.encode("utf-8"))
                c_deadline = time.monotonic() + 25.0
                while time.monotonic() < c_deadline and b"CODING_META:65534|" not in coding_out:
                    try:
                        chunk = ws_coding.recv(timeout=1.0)
                    except TimeoutError:
                        continue
                    if isinstance(chunk, (bytes, bytearray)):
                        coding_out.extend(chunk)
                    elif isinstance(chunk, str):
                        coding_out.extend(chunk.encode("utf-8", errors="replace"))
                # Wait briefly for trailing newline after CODING_META:65534| marker
                end_deadline = time.monotonic() + 1.0
                while time.monotonic() < end_deadline and b"\n" not in coding_out.split(b"CODING_META:65534|")[-1]:
                    try:
                        chunk = ws_coding.recv(timeout=0.3)
                    except TimeoutError:
                        break
                    if isinstance(chunk, (bytes, bytearray)):
                        coding_out.extend(chunk)
                    elif isinstance(chunk, str):
                        coding_out.extend(chunk.encode("utf-8", errors="replace"))

            coding_text = coding_out.decode("utf-8", errors="replace")
            assert "NET_BLOCKED" in coding_text, f"coding container was not air-gapped by default: {coding_text[-500:]}"
            assert "CODING_META:65534|" in coding_text, f"unexpected coding uid/meta: {coding_text[-500:]}"
            meta_line = next(
                (ln.strip() for ln in coding_text.splitlines() if "CODING_META:65534|" in ln),
                "",
            )

            # Auto-sync pulls notes/coding_note.md while /work/repo stays strictly excluded.
            def _assert_coding_note_synced() -> dict[str, Any]:
                st_cn, cn_body = _request_json(
                    client,
                    node_b_url,
                    f"/api/agent/bots/{coding_bot_id}/workspace/file?path=notes/coding_note.md",
                    timeout=15.0,
                )
                assert st_cn == 200 and (cn_body.get("file") or {}).get("content") == "coding note ok\n", (
                    f"waiting for coding_note.md auto-sync: {st_cn} {cn_body}"
                )
                return cn_body

            _poll_until("node-b sees auto-synced notes/coding_note.md", 12.0, _assert_coding_note_synced)
            st_c_stat, c_stat = _request_json(
                client, node_a_url, f"/api/agent/bots/{coding_bot_id}/sandbox/workspace/status", timeout=15.0
            )
            assert st_c_stat == 200
            all_ws_lists = (
                list(c_stat.get("unsynced_files") or [])
                + list(c_stat.get("auto_sync_files") or [])
                + list(c_stat.get("manual_only_files") or [])
            )
            assert not any(p.startswith("repo/") for p in all_ws_lists), (
                f"/work/repo leaked into workspace status: {c_stat}"
            )

            # Non-blocking coding diff via node-b & patch export via node-a.
            st_diff, diff_body = _request_json(
                client, node_b_url, f"/api/agent/bots/{coding_bot_id}/sandbox/coding/diff", timeout=20.0
            )
            assert st_diff == 200 and diff_body.get("container_active") is True, f"coding/diff failed: {st_diff} {diff_body}"
            assert diff_body.get("is_git_repo") is True and diff_body.get("clean") is False, f"unexpected diff: {diff_body}"
            assert "app.py" in (diff_body.get("modified") or []), f"app.py missing from modified: {diff_body}"
            assert "+v2" in str(diff_body.get("diff") or ""), f"diff missing +v2: {diff_body}"

            st_patch, patch_body = _request_json(
                client,
                node_a_url,
                f"/api/agent/bots/{coding_bot_id}/sandbox/coding/export-patch",
                method="POST",
                payload={"patch_name": "coding_accept.patch", "include_untracked": True},
                timeout=20.0,
            )
            assert st_patch == 200 and patch_body.get("filename") == "coding_accept.patch", (
                f"export-patch failed: {st_patch} {patch_body}"
            )
            assert "+v2" in str(patch_body.get("patch_text") or ""), f"patch missing +v2: {patch_body}"

            # Real PG CodingRepoSnapshotStore capture -> container reset -> restore -> verify .git & dirty file.
            from dataclasses import replace as _dc_replace

            coding_session_key = str(t12_body.get("session_key") or f"{coding_bot_id}:")
            coding_owner_subject = coding_session_key.split(":", 1)[1] if ":" in coding_session_key else ""
            coding_exec_cfg = _dc_replace(
                resolve_sandbox_config_for_template(sandbox_cfg, "coding"),
                image=coding_image,
            )
            repo_store = CodingRepoSnapshotStore(pg_url)
            ex_c1 = RemoteSandboxExecutor(
                config=coding_exec_cfg,
                session_key=coding_session_key,
                persistent_session=True,
                registry_store=registry_store,
                timeout_seconds=30.0,
            )
            try:
                snap_saved = repo_store.capture_from_executor(
                    ex_c1,
                    bot_id=coding_bot_id,
                    owner_subject=coding_owner_subject,
                    kind="manual",
                    label="pg-accept-v2",
                )
                assert snap_saved is not None and snap_saved.get("snapshot_id"), "PG repo snapshot capture failed"
                ex_c1.detach_remote()
            finally:
                with suppress(Exception):
                    if not ex_c1._closed:
                        ex_c1.detach_remote()

            st_c_rst, _ = _request_json(
                client, node_b_url, f"/api/agent/bots/{coding_bot_id}/sandbox/terminal/reset", method="POST", timeout=20.0
            )
            assert st_c_rst == 200, f"coding reset before restore failed: {st_c_rst}"

            repo_store.set_pending_restore(
                coding_bot_id,
                str(snap_saved["snapshot_id"]),
                owner_subject=coding_owner_subject,
            )
            ex_c2 = RemoteSandboxExecutor(
                config=coding_exec_cfg,
                session_key=coding_session_key,
                persistent_session=True,
                registry_store=registry_store,
                timeout_seconds=30.0,
            )
            try:
                restored_info = repo_store.restore_pending_to_executor(
                    ex_c2,
                    bot_id=coding_bot_id,
                    owner_subject=coding_owner_subject,
                )
                assert restored_info is not None and restored_info.get("ok") is True, (
                    f"PG repo snapshot restore failed: {restored_info}"
                )
                verify_out = ex_c2(
                    "import subprocess\n"
                    "content = open('/work/repo/app.py', 'r', encoding='utf-8').read()\n"
                    "msg = subprocess.check_output(['git', '-C', '/work/repo', 'log', '-1', '--pretty=%s'], text=True).strip()\n"
                    "(content, msg)\n"
                )
                assert list(verify_out.output or []) == ["v1\nv2\n", "init"], f"restored repo mismatch: {verify_out!r}"
            finally:
                with suppress(Exception):
                    ex_c2.close()
            with suppress(Exception):
                _request_json(
                    client, node_b_url, f"/api/agent/bots/{coding_bot_id}/sandbox/terminal/reset", method="POST", timeout=20.0
                )

            checks["cross_node_coding_sandbox_repo_snapshot_and_diff"] = True
            details["cross_node_coding_sandbox_repo_snapshot_and_diff"] = {
                "coding_image": coding_image,
                "meta": meta_line,
                "default_network_blocked": True,
                "repo_excluded_from_workspace_sync": True,
                "notes_auto_synced": True,
                "diff_modified": diff_body.get("modified"),
                "patch_filename": patch_body.get("filename"),
                "snapshot_id": snap_saved["snapshot_id"],
                "snapshot_restored_git_head": "init",
            }

            # Check 13: Real PG16 Stage 3D (tenant quota, usage ledger, persistent read-only lock)
            # & Stage 3E (published multi-endpoint /mcp/{slug} with API key allowlist).
            from core.agent.tenant_governance import record_tenant_token_usage

            ak_allow_id = ""
            ak_deny_id = ""
            ep_slug = "pg-ops"
            try:
                # 3D: Tenant quota sync & PG ledger aggregation.
                st_tq_put, tq_put = _request_json(
                    client,
                    node_a_url,
                    "/api/auth/tenant-quota",
                    method="PUT",
                    payload={
                        "enabled": True,
                        "force_read_only": False,
                        "max_concurrent_runs": 5,
                        "max_concurrent_sandboxes": 2,
                        "daily_token_limit": 500000,
                        "daily_cost_limit_usd": 10.0,
                    },
                )
                assert st_tq_put == 200 and (tq_put.get("policy") or {}).get("enabled") is True, (
                    f"node-a PUT /tenant-quota failed: {st_tq_put} {tq_put}"
                )
                st_tq_get, tq_get = _request_json(client, node_b_url, "/api/auth/tenant-quota")
                assert st_tq_get == 200 and (tq_get.get("policy") or {}).get("daily_token_limit") == 500000, (
                    f"node-b GET /tenant-quota mismatch: {st_tq_get} {tq_get}"
                )
                assert isinstance(tq_get.get("live"), dict), f"missing live usage dict: {tq_get}"

                record_tenant_token_usage(
                    db_path=pg_url,
                    issuer="",
                    tenant_id="",
                    owner_subject="local",
                    bot_id=gov_bot_id,
                    run_id="pg_run_3d",
                    model_name="gpt-4o",
                    input_tokens=100_000,
                    cached_input_tokens=60_000,
                    output_tokens=20_000,
                )
                st_ua, ua_body = _request_json(client, node_b_url, "/api/auth/usage-analytics?days=7")
                assert st_ua == 200, f"node-b GET /usage-analytics failed: {st_ua} {ua_body}"
                ua_sum = ua_body.get("summary") or {}
                assert int(ua_sum.get("total_tokens") or 0) >= 120_000, f"unexpected total_tokens: {ua_sum}"
                assert float(ua_sum.get("cache_hit_ratio") or 0.0) >= 0.59, f"unexpected cache_hit_ratio: {ua_sum}"
                assert float(ua_sum.get("estimated_cache_savings_usd") or 0.0) > 0, f"missing cache savings: {ua_sum}"
                assert any(r.get("key") == "gpt-4o" for r in (ua_body.get("by_model") or [])), f"by_model missing gpt-4o: {ua_body}"
                assert any(r.get("key") == gov_bot_id for r in (ua_body.get("by_bot") or [])), f"by_bot missing {gov_bot_id}: {ua_body}"
                assert any(r.get("key") == "local" for r in (ua_body.get("by_user") or [])), f"by_user missing local: {ua_body}"

                # 3D: Persistent session read-only lock across nodes.
                st_ro_on, ro_on = _request_json(
                    client,
                    node_a_url,
                    f"/api/agent/bots/{gov_bot_id}/read-only-lock",
                    method="PUT",
                    payload={"locked": True, "reason": "pg-accept-lock"},
                )
                assert st_ro_on == 200 and ro_on.get("effective_read_only") is True, (
                    f"node-a enable read-only-lock failed: {st_ro_on} {ro_on}"
                )
                st_ro_b, ro_b = _request_json(
                    client, node_b_url, f"/api/agent/bots/{gov_bot_id}/read-only-lock"
                )
                assert st_ro_b == 200 and ro_b.get("effective_read_only") is True and ro_b.get("source") == "session_lock", (
                    f"node-b did not observe session_lock: {st_ro_b} {ro_b}"
                )
                st_push_blk, push_blk = _request_json(
                    client,
                    node_b_url,
                    f"/api/agent/bots/{gov_bot_id}/sandbox/workspace/push",
                    method="POST",
                    payload={},
                )
                assert st_push_blk == 403, f"expected 403 push under read-only-lock, got {st_push_blk} {push_blk}"
                st_tk_ro, tk_ro = _request_json(
                    client,
                    node_b_url,
                    f"/api/agent/bots/{gov_bot_id}/sandbox/terminal/ticket",
                    method="POST",
                    payload={"read_only": False, "sync_workspace": False},
                    timeout=30.0,
                )
                assert st_tk_ro == 200 and tk_ro.get("read_only") is True and tk_ro.get("forced_read_only") is True, (
                    f"terminal ticket bypassed read-only-lock: {st_tk_ro} {tk_ro}"
                )
                st_ro_off, ro_off = _request_json(
                    client,
                    node_a_url,
                    f"/api/agent/bots/{gov_bot_id}/read-only-lock",
                    method="PUT",
                    payload={"locked": False},
                )
                assert st_ro_off == 200 and ro_off.get("effective_read_only") is False, (
                    f"node-a unlock read-only-lock failed: {st_ro_off} {ro_off}"
                )
                st_ro_b2, ro_b2 = _request_json(
                    client, node_b_url, f"/api/agent/bots/{gov_bot_id}/read-only-lock"
                )
                assert st_ro_b2 == 200 and ro_b2.get("effective_read_only") is False, (
                    f"node-b did not observe unlock: {st_ro_b2} {ro_b2}"
                )

                # 3E: Published /mcp/{slug} multi-endpoint routing with API key allowlist across nodes.
                st_ka, ka_body = _request_json(
                    client,
                    node_a_url,
                    "/api/auth/api-keys",
                    method="POST",
                    payload={"name": f"pg-mcp-allow-{uuid.uuid4().hex[:6]}", "scopes": ["mcp:use"]},
                )
                assert st_ka == 200 and ka_body.get("api_key"), f"create allow mcp key failed: {st_ka} {ka_body}"
                raw_ka = str(ka_body["api_key"])
                ak_allow_id = str((ka_body.get("key") or {}).get("key_id") or "")

                st_kd, kd_body = _request_json(
                    client,
                    node_a_url,
                    "/api/auth/api-keys",
                    method="POST",
                    payload={"name": f"pg-mcp-deny-{uuid.uuid4().hex[:6]}", "scopes": ["mcp:use"]},
                )
                assert st_kd == 200 and kd_body.get("api_key"), f"create deny mcp key failed: {st_kd} {kd_body}"
                raw_kd = str(kd_body["api_key"])
                ak_deny_id = str((kd_body.get("key") or {}).get("key_id") or "")

                st_ep_c, ep_c = _request_json(
                    client,
                    node_a_url,
                    "/api/mcp-server/endpoints",
                    method="POST",
                    payload={
                        "slug": ep_slug,
                        "name": "PG Ops Readonly",
                        "enabled": True,
                        "policy": {"enabled": True, "mode": "readonly"},
                        "require_api_key": True,
                        "allowed_api_key_ids": [ak_allow_id],
                    },
                )
                assert st_ep_c == 200, f"create /mcp/{ep_slug} failed: {st_ep_c} {ep_c}"

                st_ep_l, ep_l = _request_json(client, node_b_url, "/api/mcp-server/endpoints")
                assert st_ep_l == 200 and any(
                    e.get("slug") == ep_slug and e.get("url") == f"/mcp/{ep_slug}"
                    for e in (ep_l.get("endpoints") or [])
                ), f"node-b did not see /mcp/{ep_slug}: {st_ep_l} {ep_l}"

                mcp_init_body = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "pg-accept", "version": "1.0.0"},
                    },
                }
                base_mcp_headers = {
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }
                r_sess = client.post(f"{node_b_url}/mcp/{ep_slug}", json=mcp_init_body, headers=base_mcp_headers, timeout=15.0)
                assert r_sess.status_code == 403, f"expected 403 for session caller on /mcp/{ep_slug}, got {r_sess.status_code} {r_sess.text[:200]}"
                r_deny = client.post(
                    f"{node_b_url}/mcp/{ep_slug}",
                    json=mcp_init_body,
                    headers={**base_mcp_headers, "X-API-Key": raw_kd},
                    timeout=15.0,
                )
                assert r_deny.status_code == 403, f"expected 403 for denied key on /mcp/{ep_slug}, got {r_deny.status_code} {r_deny.text[:200]}"
                r_allow = client.post(
                    f"{node_b_url}/mcp/{ep_slug}",
                    json=mcp_init_body,
                    headers={**base_mcp_headers, "X-API-Key": raw_ka},
                    timeout=15.0,
                )
                assert r_allow.status_code == 200 and "serverInfo" in r_allow.text, (
                    f"expected 200 serverInfo for allowed key on /mcp/{ep_slug}, got {r_allow.status_code} {r_allow.text[:300]}"
                )

                st_ep_del, ep_del = _request_json(
                    client, node_a_url, f"/api/mcp-server/endpoints/{ep_slug}", method="DELETE"
                )
                assert st_ep_del == 200, f"delete /mcp/{ep_slug} failed: {st_ep_del} {ep_del}"
                r_gone = client.post(
                    f"{node_b_url}/mcp/{ep_slug}",
                    json=mcp_init_body,
                    headers={**base_mcp_headers, "X-API-Key": raw_ka},
                    timeout=15.0,
                )
                assert r_gone.status_code == 404, f"expected 404 after deleting /mcp/{ep_slug}, got {r_gone.status_code}"

                checks["cross_node_tenant_quota_readonly_lock_and_mcp_endpoints"] = True
                details["cross_node_tenant_quota_readonly_lock_and_mcp_endpoints"] = {
                    "usage_total_tokens": ua_sum.get("total_tokens"),
                    "usage_cache_hit_ratio": ua_sum.get("cache_hit_ratio"),
                    "read_only_lock_push_status": st_push_blk,
                    "read_only_ticket_forced": tk_ro.get("forced_read_only"),
                    "mcp_endpoint_slug": ep_slug,
                    "mcp_session_status": r_sess.status_code,
                    "mcp_denied_key_status": r_deny.status_code,
                    "mcp_allowed_key_status": r_allow.status_code,
                    "mcp_deleted_status": r_gone.status_code,
                }
            finally:
                with suppress(Exception):
                    _request_json(
                        client,
                        node_a_url,
                        "/api/auth/tenant-quota",
                        method="PUT",
                        payload={"enabled": False, "force_read_only": False},
                    )
                with suppress(Exception):
                    _request_json(
                        client,
                        node_a_url,
                        f"/api/agent/bots/{gov_bot_id}/read-only-lock",
                        method="PUT",
                        payload={"locked": False},
                    )
                with suppress(Exception):
                    _request_json(client, node_a_url, f"/api/mcp-server/endpoints/{ep_slug}", method="DELETE")
                for kid in (ak_allow_id, ak_deny_id):
                    if kid:
                        with suppress(Exception):
                            _request_json(client, node_a_url, f"/api/auth/api-keys/{kid}", method="DELETE")

            # Check 7: Gateway shutdown auto-deregistration.
            _terminate_process(gw2_proc, timeout=10.0)
            gw2_proc = None

            def _assert_only_gw1() -> dict[str, Any]:
                st, b = _request_json(client, node_a_url, "/api/agent/sandbox/status", timeout=10.0)
                assert st == 200, f"sandbox/status returned {st}: {b}"
                health = b.get("health") or {}
                gws = health.get("gateways") or []
                assert health.get("gateway_count") == 1, f"expected 1 gateway, got {health}"
                assert len(gws) == 1 and gws[0].get("gateway_id") == "gw-1" and gws[0].get("reachable") is True, (
                    f"unexpected gateways={gws}"
                )
                return {"remaining_gateway": gws[0].get("gateway_id")}

            dereg = _poll_until("node-a sees gw-2 deregistered", 10.0, _assert_only_gw1)
            checks["gateway_shutdown_deregistration"] = True
            details["gateway_shutdown_deregistration"] = dereg

        expected_checks = 12 if skip_browser else 13
        return {
            "ok": all(checks.values()) and len(checks) == expected_checks,
            "work_dir": str(work_dir),
            "pg_container": pg_container or None,
            "ports": {
                "pg": pg_port or None,
                "gw_1": gw1_port,
                "gw_2": gw2_port,
                "node_a": node_a_port,
                "node_b": node_b_port,
            },
            "checks": checks,
            "details": details,
        }
    except BaseException:
        failed = True
        raise
    finally:
        if not (failed and keep_on_error):
            for label, proc in (("node-a", node_a_proc), ("node-b", node_b_proc), ("gw-1", gw1_proc), ("gw-2", gw2_proc)):
                if proc is None:
                    continue
                out, err = _terminate_process(proc)
                if failed and (err or out):
                    print(f"=== {label} stderr ===\n{err[-3000:]}\n=== {label} stdout ===\n{out[-1000:]}", file=sys.stderr, flush=True)
            with suppress(Exception):
                close_postgres_pools()
            if pg_container:
                _stop_postgres_container(pg_container)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-image", default="postgres:16-alpine")
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--sandbox-image", default="nova-studio-sandbox:latest")
    parser.add_argument("--coding-image", default="nova-studio-sandbox-coding:latest")
    parser.add_argument("--browser-image", default="nova-studio-browser:latest")
    parser.add_argument("--skip-browser", action="store_true")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--keep-on-error", action="store_true")
    args = parser.parse_args()
    if args.timeout <= 0:
        raise SystemExit("--timeout 必须大于 0")
    if args.keep_on_error:
        work_dir = Path(tempfile.mkdtemp(prefix="tim-pg-multinode-"))
        result = _run_acceptance(
            work_dir,
            pg_image=args.pg_image,
            database_url=args.database_url,
            sandbox_image=args.sandbox_image,
            coding_image=args.coding_image,
            browser_image=args.browser_image,
            skip_browser=args.skip_browser,
            timeout=args.timeout,
            keep_on_error=True,
        )
        shutil.rmtree(work_dir, ignore_errors=True)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
        return 0
    with tempfile.TemporaryDirectory(prefix="tim-pg-multinode-") as tmp_path:
        result = _run_acceptance(
            Path(tmp_path),
            pg_image=args.pg_image,
            database_url=args.database_url,
            sandbox_image=args.sandbox_image,
            coding_image=args.coding_image,
            browser_image=args.browser_image,
            skip_browser=args.skip_browser,
            timeout=args.timeout,
            keep_on_error=False,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
