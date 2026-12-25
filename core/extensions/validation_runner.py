"""Synthetic checks in ephemeral container/remote sandboxes, with zero capabilities.

Passing these checks proves only the supplied examples under this policy. It is
not a cloud/API or business correctness certification. No arguments,
expectations, outputs, or exception messages belong in the report.
"""

from __future__ import annotations

import hashlib
import json
import math
import platform
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.agent import executor_transport, tools
from core.agent.sandbox import (
    ExecutionTimeoutError,
    SandboxUnavailableError,
    create_sandbox_executor,
    load_sandbox_config,
)
from core.agent.sandbox import protocol as sandbox_protocol
from core.runtime_context import capability_cancellation

from . import contracts

__all__ = ["validate_cases", "runtime_fingerprint", "run_validation"]

_CASE_BYTES = 32 * 1024
_TOTAL_BYTES = 128 * 1024
_RESULT_BYTES = 32 * 1024
_CASE_TIMEOUT_SECONDS = 10.0
_TOTAL_TIMEOUT_SECONDS = 30.0
_SANDBOX = "container-sandbox-no-capabilities-v2"


def _json_bytes(value: Any, limit: int) -> bytes:
    """Bounded, lossless JSON only: no coercion of keys, tuples, or subclasses."""
    stack = [(value, False)]
    active: set[int] = set()
    nodes = 0
    while stack:
        item, leaving = stack.pop()
        if leaving:
            active.remove(id(item))
            continue
        nodes += 1
        if nodes > limit:
            raise ValueError("invalid_json")
        kind = type(item)
        if kind is str and len(item) > limit:
            raise ValueError("invalid_json")
        if item is None or kind in (bool, int, str):
            continue
        if kind is float:
            if not math.isfinite(item):
                raise ValueError("invalid_json")
        elif kind in (list, dict):
            if id(item) in active or len(item) > limit:
                raise ValueError("invalid_json")
            active.add(id(item))
            stack.append((item, True))
            if kind is dict:
                if any(type(key) is not str or len(key) > limit for key in item):
                    raise ValueError("invalid_json")
                stack.extend((child, False) for child in item.values())
            else:
                stack.extend((child, False) for child in item)
        else:
            raise ValueError("invalid_json")
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    for part in encoder.iterencode(value):
        output.extend(part.encode("utf-8"))
        if len(output) > limit:
            raise ValueError("invalid_json")
    return bytes(output)


def validate_cases(cases: list[dict]) -> list[dict]:
    """Return an independent JSON snapshot, or raise ValueError without data."""
    try:
        if type(cases) is not list or not 1 <= len(cases) <= 5:
            raise ValueError
        names = set()
        for case in cases:
            if type(case) is not dict or set(case) != {"name", "arguments", "expected"}:
                raise ValueError
            name = case["name"]
            if type(name) is not str or not 1 <= len(name) <= 64 or not name.strip() or name in names:
                raise ValueError
            names.add(name)
            if type(case["arguments"]) is not dict:
                raise ValueError
            _json_bytes(case, _CASE_BYTES)
        return json.loads(_json_bytes(cases, _TOTAL_BYTES))
    except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError):
        raise ValueError("invalid_validation_cases") from None


def _python_source_digest(paths: tuple[tuple[str, Path], ...]) -> bytes:
    digest = hashlib.sha256()
    for name, source in paths:
        data = source.read_bytes()
        digest.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
    return digest.digest()


def runtime_fingerprint() -> dict:
    """Fingerprint actual sandbox configuration, worker source, and limits."""
    sources = (
        ("contracts", Path(contracts.__file__)),
        ("executor_transport", Path(executor_transport.__file__)),
        ("sandbox_protocol", Path(sandbox_protocol.__file__)),
        ("tools", Path(tools.__file__)),
        ("validation_runner", Path(__file__)),
    )
    digest = hashlib.sha256(_python_source_digest(sources))
    try:
        cfg = load_sandbox_config()
        backend_info = {
            "backend": cfg.backend,
            "image": cfg.image,
            "runtime": cfg.docker_runtime,
            "memory": cfg.memory_limit,
            "cpus": cfg.cpus,
            "pids_limit": cfg.pids_limit,
        }
    except SandboxUnavailableError:
        backend_info = {"backend": "unavailable"}
    policy = {
        "sandbox_config": backend_info,
        "limits": [_CASE_BYTES, _TOTAL_BYTES, _RESULT_BYTES, _CASE_TIMEOUT_SECONDS, _TOTAL_TIMEOUT_SECONDS],
    }
    digest.update(_json_bytes(policy, _TOTAL_BYTES))
    return {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "sandbox": _SANDBOX,
        "policy_digest": digest.hexdigest(),
    }


def _cancel_error(cancelled: Callable[[], bool] | None) -> str | None:
    try:
        return "cancelled" if cancelled is not None and cancelled() else None
    except KeyboardInterrupt:
        return "cancelled"
    except Exception:
        return "runtime_error"


def _json_equal(actual: Any, expected: Any) -> bool:
    if type(actual) in (int, float) and type(expected) in (int, float):
        return actual == expected
    if type(actual) is not type(expected):
        return False
    if type(actual) is dict:
        return actual.keys() == expected.keys() and all(_json_equal(actual[key], expected[key]) for key in actual)
    if type(actual) is list:
        return len(actual) == len(expected) and all(_json_equal(a, b) for a, b in zip(actual, expected, strict=True))
    return actual == expected


def _case_result(name: str, error: str | None, started: float, digest: str | None = None) -> dict:
    result = {
        "name": name,
        "status": "cancelled" if error == "cancelled" else "failed" if error else "passed",
        "error_code": error,
        "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
    }
    if digest is not None:
        result["actual_digest"] = digest
    return result


def _run_case(
    code: str,
    case: dict,
    schema: dict,
    schema_format: str,
    deadline: float,
    cancelled: Callable[[], bool] | None,
) -> dict:
    started = time.monotonic()
    remaining = min(deadline, started + _CASE_TIMEOUT_SECONDS) - started
    error, actual_digest = "runtime_error", None
    executor = None
    try:
        try:
            contracts.validate_arguments(schema, schema_format, case["arguments"])
        except (ValueError, TypeError, RecursionError):
            return _case_result(case["name"], "invalid_arguments", started)
        cancellation = _cancel_error(cancelled)
        if cancellation:
            return _case_result(case["name"], cancellation, started)
        if remaining <= 0:
            return _case_result(case["name"], "timeout", started)

        def _raise_if_cancelled() -> None:
            if _cancel_error(cancelled):
                raise KeyboardInterrupt

        args_json = _json_bytes(case["arguments"], _CASE_BYTES).decode("utf-8")
        executor = create_sandbox_executor(timeout_seconds=remaining)
        with capability_cancellation(lambda: bool(cancelled and cancelled())):
            executor.send_tools({})
            reply = executor.execute_skill(
                code,
                {},
                timeout_seconds=remaining,
                strict_json_result=True,
                execution_guard=_raise_if_cancelled,
                args_json=args_json,
            )
        cancellation = _cancel_error(cancelled)
        if cancellation:
            return _case_result(case["name"], cancellation, started)
        if reply.get("ok") is not True:
            err_code = reply.get("error_code")
            error = err_code if err_code in {"unsupported_result", "invalid_arguments"} else "runtime_error"
            return _case_result(case["name"], error, started)
        value_json = reply.get("value_json")
        if type(value_json) is not str:
            return _case_result(case["name"], "unsupported_result", started)
        try:
            if len(value_json.encode("utf-8")) > _RESULT_BYTES:
                raise ValueError
            actual = json.loads(value_json)
            payload = _json_bytes(actual, _RESULT_BYTES)
            matched = _json_equal(actual, case["expected"])
        except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError, MemoryError):
            return _case_result(case["name"], "unsupported_result", started)
        actual_digest = hashlib.sha256(payload).hexdigest()
        error = None if matched else "result_mismatch"
    except ExecutionTimeoutError:
        error = "timeout"
    except KeyboardInterrupt:
        error = "cancelled"
    except Exception:
        cancellation = _cancel_error(cancelled)
        error = cancellation or "runtime_error"
    finally:
        if executor is not None:
            executor.close()
    return _case_result(case["name"], error, started, actual_digest)


def run_validation(
    code: str,
    cases: list[dict],
    *,
    schema: dict | None = None,
    schema_format: str = "description-map",
    cancelled: Callable[[], bool] | None = None,
) -> dict:
    """Run sequential synthetic cases in isolated container/remote sandboxes."""
    cases = validate_cases(cases)
    if cancelled is not None and not callable(cancelled):
        raise ValueError("invalid_validation_cancellation")
    started = time.monotonic()
    runtime = runtime_fingerprint()
    preflight_error = None
    try:
        if type(code) is not str or len(code.encode("utf-8")) > tools.MAX_SKILL_CODE_BYTES:
            raise ValueError
        tools._validate_skill_ast(code)
    except (SyntaxError, ValueError, TypeError, RecursionError, UnicodeError):
        preflight_error = "invalid_code"
    try:
        schema = json.loads(_json_bytes({} if schema is None else schema, 32 * 1024))
        if type(schema) is not dict:
            raise ValueError
    except (ValueError, TypeError, OverflowError, RecursionError, UnicodeError):
        schema, preflight_error = {}, preflight_error or "invalid_arguments"
    results = []
    stop_error = None
    deadline = started + _TOTAL_TIMEOUT_SECONDS
    for case in cases:
        stop_error = stop_error or _cancel_error(cancelled)
        error = stop_error or preflight_error or ("timeout" if time.monotonic() >= deadline else None)
        if error:
            results.append(_case_result(case["name"], error, time.monotonic()))
            continue
        result = _run_case(code, case, schema, schema_format, deadline, cancelled)
        results.append(result)
        if result["error_code"] == "cancelled":
            stop_error = "cancelled"
    status = "passed" if all(item["status"] == "passed" for item in results) else "failed"
    if any(item["status"] == "cancelled" for item in results):
        status = "cancelled"
    return {
        "status": status,
        "cases": results,
        "runtime": runtime,
        "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
        "scope": "synthetic-only",
    }
