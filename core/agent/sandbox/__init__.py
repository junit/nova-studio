"""Unified container-first + remote-capable sandbox package for Nova Studio."""

from __future__ import annotations

from .docker_backend import DockerSandboxExecutor, validate_docker_runtime_policy
from .egress_proxy import (
    CODING_EGRESS_PRESETS,
    build_coding_egress_policy,
    build_coding_egress_proxy,
    normalize_coding_egress_domains,
    prepare_coding_egress_network,
    validate_coding_egress_max_mb,
)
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
from .pty_manager import (
    SandboxPtyManager,
    SandboxPtySession,
    clamp_terminal_size,
    sandbox_pty_manager,
    serve_pty_websocket,
)
from .remote_backend import (
    RemoteSandboxExecutor,
    close_remote_sandbox_prefix,
    close_remote_sandbox_session,
    ensure_remote_terminal_session,
    fetch_remote_sandbox_coding_diff,
    fetch_remote_sandbox_work_manifest,
    parse_remote_sandbox_urls,
    pull_remote_sandbox_work,
    push_remote_sandbox_work,
    resolve_remote_terminal_ws_url,
    select_remote_gateway_urls,
)
from .repo_snapshot import (
    CodingRepoSnapshotStore,
    inspect_container_coding_diff,
)
from .terminal_tickets import SandboxTerminalTicketStore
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
from .templates import (
    DEFAULT_CODING_SANDBOX_IMAGE,
    SANDBOX_TEMPLATES,
    SANDBOX_TEMPLATE_ANALYTICS,
    SANDBOX_TEMPLATE_CODING,
    SandboxTemplateSpec,
    VALID_SANDBOX_TEMPLATES,
    get_sandbox_template,
    list_sandbox_templates_public,
    normalize_sandbox_template,
    resolve_bot_sandbox_template,
    resolve_sandbox_config_for_template,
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
    "CODING_EGRESS_PRESETS",
    "COMMON_TIMEZONES",
    "CodeOutput",
    "CodingRepoSnapshotStore",
    "DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS",
    "DEFAULT_CODING_SANDBOX_IMAGE",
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
    "SANDBOX_TEMPLATES",
    "SANDBOX_TEMPLATE_ANALYTICS",
    "SANDBOX_TEMPLATE_CODING",
    "SandboxConfig",
    "SandboxGatewayRegistryStore",
    "SandboxPtyManager",
    "SandboxPtySession",
    "SandboxRuntimeSettings",
    "SandboxTemplateSpec",
    "SandboxTerminalTicketStore",
    "SandboxUnavailableError",
    "VALID_SANDBOX_TEMPLATES",
    "build_coding_egress_policy",
    "build_coding_egress_proxy",
    "clamp_terminal_size",
    "close_remote_sandbox_prefix",
    "close_remote_sandbox_session",
    "create_sandbox_executor",
    "effective_sandbox_config",
    "ensure_remote_terminal_session",
    "fetch_remote_sandbox_coding_diff",
    "fetch_remote_sandbox_work_manifest",
    "get_sandbox_template",
    "inspect_container_coding_diff",
    "is_auto_gateway_url",
    "is_gateway_registry_enabled",
    "is_persistent_sandbox_enabled",
    "list_sandbox_templates_public",
    "load_sandbox_config",
    "load_sandbox_runtime_settings",
    "normalize_coding_egress_domains",
    "normalize_gateway_urls",
    "normalize_sandbox_template",
    "parse_remote_sandbox_urls",
    "persistent_sandbox_pool",
    "prepare_coding_egress_network",
    "probe_sandbox_status",
    "pull_remote_sandbox_work",
    "push_remote_sandbox_work",
    "reset_gateway_registry_schema_cache",
    "resolve_bot_sandbox_template",
    "resolve_remote_terminal_ws_url",
    "resolve_sandbox_config_for_template",
    "sandbox_config_fingerprint",
    "sandbox_pty_manager",
    "save_sandbox_runtime_settings",
    "select_remote_gateway_urls",
    "serve_pty_websocket",
    "validate_coding_egress_max_mb",
    "validate_docker_runtime_policy",
]
