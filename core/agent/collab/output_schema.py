"""Lightweight JSON Schema validation with a single bounded retry
(inspired by Hermes subagents/output_schema.py).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


@dataclass(frozen=True)
class SchemaValidationResult:
    ok: bool
    parsed: Any
    errors: tuple[str, ...]


def extract_json_payload(raw_text: str) -> tuple[Any, str | None]:
    """Parse JSON directly or from a fenced Markdown block."""
    text = str(raw_text or "").strip()
    if not text:
        return None, "输出为空，未包含 JSON 内容"
    try:
        return json.loads(text), None
    except ValueError:
        pass
    for match in _JSON_FENCE_RE.findall(text):
        cand = match.strip()
        if not cand:
            continue
        try:
            return json.loads(cand), None
        except ValueError:
            continue
    # Try outermost object or array span.
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if 0 <= start < end:
            try:
                return json.loads(text[start : end + 1]), None
            except ValueError:
                continue
    return None, "未能解析出合法 JSON 对象或数组"


def _matches_type(value: Any, expected: str) -> bool:
    t = expected.strip().lower()
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "null":
        return value is None
    return True


def _validate_node(value: Any, schema: Mapping[str, Any], path: str, errors: list[str]) -> None:
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_type(value, expected_type):
            errors.append(f"{path}: 期望类型 {expected_type}，实际为 {type(value).__name__}")
            return
    elif isinstance(expected_type, list):
        if not any(_matches_type(value, str(t)) for t in expected_type):
            errors.append(f"{path}: 期望类型之一 {expected_type}，实际为 {type(value).__name__}")
            return

    if "enum" in schema and isinstance(schema["enum"], list):
        if value not in schema["enum"]:
            errors.append(f"{path}: 值 {value!r} 不在允许枚举 {schema['enum']} 内")

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    errors.append(f"{path}.{key}: 缺少必填字段")
        props = schema.get("properties")
        if isinstance(props, Mapping):
            for key, sub_schema in props.items():
                if key in value and isinstance(sub_schema, Mapping):
                    _validate_node(value[key], sub_schema, f"{path}.{key}", errors)
            if schema.get("additionalProperties") is False:
                extras = [k for k in value if k not in props]
                if extras:
                    errors.append(f"{path}: 不允许的多余字段 {extras}")

    if isinstance(value, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(f"{path}: 数组长度 {len(value)} 小于 minItems={min_items}")
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for idx, item in enumerate(value):
                _validate_node(item, item_schema, f"{path}[{idx}]", errors)


def validate_structured_output(
    raw_text: str,
    schema: Mapping[str, Any],
) -> SchemaValidationResult:
    """Validate ``raw_text`` as JSON against a lightweight subset of JSON Schema."""
    parsed, parse_err = extract_json_payload(raw_text)
    if parse_err is not None:
        return SchemaValidationResult(ok=False, parsed=None, errors=(parse_err,))
    errors: list[str] = []
    _validate_node(parsed, schema, "$", errors)
    return SchemaValidationResult(ok=not errors, parsed=parsed, errors=tuple(errors))


def run_with_schema_retry(
    raw_output: str,
    schema: Mapping[str, Any],
    retry_fn: Callable[[str], str],
) -> tuple[str, Any, bool, tuple[str, ...]]:
    """Validate output; on failure run exactly ONE retry carrying errors verbatim."""
    first = validate_structured_output(raw_output, schema)
    if first.ok:
        return raw_output, first.parsed, False, ()

    err_lines = "\n".join(f"- {err}" for err in first.errors[:10])
    correction_prompt = (
        "你上一次的输出未通过结构化 JSON 校验，具体错误如下：\n"
        f"{err_lines}\n"
        "请直接输出修复后的合法 JSON（不要重复解释或包裹多余文字）。"
    )
    retried_output = str(retry_fn(correction_prompt) or "")
    second = validate_structured_output(retried_output, schema)
    return retried_output, second.parsed if second.ok else None, True, second.errors


__all__ = [
    "SchemaValidationResult",
    "extract_json_payload",
    "run_with_schema_retry",
    "validate_structured_output",
]
