"""Model-output parsing helpers (self-owned, zero smolagents dependency)."""

from __future__ import annotations

import ast
import logging
import re

from .llm_types import AgentParsingError


logger = logging.getLogger("tim.agent.model_parsing")

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<think>[\s\S]*$", re.IGNORECASE)
_STRAY_THINK_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
_HALLUCINATED_CALLING_TOOLS_RE = re.compile(r"Calling tools:\s*\[[\s\S]*$")
_MAX_PARSE_ERROR_INPUT_CHARS = 4000


def strip_think_content(text: str) -> str:
    """Remove <think>...</think>, unclosed <think> tails, and stray think tags."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", str(text))
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    cleaned = _STRAY_THINK_TAG_RE.sub("", cleaned)
    return cleaned.strip()


def sanitize_step_model_output(text: str) -> str:
    """Strip reasoning envelopes and hallucinated Calling tools suffixes from step output."""
    if not text:
        return ""
    cleaned = strip_think_content(text)
    cleaned = _HALLUCINATED_CALLING_TOOLS_RE.sub("", cleaned)
    return cleaned.strip()


def _is_valid_python(code: str) -> bool:
    if not code or not code.strip():
        return False
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _extract_outermost_valid_block(
    candidate: str,
    open_pattern: str,
    close_pattern: str,
) -> str | None:
    try:
        open_match = re.search(open_pattern, candidate, re.DOTALL)
        if not open_match:
            return None
        tail = candidate[open_match.end() :]
        close_starts = [m.start() for m in re.finditer(close_pattern, tail, re.DOTALL)]
    except re.error:
        return None
    for rel_end in reversed(close_starts):
        snippet = tail[:rel_end].strip()
        if _is_valid_python(snippet):
            return snippet
    return None


def _primary_parse_code_blobs(text: str, code_block_tags: tuple[str, str]) -> str:
    open_tag, close_tag = code_block_tags
    pattern = rf"{re.escape(open_tag)}([\s\S]*?){re.escape(close_tag)}"
    matches = re.findall(pattern, text)
    if not matches:
        # Also allow regex patterns passed directly as tags (legacy behavior)
        matches = re.findall(rf"{open_tag}([\s\S]*?){close_tag}", text)
    if not matches:
        outer = _extract_outermost_valid_block(
            text,
            r"```(?:python|py)\b[^\n]*\n",
            r"\n```(?=\s|$)",
        )
        if outer is not None:
            return outer
        pattern_fence = r"```(?:python|py)?\s*\n([\s\S]*?)\n```"
        matches = re.findall(pattern_fence, text)
    if not matches:
        raise AgentParsingError(
            f"Error in code parsing:\nYour code snippet is invalid, because the regex pattern {pattern} was not found in it."
        )
    return "\n\n".join(m.strip() for m in matches if m.strip())


def _extract_code_candidate(
    candidate: str,
    code_block_tags: tuple[str, str],
) -> str | None:
    if not candidate:
        return None
    try:
        primary = _primary_parse_code_blobs(candidate, code_block_tags)
    except Exception as parse_error:
        logger.debug("Primary code parser failed: %s", parse_error)
    else:
        if _is_valid_python(primary):
            return primary
        for open_pat, close_pat in (
            (re.escape(code_block_tags[0]), re.escape(code_block_tags[1])),
            (code_block_tags[0], code_block_tags[1]),
            (r"```(?:python|py)\b[^\n]*\n", r"\n```(?=\s|$)"),
        ):
            recovered = _extract_outermost_valid_block(candidate, open_pat, close_pat)
            if recovered is not None:
                return recovered
        return primary

    dsml_match = re.search(
        r"<parameter name=[\"\']code[\"\']>([\s\S]*?)</parameter>",
        candidate,
    )
    if dsml_match:
        code = dsml_match.group(1).strip()
        if code:
            return code

    tag_match = re.search(
        r"<(?:code|python|execute)>([\s\S]*?)</(?:code|python|execute)>",
        candidate,
        re.IGNORECASE,
    )
    if tag_match:
        code = tag_match.group(1).strip()
        if code:
            return code

    return None


def robust_parse_code_blobs(text: str, code_block_tags: tuple[str, str]) -> str:
    """Parse standard, XML, and provider-native Python code blocks."""
    outside_think = strip_think_content(text)
    if outside_think:
        extracted = _extract_code_candidate(outside_think, code_block_tags)
        if extracted is not None:
            return extracted

    without_closed_think = _THINK_BLOCK_RE.sub("", str(text or ""))
    has_unclosed_think = bool(_UNCLOSED_THINK_RE.search(without_closed_think))
    if not has_unclosed_think:
        extracted = _extract_code_candidate(text, code_block_tags)
        if extracted is not None:
            return extracted

    if outside_think:
        error_source = outside_think[:_MAX_PARSE_ERROR_INPUT_CHARS]
    elif has_unclosed_think:
        error_source = "模型思考过程未闭合，未在思考链外输出正式代码块"
    else:
        error_source = str(text or "")[:_MAX_PARSE_ERROR_INPUT_CHARS]
    return _primary_parse_code_blobs(error_source, code_block_tags)


def install_code_parser() -> None:
    """Compatibility no-op: code parsing is now self-owned."""
    return None


def install_stream_optimizations() -> None:
    """Compatibility no-op: Rich Live rendering is no longer used."""
    return None


__all__ = [
    "install_code_parser",
    "install_stream_optimizations",
    "robust_parse_code_blobs",
    "sanitize_step_model_output",
    "strip_think_content",
]
