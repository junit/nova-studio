"""Real PostgreSQL + Docker two-node acceptance probe for Nova Studio.

Starts an isolated PostgreSQL 16 container (unless ``--database-url`` is given),
two independent ``nova_sandbox_gateway.py`` processes (``gw-1``, ``gw-2``), and
two stateless ``app:app`` Uvicorn processes (``node-a``, ``node-b``) with
separate local data/storage directories.  Verifies 7 end-to-end multi-node
contracts without touching the repository's ``data/`` or ``storage/``.
"""

from __future__ import annotations

import argparse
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
    return int(resp.status_code), parsed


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
            "NOVA_STUDIO_DATABASE_URL": pg_url,
            "NOVA_STUDIO_CONFIG_PATH": str(config_path),
            "NOVA_STUDIO_DATA_DIR": str(data_dir),
            "NOVA_STUDIO_STORAGE_DIR": str(storage_dir),
            "NOVA_STUDIO_RESULTS_DIR": str(results_dir),
            "NOVA_STUDIO_SANDBOX_BACKEND": "remote",
            "NOVA_STUDIO_SANDBOX_REMOTE_URL": "auto",
            "NOVA_STUDIO_SANDBOX_REMOTE_TOKEN": shared_token,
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


def _terminate_process(proc: subprocess.Popen[str] | None, *, timeout: float = 8.0) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=5.0)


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

        gw1_proc = _start_gateway("gw-1", gw1_port, pg_url, shared_token, sandbox_image)
        gw2_proc = _start_gateway("gw-2", gw2_port, pg_url, shared_token, sandbox_image)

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

            node_a_proc = _start_app_node(work_dir / "node_a", node_a_port, pg_url, shared_token)
            node_b_proc = _start_app_node(work_dir / "node_b", node_b_port, pg_url, shared_token)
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

        return {
            "ok": all(checks.values()) and len(checks) == 7,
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
            _terminate_process(node_a_proc)
            _terminate_process(node_b_proc)
            _terminate_process(gw1_proc)
            _terminate_process(gw2_proc)
            with suppress(Exception):
                close_postgres_pools()
            if pg_container:
                _stop_postgres_container(pg_container)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-image", default="postgres:16-alpine")
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--sandbox-image", default="nova-studio-sandbox:latest")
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
            timeout=args.timeout,
            keep_on_error=False,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
