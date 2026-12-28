"""Tool argument parsing, coercion, output spilling, and dispatch helpers."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import logging
import os
import re
from collections.abc import Sequence
from typing import Any

from ..runtime_context import is_read_only_mode, runtime_tool_call_id
from .model_streaming import NativeToolCall, check_model_cancellation
from .secret_redaction import redact_secrets

logger = logging.getLogger("tim.agent.tool_dispatch")

MAX_SPILLED_TOOL_OUTPUT_CHARS = 2_000_000
TRUNCATED_ARGUMENTS_ERROR = (
    "工具调用未执行：模型输出在参数序列化完成前被截断，参数不完整。"
    "请重新发起调用并提供完整 JSON 对象；若内容过长，请拆分为多次较小调用。"
)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_VALID_JSON_ESCAPE_CHARS = frozenset({'"', "\\", "/", "b", "f", "n", "r", "t"})
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _strip_code_fences(code: str) -> str:
    text = (code or "").strip()
    if text.startswith("```python"):
        text = text[9:]
    elif text.startswith("```py"):
        text = text[5:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _spill_to_work_dir(
    text: str,
    *,
    spill_dir: str,
    step: int,
    tool_name: str,
) -> str | None:
    """Write sanitized full tool output to session scratch directory with 0600 permissions."""
    try:
        if not os.path.isdir(spill_dir):
            return None
        redacted = redact_secrets(text)
        if len(redacted) > MAX_SPILLED_TOOL_OUTPUT_CHARS:
            redacted = (
                redacted[:MAX_SPILLED_TOOL_OUTPUT_CHARS]
                + f"\n\n[... 已截断超出单文件上限 {MAX_SPILLED_TOOL_OUTPUT_CHARS:,} 字符的内容 ...]"
            )
        digest = hashlib.sha256(redacted.encode("utf-8", errors="replace")).hexdigest()[:8]
        safe_tool = re.sub(r"[^a-zA-Z0-9_-]", "_", (tool_name or "tool").strip())[:24] or "tool"
        filename = f"tool_output_s{max(1, int(step or 1))}_{safe_tool}_{digest}.txt"
        dest = os.path.join(spill_dir, filename)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(redacted)
        return filename
    except Exception as exc:
        logger.debug("Failed to spill tool output: %s", exc)
        return None


def _spill_and_truncate_output(
    text: str,
    *,
    limit: int | None,
    spill_dir: str | None,
    step: int,
    tool_name: str,
) -> str:
    """Truncate oversized outputs (40% head / 60% tail) and optionally spill sanitized full text."""
    if not limit or limit <= 0 or len(text) <= limit:
        return text
    total = len(text)
    reserved = 260 if spill_dir else 120
    avail = max(200, limit - reserved)
    head_len = max(80, int(avail * 0.4))
    tail_len = max(120, avail - head_len)
    if head_len + tail_len >= total:
        return text

    spilled_name = (
        _spill_to_work_dir(text, spill_dir=spill_dir, step=step, tool_name=tool_name)
        if spill_dir
        else None
    )
    omitted = total - (head_len + tail_len)
    if spilled_name:
        notice = (
            f"\n\n... [已省略中间 {omitted} 字符，完整输出共 {total} 字符；"
            f'完整输出已脱敏暂存至临时文件 "{spilled_name}"，'
            f'可用 read_file(file_path="{spilled_name}", offset={head_len}, max_chars=8000) '
            f'或 grep_files(query="关键词", filename="{spilled_name}") '
            f"分页查看或检索省略部分，无需重复调用工具] ...\n\n"
        )
    else:
        notice = f"\n\n... [已截断中间 {omitted} 字符，完整总长 {total} 字符] ...\n\n"
    return f"{text[:head_len]}{notice}{text[-tail_len:]}"


def _format_tool_display_code(tool_name: str, arguments: dict[str, Any]) -> str:
    if tool_name == "run_python":
        return _strip_code_fences(str(arguments.get("code") or ""))
    rendered_args: list[str] = []
    for key, val in arguments.items():
        raw = repr(val)
        if len(raw) > 120:
            raw = raw[:117] + "..."
        rendered_args.append(f"{key}={raw}")
    return f"# 调用工具: {tool_name}\n{tool_name}({', '.join(rendered_args)})"


def _fix_invalid_json_escapes(text: str) -> str:
    """Escape invalid backslash sequences inside JSON strings (e.g. regex ``\\d+``)."""
    if "\\" not in text:
        return text
    out: list[str] = []
    in_string = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if not in_string:
            out.append(ch)
            if ch == '"':
                in_string = True
            i += 1
            continue
        if ch == '"':
            out.append(ch)
            in_string = False
            i += 1
            continue
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append("\\\\")
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in _VALID_JSON_ESCAPE_CHARS:
            out.append(ch)
            out.append(nxt)
            i += 2
            continue
        if nxt == "u" and i + 5 < n and all(c in _HEX_CHARS for c in text[i + 2 : i + 6]):
            out.append(text[i : i + 6])
            i += 6
            continue
        out.append("\\\\")
        out.append(nxt)
        i += 2
    return "".join(out)


def _trim_after_top_level_value(text: str) -> str:
    """Trim stray trailing tokens after the first complete top-level JSON object/array."""
    start = -1
    for idx, ch in enumerate(text):
        if ch in {"{", "["}:
            start = idx
            break
    if start < 0:
        return text
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
            continue
        if in_string:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in {"{", "["}:
            depth += 1
        elif ch in {"}", "]"}:
            depth -= 1
            if depth == 0:
                end = idx + 1
                if text[end:].strip():
                    return text[:end]
                return text
    return text


def _balance_json_brackets_detail(text: str, *, max_missing: int = 8) -> tuple[str, bool]:
    """Close unterminated string/brackets and report whether closing was required."""
    stack: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_string:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in {"}", "]"} and stack and stack[-1] == ch:
            stack.pop()
    if in_string:
        base = text[:-1] if escaped and text.endswith("\\") else text
        return base + '"' + "".join(reversed(stack)), True
    if 0 < len(stack) <= max_missing:
        return text + "".join(reversed(stack)), True
    return text, False


def _balance_json_brackets(text: str, *, max_missing: int = 4) -> str:
    """Append missing closing braces/brackets (outside double-quoted strings)."""
    stack: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_string:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in {"}", "]"} and stack and stack[-1] == ch:
            stack.pop()
    if 0 < len(stack) <= max_missing and not in_string:
        return text + "".join(reversed(stack))
    return text


def repair_tool_arguments_json_detail(raw: str | None) -> tuple[dict[str, Any], str | None, bool]:
    """Parse tool-call JSON arguments, distinguishing format glitches from truncation.

    Returns ``(parsed_dict, error_message, was_truncated)``. Ordinary formatting
    repairs (code fences, invalid regex escapes, trailing garbage, trailing commas,
    single-quoted dicts) yield ``was_truncated=False``; payloads that needed an
    unterminated string or bracket closed yield ``was_truncated=True``.
    """
    text = str(raw or "").strip()
    if not text:
        return {}, None, False
    try:
        parsed = json.loads(text)
    except ValueError as first_exc:
        candidate = _strip_code_fences(text).strip()
        if "{" in candidate and not candidate.startswith("{"):
            start = candidate.find("{")
            if start >= 0:
                candidate = candidate[start:]
        candidate = _fix_invalid_json_escapes(candidate)
        candidate = _trim_after_top_level_value(candidate)
        candidate = _TRAILING_COMMA_RE.sub(r"\1", candidate)

        # Stage 1: non-truncation format repairs.
        parsed = None
        for loader in (json.loads, ast.literal_eval):
            try:
                parsed = loader(candidate)
                if not isinstance(parsed, dict):
                    return {}, "工具参数必须是 JSON 对象", False
                return parsed, None, False
            except (ValueError, SyntaxError):
                continue

        # Stage 2: truncation detection and closing attempt.
        balanced, was_closed = _balance_json_brackets_detail(candidate)
        balanced_clean = _TRAILING_COMMA_RE.sub(r"\1", balanced)
        try:
            parsed = json.loads(balanced_clean)
        except ValueError:
            return {}, f"JSON 参数解析失败: {first_exc}", False
        if not isinstance(parsed, dict):
            return {}, "工具参数必须是 JSON 对象", False
        return parsed, None, was_closed

    if not isinstance(parsed, dict):
        return {}, "工具参数必须是 JSON 对象", False
    return parsed, None, False


def repair_tool_arguments_json(raw: str | None) -> tuple[dict[str, Any], str | None]:
    """Parse tool-call JSON arguments with safe recovery for common LLM formatting glitches."""
    parsed, err, _was_truncated = repair_tool_arguments_json_detail(raw)
    return parsed, err


def _try_parse_json_value(raw: str) -> tuple[Any, bool]:
    stripped = raw.strip()
    if not stripped:
        return None, False
    cleaned = _TRAILING_COMMA_RE.sub(r"\1", _strip_code_fences(stripped).strip())
    for cand in (stripped, cleaned, _balance_json_brackets(cleaned)):
        try:
            return json.loads(cand), True
        except ValueError:
            continue
    try:
        return ast.literal_eval(cleaned), True
    except (ValueError, SyntaxError):
        return None, False


def _coerce_tool_arguments(tool: Any, raw_args: dict[str, Any]) -> dict[str, Any]:
    declared = getattr(tool, "inputs", None) or {}
    coerced: dict[str, Any] = {}
    forward = getattr(tool, "forward", None)
    accepts_var_kw = False
    sig_params: set[str] | None = None
    if callable(forward):
        try:
            sig = inspect.signature(forward)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            sig_params = set(sig.parameters.keys())
        except (TypeError, ValueError):
            pass

    for key, val in raw_args.items():
        if not accepts_var_kw and key not in declared and (sig_params is None or key not in sig_params):
            continue
        spec = declared.get(key) or {}
        declared_type = str(spec.get("type") or "").strip().lower()
        if declared_type in {"object", "dict"} and isinstance(val, str):
            parsed_obj, err = repair_tool_arguments_json(val)
            if err is None:
                val = parsed_obj
        elif declared_type in {"array", "list"}:
            if isinstance(val, str):
                parsed_val, ok = _try_parse_json_value(val)
                if ok and isinstance(parsed_val, list):
                    val = parsed_val
                elif val.strip():
                    val = [val]
            elif val is not None and not isinstance(val, list):
                val = [val]
        elif declared_type in {"integer", "int"} and not isinstance(val, bool):
            if isinstance(val, float) and val.is_integer():
                val = int(val)
            elif isinstance(val, str):
                s = val.strip()
                try:
                    val = int(s)
                except ValueError:
                    try:
                        f = float(s)
                        if f.is_integer():
                            val = int(f)
                    except ValueError:
                        pass
        elif declared_type in {"number", "float"} and not isinstance(val, bool):
            if isinstance(val, str):
                try:
                    val = float(val.strip())
                except ValueError:
                    pass
        elif declared_type in {"boolean", "bool"} and isinstance(val, str):
            low = val.strip().lower()
            if low in {"true", "1", "yes"}:
                val = True
            elif low in {"false", "0", "no"}:
                val = False
        elif declared_type in {"string", "str"} and isinstance(val, (int, float, bool)):
            val = "true" if val is True else ("false" if val is False else str(val))
        coerced[key] = val
    return coerced


def _serialize_tool_output(
    result: Any,
    max_chars: int | None,
    *,
    spill_dir: str | None = None,
    step: int = 1,
    tool_name: str = "tool",
    tool: Any | None = None,
) -> str:
    if result is None:
        return "(执行完成，无返回值)"
    from .output_budget import budget_structured_output, resolve_tool_output_budget

    effective_limit = resolve_tool_output_budget(tool_name, max_chars, tool=tool)
    if isinstance(result, str):
        text = result
    elif isinstance(result, (dict, list, tuple)):
        try:
            text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        except Exception:
            text = str(result)
        if effective_limit and effective_limit > 0 and len(text) > effective_limit:
            budgeted_obj, did_budget = budget_structured_output(
                result,
                total_chars=max(200, effective_limit - (260 if spill_dir else 40)),
            )
            if did_budget:
                spilled_name = (
                    _spill_to_work_dir(text, spill_dir=spill_dir, step=step, tool_name=tool_name)
                    if spill_dir
                    else None
                )
                if spilled_name and isinstance(budgeted_obj, dict):
                    meta = dict(budgeted_obj.get("_output_budget") or {})
                    meta["spill_file"] = spilled_name
                    budgeted_obj["_output_budget"] = meta
                try:
                    budgeted_text = json.dumps(
                        budgeted_obj, ensure_ascii=False, indent=2, default=str
                    )
                except Exception:
                    budgeted_text = ""
                if budgeted_text:
                    if spilled_name and not isinstance(budgeted_obj, dict):
                        budgeted_text = (
                            f"{budgeted_text}\n\n"
                            f'[完整输出已脱敏暂存至临时文件 "{spilled_name}"，可用 read_file/grep_files 查阅]'
                        )
                    if len(budgeted_text) <= effective_limit:
                        return budgeted_text
                    return _spill_and_truncate_output(
                        budgeted_text,
                        limit=effective_limit,
                        spill_dir=None if spilled_name else spill_dir,
                        step=step,
                        tool_name=tool_name,
                    )
    else:
        text = str(result)
    return _spill_and_truncate_output(
        text,
        limit=effective_limit,
        spill_dir=spill_dir,
        step=step,
        tool_name=tool_name,
    )


def _canonical_action_signature(tool_calls: list[NativeToolCall]) -> str:
    parts: list[tuple[str, str]] = []
    for tc in tool_calls:
        if tc.name == "run_python":
            try:
                args = json.loads(tc.arguments) if tc.arguments else {}
            except ValueError:
                args = {}
            code = _strip_code_fences(str(args.get("code") or tc.arguments or ""))
            try:
                norm = ast.dump(ast.parse(code), include_attributes=False)
            except SyntaxError:
                norm = code
            parts.append(("run_python", norm))
        else:
            try:
                parsed = json.loads(tc.arguments) if tc.arguments else {}
                norm_args = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
            except ValueError:
                norm_args = (tc.arguments or "").strip()
            parts.append((tc.name, norm_args))
    return json.dumps(parts, ensure_ascii=False)


def _run_tool_call_in_worker(
    tool: Any,
    coerced: dict[str, Any],
    tool_name: str,
    step_number: int,
    max_print_outputs_length: int,
    spill_dir: str | None,
    call_id: str = "",
) -> tuple[str, bool, Exception | None]:
    """Execute one concurrency-safe tool call inside a worker thread."""
    token = runtime_tool_call_id.set(str(call_id or ""))
    try:
        mutates = (
            bool(tool.is_mutating_call(coerced))
            if callable(getattr(tool, "is_mutating_call", None))
            else bool(getattr(tool, "mutates_state", False))
        )
        if is_read_only_mode() and mutates and not bool(getattr(tool, "handles_own_read_only", False)):
            raw_result = {
                "ok": False,
                "blocked": True,
                "error": f"当前会话处于「只读安全模式」，已拦截写操作工具 '{tool_name}'。",
            }
        else:
            raw_result = tool.forward(**coerced)
        output_text = _serialize_tool_output(
            raw_result,
            max_print_outputs_length,
            spill_dir=spill_dir,
            step=step_number,
            tool_name=tool_name,
            tool=tool,
        )
        return output_text, False, None
    except Exception as exc:
        from .native_events import HITLSuspendException

        if isinstance(exc, HITLSuspendException):
            return "", False, exc
        check_model_cancellation()
        return f"工具执行异常 ({type(exc).__name__}): {exc}", True, exc
    finally:
        runtime_tool_call_id.reset(token)


def partition_tool_call_batches(
    completed_calls: Sequence[NativeToolCall],
    is_concurrent_safe: Any,
) -> list[tuple[bool, list[NativeToolCall]]]:
    """Partition tool calls into contiguous parallel-safe batches preserving order."""
    batches: list[tuple[bool, list[NativeToolCall]]] = []
    for tc in completed_calls:
        is_safe = bool(is_concurrent_safe(tc))
        if is_safe and batches and batches[-1][0]:
            batches[-1][1].append(tc)
        else:
            batches.append((is_safe, [tc]))
    return batches


__all__ = [
    "MAX_SPILLED_TOOL_OUTPUT_CHARS",
    "TRUNCATED_ARGUMENTS_ERROR",
    "_balance_json_brackets",
    "_canonical_action_signature",
    "_coerce_tool_arguments",
    "_format_tool_display_code",
    "_run_tool_call_in_worker",
    "_serialize_tool_output",
    "_spill_and_truncate_output",
    "_spill_to_work_dir",
    "_strip_code_fences",
    "_try_parse_json_value",
    "partition_tool_call_batches",
    "repair_tool_arguments_json",
    "repair_tool_arguments_json_detail",
]
