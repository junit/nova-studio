"""Built-in native agent tools, schema conversion, and sandbox hint helpers.

Extracted verbatim from ``core/agent/native_agent.py``.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from ..runtime_context import is_read_only_mode
from .model_streaming import NativeToolCall
from .tool_dispatch import (
    _serialize_tool_output,
    _spill_and_truncate_output,
    _strip_code_fences,
)

if TYPE_CHECKING:
    from .native_agent import NativeToolCallingAgent

_CORE_TOOL_NAMES = frozenset(
    {
        "run_python",
        "search_tools",
        "discover_mcp_tools",
        "cloud_call",
        "cloud_search_apis",
        "cloud_get_doc",
        "ask_user",
        "list_files",
        "read_file",
        "grep_files",
        "read_file_lines",
        "sandbox_shell",
        "sandbox_ls",
        "sandbox_read",
        "sandbox_edit",
        "sandbox_write",
        "sandbox_diff",
        "inspect_image",
        "query_table",
        "search_knowledge",
        "read_knowledge_doc",
        "update_plan",
        "web_search",
        "web_fetch",
        "browser_open",
        "browser_snapshot",
        "browser_screenshot",
        "browser_click",
        "browser_type",
        "browser_scroll",
        "browser_press",
        "browser_hover",
        "browser_select",
        "browser_navigate",
        "browser_tabs",
        "browser_page_action",
        "browser_fill_secret",
        "browser_request_help",
        "browser_console",
        "browser_network",
    }
)

_JSON_SCHEMA_TYPE_MAP = {
    "any": "string",
    "str": "string",
    "int": "integer",
    "float": "number",
    "dict": "object",
    "list": "array",
    "bool": "boolean",
}


def _normalize_schema_property(name: str, raw_spec: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    spec = deepcopy(raw_spec) if isinstance(raw_spec, dict) else {"type": "string"}
    is_nullable = bool(spec.pop("nullable", False))

    if "anyOf" in spec and isinstance(spec["anyOf"], list):
        types: list[str] = []
        enum_vals = None
        for entry in spec.pop("anyOf"):
            if not isinstance(entry, dict):
                continue
            entry_type = str(entry.get("type") or "string")
            if entry_type == "null":
                is_nullable = True
                continue
            types.append(_JSON_SCHEMA_TYPE_MAP.get(entry_type, entry_type))
            if "enum" in entry:
                enum_vals = entry["enum"]
        if types:
            spec["type"] = types[0] if len(types) == 1 else types
        if enum_vals is not None:
            spec["enum"] = enum_vals

    raw_type = spec.get("type", "string")
    if isinstance(raw_type, str):
        spec["type"] = _JSON_SCHEMA_TYPE_MAP.get(raw_type, raw_type)

    if spec.get("type") == "array" and "items" not in spec:
        spec["items"] = {"type": "object"} if name == "questions" else {"type": "string"}

    return spec, is_nullable


def tool_to_openai_schema(tool: Any) -> dict[str, Any]:
    """Convert a Tool instance into strict OpenAI function-calling schema."""
    raw_json = getattr(tool, "raw_json_schema", None)
    if isinstance(raw_json, dict) and raw_json.get("type") == "object" and isinstance(raw_json.get("properties"), dict):
        params: dict[str, Any] = {
            "type": "object",
            "properties": raw_json["properties"],
        }
        if isinstance(raw_json.get("required"), list):
            params["required"] = [
                str(item) for item in raw_json["required"] if item in raw_json["properties"]
            ]
        return {
            "type": "function",
            "function": {
                "name": str(getattr(tool, "name", "")),
                "description": str(getattr(tool, "description", "") or getattr(tool, "name", "")),
                "parameters": params,
            },
        }
    raw_inputs = getattr(tool, "inputs", None) or {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for key, raw_spec in raw_inputs.items():
        norm_spec, is_nullable = _normalize_schema_property(key, raw_spec)
        properties[key] = norm_spec
        if not is_nullable:
            required.append(key)

    return {
        "type": "function",
        "function": {
            "name": str(getattr(tool, "name", "")),
            "description": str(getattr(tool, "description", "") or getattr(tool, "name", "")),
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


_MISSING_MODULE_RE = re.compile(r"ModuleNotFoundError:\s*No module named ['\"]([\w.]+)['\"]")
_STR_NOT_DICT_RE = re.compile(
    r"TypeError:\s*string indices must be integers"
    r"|AttributeError:\s*'str' object has no attribute '(?:get|items|keys|values)'"
)


def _sandbox_failure_hint(
    exc: BaseException,
    raw_code: str,
    *,
    funcs: list[str],
    authorized_imports: list[str],
) -> str | None:
    msg = str(exc or "")
    mod_match = _MISSING_MODULE_RE.search(msg)
    if mod_match:
        mod_name = mod_match.group(1)
        preinstalled = ", ".join(authorized_imports[:12]) or "pandas, numpy, openpyxl, pillow, pypdf, reportlab, python-docx, matplotlib"
        return (
            f"沙箱镜像未安装第三方库 '{mod_name}'，请使用 Python 标准库或镜像预装包（{preinstalled}），"
            "或改用内置 save_file / create_pdf_report / render_chart。"
        )
    if _STR_NOT_DICT_RE.search(msg):
        return (
            "沙箱工具函数（如 cloud_call / live_call / im_call）返回的是已解析的 dict/list，"
            "请直接 res.get(...) 取值，不要再对其 json.loads() 或按字符串索引。"
        )
    if isinstance(exc, SyntaxError) or "SyntaxError" in type(exc).__name__ or "SyntaxError" in msg:
        if "```" in raw_code or "final_answer(" in raw_code:
            return "run_python 只接受纯 Python 代码：请去掉 Markdown ``` 包裹，且直接用自然语言回复，不要调用 final_answer(...)。"
    return None


_CORE_SANDBOX_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("cloud_call", "cloud_call(action_or_path, payload={}, service=None)"),
    ("live_call", "live_call(action, payload={})"),
    ("im_call", "im_call(path, payload={})"),
    ("search_apis", "search_apis(keyword, service='all') -> [{api_id, action_or_command, name, ...}]"),
    ("get_doc", "get_doc(api_identifier) -> {api_id, action_or_command, sample_payload, fields: [...]}"),
    ("save_file", "save_file(filename, data, publish=False)"),
    ("publish_file", "publish_file(filename)"),
    ("create_pdf_report", "create_pdf_report(filename, title, content)  # 也兼容 (filename, content)"),
    ("list_files", "list_files() -> [{name, size, ...}]"),
    ("read_file", "read_file(file_path)"),
    ("render_chart", "render_chart(chart_type, title, labels, data)"),
    ("save_memory", "save_memory(key, content)"),
    ("recall_memory", "recall_memory(keyword='')"),
    ("web_fetch", "web_fetch(url)"),
)


def _ends_with_bare_expression(code: str) -> bool:
    """Return True only when the last top-level AST statement is a non-print expression."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return True
    if not tree.body:
        return False
    last_stmt = tree.body[-1]
    if not isinstance(last_stmt, ast.Expr):
        return False
    value = last_stmt.value
    if (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "print"
    ):
        return False
    return True


def _format_sandbox_signature_hints(funcs: list[str]) -> str:
    func_set = set(funcs)
    known_names = {name for name, _sig in _CORE_SANDBOX_SIGNATURES}
    hints = [sig for name, sig in _CORE_SANDBOX_SIGNATURES if name in func_set]
    dynamic_calls = [
        f"{name}(action_or_path, payload={{}})"
        for name in sorted(func_set)
        if name.endswith("_call") and name not in known_names
    ][:8]
    hints.extend(dynamic_calls)
    return "; ".join(hints)


class RunPythonTool:
    """Expose the sandboxed Python executor as a native function-calling tool."""

    name = "run_python"
    handles_own_read_only = True
    description = (
        "在隔离容器沙箱中执行批量接口查询、数据清洗、统计分析、图表/PDF/Excel/Word 产出等 Python 脚本。"
        "预装 pandas/numpy/openpyxl/pillow/pypdf/reportlab/python-docx/matplotlib，可读写 /work 临时目录，"
        "并已注入当前会话已授权的宿主工具和跨轮变量；请用 print(...) 输出核心数据供后续总结。"
    )
    inputs = {
        "code": {
            "type": "string",
            "description": "要执行的纯 Python 代码（不要包含 Markdown ``` 包裹）。",
        }
    }

    def __init__(self, agent: NativeToolCallingAgent) -> None:
        self._agent = agent

    def is_mutating_call(self, arguments: Mapping[str, Any] | None = None) -> bool:
        del arguments
        return not is_read_only_mode()

    def forward(self, code: str) -> str:
        clean_code = _strip_code_fences(code)
        if not clean_code:
            raise ValueError("Python 代码不能为空")
        executor = self._agent.python_executor
        if executor is None:
            raise RuntimeError("智能体未配置 Python 沙箱执行器")
        self._agent._ensure_sandbox_ready()
        if hasattr(executor, "send_variables") and self._agent.state:
            executor.send_variables(dict(self._agent.state))
        try:
            code_output = executor(clean_code)
        except Exception as exc:
            funcs, _ = self._agent._describe_sandbox_symbols()
            hint = _sandbox_failure_hint(
                exc,
                str(code or ""),
                funcs=funcs,
                authorized_imports=self._agent.additional_authorized_imports,
            )
            if hint and "【纠错提示】" not in str(exc):
                enriched_msg = f"{exc}\n【纠错提示】{hint}"
                try:
                    raise type(exc)(enriched_msg) from exc
                except TypeError:
                    raise RuntimeError(enriched_msg) from exc
            raise
        if isinstance(getattr(executor, "state", None), dict):
            self._agent.state.update(executor.state)

        parts: list[str] = []
        logs = getattr(code_output, "logs", "") or ""
        if logs.strip():
            parts.append(logs.rstrip())
        expr_out = getattr(code_output, "output", None)
        if expr_out is not None and str(expr_out).strip():
            # When the script already printed logs and did not end with a bare
            # expression (e.g. a trailing `for` loop evaluates its last body expr),
            # suppress the redundant trailing `返回值:` block.
            if not logs.strip() or _ends_with_bare_expression(clean_code):
                rendered = _serialize_tool_output(expr_out, None)
                if not parts or rendered.strip() != logs.strip():
                    parts.append(f"返回值:\n{rendered}")
        combined = "\n".join(parts).strip() or "(代码已执行完成，无标准输出)"
        return _spill_and_truncate_output(
            combined,
            limit=self._agent.max_print_outputs_length,
            spill_dir=self._agent.spill_dir,
            step=self._agent._current_step_number,
            tool_name="run_python",
        )


def _supports_kwarg(fn: Any, name: str) -> bool:
    """Return True when ``fn`` accepts keyword argument ``name`` or ``**kwargs``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _token_matches(token: str, text: str) -> bool:
    """Match short ASCII tokens on non-alphanumeric boundaries so 'ack' doesn't hit 'package'."""
    if not token or not text:
        return False
    if len(token) <= 4 and token.isascii() and token.isalnum():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", text))
    return token in text


class SearchToolsTool:
    """Dynamically search and activate deferred tools when the tool catalog is large."""

    name = "search_tools"
    concurrent_safe = True
    description = (
        "按关键词检索并激活当前会话中暂未展开的扩展工具（如记忆读写、自进化准则、脚本技能、MCP 扩展、协同调度、"
        "浏览器下载与关闭 browser_download/browser_close 等）。"
        "命中后下一轮即可直接按完整参数规范调用；传空或 'all' 可查看全部延迟工具。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "要查找的工具关键词或功能描述（留空或 'all' 列出全部延迟工具）",
            "nullable": True,
        }
    }

    def __init__(self, agent: NativeToolCallingAgent) -> None:
        self._agent = agent

    def is_mutating_call(self, arguments: Mapping[str, Any] | None = None) -> bool:
        del arguments
        return not is_read_only_mode()

    def forward(self, query: str | None = "") -> str:
        raw_q = (query or "").strip().lower()
        show_all = not raw_q or raw_q in {"all", "*"}
        tokens = [tok for tok in re.split(r"[\s,_./-]+", raw_q) if tok]
        candidates: list[tuple[int, str, Any]] = []

        for name, tool in sorted(self._agent.tools.items()):
            if name in _CORE_TOOL_NAMES:
                continue
            desc = str(getattr(tool, "description", "") or "")
            param_names = " ".join((getattr(tool, "inputs", None) or {}).keys())
            name_lower = name.lower()
            desc_lower = desc.lower()
            haystack = f"{name_lower} {desc_lower} {param_names.lower()}"
            if show_all:
                score = 1
            else:
                score = 0
                if _token_matches(raw_q, name_lower):
                    score += 10
                for tok in tokens:
                    if _token_matches(tok, name_lower):
                        score += 5
                    elif _token_matches(tok, desc_lower):
                        score += 3
                    elif _token_matches(tok, haystack):
                        score += 1
            if score > 0:
                candidates.append((score, name, tool))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        mcp_run = getattr(self._agent, "_mcp_connection_run", None)
        has_mcp_catalog = mcp_run is not None and hasattr(mcp_run, "search_catalog_tools")
        local_limit = 6 if (has_mcp_catalog and not show_all) else 8
        matched = candidates[:local_limit]
        activated_items = []
        activated_names: set[str] = set()
        for _score, name, tool in matched:
            self._agent._activate_tool(name)
            activated_names.add(name)
            params = list((getattr(tool, "inputs", None) or {}).keys())
            activated_items.append(
                {
                    "name": name,
                    "description": str(getattr(tool, "description", "") or "")[:160],
                    "parameters": params,
                }
            )

        # Always query deferred MCP tool catalogs (reserving slots) so large hubs stay discoverable.
        mcp_total_matched = 0
        if has_mcp_catalog and (not show_all or len(activated_items) < 8):
            try:
                mcp_limit = max(4, 10 - len(activated_items)) if not show_all else max(1, 8 - len(activated_items))
                mcp_res = mcp_run.search_catalog_tools(raw_q, limit=mcp_limit)
                mcp_total_matched = int(mcp_res.get("total_matched") or 0)
                for item in mcp_res.get("activated") or []:
                    if len(activated_items) >= 10:
                        break
                    t_name = str(item.get("tool_name") or "").strip()
                    if not t_name or t_name in activated_names:
                        continue
                    activated_names.add(t_name)
                    activated_items.append(
                        {
                            "name": t_name,
                            "description": f"[MCP {item.get('connection_name') or ''} · {item.get('remote_name') or ''}] {item.get('description') or ''}"[:160],
                            "parameters": list(item.get("parameters") or []),
                        }
                    )
            except Exception:
                pass

        if not activated_items:
            available = sorted(n for n in self._agent.tools if n not in _CORE_TOOL_NAMES)
            return json.dumps(
                {"activated": [], "message": f"未匹配到 '{query}'，可用延迟工具: {', '.join(available[:40])}"},
                ensure_ascii=False,
            )
        payload: dict[str, Any] = {
            "activated": activated_items,
            "hint": "以上工具已加载，下一轮可直接调用。",
        }
        if mcp_total_matched > len(activated_items):
            payload["mcp_total_matched"] = mcp_total_matched
        return json.dumps(payload, ensure_ascii=False)


def NativeToolCallDeltaProxy(index: int, tc: NativeToolCall):
    from .model_streaming import NativeToolCallDelta

    return NativeToolCallDelta(
        index=index,
        id=tc.id,
        name=tc.name,
        arguments=tc.arguments,
    )


def _adapt_tool_call_deltas(raw_deltas: Any) -> list[Any] | None:
    if not raw_deltas:
        return None
    from .model_streaming import NativeToolCallDelta

    converted: list[NativeToolCallDelta] = []
    for idx, d in enumerate(raw_deltas):
        if isinstance(d, NativeToolCallDelta):
            converted.append(d)
        elif isinstance(d, dict):
            fn = d.get("function") or {}
            converted.append(
                NativeToolCallDelta(
                    index=int(d.get("index", idx) or 0),
                    id=d.get("id"),
                    name=fn.get("name"),
                    arguments=fn.get("arguments"),
                )
            )
        else:
            fn = getattr(d, "function", None)
            converted.append(
                NativeToolCallDelta(
                    index=int(getattr(d, "index", idx) or 0),
                    id=getattr(d, "id", None),
                    name=getattr(fn, "name", None) if fn is not None else None,
                    arguments=getattr(fn, "arguments", None) if fn is not None else None,
                )
            )
    return converted
