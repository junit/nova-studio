"""Native OpenAI tool-calling agent runtime with sandboxed ``run_python`` execution."""

from __future__ import annotations

import ast
import concurrent.futures
import contextvars
import inspect
import json
import logging
import queue
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..runtime_context import is_read_only_mode, runtime_tool_call_id
from .compaction import (
    FileOpsLedger,
    build_degraded_archive,
    check_summary_gaps,
    clear_old_tool_outputs,
    extract_critical_identifiers,
    extract_file_ops_from_rounds,
    render_file_ops_xml,
    repair_summary_with_gaps,
    select_cut_point,
)
from .execution_guard import RepeatedActionGuard
from .llm_types import TokenUsage
from .loop_hooks import AgentLoopHook, LoopHookContext, LoopHookRunner
from .prefix_divergence import PrefixDivergenceTracker
from .tool_dispatch import (
    MAX_SPILLED_TOOL_OUTPUT_CHARS,
    _balance_json_brackets,
    _canonical_action_signature,
    _coerce_tool_arguments,
    _format_tool_display_code,
    _run_tool_call_in_worker,
    _serialize_tool_output,
    _spill_and_truncate_output,
    _spill_to_work_dir,
    _strip_code_fences,
    _try_parse_json_value,
    partition_tool_call_batches,
    repair_tool_arguments_json,
)

from .context_runtime import (
    TokenCalibrator,
    build_native_history_messages,
    estimate_model_context_window,
    estimate_tools_tokens,
    fold_native_tool_rounds,
    is_context_overflow_error,
    sanitize_dangling_tool_calls,
)
from .model_parsing import strip_think_content
from .model_streaming import (
    NativeStreamDelta,
    NativeToolCall,
    _InlineThinkSplitter,
    check_model_cancellation,
)
from .multimodal import is_vision_unsupported_error

DEFAULT_DEFERRED_TOOL_THRESHOLD = 15
_CORE_TOOL_NAMES = frozenset(
    {
        "run_python",
        "search_tools",
        "cloud_call",
        "cloud_search_apis",
        "cloud_get_doc",
        "ask_user",
        "list_files",
        "read_file",
        "grep_files",
        "read_file_lines",
        "sandbox_shell",
        "inspect_image",
        "query_table",
        "search_knowledge",
        "update_plan",
        "web_search",
        "web_fetch",
        "browser_open",
        "browser_snapshot",
        "browser_screenshot",
        "browser_request_help",
        "browser_console",
        "browser_network",
    }
)

logger = logging.getLogger("tim.agent.native_agent")

_JSON_SCHEMA_TYPE_MAP = {
    "any": "string",
    "str": "string",
    "int": "integer",
    "float": "number",
    "dict": "object",
    "list": "array",
    "bool": "boolean",
}


@dataclass
class ReasoningDelta:
    delta: str


@dataclass
class AnswerStart:
    reset: bool = False


@dataclass
class AnswerDelta:
    delta: str


@dataclass
class ToolCallPreparing:
    step: int
    tool_name: str
    arg_chars: int = 0


@dataclass
class ToolCallStart:
    step: int
    tool_name: str
    call_id: str
    arguments: dict[str, Any]
    display_code: str


@dataclass
class ToolCallOutputDelta:
    step: int
    tool_name: str
    call_id: str
    delta: str


@dataclass
class ToolCallResult:
    step: int
    tool_name: str
    call_id: str
    output: str
    is_error: bool = False


@dataclass
class SteerInjected:
    step: int
    message: str


@dataclass
class FollowUpInjected:
    step: int
    message: str


@dataclass
class StepCompleted:
    step_number: int
    thought: str
    action_signature: str
    code_action: str | None
    observations: str
    error: Exception | None = None
    is_final_answer: bool = False
    ttft_ms: int | None = None
    llm_ms: int = 0
    tool_ms: int = 0
    prompt_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    prefix_diverged_at: str | None = None


@dataclass
class FinalAnswerEvent:
    content: str
    streamed: bool = False
    is_max_steps_reached: bool = False
    stop_reason: str = ""


class _SimpleMonitor:
    """Minimal token usage tracker compatible with AgentEngine metrics."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.last_prompt_tokens = 0

    def reset(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.last_prompt_tokens = 0

    def record(self, usage: TokenUsage | None) -> None:
        if not usage:
            return
        raw_in = getattr(usage, "input_tokens", 0) or 0
        raw_out = getattr(usage, "output_tokens", 0) or 0
        raw_cached = getattr(usage, "cached_input_tokens", 0) or 0
        if raw_in:
            self.last_prompt_tokens = int(raw_in)
        self.input_tokens += int(raw_in)
        self.output_tokens += int(raw_out)
        self.cached_input_tokens += int(raw_cached)

    def get_total_token_counts(self) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_input_tokens=self.cached_input_tokens,
        )


class _SimpleMemory:
    """Minimal conversation & step store for NativeToolCallingAgent."""

    def __init__(self) -> None:
        self.steps: list[Any] = []

    def reset(self) -> None:
        self.steps.clear()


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


class SearchToolsTool:
    """Dynamically search and activate deferred tools when the tool catalog is large."""

    name = "search_tools"
    concurrent_safe = True
    description = (
        "按关键词检索并激活当前会话中暂未展开的扩展工具（如记忆读写、自进化准则、脚本技能、MCP 扩展、协同调度、"
        "浏览器交互 browser_click/browser_type/browser_download/browser_close 等）。"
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
            haystack = f"{name} {desc} {param_names}".lower()
            if show_all:
                score = 1
            else:
                score = 0
                if raw_q in name.lower():
                    score += 10
                for tok in tokens:
                    if tok in name.lower():
                        score += 5
                    elif tok in desc.lower():
                        score += 3
                    elif tok in haystack:
                        score += 1
            if score > 0:
                candidates.append((score, name, tool))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        matched = candidates[:8]
        if not matched:
            available = sorted(n for n in self._agent.tools if n not in _CORE_TOOL_NAMES)
            return json.dumps(
                {"activated": [], "message": f"未匹配到 '{query}'，可用延迟工具: {', '.join(available)}"},
                ensure_ascii=False,
            )

        activated_items = []
        for _score, name, tool in matched:
            self._agent._activate_tool(name)
            params = list((getattr(tool, "inputs", None) or {}).keys())
            activated_items.append(
                {
                    "name": name,
                    "description": str(getattr(tool, "description", "") or "")[:160],
                    "parameters": params,
                }
            )
        return json.dumps(
            {
                "activated": activated_items,
                "hint": "以上工具已加载，下一轮可直接调用。",
            },
            ensure_ascii=False,
        )


class NativeToolCallingAgent:
    """OpenAI-compatible native tool-calling loop paired with container/remote PythonExecutor."""

    def __init__(
        self,
        tools: list[Any],
        model: Any,
        instructions: str = "",
        additional_authorized_imports: list[str] | None = None,
        max_print_outputs_length: int = 16000,
        max_steps: int = 15,
        stream_outputs: bool = False,
        executor: Any | None = None,
        final_answer_checks: list[Callable[..., Any]] | None = None,
        deferred_tool_threshold: int = DEFAULT_DEFERRED_TOOL_THRESHOLD,
        volatile_context: str = "",
        spill_dir: str | None = None,
        context_window: int | None = None,
        steer_drainer: Callable[[], list[str]] | None = None,
        max_steer_overruns: int = 1,
        follow_up_drainer: Callable[[], list[str]] | None = None,
        max_follow_up_overruns: int = 3,
        pre_compaction_flush: Callable[[int, list[dict[str, Any]], str], Any] | None = None,
        max_total_tokens: int = 0,
        initial_token_scale: float = 1.0,
        semantic_compactor: Callable[[list[dict[str, Any]]], str] | None = None,
        repeated_action_limit: int = 3,
        vision_bridge: Callable[[list[dict[str, Any]], str], tuple[str | None, str | None]] | None = None,
        hooks: list[AgentLoopHook] | None = None,
        checkpoint_saver: Callable[[dict[str, Any]], None] | None = None,
        initial_checkpoint: Mapping[str, Any] | None = None,
    ) -> None:
        self.model = model
        self.instructions = instructions or ""
        self.additional_authorized_imports = list(additional_authorized_imports or [])
        self.max_print_outputs_length = int(max_print_outputs_length or 16000)
        self.max_steps = max(1, int(max_steps or 1))
        self.stream_outputs = bool(stream_outputs)
        self.python_executor = executor
        self.final_answer_checks = list(final_answer_checks or [])
        self.deferred_tool_threshold = max(1, int(deferred_tool_threshold or DEFAULT_DEFERRED_TOOL_THRESHOLD))
        self.volatile_context = str(volatile_context or "").strip()
        self.spill_dir = str(spill_dir).strip() if spill_dir else None
        self.context_window = (
            int(context_window)
            if context_window
            else estimate_model_context_window(
                getattr(model, "model_id", None),
                getattr(model, "_provider", None),
                base_url=getattr(model, "api_base", None),
            )
        )
        safe_scale = float(initial_token_scale) if isinstance(initial_token_scale, (int, float)) and 0.3 <= float(initial_token_scale) <= 3.0 else 1.0
        self._token_calibrator = TokenCalibrator(scale=safe_scale)
        self._steer_drainer = steer_drainer
        self._max_steer_overruns = max(0, int(max_steer_overruns or 0))
        self._follow_up_drainer = follow_up_drainer
        self._max_follow_up_overruns = max(0, int(max_follow_up_overruns or 0))
        self._pre_compaction_flush = pre_compaction_flush
        self._compaction_epoch = 0
        self._max_total_tokens = max(0, int(max_total_tokens or 0))
        self.last_stop_reason: str = ""
        self._semantic_compactor = semantic_compactor
        self._repeated_action_limit = max(0, int(repeated_action_limit or 0))
        self._semantic_compacted_summary: str | None = None
        self._context_rewrites = 0
        self._overflow_compaction_level = 0
        self._current_step_number = 0
        self._auto_resume_attempts = 0
        self._restored_plan: list[dict[str, str]] = []
        self._initial_state_vars: list[str] = []

        self.state: dict[str, Any] = {}
        self.memory = _SimpleMemory()
        self.monitor = _SimpleMonitor()
        self.current_turn_images: list[dict[str, Any]] = []
        self.vision_fallback_notice: str = ""
        self.vision_bridge = vision_bridge
        self.vision_bridge_summary: str = ""

        self._sandbox_tools: dict[str, Any] = {tool.name: tool for tool in tools}
        self._sandbox_initialized = False
        self._activated_tools: set[str] = set()
        self._activated_tool_order: list[str] = []
        self._prefix_tracker = PrefixDivergenceTracker()
        self._hook_runner = LoopHookRunner(hooks or [])
        self._checkpoint_saver = checkpoint_saver
        self._initial_checkpoint = dict(initial_checkpoint) if isinstance(initial_checkpoint, Mapping) else None
        self._tool_clear_watermark: str | None = (
            str(self._initial_checkpoint.get("tool_clear_watermark")).strip() or None
            if self._initial_checkpoint and self._initial_checkpoint.get("tool_clear_watermark")
            else None
        )
        self._file_ops_ledger: FileOpsLedger = FileOpsLedger.from_dict(
            self._initial_checkpoint.get("file_ops") if self._initial_checkpoint else None
        )
        self._mid_run_checkpoint_saved = False

        self.run_python_tool = RunPythonTool(self)
        self.tools: dict[str, Any] = {}
        if self.python_executor is not None:
            self.tools[self.run_python_tool.name] = self.run_python_tool
        self.tools.update(self._sandbox_tools)
        self.search_tools_tool: SearchToolsTool | None = None
        if len(self.tools) > self.deferred_tool_threshold and "search_tools" not in self.tools:
            self.search_tools_tool = SearchToolsTool(self)
            self.tools[self.search_tools_tool.name] = self.search_tools_tool
        self._initial_deferred_names: list[str] = sorted(
            name for name in self.tools if name not in _CORE_TOOL_NAMES
        )
        self._tool_schemas = [tool_to_openai_schema(tool) for tool in self.tools.values()]

    def _activate_tool(self, name: str) -> None:
        if name in _CORE_TOOL_NAMES or name not in self.tools:
            return
        if name not in self._activated_tools:
            self._activated_tools.add(name)
        if name not in self._activated_tool_order:
            self._activated_tool_order.append(name)

    def register_dynamic_tools(self, tools: list[Any], *, activate: bool = True) -> list[str]:
        """Register additional runtime tools (e.g. discovered MCP tools) safely."""
        added: list[str] = []
        for tool in tools:
            name = str(getattr(tool, "name", "") or "").strip()
            if not name or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name):
                continue
            self.tools[name] = tool
            if activate:
                self._activate_tool(name)
            added.append(name)
        if added:
            self._tool_schemas = [tool_to_openai_schema(t) for t in self.tools.values()]
        return added

    def _describe_sandbox_symbols(self) -> tuple[list[str], list[str]]:
        funcs = {name for name in self._sandbox_tools if not name.startswith("_")}
        additional = getattr(self.python_executor, "additional_functions", None)
        if isinstance(additional, dict):
            funcs.update(name for name in additional if isinstance(name, str) and not name.startswith("_"))
        vars_ = sorted(
            name
            for name, val in self.state.items()
            if isinstance(name, str) and not name.startswith("_") and not callable(val)
        )
        return sorted(funcs), vars_

    def _build_tool_schemas(self) -> list[dict[str, Any]]:
        deferred_active = (
            self.search_tools_tool is not None
            and len(self.tools) > self.deferred_tool_threshold
        )
        core_ordered = [
            self.tools[name]
            for name in sorted(self.tools)
            if name in _CORE_TOOL_NAMES
        ]
        if deferred_active:
            ordered_names: list[str] = [
                name
                for name in self._activated_tool_order
                if name in self.tools and name not in _CORE_TOOL_NAMES and name in self._activated_tools
            ]
            ordered_set = set(ordered_names)
            for name in sorted(self._activated_tools):
                if name in self.tools and name not in _CORE_TOOL_NAMES and name not in ordered_set:
                    ordered_names.append(name)
                    ordered_set.add(name)
            dynamic_ordered = [self.tools[name] for name in ordered_names]
        else:
            dynamic_ordered = [
                self.tools[name]
                for name in sorted(self.tools)
                if name not in _CORE_TOOL_NAMES
            ]
        selected_tools = core_ordered + dynamic_ordered

        schemas = [tool_to_openai_schema(tool) for tool in selected_tools]
        funcs, _vars = self._describe_sandbox_symbols()
        for schema in schemas:
            fn = schema.get("function") or {}
            if fn.get("name") == self.run_python_tool.name:
                # Keep tool schemas invariant across turns so LLM prefix caching remains intact.
                # Dynamic sandbox variables are injected via the user turn (Layer 4) instead.
                extra_parts = []
                if funcs:
                    extra_parts.append(f"当前沙箱已预置函数：{', '.join(funcs)}")
                    sig_hints = _format_sandbox_signature_hints(funcs)
                    if sig_hints:
                        extra_parts.append(f"核心签名：{sig_hints}")
                extra_parts.append("沙箱不支持 dir()/globals()/locals()/vars()，请直接使用以上符号")
                fn["description"] = f"{fn.get('description', '')}\n{'；'.join(extra_parts)}。"
            elif deferred_active and self._initial_deferred_names and fn.get("name") == "search_tools":
                # Keep search_tools description frozen to the initial catalog so activating
                # deferred tools never mutates the leading tool schema prefix.
                fn["description"] = (
                    f"{fn.get('description', '')}\n"
                    f"可按需展开的扩展工具（{len(self._initial_deferred_names)} 项）：{', '.join(self._initial_deferred_names)}。"
                )
        return schemas

    def _ensure_sandbox_ready(self) -> None:
        if self.python_executor is None:
            return
        if not self._sandbox_initialized:
            if hasattr(self.python_executor, "send_tools"):
                self.python_executor.send_tools(dict(self._sandbox_tools))
            if hasattr(self.python_executor, "send_variables") and self.state:
                self.python_executor.send_variables(dict(self.state))
            self._sandbox_initialized = True

    def write_memory_to_messages(
        self,
        task_prompt: str,
        *,
        runtime_notice: str = "",
    ) -> list[dict[str, Any]]:
        """Assemble cache-stable system/history/user prefix plus folded tool rounds and trailing notices."""
        messages: list[dict[str, Any]] = []
        if self.instructions.strip():
            messages.append({"role": "system", "content": self.instructions})

        tool_rounds: list[dict[str, Any]] = []
        for step in self.memory.steps:
            if isinstance(step, dict) and "assistant_message" in step:
                tool_rounds.append(step)

        if tool_rounds:
            self._file_ops_ledger = extract_file_ops_from_rounds(
                tool_rounds,
                existing=self._file_ops_ledger,
            )

        for step in self.memory.steps:
            if isinstance(step, dict) and "assistant_message" in step:
                continue
            elif hasattr(step, "background_summary") and hasattr(step, "messages"):
                raw_history = getattr(step, "messages", None) or []
                bg_summary = getattr(step, "background_summary", "") or ""
                if self._overflow_compaction_level >= 2 and len(raw_history) > 2:
                    keep_budget = max(2000, int(self.context_window * 0.15))
                    cut = select_cut_point(raw_history, keep_recent_tokens=keep_budget)
                    compacted_slice = (
                        list(raw_history[: cut.cut_index])
                        if not cut.nothing_to_compact
                        else list(raw_history[:-2])
                    )
                    kept_history = (
                        list(raw_history[cut.cut_index :])
                        if not cut.nothing_to_compact
                        else list(raw_history[-2:])
                    )
                    if self._semantic_compacted_summary is None:
                        file_ops_block = render_file_ops_xml(self._file_ops_ledger)
                        if callable(self._pre_compaction_flush):
                            self._compaction_epoch += 1
                            try:
                                self._pre_compaction_flush(
                                    self._compaction_epoch,
                                    compacted_slice or list(raw_history[:-2]),
                                    file_ops_block,
                                )
                            except Exception as flush_exc:
                                logger.debug("Pre-compaction memory flush failed (ignored): %s", flush_exc)
                        degraded = False
                        summary_candidate = ""
                        if compacted_slice and callable(self._semantic_compactor):
                            try:
                                summary_candidate = (self._semantic_compactor(compacted_slice) or "").strip()
                            except Exception as exc:
                                logger.debug("Mid-run semantic compaction failed: %s", exc)
                                summary_candidate = ""
                        if not summary_candidate and (compacted_slice or cut.nothing_to_compact):
                            degraded_payload = build_degraded_archive(
                                compacted_slice or list(raw_history[:-2]),
                                file_ops_block=file_ops_block,
                            )
                            summary_candidate = str(degraded_payload.get("summary") or "")
                            degraded = True
                        elif summary_candidate:
                            source_ids = extract_critical_identifiers(compacted_slice)
                            gap_report = check_summary_gaps(summary_candidate, source_ids)
                            summary_candidate = repair_summary_with_gaps(
                                summary_candidate,
                                gap_report,
                                file_ops_block=file_ops_block,
                            )
                        self._semantic_compacted_summary = summary_candidate
                        if (
                            summary_candidate
                            and not self._mid_run_checkpoint_saved
                            and callable(self._checkpoint_saver)
                        ):
                            self._mid_run_checkpoint_saved = True
                            try:
                                self._checkpoint_saver(
                                    {
                                        "summary": summary_candidate,
                                        "file_ops": self._file_ops_ledger.to_dict(),
                                        "tool_clear_watermark": self._tool_clear_watermark,
                                        "degraded": degraded,
                                        "split_turn": bool(cut.split_turn),
                                        "updated_at": datetime.now(timezone.utc).isoformat(),
                                    }
                                )
                            except Exception as save_exc:
                                logger.debug("Failed to persist context checkpoint: %s", save_exc)
                    if self._semantic_compacted_summary:
                        bg_summary = (
                            f"{bg_summary}\n\n{self._semantic_compacted_summary}".strip()
                            if bg_summary
                            else self._semantic_compacted_summary
                        )
                    raw_history = kept_history
                messages.extend(
                    build_native_history_messages(
                        bg_summary,
                        raw_history,
                    )
                )

        effective_prompt = task_prompt
        if self.volatile_context:
            effective_prompt = f"{effective_prompt}\n\n{self.volatile_context}"
        if self._initial_state_vars and "当前沙箱已存变量" not in effective_prompt and "沙箱常驻运行时变量" not in effective_prompt:
            effective_prompt = (
                f"{effective_prompt}\n\n【当前沙箱已存变量】{', '.join(self._initial_state_vars)}"
            )
        if self.vision_bridge_summary:
            effective_prompt = (
                f"{effective_prompt}\n\n## 🖼️ VLM 旁路读图解析结果\n{self.vision_bridge_summary}"
            )
        if self.current_turn_images:
            user_content: Any = [{"type": "text", "text": effective_prompt}, *self.current_turn_images]
        else:
            user_content = effective_prompt
        messages.append({"role": "user", "content": user_content})

        clear_res = clear_old_tool_outputs(
            tool_rounds,
            existing_watermark=self._tool_clear_watermark,
            target_context_tokens=self.context_window,
            force=(self._overflow_compaction_level >= 1),
        )
        if clear_res.watermark_tool_call_id:
            self._tool_clear_watermark = clear_res.watermark_tool_call_id

        folded_rounds = fold_native_tool_rounds(
            clear_res.rounds,
            aggressive=(self._overflow_compaction_level >= 1),
        )
        messages.extend(folded_rounds)

        trailing_notices: list[str] = []
        if self._restored_plan:
            total = len(self._restored_plan)
            completed = sum(1 for item in self._restored_plan if item.get("status") == "completed")
            plan_lines = [f"【断点恢复任务清单（已完成 {completed}/{total}）】"]
            for item in self._restored_plan:
                plan_lines.append(f"- [{item.get('status', 'pending')}] {item.get('content', '')}")
            trailing_notices.append("\n".join(plan_lines))
        if self.vision_fallback_notice:
            trailing_notices.append(self.vision_fallback_notice)
        if self._overflow_compaction_level >= 1:
            trailing_notices.append(
                "上下文接近或超出模型窗口上限，已自动压缩较早步骤的原始输出，请基于保留的关键结论与最新观测继续完成任务。"
            )
        if runtime_notice.strip():
            trailing_notices.append(runtime_notice.strip())
        if trailing_notices:
            notice_block = "【运行时系统提示】\n" + "\n".join(trailing_notices)
            if not folded_rounds and isinstance(messages[-1].get("content"), str):
                messages[-1] = {
                    "role": "user",
                    "content": f"{messages[-1]['content']}\n\n{notice_block}",
                }
            else:
                messages.append({"role": "user", "content": notice_block})
        return sanitize_dangling_tool_calls(messages)

    def _is_call_concurrent_safe(self, tc: NativeToolCall) -> bool:
        tool = self.tools.get(tc.name)
        return bool(tool is not None and getattr(tool, "concurrent_safe", False))

    def _call_model_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | None = "auto",
        reasoning_effort: str | None = None,
    ) -> Iterator[NativeStreamDelta]:
        if self.stream_outputs and hasattr(self.model, "generate_native_stream"):
            target_fn = self.model.generate_native_stream
            extra = (
                {"reasoning_effort_override": reasoning_effort}
                if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
                else {}
            )
            yield from target_fn(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                **extra,
            )
            return

        if not self.stream_outputs and hasattr(self.model, "generate_native"):
            target_fn = self.model.generate_native
            extra = (
                {"reasoning_effort_override": reasoning_effort}
                if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
                else {}
            )
            resp = target_fn(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                **extra,
            )
            if resp.reasoning:
                yield NativeStreamDelta(reasoning=resp.reasoning)
            if resp.content:
                yield NativeStreamDelta(content=resp.content)
            if resp.tool_calls:
                yield NativeStreamDelta(
                    tool_calls=[
                        NativeToolCallDeltaProxy(idx, tc)
                        for idx, tc in enumerate(resp.tool_calls)
                    ]
                )
            yield NativeStreamDelta(token_usage=resp.token_usage)
            return

        # Fallback adapter for scripted mock models in tests.
        if self.stream_outputs and hasattr(self.model, "generate_stream"):
            target_fn = self.model.generate_stream
            extra = (
                {"reasoning_effort_override": reasoning_effort}
                if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
                else {}
            )
            splitter = _InlineThinkSplitter()
            for chunk in target_fn(
                messages,
                tools_to_call_from=list(self.tools.values()) if tools else None,
                **extra,
            ):
                usage = getattr(chunk, "token_usage", None)
                text = getattr(chunk, "content", None) or ""
                tc_deltas = getattr(chunk, "tool_calls", None)
                r_part, c_part = splitter.feed(text) if text else ("", "")
                converted_deltas = _adapt_tool_call_deltas(tc_deltas)
                if r_part or c_part or converted_deltas or usage:
                    yield NativeStreamDelta(
                        reasoning=r_part,
                        content=c_part,
                        tool_calls=converted_deltas,
                        token_usage=usage,
                    )
            rem_r, rem_c = splitter.flush()
            if rem_r or rem_c:
                yield NativeStreamDelta(reasoning=rem_r, content=rem_c)
            return

        target_fn = self.model.generate
        extra = (
            {"reasoning_effort_override": reasoning_effort}
            if reasoning_effort is not None and _supports_kwarg(target_fn, "reasoning_effort_override")
            else {}
        )
        msg = target_fn(
            messages,
            tools_to_call_from=list(self.tools.values()) if tools else None,
            **extra,
        )
        raw_content = getattr(msg, "content", None) or ""
        splitter = _InlineThinkSplitter()
        r_part, c_part = splitter.feed(raw_content)
        rem_r, rem_c = splitter.flush()
        reasoning = r_part + rem_r
        content = c_part + rem_c
        raw_tcs = getattr(msg, "tool_calls", None) or []
        if reasoning:
            yield NativeStreamDelta(reasoning=reasoning)
        if content:
            yield NativeStreamDelta(content=content)
        if raw_tcs:
            from .model_streaming import NativeToolCallDelta

            yield NativeStreamDelta(
                tool_calls=[
                    NativeToolCallDelta(
                        index=idx,
                        id=str(
                            getattr(tc, "id", None)
                            or (tc.get("id") if isinstance(tc, dict) else None)
                            or f"call_{idx}_{uuid.uuid4().hex[:8]}"
                        ),
                        name=str(
                            getattr(getattr(tc, "function", None), "name", None)
                            or (tc.get("function", {}).get("name") if isinstance(tc, dict) else None)
                            or ""
                        ),
                        arguments=str(
                            getattr(getattr(tc, "function", None), "arguments", None)
                            or (
                                tc.get("function", {}).get("arguments")
                                if isinstance(tc, dict)
                                else None
                            )
                            or "{}"
                        ),
                    )
                    for idx, tc in enumerate(raw_tcs)
                ]
            )
        usage = getattr(msg, "token_usage", None)
        if usage:
            yield NativeStreamDelta(token_usage=usage)

    def _drain_steers(self) -> list[str]:
        if not callable(self._steer_drainer):
            return []
        try:
            raw = self._steer_drainer() or []
        except Exception as exc:
            logger.debug("Failed to drain steering messages: %s", exc)
            return []
        return [str(item).strip() for item in raw if str(item or "").strip()]

    def _drain_follow_ups(self) -> list[str]:
        if not callable(self._follow_up_drainer):
            return []
        try:
            raw = self._follow_up_drainer() or []
        except Exception as exc:
            logger.debug("Failed to drain follow-up messages: %s", exc)
            return []
        return [str(item).strip() for item in raw if str(item or "").strip()]

    def _run_stream(self, task: str) -> Iterator[Any]:
        turn_state = {"final_content": "", "stop_reason": ""}
        try:
            yield from self._run_stream_body(task, turn_state)
        finally:
            self._hook_runner.on_turn_end(
                LoopHookContext(
                    step_number=self._current_step_number,
                    task=task,
                    final_content=turn_state["final_content"],
                    stop_reason=turn_state["stop_reason"],
                )
            )

    def _run_stream_body(self, task: str, turn_state: dict[str, str]) -> Iterator[Any]:
        emitted_any_answer = False
        _funcs, init_vars = self._describe_sandbox_symbols()
        self._initial_state_vars = init_vars
        repeated_guard = (
            RepeatedActionGuard(limit=self._repeated_action_limit)
            if self._repeated_action_limit > 0
            else None
        )

        step_number = max(0, int(self._current_step_number or 0))
        steer_overruns = 0
        follow_up_overruns = 0
        while step_number < self.max_steps + steer_overruns + follow_up_overruns:
            step_number += 1
            self._current_step_number = step_number
            check_model_cancellation()
            if self._max_total_tokens > 0 and step_number > 1:
                total_used = int(self.monitor.input_tokens or 0) + int(self.monitor.output_tokens or 0)
                if total_used >= self._max_total_tokens:
                    msg = (
                        f"本次执行已达到 Token 预算上限（已用 {total_used} / 上限 {self._max_total_tokens}），"
                        "已停止继续迭代并输出当前阶段结论。"
                    )
                    turn_state["final_content"] = msg
                    turn_state["stop_reason"] = "token_budget_exceeded"
                    self.last_stop_reason = "token_budget_exceeded"
                    yield FinalAnswerEvent(
                        content=msg,
                        streamed=False,
                        is_max_steps_reached=True,
                        stop_reason="token_budget_exceeded",
                    )
                    return
            round_ctx = LoopHookContext(step_number=step_number, task=task)
            round_notices = self._hook_runner.on_round_start(round_ctx)
            wire_messages = self.write_memory_to_messages(
                task,
                runtime_notice="\n".join(round_notices),
            )

            step_reasoning_parts: list[str] = []
            step_model_reasoning_parts: list[str] = []
            step_content_parts: list[str] = []
            step_provider_metadata: dict[str, Any] = {}
            pending_answer_chunks: list[str] = []
            pending_answer_chars = 0
            _answer_buffer_threshold = 160
            tool_acc: dict[int, dict[str, Any]] = {}
            streamed_this_step = False
            saw_tool_calls = False

            tool_schemas = self._build_tool_schemas()
            tool_tokens = estimate_tools_tokens(tool_schemas)
            if (
                self._overflow_compaction_level == 0
                and len(self.memory.steps) > 0
                and self._token_calibrator.calibrated_tokens(wire_messages, tool_tokens)
                > int(self.context_window * 0.85)
            ):
                self._overflow_compaction_level = 1
                self._context_rewrites += 1
                wire_messages = self.write_memory_to_messages(
                    task,
                    runtime_notice="\n".join(round_notices),
                )

            prefix_div = self._prefix_tracker.observe(
                str(getattr(self.model, "model_id", "") or ""),
                tool_schemas,
                wire_messages,
            )
            round_ctx.messages = wire_messages
            round_ctx.tool_schemas = tool_schemas
            round_ctx.prefix_diverged_at = prefix_div.diverged_at
            self._hook_runner.on_before_llm(round_ctx)

            step_prompt_tokens = 0
            step_cached_tokens = 0
            step_output_tokens = 0
            step_llm_start = time.monotonic()
            first_token_at: float | None = None

            def _consume_step_stream(step_messages: list[dict[str, Any]]):
                nonlocal emitted_any_answer, streamed_this_step, saw_tool_calls
                nonlocal pending_answer_chars, step_prompt_tokens, step_cached_tokens
                nonlocal step_output_tokens, first_token_at
                last_prepare_emit = 0.0
                last_prepare_chars = 0
                for delta in self._call_model_stream(
                    step_messages,
                    tools=tool_schemas,
                    tool_choice="auto",
                ):
                    check_model_cancellation()
                    if delta.token_usage:
                        self.monitor.record(delta.token_usage)
                        if delta.token_usage.input_tokens > 0:
                            step_prompt_tokens = max(
                                step_prompt_tokens,
                                int(delta.token_usage.input_tokens),
                            )
                        raw_cached = int(getattr(delta.token_usage, "cached_input_tokens", 0) or 0)
                        if raw_cached > 0:
                            step_cached_tokens = max(step_cached_tokens, raw_cached)
                        raw_out = int(getattr(delta.token_usage, "output_tokens", 0) or 0)
                        if raw_out > 0:
                            step_output_tokens = max(step_output_tokens, raw_out)
                    if first_token_at is None and (delta.reasoning or delta.content or delta.tool_calls):
                        first_token_at = time.monotonic()
                    provider_meta = getattr(delta, "provider_metadata", None)
                    if provider_meta:
                        for mk, mv in provider_meta.items():
                            if isinstance(mv, list) and isinstance(step_provider_metadata.get(mk), list):
                                step_provider_metadata[mk].extend(mv)
                            else:
                                step_provider_metadata[mk] = deepcopy(mv)
                    if delta.reasoning:
                        step_reasoning_parts.append(delta.reasoning)
                        step_model_reasoning_parts.append(delta.reasoning)
                        yield ReasoningDelta(delta=delta.reasoning)
                    if delta.tool_calls:
                        saw_tool_calls = True
                        if pending_answer_chunks:
                            preamble = "".join(pending_answer_chunks)
                            pending_answer_chunks.clear()
                            pending_answer_chars = 0
                            if preamble:
                                step_reasoning_parts.append(preamble)
                                yield ReasoningDelta(delta=preamble)
                        for tc_delta in delta.tool_calls:
                            entry = tool_acc.setdefault(
                                tc_delta.index,
                                {"id": "", "name": "", "arguments": "", "provider_metadata": {}},
                            )
                            if tc_delta.id:
                                entry["id"] = tc_delta.id
                            if tc_delta.name:
                                entry["name"] += tc_delta.name
                            if tc_delta.arguments:
                                entry["arguments"] += tc_delta.arguments
                            if tc_delta.provider_metadata:
                                entry["provider_metadata"].update(tc_delta.provider_metadata)
                        if self.stream_outputs:
                            total_arg_chars = sum(len(v["arguments"]) for v in tool_acc.values())
                            now_mono = time.monotonic()
                            if (
                                last_prepare_emit == 0.0
                                or (now_mono - last_prepare_emit) >= 3.0
                                or (total_arg_chars - last_prepare_chars) >= 2000
                            ):
                                active_name = next(
                                    (v["name"].strip() for v in reversed(list(tool_acc.values())) if v["name"].strip()),
                                    "",
                                )
                                last_prepare_emit = now_mono
                                last_prepare_chars = total_arg_chars
                                yield ToolCallPreparing(
                                    step=step_number,
                                    tool_name=active_name,
                                    arg_chars=total_arg_chars,
                                )
                    if delta.content:
                        step_content_parts.append(delta.content)
                        if self.stream_outputs and not saw_tool_calls:
                            if streamed_this_step:
                                yield AnswerDelta(delta=delta.content)
                            else:
                                pending_answer_chunks.append(delta.content)
                                pending_answer_chars += len(delta.content)
                                if pending_answer_chars > _answer_buffer_threshold:
                                    yield AnswerStart(reset=emitted_any_answer)
                                    emitted_any_answer = True
                                    streamed_this_step = True
                                    yield AnswerDelta(delta="".join(pending_answer_chunks))
                                    pending_answer_chunks.clear()
                                    pending_answer_chars = 0

            for _recovery_attempt in range(3):
                try:
                    yield from _consume_step_stream(wire_messages)
                    break
                except Exception as exc:
                    if (
                        step_number == 1
                        and self.current_turn_images
                        and not step_content_parts
                        and not tool_acc
                        and is_vision_unsupported_error(exc)
                    ):
                        pending_images = list(self.current_turn_images)
                        self.current_turn_images = []
                        if callable(self.vision_bridge):
                            yield ReasoningDelta(
                                delta="当前主模型不支持原生图片输入，正在调用 VLM 旁路模型解析图像...\n"
                            )
                            try:
                                vlm_desc, vlm_err = self.vision_bridge(pending_images, task)
                            except Exception as vlm_exc:
                                vlm_desc, vlm_err = None, str(vlm_exc)
                            if vlm_desc:
                                self.vision_bridge_summary = vlm_desc
                                self.vision_fallback_notice = (
                                    "主模型不支持原生视觉输入，已通过 VLM 旁路读图桥接提取图像内容并交由主模型继续推理。"
                                )
                            else:
                                self.vision_fallback_notice = (
                                    f"当前模型不支持原生图片视觉输入，且 VLM 旁路读图未成功（{vlm_err or '未配置'}），"
                                    "已降级为文本模式处理；可在模型配置中检查 VLM 旁路读图设置。"
                                )
                        else:
                            self.vision_fallback_notice = (
                                "当前模型不支持原生图片视觉输入，已自动降级为文本/OCR 摘要模式处理；"
                                "可在「模型配置 → 视觉旁路模型（VLM 读图桥接）」中启用旁路读图，或切换支持视觉的主模型。"
                            )
                        self._context_rewrites += 1
                        yield ReasoningDelta(delta=self.vision_fallback_notice + "\n")
                        wire_messages = self.write_memory_to_messages(task)
                        pending_answer_chunks.clear()
                        pending_answer_chars = 0
                        step_reasoning_parts.clear()
                        step_model_reasoning_parts.clear()
                        step_provider_metadata.clear()
                        saw_tool_calls = False
                        streamed_this_step = False
                        step_prompt_tokens = 0
                        continue
                    if (
                        not step_content_parts
                        and not tool_acc
                        and is_context_overflow_error(exc)
                        and self._overflow_compaction_level < 2
                    ):
                        self._overflow_compaction_level += 1
                        self._context_rewrites += 1
                        yield ReasoningDelta(
                            delta="⚠️ 请求上下文超出模型窗口上限，已自动压缩历史观测并重试当前步骤。\n"
                        )
                        wire_messages = self.write_memory_to_messages(task)
                        pending_answer_chunks.clear()
                        pending_answer_chars = 0
                        step_reasoning_parts.clear()
                        step_model_reasoning_parts.clear()
                        step_provider_metadata.clear()
                        saw_tool_calls = False
                        streamed_this_step = False
                        step_prompt_tokens = 0
                        continue
                    raise

            if step_prompt_tokens > 0:
                self._token_calibrator.observe(
                    wire_messages,
                    tool_tokens,
                    step_prompt_tokens,
                    self._context_rewrites,
                )

            step_reasoning = "".join(step_reasoning_parts).strip()
            step_content = strip_think_content("".join(step_content_parts)).strip()
            completed_calls = [
                NativeToolCall(
                    id=entry["id"] or f"call_{step_number}_{idx}_{uuid.uuid4().hex[:6]}",
                    name=entry["name"].strip(),
                    arguments=entry["arguments"] or "{}",
                    provider_metadata=entry.get("provider_metadata") or None,
                )
                for idx, (_, entry) in enumerate(sorted(tool_acc.items()))
                if entry["name"].strip()
            ]

            if pending_answer_chunks:
                buffered_text = "".join(pending_answer_chunks)
                pending_answer_chunks.clear()
                pending_answer_chars = 0
                if completed_calls:
                    step_reasoning_parts.append(buffered_text)
                    yield ReasoningDelta(delta=buffered_text)
                elif self.stream_outputs:
                    yield AnswerStart(reset=emitted_any_answer)
                    emitted_any_answer = True
                    streamed_this_step = True
                    yield AnswerDelta(delta=buffered_text)

            step_llm_ms = int((time.monotonic() - step_llm_start) * 1000)
            step_ttft_ms = (
                int((first_token_at - step_llm_start) * 1000)
                if first_token_at is not None
                else None
            )

            if completed_calls:
                step_tool_start = time.monotonic()
                model_reasoning = "".join(step_model_reasoning_parts).strip()
                assistant_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": step_content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": tc.arguments,
                            },
                            **({"_provider_metadata": tc.provider_metadata} if tc.provider_metadata else {}),
                        }
                        for tc in completed_calls
                    ],
                }
                if model_reasoning:
                    assistant_message["reasoning_content"] = model_reasoning
                if step_provider_metadata:
                    assistant_message["_provider_metadata"] = step_provider_metadata
                tool_messages: list[dict[str, Any]] = []
                obs_parts: list[str] = []
                step_error: Exception | None = None
                first_python_code: str | None = None

                # Partition into contiguous parallel-safe batches while preserving call ordering.
                batches = partition_tool_call_batches(
                    completed_calls, self._is_call_concurrent_safe
                )

                for is_safe_batch, batch_calls in batches:
                    if is_safe_batch and len(batch_calls) >= 2:
                        # Phase A: parse, validate, activate, and announce on the main thread.
                        prepared: list[
                            tuple[
                                NativeToolCall,
                                Any | None,
                                dict[str, Any] | None,
                                str | None,
                                Exception | None,
                            ]
                        ] = []
                        runnable_indices: list[int] = []
                        for tc in batch_calls:
                            check_model_cancellation()
                            parsed_args, repair_err = repair_tool_arguments_json(tc.arguments)
                            parse_error = f"工具 {tc.name} 的{repair_err}" if repair_err else None

                            display_code = _format_tool_display_code(tc.name, parsed_args)
                            yield ToolCallStart(
                                step=step_number,
                                tool_name=tc.name,
                                call_id=tc.id,
                                arguments=parsed_args,
                                display_code=display_code,
                            )

                            if parse_error:
                                prepared.append(
                                    (
                                        tc,
                                        None,
                                        None,
                                        f"参数错误: {parse_error}。请检查参数格式后重试。",
                                        ValueError(parse_error),
                                    )
                                )
                                continue

                            tool = self.tools[tc.name]
                            self._activate_tool(tc.name)
                            try:
                                coerced = _coerce_tool_arguments(tool, parsed_args)
                                if hasattr(tool, "_validate_inputs"):
                                    tool._validate_inputs(coerced)
                            except Exception as exc:
                                prepared.append(
                                    (
                                        tc,
                                        None,
                                        None,
                                        f"工具执行异常 ({type(exc).__name__}): {exc}",
                                        exc,
                                    )
                                )
                                continue

                            mutates = (
                                bool(tool.is_mutating_call(coerced))
                                if callable(getattr(tool, "is_mutating_call", None))
                                else bool(getattr(tool, "mutates_state", False))
                            )
                            guard_decision, guarded_args = self._hook_runner.run_tool_guards(
                                round_ctx,
                                tool_name=tc.name,
                                call_id=tc.id,
                                arguments=coerced,
                                mutates_state=mutates,
                            )
                            if guard_decision.action in {"deny", "ask"}:
                                block_reason = (
                                    guard_decision.reason
                                    or f"工具 '{tc.name}' 被安全守卫钩子拦截（{guard_decision.action}）"
                                )
                                blocked_payload = json.dumps(
                                    {
                                        "ok": False,
                                        "blocked": True,
                                        "guard_action": guard_decision.action,
                                        "error": block_reason,
                                    },
                                    ensure_ascii=False,
                                )
                                prepared.append(
                                    (
                                        tc,
                                        None,
                                        None,
                                        blocked_payload,
                                        PermissionError(block_reason),
                                    )
                                )
                                continue
                            if guarded_args != coerced:
                                try:
                                    if hasattr(tool, "_validate_inputs"):
                                        tool._validate_inputs(guarded_args)
                                    coerced = _coerce_tool_arguments(tool, guarded_args)
                                except Exception as exc:
                                    prepared.append(
                                        (
                                            tc,
                                            None,
                                            None,
                                            f"工具执行异常 ({type(exc).__name__}): 守卫钩子改写后的参数校验失败: {exc}",
                                            exc,
                                        )
                                    )
                                    continue
                                mutates = (
                                    bool(tool.is_mutating_call(coerced))
                                    if callable(getattr(tool, "is_mutating_call", None))
                                    else bool(getattr(tool, "mutates_state", False))
                                )
                            runnable_indices.append(len(prepared))
                            self._hook_runner.on_before_tool(
                                round_ctx,
                                tool_name=tc.name,
                                call_id=tc.id,
                                mutates_state=mutates,
                            )
                            prepared.append((tc, tool, coerced, None, None))

                        # Phase B: execute validated read-only calls concurrently with ContextVar propagation.
                        worker_results: dict[int, tuple[str, bool, Exception | None]] = {}
                        if runnable_indices:
                            max_workers = min(len(runnable_indices), 6)
                            executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
                            future_to_idx: dict[concurrent.futures.Future[Any], int] = {}
                            try:
                                for idx in runnable_indices:
                                    tc, tool, coerced, _, _ = prepared[idx]
                                    ctx = contextvars.copy_context()
                                    fut = executor.submit(
                                        ctx.run,
                                        _run_tool_call_in_worker,
                                        tool,
                                        coerced or {},
                                        tc.name,
                                        step_number,
                                        self.max_print_outputs_length,
                                        self.spill_dir,
                                        tc.id,
                                    )
                                    future_to_idx[fut] = idx

                                pending = set(future_to_idx.keys())
                                while pending:
                                    check_model_cancellation()
                                    done, pending = concurrent.futures.wait(pending, timeout=0.05)
                                    for fut in done:
                                        worker_results[future_to_idx[fut]] = fut.result()
                            except BaseException:
                                for fut in future_to_idx:
                                    fut.cancel()
                                executor.shutdown(wait=False, cancel_futures=True)
                                raise
                            else:
                                executor.shutdown(wait=True)

                        # Phase C: emit results and append tool_messages strictly in original order.
                        for idx, (tc, _, _, immediate_out, immediate_err) in enumerate(prepared):
                            if immediate_out is not None:
                                output_text = immediate_out
                                is_error = True
                                step_error = immediate_err
                            else:
                                output_text, is_error, exc_obj = worker_results[idx]
                                if exc_obj is not None:
                                    step_error = exc_obj
                            if tc.name == "update_plan" and not is_error:
                                self._restored_plan = []
                            yield ToolCallResult(
                                step=step_number,
                                tool_name=tc.name,
                                call_id=tc.id,
                                output=output_text,
                                is_error=is_error,
                            )
                            self._hook_runner.on_after_tool(
                                round_ctx,
                                tool_name=tc.name,
                                call_id=tc.id,
                                output=output_text,
                                is_error=is_error,
                            )
                            tool_messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "content": output_text,
                                    **({"is_error": True} if is_error else {}),
                                }
                            )
                            obs_parts.append(output_text)
                        continue

                    for tc in batch_calls:
                        check_model_cancellation()
                        parsed_args, repair_err = repair_tool_arguments_json(tc.arguments)
                        parse_error = f"工具 {tc.name} 的{repair_err}" if repair_err else None

                        display_code = (
                            _strip_code_fences(str(parsed_args.get("code") or tc.arguments or ""))
                            if tc.name == "run_python"
                            else _format_tool_display_code(tc.name, parsed_args)
                        )
                        if tc.name == "run_python" and first_python_code is None:
                            first_python_code = display_code

                        yield ToolCallStart(
                            step=step_number,
                            tool_name=tc.name,
                            call_id=tc.id,
                            arguments=parsed_args,
                            display_code=display_code,
                        )

                        is_error = False
                        if parse_error:
                            is_error = True
                            step_error = ValueError(parse_error)
                            output_text = f"参数错误: {parse_error}。请检查参数格式后重试。"
                        elif tc.name not in self.tools:
                            is_error = True
                            step_error = ValueError(f"未知工具: {tc.name}")
                            output_text = (
                                f"错误: 工具 `{tc.name}` 不存在或当前未启用。"
                                f"可用工具: {', '.join(self.tools.keys())}"
                            )
                        else:
                            tool = self.tools[tc.name]
                            self._activate_tool(tc.name)
                            try:
                                coerced = _coerce_tool_arguments(tool, parsed_args)
                                if hasattr(tool, "_validate_inputs"):
                                    tool._validate_inputs(coerced)
                                _call_id_token = runtime_tool_call_id.set(str(tc.id or ""))
                                try:
                                    mutates = (
                                        bool(tool.is_mutating_call(coerced))
                                        if callable(getattr(tool, "is_mutating_call", None))
                                        else bool(getattr(tool, "mutates_state", False))
                                    )
                                    guard_decision, guarded_args = self._hook_runner.run_tool_guards(
                                        round_ctx,
                                        tool_name=tc.name,
                                        call_id=tc.id,
                                        arguments=coerced,
                                        mutates_state=mutates,
                                    )
                                    if guard_decision.action in {"deny", "ask"}:
                                        is_error = True
                                        block_reason = (
                                            guard_decision.reason
                                            or f"工具 '{tc.name}' 被安全守卫钩子拦截（{guard_decision.action}）"
                                        )
                                        step_error = PermissionError(block_reason)
                                        raw_result = {
                                            "ok": False,
                                            "blocked": True,
                                            "guard_action": guard_decision.action,
                                            "error": block_reason,
                                        }
                                    else:
                                        if guarded_args != coerced:
                                            if hasattr(tool, "_validate_inputs"):
                                                tool._validate_inputs(guarded_args)
                                            coerced = _coerce_tool_arguments(tool, guarded_args)
                                            mutates = (
                                                bool(tool.is_mutating_call(coerced))
                                                if callable(getattr(tool, "is_mutating_call", None))
                                                else bool(getattr(tool, "mutates_state", False))
                                            )
                                        handles_own_ro = bool(getattr(tool, "handles_own_read_only", False))
                                        if is_read_only_mode() and mutates and not handles_own_ro:
                                            raw_result = {
                                                "ok": False,
                                                "blocked": True,
                                                "error": f"当前会话处于「只读安全模式」，已拦截写操作工具 '{tc.name}'。",
                                            }
                                        elif (
                                            tc.name == "run_python"
                                            and self.stream_outputs
                                            and hasattr(self.python_executor, "stream_stdout")
                                        ):
                                            self._hook_runner.on_before_tool(
                                                round_ctx,
                                                tool_name=tc.name,
                                                call_id=tc.id,
                                                mutates_state=mutates,
                                            )
                                            stdout_queue: queue.Queue[str | None] = queue.Queue()
                                            result_holder: dict[str, Any] = {}
                                            ctx = contextvars.copy_context()

                                            def _run_python_worker() -> None:
                                                try:
                                                    with self.python_executor.stream_stdout(stdout_queue.put):
                                                        result_holder["value"] = tool.forward(**coerced)
                                                except BaseException as worker_exc:
                                                    result_holder["error"] = worker_exc
                                                finally:
                                                    stdout_queue.put(None)

                                            runner = threading.Thread(
                                                target=ctx.run, args=(_run_python_worker,), daemon=True
                                            )
                                            runner.start()
                                            while True:
                                                check_model_cancellation()
                                                try:
                                                    chunk = stdout_queue.get(timeout=0.05)
                                                except queue.Empty:
                                                    if not runner.is_alive() and stdout_queue.empty():
                                                        break
                                                    continue
                                                if chunk is None:
                                                    break
                                                if chunk:
                                                    yield ToolCallOutputDelta(
                                                        step=step_number,
                                                        tool_name=tc.name,
                                                        call_id=tc.id,
                                                        delta=chunk,
                                                    )
                                            runner.join(timeout=1.0)
                                            if "error" in result_holder:
                                                raise result_holder["error"]
                                            raw_result = result_holder.get("value")
                                        else:
                                            self._hook_runner.on_before_tool(
                                                round_ctx,
                                                tool_name=tc.name,
                                                call_id=tc.id,
                                                mutates_state=mutates,
                                            )
                                            raw_result = tool.forward(**coerced)
                                finally:
                                    runtime_tool_call_id.reset(_call_id_token)
                                if tc.name == "run_python" and isinstance(raw_result, str) and len(raw_result) <= self.max_print_outputs_length:
                                    output_text = raw_result
                                else:
                                    output_text = _serialize_tool_output(
                                        raw_result,
                                        self.max_print_outputs_length,
                                        spill_dir=self.spill_dir,
                                        step=step_number,
                                        tool_name=tc.name,
                                    )
                            except Exception as exc:
                                check_model_cancellation()
                                is_error = True
                                step_error = exc
                                output_text = f"工具执行异常 ({type(exc).__name__}): {exc}"

                        if tc.name == "update_plan" and not is_error:
                            self._restored_plan = []
                        yield ToolCallResult(
                            step=step_number,
                            tool_name=tc.name,
                            call_id=tc.id,
                            output=output_text,
                            is_error=is_error,
                        )
                        self._hook_runner.on_after_tool(
                            round_ctx,
                            tool_name=tc.name,
                            call_id=tc.id,
                            output=output_text,
                            is_error=is_error,
                        )
                        tool_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": output_text,
                                **({"is_error": True} if is_error else {}),
                            }
                        )
                        obs_parts.append(output_text)

                step_tool_ms = int((time.monotonic() - step_tool_start) * 1000)
                step_entry: dict[str, Any] = {
                    "step_number": step_number,
                    "assistant_message": assistant_message,
                    "tool_messages": tool_messages,
                }
                steers = self._drain_steers()
                if steers:
                    joined_steer = "\n".join(steers)
                    step_entry["user_message"] = {
                        "role": "user",
                        "content": (
                            f"【用户运行中补充指令】\n{joined_steer}\n"
                            "请结合上述最新补充指令调整接下来的执行计划。"
                        ),
                    }
                    if step_number >= self.max_steps and steer_overruns < self._max_steer_overruns:
                        steer_overruns += 1
                self.memory.steps.append(step_entry)
                combined_obs = "\n\n".join(obs_parts).strip()
                step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature=_canonical_action_signature(completed_calls),
                    code_action=first_python_code,
                    observations=combined_obs,
                    error=step_error,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=step_tool_ms,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield step_event
                if repeated_guard is not None and repeated_guard.observe(step_event):
                    turn_state["final_content"] = (
                        "本次执行已停止：连续三步重复同一动作且结果没有变化，或持续遇到同一错误。"
                        "继续重试无法推进当前任务，因此已提前终止，未等待耗尽步数上限。"
                    )
                    turn_state["stop_reason"] = "repeated_action"
                    self.last_stop_reason = "repeated_action"
                    yield FinalAnswerEvent(
                        content=turn_state["final_content"],
                        streamed=False,
                        is_max_steps_reached=False,
                        stop_reason="repeated_action",
                    )
                    return
                if steers:
                    yield SteerInjected(step=step_number, message="\n".join(steers))
                continue

            # No tool calls: treat model content as a final natural-language answer.
            candidate = step_content
            check_error: Exception | None = None
            for check in self.final_answer_checks:
                try:
                    ok = check(candidate, self.memory, agent=self)
                except Exception as exc:
                    check_error = exc
                    break
                if ok is False:
                    check_name = getattr(check, "__name__", "final_answer_check")
                    check_error = ValueError(f"Check {check_name} returned False")
                    break

            if check_error is not None:
                check_name = getattr(check, "__name__", "final_answer_check") if self.final_answer_checks else "check"
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": f"Check {check_name} failed: {check_error}\n请根据上述校验要求调用对应工具或修正最终答复。",
                        },
                    }
                )
                check_step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations="",
                    error=check_error,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=0,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = check_step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield check_step_event
                if repeated_guard is not None and repeated_guard.observe(check_step_event):
                    turn_state["final_content"] = (
                        "本次执行已停止：连续三步重复同一动作且结果没有变化，或持续遇到同一错误。"
                        "继续重试无法推进当前任务，因此已提前终止，未等待耗尽步数上限。"
                    )
                    turn_state["stop_reason"] = "repeated_action"
                    self.last_stop_reason = "repeated_action"
                    yield FinalAnswerEvent(
                        content=turn_state["final_content"],
                        streamed=False,
                        is_max_steps_reached=False,
                        stop_reason="repeated_action",
                    )
                    return
                continue

            steers = self._drain_steers()
            if steers and (step_number < self.max_steps or steer_overruns < self._max_steer_overruns):
                if step_number >= self.max_steps:
                    steer_overruns += 1
                joined_steer = "\n".join(steers)
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": (
                                f"【用户运行中补充指令】\n{joined_steer}\n"
                                "请基于以上最新补充指令修正或继续完善回复。"
                            ),
                        },
                    }
                )
                steer_step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations=candidate,
                    error=None,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=0,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = steer_step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield steer_step_event
                yield SteerInjected(step=step_number, message=joined_steer)
                emitted_any_answer = True
                continue

            follow_ups = self._drain_follow_ups()
            if follow_ups and (
                step_number < self.max_steps or follow_up_overruns < self._max_follow_up_overruns
            ):
                if step_number >= self.max_steps:
                    follow_up_overruns += 1
                joined_fu = "\n".join(follow_ups)
                self.memory.steps.append(
                    {
                        "step_number": step_number,
                        "assistant_message": {
                            "role": "assistant",
                            "content": candidate or "(empty)",
                        },
                        "user_message": {
                            "role": "user",
                            "content": (
                                f"【用户排队后续指令】\n{joined_fu}\n"
                                "请基于上轮已完成的结论继续处理该后续指令。"
                            ),
                        },
                    }
                )
                fu_step_event = StepCompleted(
                    step_number=step_number,
                    thought=step_reasoning,
                    action_signature="",
                    code_action=None,
                    observations=candidate,
                    error=None,
                    is_final_answer=False,
                    ttft_ms=step_ttft_ms,
                    llm_ms=step_llm_ms,
                    tool_ms=0,
                    prompt_tokens=step_prompt_tokens,
                    cached_input_tokens=step_cached_tokens,
                    output_tokens=step_output_tokens,
                    prefix_diverged_at=prefix_div.diverged_at,
                )
                round_ctx.step_event = fu_step_event
                self._hook_runner.on_step_completed(round_ctx)
                yield fu_step_event
                yield FollowUpInjected(step=step_number, message=joined_fu)
                emitted_any_answer = True
                continue

            round_ctx.final_content = candidate
            revised_final = self._hook_runner.on_before_final(round_ctx)
            if revised_final is not None:
                candidate = revised_final
                round_ctx.final_content = candidate

            final_step_event = StepCompleted(
                step_number=step_number,
                thought=step_reasoning,
                action_signature="",
                code_action=None,
                observations=candidate,
                error=None,
                is_final_answer=True,
                ttft_ms=step_ttft_ms,
                llm_ms=step_llm_ms,
                tool_ms=0,
                prompt_tokens=step_prompt_tokens,
                cached_input_tokens=step_cached_tokens,
                output_tokens=step_output_tokens,
                prefix_diverged_at=prefix_div.diverged_at,
            )
            round_ctx.step_event = final_step_event
            self._hook_runner.on_step_completed(round_ctx)
            yield final_step_event
            turn_state["final_content"] = candidate
            self.last_stop_reason = ""
            yield FinalAnswerEvent(
                content=candidate,
                streamed=streamed_this_step,
                is_max_steps_reached=False,
            )
            return

        # Max steps reached: request one final tool-free summary directly in Markdown.
        check_model_cancellation()
        summary_instruction = {
            "role": "user",
            "content": (
                "已达到最大执行步数上限。请基于上面已执行工具收集到的全部数据和输出，"
                "直接用清晰专业的自然语言和 Markdown 向用户汇报结果与尚未完成的部分；"
                "不要再调用任何工具或输出可执行代码块。"
            ),
        }
        summary_messages = [*self.write_memory_to_messages(task), summary_instruction]
        summary_parts: list[str] = []
        streamed_summary = False
        for _summary_attempt in range(2):
            try:
                for delta in self._call_model_stream(
                    summary_messages,
                    tools=None,
                    tool_choice=None,
                    reasoning_effort="off",
                ):
                    check_model_cancellation()
                    if delta.token_usage:
                        self.monitor.record(delta.token_usage)
                    if delta.reasoning:
                        yield ReasoningDelta(delta=delta.reasoning)
                    if delta.content:
                        summary_parts.append(delta.content)
                        if self.stream_outputs:
                            if not streamed_summary:
                                yield AnswerStart(reset=emitted_any_answer)
                                emitted_any_answer = True
                                streamed_summary = True
                            yield AnswerDelta(delta=delta.content)
                break
            except Exception as exc:
                if (
                    not summary_parts
                    and _summary_attempt == 0
                    and is_context_overflow_error(exc)
                    and self._overflow_compaction_level < 2
                ):
                    self._overflow_compaction_level = 2
                    self._context_rewrites += 1
                    yield ReasoningDelta(
                        delta="⚠️ 汇总阶段上下文超出模型窗口上限，已深度压缩历史后重试。\n"
                    )
                    summary_messages = [*self.write_memory_to_messages(task), summary_instruction]
                    continue
                raise

        summary_text = strip_think_content("".join(summary_parts)).strip()
        final_ctx = LoopHookContext(step_number=self._current_step_number, task=task, final_content=summary_text, stop_reason="max_steps")
        revised_summary = self._hook_runner.on_before_final(final_ctx)
        if revised_summary is not None:
            summary_text = revised_summary
        turn_state["final_content"] = summary_text
        turn_state["stop_reason"] = "max_steps"
        self.last_stop_reason = "max_steps_reached"
        yield FinalAnswerEvent(
            content=summary_text,
            streamed=streamed_summary,
            is_max_steps_reached=True,
            stop_reason="max_steps_reached",
        )

    def run(
        self,
        task: str,
        *,
        stream: bool = False,
        reset: bool = True,
    ) -> Any:
        if reset:
            self.memory.reset()
            self.monitor.reset()
            self._prefix_tracker.reset()
            self._mid_run_checkpoint_saved = False
            self._semantic_compacted_summary = None
            self._current_step_number = 0
            self._auto_resume_attempts = 0
            self._restored_plan = []
        if stream:
            return self._run_stream(task)
        final_text = ""
        for event in self._run_stream(task):
            if isinstance(event, FinalAnswerEvent):
                final_text = event.content
        return final_text or "任务已处理。"

    def hydrate_from_checkpoint(self, state: Mapping[str, Any]) -> None:
        """Restore replayable safe-boundary state from a persisted ``StepCheckpointStore`` row."""
        if not isinstance(state, Mapping):
            return
        steps = state.get("memory_steps")
        if isinstance(steps, list):
            prefix = [
                s
                for s in self.memory.steps
                if not (isinstance(s, dict) and "assistant_message" in s)
            ]
            self.memory.steps = prefix + [deepcopy(s) for s in steps if isinstance(s, dict)]
        activated = state.get("activated_tool_order")
        if isinstance(activated, list):
            for name in activated:
                self._activate_tool(str(name))
        wm = state.get("tool_clear_watermark")
        if isinstance(wm, str) and wm.strip():
            self._tool_clear_watermark = wm.strip()
        file_ops = state.get("file_ops")
        if isinstance(file_ops, Mapping):
            self._file_ops_ledger = FileOpsLedger.from_dict(file_ops)
        step_num = state.get("step_number")
        if isinstance(step_num, int) and step_num >= 0:
            self._current_step_number = step_num
        if "auto_resume_attempts" in state:
            self._auto_resume_attempts = max(0, int(state.get("auto_resume_attempts") or 0))
        if state.get("force_context_compaction"):
            self._overflow_compaction_level = max(
                int(getattr(self, "_overflow_compaction_level", 0) or 0),
                1,
            )
        plan_items = state.get("plan")
        if isinstance(plan_items, list):
            from .tool_plan import normalize_plan_todos

            self._restored_plan = normalize_plan_todos(plan_items)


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


__all__ = [
    "AnswerDelta",
    "AnswerStart",
    "DEFAULT_DEFERRED_TOOL_THRESHOLD",
    "FinalAnswerEvent",
    "NativeToolCallingAgent",
    "ReasoningDelta",
    "RunPythonTool",
    "SearchToolsTool",
    "SteerInjected",
    "StepCompleted",
    "ToolCallOutputDelta",
    "ToolCallPreparing",
    "ToolCallResult",
    "ToolCallStart",
    "tool_to_openai_schema",
]
