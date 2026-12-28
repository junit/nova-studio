"""Distill reusable script skill drafts from agent troubleshooting turns."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .secret_redaction import redact_secrets
from .skill_security_scan import scan_script_skill

_API_CALL_RE = re.compile(
    r"""\b(?:live_call|im_call|cloud_call|[a-z0-9_]+_call)\s*\(\s*["']([^"']+)["']""",
    re.IGNORECASE,
)

_CANDIDATE_PARAM_DOCS: tuple[tuple[str, str], ...] = (
    ("GroupId", "群组 ID（如 @TGS#...）"),
    ("GroupIdList", "群组 ID 列表"),
    ("StreamName", "直播流名称"),
    ("DomainName", "推流或播放域名"),
    ("AppName", "直播应用名称（如 live）"),
    ("UserId", "用户账号 ID"),
    ("To_Account", "目标账号 ID"),
    ("Account", "账号 ID"),
    ("RoomId", "房间 ID"),
    ("keyword", "检索关键词"),
)

_PYTHON_CONTROL_LINES = frozenset({"return", "raise", "break", "continue", "pass"})


def _snake_identifier(raw: str) -> str:
    # Split camelCase/PascalCase and replace path/punctuators with underscores.
    s1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(raw or ""))
    s2 = re.sub(r"[^a-zA-Z0-9]+", "_", s1).strip("_").lower()
    s2 = re.sub(r"_+", "_", s2)
    return s2


def _derive_skill_name(
    code_text: str,
    user_prompt: str,
    existing_names: set[str],
) -> str:
    base = ""
    api_match = _API_CALL_RE.search(code_text)
    if api_match:
        target = api_match.group(1).strip("/")
        tail = target.split("/")[-1]
        snake = _snake_identifier(tail)
        if snake:
            base = f"skill_{snake}"
    if not base:
        ascii_words = re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", user_prompt)
        if ascii_words:
            base = f"skill_{_snake_identifier('_'.join(ascii_words[:3]))}"
    if not base:
        base = "skill_troubleshooting_workflow"

    base = re.sub(r"[^a-z0-9_]", "_", base.lower()).strip("_")
    if not base or not base[0].isalpha():
        base = f"skill_{base or 'workflow'}"
    base = base[:56].rstrip("_") or "skill_workflow"

    candidate = base
    suffix = 2
    while candidate in existing_names:
        cand_suffix = f"_{suffix}"
        candidate = f"{base[: 64 - len(cand_suffix)]}{cand_suffix}"
        suffix += 1
    return candidate


def _extract_input_schema(code_text: str) -> dict[str, str]:
    schema: dict[str, str] = {}
    for key, desc in _CANDIDATE_PARAM_DOCS:
        if re.search(rf"""["']{re.escape(key)}["']|\b{re.escape(key)}\s*=""", code_text):
            schema[key] = desc
    return schema


def _sanitize_body_lines(raw_code: str, *, step_idx: int) -> list[str]:
    safe_code = redact_secrets(str(raw_code or "").replace("\r\n", "\n").strip())
    if not safe_code:
        return []
    lines = [line.rstrip() for line in safe_code.split("\n")]
    out = [f"    # --- 历史执行步骤 {step_idx} ---"]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        # Avoid top-level return inside raw step snippet clobbering multi-step execution
        if re.match(r"^return\b", stripped) and not line.startswith(" "):
            expr = stripped[6:].strip() or "None"
            out.append(f"    last_result = {expr}")
        else:
            out.append(f"    {line}")
    return out


def _compose_python_code(
    *,
    blocks: list[str],
    user_prompt: str,
    assistant_content: str,
    input_schema: dict[str, str],
) -> str:
    safe_prompt = redact_secrets(str(user_prompt or "").strip()).replace("\n", " ")[:120]
    param_hints = ", ".join(input_schema.keys()) if input_schema else "按需传入 kwargs 参数"

    if blocks:
        body_sections: list[str] = [
            "def execute(**kwargs):",
            f'    """从排障会话沉淀：{safe_prompt or "复用执行流程"}（入参：{param_hints}）"""',
            "    last_result = None",
        ]
        for key in input_schema:
            body_sections.append(f'    # {key} = kwargs.get("{key}")')
        for idx, code in enumerate(blocks, 1):
            body_sections.extend(_sanitize_body_lines(code, step_idx=idx))
        body_sections.extend(
            [
                "",
                "    return {",
                '        "status": "ok",',
                '        "params": dict(kwargs),',
                '        "result": last_result,',
                "    }",
                "",
            ]
        )
        return "\n".join(body_sections)

    safe_summary = redact_secrets(str(assistant_content or "").strip())
    comment_lines: list[str] = []
    for line in safe_summary.split("\n"):
        cleaned = re.sub(r"\s+", " ", line).strip()[:100]
        if cleaned:
            comment_lines.append(f"    # {cleaned}")
            if len(comment_lines) >= 6:
                break
    skeleton = [
        "def execute(**kwargs):",
        f'    """从会话总结沉淀：{safe_prompt or "自动化排查草案"}"""',
        "    # 请补充实际云 API 调用（例如 cloud_call / live_call / im_call）：",
        *comment_lines,
        '    return {"status": "draft", "params": dict(kwargs)}',
        "",
    ]
    return "\n".join(skeleton)


def distill_script_skill_draft(
    *,
    user_prompt: str = "",
    assistant_content: str = "",
    code_blocks: Sequence[Mapping[str, Any]] | None = None,
    existing_names: Sequence[str] | set[str] | None = None,
    high_risk_keywords: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Assemble an AST-checked, security-scanned script skill draft from chat history."""
    used_blocks: list[str] = []
    for block in code_blocks or ():
        status = str(block.get("status") or "").strip().lower()
        code = str(block.get("code") or "").strip()
        if not code or status == "error":
            continue
        used_blocks.append(code)

    combined_source = "\n".join(used_blocks)
    existing_set = {str(n).strip() for n in (existing_names or ()) if str(n).strip()}
    name = _derive_skill_name(combined_source, str(user_prompt or ""), existing_set)
    input_schema = _extract_input_schema(combined_source)
    python_code = _compose_python_code(
        blocks=used_blocks,
        user_prompt=user_prompt,
        assistant_content=assistant_content,
        input_schema=input_schema,
    )

    desc_source = redact_secrets(str(user_prompt or assistant_content or "").strip())
    desc_source = re.sub(r"\s+", " ", desc_source).strip()
    description = (desc_source[:180] + "...") if len(desc_source) > 180 else (desc_source or "从会话排障过程沉淀的复用脚本技能")

    ast_error: str | None = None
    try:
        from .tools import _validate_skill_ast

        _validate_skill_ast(python_code)
    except (SyntaxError, ValueError) as exc:
        ast_error = str(exc)

    scan_report = scan_script_skill(
        python_code,
        high_risk_keywords=high_risk_keywords,
    )

    return {
        "draft": {
            "name": name,
            "description": description,
            "python_code": python_code,
            "input_schema": input_schema,
            "schema_format": "description-map",
        },
        "ast_error": ast_error,
        "security_scan": scan_report.to_dict(),
        "source_blocks_used": len(used_blocks),
    }


_VALID_SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    fenced = _CODE_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None
    return None


def refine_skill_draft_with_llm(
    distilled_bundle: Mapping[str, Any],
    *,
    llm_call: Callable[[str], str],
    user_prompt: str = "",
    assistant_content: str = "",
    high_risk_keywords: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Optionally refactor a deterministic skill draft with an LLM, failing safe to original.

    The LLM output is accepted only if it parses as valid JSON, contains valid
    Python with a top-level ``def run(...)`` function, fits within 64 KiB, and
    does not trigger a ``dangerous`` verdict from ``scan_script_skill``.
    """
    base = dict(distilled_bundle or {})
    draft = base.get("draft")
    if not isinstance(draft, Mapping):
        return base
    orig_code = str(draft.get("python_code") or "").strip()
    if not orig_code or not callable(llm_call):
        return base

    prompt = (
        "请把下面自动蒸馏的 Python 排障脚本草稿重构为更清晰、可复用的技能代码。\n"
        "硬性要求：\n"
        "1. 必须保留顶层函数 `def run(**kwargs):` 作为唯一入口，把硬编码参数提取到 kwargs 和 input_schema。\n"
        "2. 严禁包含任何密钥、token、密码、eval/exec/os.system/subprocess 等危险调用。\n"
        "3. 仅输出一个严格 JSON 对象，不要附加额外解释：\n"
        '{"name": "snake_case_name", "description": "简短中文描述", '
        '"input_schema": {"param": "说明"}, "python_code": "完整 Python 代码"}\n\n'
        f"原始用户需求：{redact_secrets(str(user_prompt or ''))[:600]}\n"
        f"原始结论摘要：{redact_secrets(str(assistant_content or ''))[:600]}\n"
        f"当前草案名称：{draft.get('name', '')}\n"
        f"当前草案代码：\n```python\n{redact_secrets(orig_code)[:8000]}\n```"
    )
    try:
        raw_reply = str(llm_call(prompt) or "")
    except Exception:
        return base

    parsed = _extract_json_object(raw_reply)
    if parsed is None:
        return base

    candidate_code = redact_secrets(str(parsed.get("python_code") or "").strip())
    if not candidate_code or len(candidate_code.encode("utf-8")) > 64_000:
        return base

    try:
        tree = ast.parse(candidate_code)
    except SyntaxError:
        return base
    if not any(isinstance(node, ast.FunctionDef) and node.name == "run" for node in tree.body):
        return base

    try:
        from .tools import _validate_skill_ast

        _validate_skill_ast(candidate_code)
    except (SyntaxError, ValueError):
        return base

    scan_report = scan_script_skill(candidate_code, high_risk_keywords=high_risk_keywords)
    if scan_report.verdict == "dangerous":
        return base

    raw_name = str(parsed.get("name") or "").strip().lower()
    next_name = raw_name if _VALID_SKILL_NAME_RE.match(raw_name) else str(draft.get("name") or "skill_workflow")
    raw_desc = redact_secrets(str(parsed.get("description") or "").strip())
    next_desc = raw_desc[:240] if raw_desc else str(draft.get("description") or "")
    raw_schema = parsed.get("input_schema")
    next_schema: dict[str, str] = {}
    if isinstance(raw_schema, Mapping):
        for k, v in list(raw_schema.items())[:20]:
            ck = str(k or "").strip()[:64]
            if ck:
                next_schema[ck] = redact_secrets(str(v or "").strip())[:160]
    else:
        next_schema = dict(draft.get("input_schema") or {})

    next_draft = dict(draft)
    next_draft.update(
        {
            "name": next_name,
            "description": next_desc,
            "python_code": candidate_code,
            "input_schema": next_schema,
            "refined_by_llm": True,
        }
    )
    return {
        **base,
        "draft": next_draft,
        "ast_error": None,
        "security_scan": scan_report.to_dict(),
    }


__all__ = ["distill_script_skill_draft", "refine_skill_draft_with_llm"]
