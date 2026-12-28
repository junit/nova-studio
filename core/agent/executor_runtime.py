"""Unified sandbox executor runtime re-exporting container & remote backends."""

from __future__ import annotations

import inspect
from typing import Any

from .sandbox import (
    DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    MAX_IPC_BYTES as MAX_EXECUTOR_IPC_BYTES,
    MAX_STATE_BYTES as MAX_EXECUTOR_STATE_BYTES,
    BaseRpcSandboxExecutor,
    CodeOutput,
    DockerSandboxExecutor,
    ExecutionTimeoutError,
    FinalAnswerException,
    InterpreterError,
    PythonExecutor,
    RemoteSandboxExecutor,
    SandboxConfig,
    SandboxUnavailableError,
    create_sandbox_executor,
    load_sandbox_config,
)


def _install_sandbox_scope(agent: Any, scope: dict[str, Any]) -> None:
    """Install host-owned callable capabilities and constants into executor scope."""
    executor = getattr(agent, "python_executor", None)
    if executor is None:
        raise RuntimeError("Agent 未初始化 Python 沙箱执行器")

    additional_functions = getattr(executor, "additional_functions", None)
    if not isinstance(additional_functions, dict):
        additional_functions = {}
        executor.additional_functions = additional_functions

    forbidden_names = {"cloud_client", "tim_client", "get_usersig"}
    function_scope = {
        name: value
        for name, value in scope.items()
        if name not in forbidden_names and inspect.isroutine(value)
    }
    state_scope = {
        name: value
        for name, value in scope.items()
        if name not in function_scope and name not in forbidden_names
    }
    for name in forbidden_names:
        agent.state.pop(name, None)
        additional_functions.pop(name, None)
    additional_functions.update(function_scope)
    agent.state.update(state_scope)


def _create_code_executor(
    additional_authorized_imports: list[str] | None = None,
    *,
    max_print_outputs_length: int | None = None,
    timeout_seconds: float | None = DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS,
    config: SandboxConfig | None = None,
    session_key: str | None = None,
    persistent_session: bool = False,
) -> BaseRpcSandboxExecutor:
    """Instantiate the configured container/remote sandbox backend.

    ``additional_authorized_imports`` is kept for caller signature compatibility;
    isolation is now enforced at the container/VM boundary rather than via import allowlists.
    """
    del additional_authorized_imports
    return create_sandbox_executor(
        max_print_outputs_length=max_print_outputs_length,
        timeout_seconds=timeout_seconds,
        config=config,
        session_key=session_key,
        persistent_session=persistent_session,
    )


__all__ = [
    "BaseRpcSandboxExecutor",
    "CodeOutput",
    "DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS",
    "DockerSandboxExecutor",
    "ExecutionTimeoutError",
    "FinalAnswerException",
    "InterpreterError",
    "MAX_EXECUTOR_IPC_BYTES",
    "MAX_EXECUTOR_STATE_BYTES",
    "PythonExecutor",
    "RemoteSandboxExecutor",
    "SandboxConfig",
    "SandboxUnavailableError",
    "_create_code_executor",
    "_install_sandbox_scope",
    "create_sandbox_executor",
    "load_sandbox_config",
]
