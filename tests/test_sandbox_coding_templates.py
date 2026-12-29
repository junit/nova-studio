"""Tests for Stage 2 Batch 2A: dual analytics/coding sandbox templates, Dockerfile.sandbox.coding, and bg-job eviction protection."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from core.agent.models import BotCapabilities
from core.agent.sandbox import (
    DEFAULT_CODING_SANDBOX_IMAGE,
    DEFAULT_SANDBOX_IMAGE,
    PersistentSandboxPool,
    SandboxConfig,
    list_sandbox_templates_public,
    resolve_bot_sandbox_template,
    resolve_sandbox_config_for_template,
    sandbox_config_fingerprint,
)
from core.agent.sandbox.gateway import GatewaySessionRegistry, create_sandbox_gateway_app
from core.agent.sandbox.templates import (
    DEFAULT_CODING_NOFILE_LIMIT,
    DEFAULT_CODING_PIDS_LIMIT,
)
from core.agent.sandbox.docker_backend import build_docker_run_command
from core.agent.sandbox.remote_backend import _build_remote_ws_url


def test_template_config_resolution_and_fail_closed_gate(monkeypatch):
    base = SandboxConfig(backend="docker", image=DEFAULT_SANDBOX_IMAGE)

    analytics_cfg = resolve_sandbox_config_for_template(base, "analytics")
    assert analytics_cfg.template == "analytics"
    assert analytics_cfg.image == DEFAULT_SANDBOX_IMAGE
    assert analytics_cfg.allow_exec_in_work is False
    assert analytics_cfg.nofile_limit == 256
    assert analytics_cfg.pids_limit == 64

    coding_cfg = resolve_sandbox_config_for_template(base, "coding")
    assert coding_cfg.template == "coding"
    assert coding_cfg.image == DEFAULT_CODING_SANDBOX_IMAGE
    assert coding_cfg.allow_exec_in_work is True
    assert coding_cfg.nofile_limit == DEFAULT_CODING_NOFILE_LIMIT
    assert coding_cfg.pids_limit == DEFAULT_CODING_PIDS_LIMIT
    assert coding_cfg.memory_limit == "2g"
    assert coding_cfg.cpus == "2"
    assert coding_cfg.tmpfs_size == "512m"
    assert coding_cfg.work_tmpfs_size == "2g"
    assert coding_cfg.preimport_modules == ()

    # Env overrides apply only to coding template.
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_IMAGE", "custom-coding:v2")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_MEMORY", "4g")
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_CODING_NOFILE_LIMIT", "8192")
    coding_override = resolve_sandbox_config_for_template(base, "coding")
    assert coding_override.image == "custom-coding:v2"
    assert coding_override.memory_limit == "4g"
    assert coding_override.nofile_limit == 8192

    # Fail-closed bot/tenant resolution.
    snap_off = SimpleNamespace(enabled=lambda cap_id, kind: False)
    snap_on = SimpleNamespace(enabled=lambda cap_id, kind: cap_id == "sandbox_coding")
    bot_coding = SimpleNamespace(capabilities=BotCapabilities(sandbox_template="coding"))
    bot_denied = SimpleNamespace(capabilities=BotCapabilities(sandbox_template="coding", sandbox_coding=False))
    bot_analytics = SimpleNamespace(capabilities=BotCapabilities(sandbox_template="analytics"))

    assert resolve_bot_sandbox_template(bot_coding, snap_off) == "analytics"
    assert resolve_bot_sandbox_template(bot_analytics, snap_off, session_override="coding") == "analytics"
    assert resolve_bot_sandbox_template(bot_denied, snap_on) == "analytics"
    assert resolve_bot_sandbox_template(bot_denied, snap_on, session_override="coding") == "analytics"
    assert resolve_bot_sandbox_template(bot_coding, snap_on) == "coding"
    assert resolve_bot_sandbox_template(bot_analytics, snap_on, session_override="coding") == "coding"
    assert resolve_bot_sandbox_template(bot_coding, snap_on, session_override="analytics") == "analytics"

    # Remote WS URL carries template only for non-default templates.
    assert "template=" not in _build_remote_ws_url("ws://gw/v1/sandbox/sessions", session_key="s1", persistent_session=True, template="analytics")
    assert "template=coding" in _build_remote_ws_url("ws://gw/v1/sandbox/sessions", session_key="s1", persistent_session=True, template="coding")


def test_docker_run_command_preserves_analytics_hardening_and_enables_coding_exec():
    base = SandboxConfig(backend="docker", image=DEFAULT_SANDBOX_IMAGE)
    cmd_analytics = build_docker_run_command("docker", resolve_sandbox_config_for_template(base, "analytics"), "c-ana")
    assert "nova-studio.sandbox.template=analytics" in cmd_analytics
    assert "nofile=256:256" in cmd_analytics
    assert "/work:rw,noexec,nosuid,nodev,size=64m,mode=1777" in cmd_analytics
    assert "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777" in cmd_analytics
    for flag in ("--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534", "--network=none"):
        assert flag in cmd_analytics

    coding_cfg = resolve_sandbox_config_for_template(base, "coding")
    cmd_coding = build_docker_run_command("docker", coding_cfg, "c-cod")
    assert "nova-studio.sandbox.template=coding" in cmd_coding
    assert "nofile=4096:4096" in cmd_coding
    assert "--pids-limit=512" in cmd_coding
    assert "/work:rw,nosuid,nodev,size=2g,mode=1777" in cmd_coding
    assert "/tmp:rw,nosuid,nodev,size=512m,mode=1777" in cmd_coding
    assert "noexec" not in " ".join(cmd_coding)
    for flag in ("--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534", "--network=none"):
        assert flag in cmd_coding

    # Optional named volume mount replaces /work tmpfs cleanly.
    vol_cfg = SandboxConfig(backend="docker", template="coding", allow_exec_in_work=True, work_volume="nova-work-123")
    cmd_vol = build_docker_run_command("docker", vol_cfg, "c-vol")
    assert "-v" in cmd_vol and "nova-work-123:/work:rw" in cmd_vol


def test_local_pool_separates_template_fingerprints_and_protects_active_bg_jobs():
    base = SandboxConfig(backend="docker", image=DEFAULT_SANDBOX_IMAGE)
    fp_ana = sandbox_config_fingerprint(resolve_sandbox_config_for_template(base, "analytics"))
    fp_cod = sandbox_config_fingerprint(resolve_sandbox_config_for_template(base, "coding"))
    assert fp_ana != fp_cod

    now = [100.0]
    pool = PersistentSandboxPool(idle_ttl_seconds=60.0, max_sessions=1, clock=lambda: now[0])

    class _FakeExec:
        def __init__(self, tag: str) -> None:
            self.tag = tag
            self.closed = False
            self.bg_active = False

        def is_reusable(self) -> bool:
            return not self.closed

        def has_active_bg_jobs(self) -> bool:
            return self.bg_active

        def detach_for_pool(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    exec_1, _ = pool.acquire("sess1", fingerprint=fp_ana, factory=lambda: _FakeExec("ana"))
    exec_1.bg_active = True
    pool.release("sess1", exec_1, keep_alive=True)

    # Even past idle TTL, active bg job protects container from pruning & LRU eviction.
    now[0] += 300.0
    assert pool.prune_idle() == 0
    assert exec_1.closed is False

    # Acquiring a second session when max_sessions=1 must NOT evict the bg-pinned session.
    exec_2, managed_2 = pool.acquire("sess2", fingerprint=fp_cod, factory=lambda: _FakeExec("cod"))
    assert managed_2 is False
    assert exec_1.closed is False
    exec_2.close()

    # Once bg job completes, idle pruning reclaims it normally.
    exec_1.bg_active = False
    assert pool.prune_idle() == 1
    assert exec_1.closed is True

    # Template switch replaces the old idle container with a new one.
    exec_a, _ = pool.acquire("switch", fingerprint=fp_ana, factory=lambda: _FakeExec("ana"))
    pool.release("switch", exec_a, keep_alive=True)
    exec_c, _ = pool.acquire("switch", fingerprint=fp_cod, factory=lambda: _FakeExec("cod"))
    assert exec_a.closed is True
    assert exec_c.tag == "cod"
    pool.release("switch", exec_c, keep_alive=False)


def test_gateway_registry_bg_pin_template_switch_and_healthz_templates():
    async def _run():
        reg = GatewaySessionRegistry(idle_ttl_seconds=0.05)
        disposed: list[str] = []

        async def _disposer(name: str, _proc):
            disposed.append(name)

        fake_proc = SimpleNamespace(returncode=None)
        await reg.register_attached(
            "s1", "c-ana", fake_proc, b'{"kind":"ready"}', _disposer, attached=False, template="analytics"
        )
        await reg.set_active_bg_jobs("s1", 1)
        await asyncio.sleep(0.08)
        assert await reg.prune_idle() == 0
        assert await reg.evict_one_idle() is False
        assert "c-ana" not in disposed

        await reg.set_active_bg_jobs("s1", 0)
        await asyncio.sleep(0.08)
        assert await reg.prune_idle() == 1
        assert disposed == ["c-ana"]

        # Template mismatch disposes stale idle analytics container on attach.
        await reg.register_attached(
            "s2", "c-old-ana", fake_proc, b'{"kind":"ready"}', _disposer, attached=False, template="analytics"
        )
        attached, conflict = await reg.try_attach_existing("s2", expected_template="coding")
        assert attached is None and conflict is False
        assert "c-old-ana" in disposed

    asyncio.run(_run())

    app = create_sandbox_gateway_app(
        config=SandboxConfig(backend="docker", image=DEFAULT_SANDBOX_IMAGE, warm_pool_size=0),
        auth_token="tok",
    )
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        body = resp.json()
        tpl_ids = [t["id"] for t in body.get("templates") or []]
        assert tpl_ids == ["analytics", "coding"]
        assert len(list_sandbox_templates_public()) == 2


def test_coding_dockerfile_invariants():
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile.sandbox.coding"
    text = dockerfile.read_text(encoding="utf-8")
    assert "\nVOLUME " not in text and not text.startswith("VOLUME ")
    assert "USER 65534:65534" in text
    assert "ARG INSTALL_GO=false" in text
    for pkg in ("git", "pytest", "ruff", "duckdb", "node", "pnpm", "/uv"):
        assert pkg in text
