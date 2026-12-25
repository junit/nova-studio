"""Unified container sandbox capability and isolation policy tests."""

from __future__ import annotations

import pytest

from core.agent.sandbox import (
    DockerSandboxExecutor,
    InterpreterError,
    SandboxConfig,
    SandboxUnavailableError,
    load_sandbox_config,
)
from core.agent.tools import _validate_skill_ast


def test_container_sandbox_allows_full_stdlib_and_data_stack():
    executor = DockerSandboxExecutor(timeout_seconds=15.0)
    executor.additional_functions["render_sample"] = lambda title: {"title": title, "ok": True}
    try:
        executor.send_tools({})
        result = executor(
            "import json, math, random, statistics, datetime, time, pandas as pd\n"
            "from collections import Counter, namedtuple\n"
            "dt = datetime.datetime.strptime('2026-12-22', '%Y-%m-%d')\n"
            "Point = namedtuple('Point', ['x', 'y'])\n"
            "sample = render_sample('report')\n"
            "print(math.sqrt(9), statistics.mean([2, 4]), dt.year, Point(3, 4).x)\n"
            "print(Counter(['a', 'a'])['a'], '中文'.encode('gbk').decode('gbk'))\n"
            "print(pd.Series([1, 2, 3]).sum(), json.loads(json.dumps(sample))['title'])"
        )
        assert result.logs.strip().splitlines() == [
            "3.0 3 2026 3",
            "2 中文",
            "6 report",
        ]
    finally:
        executor.close()


def test_container_sandbox_isolates_host_fs_env_and_network(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_STUDIO_POLICY_SENTINEL", "secret-token")
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("host-only", encoding="utf-8")

    executor = DockerSandboxExecutor(timeout_seconds=10.0)
    try:
        executor.send_tools({})
        result = executor(
            f"import os, socket\n"
            f"assert os.getuid() == 65534\n"
            f"assert 'NOVA_STUDIO_POLICY_SENTINEL' not in os.environ\n"
            f"try:\n"
            f"    open({str(secret_file)!r}, 'r').read()\n"
            f"    raise AssertionError('host file leaked')\n"
            f"except OSError:\n"
            f"    pass\n"
            f"try:\n"
            f"    socket.create_connection(('1.1.1.1', 53), timeout=1)\n"
            f"    raise AssertionError('network leaked')\n"
            f"except OSError:\n"
            f"    pass\n"
            f"'isolated-ok'"
        )
        assert result.output == "isolated-ok"
    finally:
        executor.close()


def test_validate_skill_ast_checks_syntax_without_crippling_python():
    # Full Python syntax (including match/case & format) is valid inside container sandbox.
    _validate_skill_ast("def execute(x):\n    match x:\n        case 1:\n            return f'{x}'\n        case _:\n            return 'other'\n")
    with pytest.raises(ValueError, match="不能为空"):
        _validate_skill_ast("   ")
    with pytest.raises(SyntaxError):
        _validate_skill_ast("def broken(:")


def test_legacy_executor_modes_fail_closed(monkeypatch):
    for mode in ("fork", "spawn", "nsjail", "local", "inprocess"):
        monkeypatch.setenv("NOVA_STUDIO_SANDBOX_BACKEND", mode)
        with pytest.raises(SandboxUnavailableError, match="已移除"):
            load_sandbox_config()


def test_docker_sandbox_rejects_missing_image():
    executor = DockerSandboxExecutor(
        config=SandboxConfig(backend="docker", image="nova-studio-sandbox-missing:never"),
        timeout_seconds=5.0,
    )
    try:
        with pytest.raises(SandboxUnavailableError, match="Dockerfile.sandbox"):
            executor.send_tools({})
    finally:
        executor.close()


def test_container_sandbox_surfaces_runtime_errors():
    executor = DockerSandboxExecutor(timeout_seconds=5.0)
    try:
        executor.send_tools({})
        with pytest.raises(InterpreterError, match="ZeroDivisionError"):
            executor("1 / 0")
    finally:
        executor.close()
