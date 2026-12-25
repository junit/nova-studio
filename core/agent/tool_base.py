"""Self-owned BaseTool contract with optional typed input validation."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any


_JSON_TYPE_CHECKS: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list, tuple),
    "object": (dict,),
}


class BaseTool:
    """Lightweight tool base class replacing smolagents.Tool.

    Preserves the exact attribute contract (`name`, `description`, `inputs`,
    `output_type`) and call signature (`forward` / `__call__`), while adding
    opt-in PydanticAI-style input validation for self-correcting tool errors.
    """

    name: str = ""
    description: str = ""
    inputs: dict[str, dict[str, Any]] = {}
    output_type: str = "any"
    concurrent_safe: bool = False
    mutates_state: bool = False
    handles_own_read_only: bool = False

    def is_mutating_call(self, arguments: Mapping[str, Any] | None = None) -> bool:
        """Return True if invoking this tool with ``arguments`` may mutate external/durable state."""
        del arguments
        return bool(getattr(self, "mutates_state", False))

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.is_initialized = False

    def setup(self) -> None:
        self.is_initialized = True

    def forward(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("Subclasses must implement forward()")

    def _validate_inputs(self, bound_kwargs: dict[str, Any]) -> None:
        if not isinstance(self.inputs, dict) or not self.inputs:
            return
        try:
            sig = inspect.signature(self.forward)
        except (TypeError, ValueError):
            sig = None

        for param, spec in self.inputs.items():
            if not isinstance(spec, dict):
                continue
            nullable = bool(spec.get("nullable", False))
            has_default = (
                sig is not None
                and param in sig.parameters
                and sig.parameters[param].default is not inspect.Parameter.empty
            )
            value = bound_kwargs.get(param)
            if param not in bound_kwargs:
                if not nullable and not has_default:
                    raise ValueError(f"工具 '{self.name}' 缺少必填参数 '{param}'")
                continue
            if value is None:
                if not nullable and not has_default:
                    raise ValueError(f"工具 '{self.name}' 参数 '{param}' 不能为空")
                continue

            expected_type = str(spec.get("type") or "").strip().lower()
            allowed_types = _JSON_TYPE_CHECKS.get(expected_type)
            if allowed_types is None:
                continue
            # Reject bool for integer/number since isinstance(True, int) is True.
            if expected_type in {"integer", "number"} and isinstance(value, bool):
                raise ValueError(
                    f"工具 '{self.name}' 参数 '{param}' 类型错误：期望 {expected_type}，实际收到 bool"
                )
            if not isinstance(value, allowed_types):
                raise ValueError(
                    f"工具 '{self.name}' 参数 '{param}' 类型错误：期望 {expected_type}，实际收到 {type(value).__name__}"
                )

    def validate_and_call(self, **kwargs: Any) -> Any:
        """Validate declared input types before calling forward()."""
        self._validate_inputs(kwargs)
        return self.forward(**kwargs)

    def __call__(self, *args: Any, sanitize_inputs_outputs: bool = False, **kwargs: Any) -> Any:
        if not getattr(self, "is_initialized", False):
            self.setup()
        return self.forward(*args, **kwargs)


Tool = BaseTool

__all__ = ["BaseTool", "Tool"]
