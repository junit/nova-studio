"""Hardened local/self-hosted Docker container sandbox backend."""

from __future__ import annotations

import logging
import queue
import shutil
import struct
import subprocess
import threading
import uuid
from contextlib import suppress
from typing import Any

from .container_runtime import (
    remove_container_best_effort,
    safe_docker_env,
    validate_docker_runtime_policy as _validate_runtime_policy,
    verify_docker_image,
)
from .protocol import (
    DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    MAX_IPC_BYTES,
    BaseRpcSandboxExecutor,
    SandboxConfig,
    SandboxUnavailableError,
    load_sandbox_config,
    pack_frame,
    unpack_payload,
)

logger = logging.getLogger("tim.agent.sandbox.docker")

_EOF = object()


def validate_docker_runtime_policy(
    config: SandboxConfig,
    *,
    platform_name: str | None = None,
    app_env: str | None = None,
) -> None:
    """Fail closed in Linux production when bare runc would share the host kernel."""
    _validate_runtime_policy(
        config.docker_runtime,
        allow_runc_in_production=config.allow_runc_in_production,
        platform_name=platform_name,
        app_env=app_env,
        label="沙箱",
    )


def build_docker_run_command(
    docker_bin: str,
    config: SandboxConfig,
    container_name: str,
) -> list[str]:
    """Single source of truth for container hardening flags (shared with gateway)."""
    template_id = str(getattr(config, "template", "analytics") or "analytics").strip().lower()
    nofile = max(64, int(getattr(config, "nofile_limit", 256) or 256))
    allow_exec = bool(getattr(config, "allow_exec_in_work", False))
    exec_opt = "" if allow_exec else ",noexec"
    work_volume = str(getattr(config, "work_volume", "") or "").strip()
    work_size = str(getattr(config, "work_tmpfs_size", "") or config.tmpfs_size).strip()
    cmd = [
        docker_bin,
        "run",
        "--rm",
        "--pull=never",
        "--init",
        "--no-healthcheck",
        "--log-driver=none",
        "--ipc=none",
        "--name",
        container_name,
        "--label",
        "nova-studio.sandbox=agent",
        "--label",
        f"nova-studio.sandbox.template={template_id}",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={config.pids_limit}",
        f"--memory={config.memory_limit}",
        f"--memory-swap={config.memory_limit}",
        f"--cpus={config.cpus}",
        "--ulimit",
        f"nofile={nofile}:{nofile}",
        "--user=65534:65534",
        "--network=none",
        "--tmpfs",
        f"/tmp:rw{exec_opt},nosuid,nodev,size={config.tmpfs_size},mode=1777",
    ]
    if work_volume:
        cmd.extend(["-v", f"{work_volume}:/work:rw"])
    else:
        cmd.extend(
            [
                "--tmpfs",
                f"/work:rw{exec_opt},nosuid,nodev,size={work_size},mode=1777",
            ]
        )
    cmd.append("--workdir=/work")
    if config.docker_runtime:
        cmd.extend(["--runtime", config.docker_runtime])
    if config.timezone:
        cmd.extend(["-e", f"TZ={config.timezone}"])
    if config.preimport_modules:
        cmd.extend(["-e", f"NOVA_STUDIO_SANDBOX_PREIMPORT={','.join(config.preimport_modules)}"])
    cmd.extend(["-i", config.image])
    return cmd


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("docker sandbox stdout closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class DockerSandboxExecutor(BaseRpcSandboxExecutor):
    """Execute Python code inside an ephemeral hardened Docker container."""

    def __init__(
        self,
        *,
        config: SandboxConfig | None = None,
        max_print_outputs_length: int | None = None,
        timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=timeout_seconds,
        )
        self.config = config or load_sandbox_config()
        self._docker_bin: str | None = None
        self._container_name: str | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._env = safe_docker_env()

    @property
    def container_name(self) -> str | None:
        return self._container_name

    @property
    def docker_bin(self) -> str | None:
        return self._docker_bin

    @property
    def docker_env(self) -> dict[str, str]:
        return dict(self._env)

    def ensure_started(self) -> str:
        """Start the Docker container if not yet running and return its container name."""
        self._ensure_ready()
        name = self._container_name
        if not name:
            raise SandboxUnavailableError("Docker 沙箱容器未就绪")
        return name

    def _start_backend(self) -> None:
        validate_docker_runtime_policy(self.config)
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise SandboxUnavailableError(
                "未安装 Docker 客户端；请安装并启动 Docker，或配置 NOVA_STUDIO_SANDBOX_BACKEND=remote。"
            )
        from .templates import get_sandbox_template

        verify_docker_image(
            docker_bin,
            self.config.image,
            self._env,
            dockerfile_hint=get_sandbox_template(self.config.template).dockerfile,
        )
        container_name = f"nova-studio-sb-{uuid.uuid4().hex}"
        cmd = build_docker_run_command(docker_bin, self.config, container_name)
        try:
            proc = subprocess.Popen(
                cmd,
                env=self._env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise SandboxUnavailableError(f"启动 Docker 沙箱容器失败: {exc}") from exc

        self._docker_bin = docker_bin
        self._container_name = container_name
        self._process = proc
        self._inbox = queue.Queue()

        def _reader() -> None:
            stdout = proc.stdout
            try:
                if stdout is None:
                    self._inbox.put(EOFError("docker sandbox stdout missing"))
                    return
                while True:
                    header = _read_exact(stdout, 4)
                    size = struct.unpack("!I", header)[0]
                    if size > MAX_IPC_BYTES:
                        self._inbox.put(RuntimeError("沙箱 IPC 消息超过上限"))
                        return
                    payload = _read_exact(stdout, size)
                    self._inbox.put(unpack_payload(payload))
            except EOFError:
                self._inbox.put(_EOF)
            except Exception as exc:
                self._inbox.put(exc)

        reader = threading.Thread(
            target=_reader,
            daemon=True,
            name=f"SandboxReader-{container_name[-8:]}",
        )
        reader.start()
        self._reader_thread = reader

    def _is_backend_alive(self) -> bool:
        proc = self._process
        return proc is not None and proc.poll() is None

    def _send_message(self, message: dict[str, Any]) -> None:
        proc = self._process
        if proc is None or proc.stdin is None:
            raise EOFError("Docker 沙箱 stdin 已关闭")
        frame = pack_frame(message)
        proc.stdin.write(frame)
        proc.stdin.flush()

    def _recv_message(self, timeout: float) -> dict[str, Any] | None:
        try:
            item = self._inbox.get(timeout=max(0.01, float(timeout)))
        except queue.Empty:
            return None
        if item is _EOF:
            raise EOFError("Docker 沙箱已退出")
        if isinstance(item, BaseException):
            raise item
        return item

    def _terminate_backend(self) -> None:
        proc = self._process
        container_name = self._container_name
        docker_bin = self._docker_bin
        self._process = None
        self._container_name = None
        if proc is not None:
            with suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            if proc.poll() is None:
                with suppress(Exception):
                    proc.kill()
                with suppress(Exception):
                    proc.wait(timeout=2.0)
            for stream in (proc.stdout, proc.stderr):
                with suppress(Exception):
                    if stream is not None:
                        stream.close()
        remove_container_best_effort(docker_bin, container_name, self._env)


__all__ = [
    "DockerSandboxExecutor",
    "build_docker_run_command",
    "remove_container_best_effort",
    "safe_docker_env",
    "validate_docker_runtime_policy",
    "verify_docker_image",
]
