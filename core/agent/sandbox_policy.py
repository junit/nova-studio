"""Reviewed Python policies. Dependency defaults must not silently widen them."""

import ast
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
import difflib
from functools import wraps
import importlib
import multiprocessing
import os
import sys
import threading
from typing import Any
from types import (
    AsyncGeneratorType,
    CodeType,
    CoroutineType,
    FrameType,
    GeneratorType,
    MappingProxyType,
    ModuleType,
    TracebackType,
)

AGENT_IMPORTS = (
    "base64", "bisect", "collections", "copy", "csv", "datetime",
    "decimal", "difflib", "hashlib", "heapq", "hmac", "itertools",
    "json", "math", "queue", "random", "re", "stat", "statistics",
    "textwrap", "time", "unicodedata",
)
# Preserve the locked evaluator's historical baseline for low-level callers
# passing [], but do not inherit new defaults from future dependency versions.
AGENT_BASE_IMPORTS = (
    "collections", "datetime", "itertools", "math", "queue",
    "random", "re", "stat", "statistics", "time", "unicodedata",
)
# Pure-data built-ins audited to expose no file/network/frame introspection.
SAFE_EXTRA_BUILTINS = MappingProxyType({
    "bin": bin,
    "bytearray": bytearray,
    "bytes": bytes,
    "format": format,
    "frozenset": frozenset,
    "hex": hex,
    "oct": oct,
    "repr": repr,
    "slice": slice,
})
# Pure standard-library modules preloaded into evaluator state ONLY when also
# present in evaluator.authorized_imports. Never widens the import allowlist.
PRELOADED_SAFE_MODULES = ("json", "re", "math", "datetime", "time", "csv")
SKILL_MODULE_ATTRIBUTES = MappingProxyType({
    "csv": frozenset({"reader", "writer", "DictReader", "DictWriter", "QUOTE_ALL", "QUOTE_MINIMAL"}),
    "datetime": frozenset({"datetime", "date", "time", "timedelta", "timezone"}),
    "json": frozenset({"dumps", "loads", "dump", "load", "JSONDecodeError"}),
    "math": frozenset({"ceil", "floor", "sqrt", "pi", "fabs", "isfinite", "isnan"}),
    "random": frozenset({"randint", "randrange", "choice", "choices", "sample", "shuffle", "random", "uniform"}),
    "re": frozenset({"compile", "match", "search", "sub", "findall", "split", "escape", "IGNORECASE"}),
    "time": frozenset({"time", "sleep", "strftime", "localtime", "gmtime"}),
})
SKILL_IMPORTS = frozenset(SKILL_MODULE_ATTRIBUTES)

# Frame, generator, coroutine, traceback and function introspection attributes
# do not use dunder names, so dunder-only filters miss them.
BLOCKED_INTROSPECTION_ATTRIBUTES = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom",
    "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "ag_await",
    "tb_frame", "tb_next",
    "f_back", "f_builtins", "f_code", "f_globals", "f_locals", "f_trace",
    "co_consts", "func_globals", "func_code", "im_func", "im_self", "im_class",
    # C-level str.format/format_map traverse arbitrary attributes past AST guards.
    "format", "format_map",
})

_BLOCKED_INTROSPECTION_TYPES = (
    FrameType,
    CodeType,
    TracebackType,
    GeneratorType,
    CoroutineType,
    AsyncGeneratorType,
    ModuleType,
)
_SENTINEL = object()


def _is_blocked_attr_name(name: str) -> bool:
    return (
        name in BLOCKED_INTROSPECTION_ATTRIBUTES
        or name.startswith("_")
        or (name.startswith("__") and name.endswith("__"))
    )


def _safe_getattr(obj: Any, name: str, default: Any = _SENTINEL):
    from smolagents.local_python_executor import InterpreterError

    if not isinstance(name, str):
        raise InterpreterError("getattr 属性名必须是字符串")
    if isinstance(obj, _BLOCKED_INTROSPECTION_TYPES):
        raise InterpreterError(f"安全拦截：禁止对内部运行时对象调用 getattr('{name}')")
    if _is_blocked_attr_name(name):
        raise InterpreterError(f"安全拦截：禁止访问内省或私有属性 '{name}'")
    try:
        value = getattr(obj, name)
    except AttributeError:
        if default is not _SENTINEL:
            return default
        raise
    if isinstance(value, _BLOCKED_INTROSPECTION_TYPES):
        raise InterpreterError(f"安全拦截：禁止通过 getattr 获取内部运行时对象 '{name}'")
    return value


def _safe_hasattr(obj: Any, name: str) -> bool:
    try:
        _safe_getattr(obj, name)
        return True
    except AttributeError:
        return False


def _blocked_setattr(*_args, **_kwargs):
    from smolagents.local_python_executor import InterpreterError

    raise InterpreterError("安全拦截：禁止在沙箱中调用 setattr")


def harden_static_tools(static_tools: dict | None) -> dict:
    """Replace dunder-only getattr/hasattr/setattr and inject safe pure builtins."""
    if static_tools is None:
        return {}
    for name, fn in SAFE_EXTRA_BUILTINS.items():
        static_tools.setdefault(name, fn)
    static_tools["getattr"] = _safe_getattr
    static_tools["hasattr"] = _safe_hasattr
    static_tools["setattr"] = _blocked_setattr
    static_tools.pop("delattr", None)
    return static_tools


# Non-essential math shortcuts and pure data builtins frequently shadowed by
# script variables (e.g. `exp`, `log`, `format`, `filter`, `type`, `min`, `max`).
SHADOWABLE_BASE_TOOLS: frozenset[str] = frozenset(
    {
        "acos",
        "asin",
        "atan",
        "atan2",
        "ceil",
        "cos",
        "degrees",
        "exp",
        "filter",
        "floor",
        "format",
        "log",
        "map",
        "max",
        "min",
        "next",
        "radians",
        "sin",
        "slice",
        "sqrt",
        "sum",
        "tan",
        "type",
    }
)


def _wrap_shadowable_builtin(fn: Any) -> Any:
    """Wrap C builtins moved into custom_tools so evaluate_call accepts them."""
    import builtins
    import inspect

    if inspect.getmodule(fn) is builtins and inspect.isbuiltin(fn):
        def _shadowable_wrapper(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        return _shadowable_wrapper
    return fn


def split_shadowable_tools(
    static_tools: dict | None,
    custom_tools: dict | None = None,
) -> tuple[dict, dict]:
    """Keep security/business tools immutable while allowing safe builtin shadowing."""
    hardened = harden_static_tools(static_tools)
    target_custom = custom_tools if custom_tools is not None else {}
    from smolagents import local_python_executor as lpe

    base_tools = getattr(lpe, "BASE_PYTHON_TOOLS", {}) or {}
    for name in list(hardened):
        if name not in SHADOWABLE_BASE_TOOLS:
            continue
        val = hardened[name]
        # Never move an explicitly injected business tool/function whose name
        # happens to collide with a shadowable builtin.
        is_builtin_default = (
            (name in base_tools and val is base_tools[name])
            or (name in SAFE_EXTRA_BUILTINS and val is SAFE_EXTRA_BUILTINS[name])
        )
        if is_builtin_default:
            hardened.pop(name, None)
            target_custom.setdefault(name, _wrap_shadowable_builtin(val))
    return hardened, target_custom


_MAX_UNPACKED_COLLECTION_ITEMS = 100_000
MAX_SANDBOX_FOR_ITERATIONS = 100_000
_sandbox_active_exceptions = threading.local()


def _current_max_for_iterations() -> int:
    runtime_mod = sys.modules.get("core.agent.executor_runtime")
    val = getattr(runtime_mod, "MAX_SANDBOX_FOR_ITERATIONS", MAX_SANDBOX_FOR_ITERATIONS)
    return int(val) if isinstance(val, int) and val > 0 else MAX_SANDBOX_FOR_ITERATIONS


def _active_exc_stack() -> list[BaseException]:
    stack = getattr(_sandbox_active_exceptions, "stack", None)
    if stack is None:
        stack = []
        _sandbox_active_exceptions.stack = stack
    return stack


def patch_local_python_executor() -> None:
    """Apply all reviewed LocalPythonExecutor semantic, safety, and limit patches idempotently."""
    from smolagents import local_python_executor as lpe

    # 0. Non-blocking timeout + while-loop cap (consolidated from executor_runtime.py)
    if not getattr(lpe, "_nova_timeout_patched", False):
        def _nonblocking_timeout(timeout_seconds: int):
            def decorator(func):
                @wraps(func)
                def wrapper(*args, **kwargs):
                    executor = ThreadPoolExecutor(max_workers=1)
                    future: Future = executor.submit(func, *args, **kwargs)
                    try:
                        return future.result(timeout=timeout_seconds)
                    except FuturesTimeoutError as exc:
                        future.cancel()
                        executor.shutdown(wait=False, cancel_futures=True)
                        raise lpe.ExecutionTimeoutError(
                            "Code execution exceeded the maximum execution time "
                            f"of {timeout_seconds} seconds"
                        ) from exc
                    except BaseException:
                        executor.shutdown(wait=True, cancel_futures=True)
                        raise
                    else:
                        executor.shutdown(wait=True, cancel_futures=True)

                return wrapper

            return decorator

        lpe.timeout = _nonblocking_timeout
        lpe._nova_timeout_patched = True

    if hasattr(lpe, "MAX_WHILE_ITERATIONS"):
        lpe.MAX_WHILE_ITERATIONS = min(
            lpe.MAX_WHILE_ITERATIONS,
            _current_max_for_iterations(),
        )

    # 1. Strict evaluate_name: never silently substitute a fuzzy-matched variable!
    if not getattr(lpe, "_nova_strict_name_patched", False):
        def _strict_evaluate_name(
            name: ast.Name,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ) -> Any:
            if name.id in state:
                return state[name.id]
            if name.id in static_tools:
                return lpe.safer_func(
                    static_tools[name.id],
                    static_tools=static_tools,
                    authorized_imports=authorized_imports,
                )
            if name.id in custom_tools:
                return custom_tools[name.id]
            if name.id in lpe.ERRORS:
                return lpe.ERRORS[name.id]
            close_matches = difflib.get_close_matches(name.id, list(state.keys()))
            msg = f"The variable `{name.id}` is not defined."
            if close_matches:
                msg += f" Did you mean: {', '.join(close_matches)}?"
            raise lpe.InterpreterError(msg)

        lpe.evaluate_name = _strict_evaluate_name
        lpe._nova_strict_name_patched = True

    # 3. Enhanced set_value: ast.List targets, *starred unpacking, and blocked attr guard
    if not getattr(lpe, "_nova_set_value_patched", False):
        def _enhanced_set_value(
            target: ast.AST,
            value: Any,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ) -> None:
            if isinstance(target, ast.Name):
                if target.id in static_tools:
                    raise lpe.InterpreterError(
                        f"Cannot assign to name '{target.id}': doing this would erase the existing tool!"
                    )
                state[target.id] = value
                return
            if isinstance(target, (ast.Tuple, ast.List)):
                if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
                    raise lpe.InterpreterError("Cannot unpack non-iterable value")
                items: list[Any] = []
                for item in value:
                    items.append(item)
                    if len(items) > _MAX_UNPACKED_COLLECTION_ITEMS:
                        raise lpe.InterpreterError("序列解包元素数量超出沙箱限制")
                starred_indices = [i for i, elem in enumerate(target.elts) if isinstance(elem, ast.Starred)]
                if len(starred_indices) > 1:
                    raise lpe.InterpreterError("Multiple starred expressions in assignment")
                if not starred_indices:
                    if len(target.elts) != len(items):
                        raise lpe.InterpreterError("Cannot unpack tuple of wrong size")
                    for elem, item in zip(target.elts, items):
                        _enhanced_set_value(elem, item, state, static_tools, custom_tools, authorized_imports)
                    return
                star_idx = starred_indices[0]
                before = target.elts[:star_idx]
                after = target.elts[star_idx + 1:]
                min_len = len(before) + len(after)
                if len(items) < min_len:
                    raise lpe.InterpreterError(
                        f"not enough values to unpack (expected at least {min_len}, got {len(items)})"
                    )
                for elem, item in zip(before, items[:len(before)]):
                    _enhanced_set_value(elem, item, state, static_tools, custom_tools, authorized_imports)
                mid_end = len(items) - len(after) if after else len(items)
                star_target = target.elts[star_idx]
                assert isinstance(star_target, ast.Starred)
                _enhanced_set_value(
                    star_target.value,
                    items[len(before):mid_end],
                    state,
                    static_tools,
                    custom_tools,
                    authorized_imports,
                )
                if after:
                    for elem, item in zip(after, items[mid_end:]):
                        _enhanced_set_value(elem, item, state, static_tools, custom_tools, authorized_imports)
                return
            if isinstance(target, ast.Subscript):
                obj = lpe.evaluate_ast(target.value, state, static_tools, custom_tools, authorized_imports)
                key = lpe.evaluate_ast(target.slice, state, static_tools, custom_tools, authorized_imports)
                obj[key] = value
                return
            if isinstance(target, ast.Attribute):
                if _is_blocked_attr_name(target.attr):
                    raise lpe.InterpreterError(f"安全拦截：禁止修改内省或私有属性 '{target.attr}'")
                obj = lpe.evaluate_ast(target.value, state, static_tools, custom_tools, authorized_imports)
                setattr(obj, target.attr, value)
                return
            raise lpe.InterpreterError(f"Assignment target {type(target).__name__} is not supported")

        lpe.set_value = _enhanced_set_value
        lpe._nova_set_value_patched = True

    # 4. Multi-generator expression support (reuses _evaluate_comprehensions)
    if not getattr(lpe, "_nova_genexp_patched", False):
        def _multi_evaluate_generatorexp(
            genexp: ast.GeneratorExp,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ):
            return lpe._evaluate_comprehensions(
                genexp.generators,
                lambda comp_state: lpe.evaluate_ast(
                    genexp.elt, comp_state, static_tools, custom_tools, authorized_imports
                ),
                state,
                static_tools,
                custom_tools,
                authorized_imports,
            )

        lpe.evaluate_generatorexp = _multi_evaluate_generatorexp
        lpe._nova_genexp_patched = True

    # 5. print(..., sep=..., end=...) keyword argument support
    if not getattr(lpe, "_nova_print_patched", False):
        orig_evaluate_call = lpe.evaluate_call

        def _print_aware_evaluate_call(
            call: ast.Call,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ) -> Any:
            if (
                isinstance(call.func, ast.Name)
                and call.func.id == "print"
                and "print" not in state
                and call.keywords
            ):
                args: list[Any] = []
                for arg in call.args:
                    if isinstance(arg, ast.Starred):
                        args.extend(lpe.evaluate_ast(arg.value, state, static_tools, custom_tools, authorized_imports))
                    else:
                        args.append(lpe.evaluate_ast(arg, state, static_tools, custom_tools, authorized_imports))
                kwargs: dict[str, Any] = {}
                for kw in call.keywords:
                    if kw.arg is None:
                        starred = lpe.evaluate_ast(kw.value, state, static_tools, custom_tools, authorized_imports)
                        if not isinstance(starred, Mapping):
                            raise TypeError(f"print() argument after ** must be a mapping, not {type(starred).__name__}")
                        kwargs.update(starred)
                    else:
                        kwargs[kw.arg] = lpe.evaluate_ast(kw.value, state, static_tools, custom_tools, authorized_imports)
                allowed_kw = {"sep", "end", "file", "flush"}
                unknown = set(kwargs) - allowed_kw
                if unknown:
                    raise TypeError(f"print() got unexpected keyword argument '{sorted(unknown)[0]}'")
                if kwargs.get("file") is not None:
                    raise lpe.InterpreterError("沙箱 print() 不支持自定义 file 输出目标")
                sep = kwargs.get("sep", " ")
                end = kwargs.get("end", "\n")
                if sep is None:
                    sep = " "
                if end is None:
                    end = "\n"
                if not isinstance(sep, str):
                    raise TypeError(f"sep must be None or a string, not {type(sep).__name__}")
                if not isinstance(end, str):
                    raise TypeError(f"end must be None or a string, not {type(end).__name__}")
                state["_print_outputs"] += sep.join(map(str, args)) + end
                return None
            return orig_evaluate_call(call, state, static_tools, custom_tools, authorized_imports)

        lpe.evaluate_call = _print_aware_evaluate_call
        lpe._nova_print_patched = True

    # 6. Bounded evaluate_for WITH for ... else support (consolidated from executor_runtime.py)
    if not getattr(lpe, "_nova_for_loop_patched", False):
        def _bounded_evaluate_for(
            for_loop: ast.For,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ) -> Any:
            result = None
            iterator = lpe.evaluate_ast(for_loop.iter, state, static_tools, custom_tools, authorized_imports)
            max_iters = _current_max_for_iterations()
            broke = False
            for iteration, counter in enumerate(iterator, start=1):
                if iteration > max_iters:
                    raise lpe.InterpreterError(
                        f"Maximum number of {max_iters} for-loop iterations exceeded"
                    )
                lpe.set_value(for_loop.target, counter, state, static_tools, custom_tools, authorized_imports)
                continued = False
                for node in for_loop.body:
                    try:
                        line_result = lpe.evaluate_ast(node, state, static_tools, custom_tools, authorized_imports)
                        if line_result is not None:
                            result = line_result
                    except lpe.BreakException:
                        broke = True
                        break
                    except lpe.ContinueException:
                        continued = True
                        break
                if broke:
                    break
                if continued:
                    continue
            if not broke and for_loop.orelse:
                for node in for_loop.orelse:
                    line_result = lpe.evaluate_ast(node, state, static_tools, custom_tools, authorized_imports)
                    if line_result is not None:
                        result = line_result
            return result

        lpe.evaluate_for = _bounded_evaluate_for
        lpe._nova_for_loop_patched = True

    # 7. evaluate_try (control-flow propagation + active exception stack) & bare raise
    if not getattr(lpe, "_nova_try_raise_patched", False):
        control_flow_types = tuple(
            cls
            for attr in ("BreakException", "ContinueException", "ReturnException", "FinalAnswerException")
            if isinstance((cls := getattr(lpe, attr, None)), type) and issubclass(cls, BaseException)
        )
        orig_evaluate_raise = lpe.evaluate_raise

        def _safe_evaluate_try(
            try_node: ast.Try,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ) -> None:
            try:
                for stmt in try_node.body:
                    lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)
            except control_flow_types:
                raise
            except Exception as exc:
                matched = False
                for handler in try_node.handlers:
                    if handler.type is None or isinstance(
                        exc,
                        lpe.evaluate_ast(handler.type, state, static_tools, custom_tools, authorized_imports),
                    ):
                        matched = True
                        if handler.name:
                            state[handler.name] = exc
                        stack = _active_exc_stack()
                        stack.append(exc)
                        try:
                            for stmt in handler.body:
                                lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)
                        finally:
                            stack.pop()
                        break
                if not matched:
                    raise exc
            else:
                if try_node.orelse:
                    for stmt in try_node.orelse:
                        lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)
            finally:
                if try_node.finalbody:
                    for stmt in try_node.finalbody:
                        lpe.evaluate_ast(stmt, state, static_tools, custom_tools, authorized_imports)

        def _safe_evaluate_raise(
            raise_node: ast.Raise,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str],
        ) -> None:
            if raise_node.exc is None:
                stack = _active_exc_stack()
                if stack:
                    raise stack[-1]
                raise lpe.InterpreterError("No active exception to re-raise")
            orig_evaluate_raise(raise_node, state, static_tools, custom_tools, authorized_imports)

        lpe.evaluate_try = _safe_evaluate_try
        lpe.evaluate_raise = _safe_evaluate_raise
        lpe._nova_try_raise_patched = True

    # 2, 8 & dict/sequence unpacking inside evaluate_ast
    if not getattr(lpe, "_nova_evaluate_ast_patched", False):
        orig_evaluate_ast = lpe.evaluate_ast

        def _enhanced_evaluate_ast(
            expression: ast.AST,
            state: dict[str, Any],
            static_tools: dict[str, Any],
            custom_tools: dict[str, Any],
            authorized_imports: list[str] = lpe.BASE_BUILTIN_MODULES,
        ) -> Any:
            is_named_expr = isinstance(expression, ast.NamedExpr)
            is_formatted_conv = (
                isinstance(expression, ast.FormattedValue) and expression.conversion in (114, 115, 97)
            )
            is_unpacked_dict = isinstance(expression, ast.Dict) and any(k is None for k in expression.keys)
            is_unpacked_seq = isinstance(expression, (ast.List, ast.Tuple, ast.Set)) and any(
                isinstance(elt, ast.Starred) for elt in expression.elts
            )
            if not (is_named_expr or is_formatted_conv or is_unpacked_dict or is_unpacked_seq):
                return orig_evaluate_ast(expression, state, static_tools, custom_tools, authorized_imports)

            if state.setdefault("_operations_count", {"counter": 0})["counter"] >= lpe.MAX_OPERATIONS:
                raise lpe.InterpreterError(
                    f"Reached the max number of operations of {lpe.MAX_OPERATIONS}. Maybe there is an infinite loop somewhere in the code, or you're just asking too many calculations."
                )
            state["_operations_count"]["counter"] += 1

            if is_named_expr:
                assert isinstance(expression, ast.NamedExpr)
                value = lpe.evaluate_ast(expression.value, state, static_tools, custom_tools, authorized_imports)
                lpe.set_value(expression.target, value, state, static_tools, custom_tools, authorized_imports)
                return value

            if is_formatted_conv:
                assert isinstance(expression, ast.FormattedValue)
                value = lpe.evaluate_ast(expression.value, state, static_tools, custom_tools, authorized_imports)
                if expression.conversion == 114:  # !r
                    value = repr(value)
                elif expression.conversion == 115:  # !s
                    value = str(value)
                elif expression.conversion == 97:  # !a
                    value = ascii(value)
                if not expression.format_spec:
                    return value
                format_spec = lpe.evaluate_ast(
                    expression.format_spec, state, static_tools, custom_tools, authorized_imports
                )
                return format(value, format_spec)

            if is_unpacked_dict:
                assert isinstance(expression, ast.Dict)
                result: dict[Any, Any] = {}
                for k_node, v_node in zip(expression.keys, expression.values):
                    if k_node is None:
                        val = lpe.evaluate_ast(v_node, state, static_tools, custom_tools, authorized_imports)
                        if not isinstance(val, Mapping):
                            raise TypeError(f"'{type(val).__name__}' object is not a mapping")
                        for sub_k, sub_v in val.items():
                            result[sub_k] = sub_v
                            if len(result) > _MAX_UNPACKED_COLLECTION_ITEMS:
                                raise lpe.InterpreterError("字典解包元素数量超出沙箱限制")
                    else:
                        key = lpe.evaluate_ast(k_node, state, static_tools, custom_tools, authorized_imports)
                        val = lpe.evaluate_ast(v_node, state, static_tools, custom_tools, authorized_imports)
                        result[key] = val
                        if len(result) > _MAX_UNPACKED_COLLECTION_ITEMS:
                            raise lpe.InterpreterError("字典解包元素数量超出沙箱限制")
                return result

            assert isinstance(expression, (ast.List, ast.Tuple, ast.Set))
            items: list[Any] = []
            for elt in expression.elts:
                if isinstance(elt, ast.Starred):
                    seq = lpe.evaluate_ast(elt.value, state, static_tools, custom_tools, authorized_imports)
                    for item in seq:
                        items.append(item)
                        if len(items) > _MAX_UNPACKED_COLLECTION_ITEMS:
                            raise lpe.InterpreterError("序列解包元素数量超出沙箱限制")
                else:
                    items.append(lpe.evaluate_ast(elt, state, static_tools, custom_tools, authorized_imports))
                    if len(items) > _MAX_UNPACKED_COLLECTION_ITEMS:
                        raise lpe.InterpreterError("序列解包元素数量超出沙箱限制")
            if isinstance(expression, ast.Tuple):
                return tuple(items)
            if isinstance(expression, ast.Set):
                return set(items)
            return items

        lpe.evaluate_ast = _enhanced_evaluate_ast
        lpe._nova_evaluate_ast_patched = True


_patch_local_python_executor = patch_local_python_executor


def scrub_worker_environment() -> None:
    """Remove host secrets and control-plane config variables from sandbox workers."""
    if multiprocessing.current_process().name == "MainProcess":
        return
    sensitive_tokens = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "AUTH", "DATABASE_URL", "DSN")
    for key in list(os.environ.keys()):
        upper = key.upper()
        if (
            upper.startswith("NOVA_STUDIO_")
            or upper.startswith("TC_STUDIO_")
            or upper.startswith("TIM_")
            or upper.startswith("OIDC_")
            or any(token in upper for token in sensitive_tokens)
        ):
            os.environ.pop(key, None)


def reject_blocked_introspection(code: str) -> None:
    """Reject non-dunder frame/code introspection attributes before evaluation."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in BLOCKED_INTROSPECTION_ATTRIBUTES:
            raise ValueError(f"安全拦截：禁止访问运行时内省属性 '{node.attr}'")


def create_local_evaluator(imports, **kwargs):
    from smolagents.local_python_executor import InterpreterError, LocalPythonExecutor

    _patch_local_python_executor()

    class _GuardedLocalPythonExecutor(LocalPythonExecutor):
        def send_tools(self, tools):
            super().send_tools(tools)
            split_shadowable_tools(self.static_tools, self.custom_tools)

        def __call__(self, code_action: str):
            try:
                reject_blocked_introspection(code_action)
            except ValueError as exc:
                raise InterpreterError(str(exc)) from exc
            for mod_name in PRELOADED_SAFE_MODULES:
                if mod_name in self.authorized_imports and mod_name not in self.state:
                    self.state[mod_name] = importlib.import_module(mod_name)
            return super().__call__(code_action)

    # LocalPythonExecutor adds BASE_BUILTIN_MODULES itself. Replace its resolved
    # list with an immutable tuple so runtime introspection cannot mutate it.
    evaluator = _GuardedLocalPythonExecutor(list(imports), **kwargs)
    evaluator.authorized_imports = tuple(dict.fromkeys((*AGENT_BASE_IMPORTS, *imports)))
    if getattr(evaluator, "static_tools", None) is not None:
        split_shadowable_tools(evaluator.static_tools, evaluator.custom_tools)
    return evaluator
