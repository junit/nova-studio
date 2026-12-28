"""Unified container-first + remote-capable sandbox package for Nova Studio."""

from __future__ import annotations

from .docker_backend import DockerSandboxExecutor, validate_docker_runtime_policy
from .gateway_registry import (
    SandboxGatewayRegistryStore,
    is_auto_gateway_url,
    is_gateway_registry_enabled,
    normalize_gateway_urls,
    reset_gateway_registry_schema_cache,
)
from .protocol import (
    DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    DEFAULT_MAX_LEN_OUTPUT,
    DEFAULT_SANDBOX_IMAGE,
    MAX_IPC_BYTES,
    MAX_STATE_BYTES,
    SANDBOX_PREINSTALLED_PACKAGES,
    BaseRpcSandboxExecutor,
    CodeOutput,
    ExecutionTimeoutError,
    FinalAnswerException,
    InterpreterError,
    PythonExecutor,
    SandboxConfig,
    SandboxUnavailableError,
    load_sandbox_config,
)
from .remote_backend import (
    RemoteSandboxExecutor,
    close_remote_sandbox_prefix,
    close_remote_sandbox_session,
    parse_remote_sandbox_urls,
    select_remote_gateway_urls,
)
from .session_pool import (
    PersistentSandboxPool,
    is_persistent_sandbox_enabled,
    persistent_sandbox_pool,
    sandbox_config_fingerprint,
)
from .settings import (
    COMMON_TIMEZONES,
    DEFAULT_SKILL_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    SANDBOX_SETTINGS_KEY,
    SandboxRuntimeSettings,
    effective_sandbox_config,
    load_sandbox_runtime_settings,
    probe_sandbox_status,
    save_sandbox_runtime_settings,
)


def create_sandbox_executor(
    *,
    max_print_outputs_length: int | None = None,
    timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    config: SandboxConfig | None = None,
    session_key: str | None = None,
    persistent_session: bool = False,
) -> BaseRpcSandboxExecutor:
    """Instantiate the configured sandbox backend (docker or remote)."""
    cfg = config or load_sandbox_config()
    if cfg.backend == "docker":
        return DockerSandboxExecutor(
            config=cfg,
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=timeout_seconds,
        )
    if cfg.backend == "remote":
        return RemoteSandboxExecutor(
            config=cfg,
            max_print_outputs_length=max_print_outputs_length,
            timeout_seconds=timeout_seconds,
            session_key=session_key,
            persistent_session=persistent_session,
        )
    raise SandboxUnavailableError(f"不支持的沙箱后端 '{cfg.backend}'")


__all__ = [
    "BaseRpcSandboxExecutor",
    "COMMON_TIMEZONES",
    "CodeOutput",
    "DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS",
    "DEFAULT_MAX_LEN_OUTPUT",
    "DEFAULT_SANDBOX_IMAGE",
    "DEFAULT_SKILL_TIMEOUT_SECONDS",
    "DockerSandboxExecutor",
    "ExecutionTimeoutError",
    "FinalAnswerException",
    "InterpreterError",
    "MAX_IPC_BYTES",
    "MAX_STATE_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "MIN_TIMEOUT_SECONDS",
    "PythonExecutor",
    "PersistentSandboxPool",
    "RemoteSandboxExecutor",
    "SANDBOX_PREINSTALLED_PACKAGES",
    "SANDBOX_SETTINGS_KEY",
    "SandboxConfig",
    "SandboxGatewayRegistryStore",
    "SandboxRuntimeSettings",
    "SandboxUnavailableError",
    "close_remote_sandbox_prefix",
    "close_remote_sandbox_session",
    "create_sandbox_executor",
    "effective_sandbox_config",
    "is_auto_gateway_url",
    "is_gateway_registry_enabled",
    "is_persistent_sandbox_enabled",
    "load_sandbox_config",
    "load_sandbox_runtime_settings",
    "normalize_gateway_urls",
    "parse_remote_sandbox_urls",
    "persistent_sandbox_pool",
    "probe_sandbox_status",
    "reset_gateway_registry_schema_cache",
    "sandbox_config_fingerprint",
    "save_sandbox_runtime_settings",
    "select_remote_gateway_urls",
    "validate_docker_runtime_policy",
]
