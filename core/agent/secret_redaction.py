"""Unified credential and secret redaction for agent memory, guidelines, summaries, and spills."""

from __future__ import annotations

import re
from typing import Any

_PLACEHOLDER_PREFIXES = ("[redacted", "<redacted", "redacted", "***", "...")

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_KNOWN_SECRET_PREFIX_RE = re.compile(
    r"\b(?:"
    r"AKID[A-Za-z0-9]{20,}"
    r"|sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{20,}"
    r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{16,}"
    r")\b"
)
_AUTH_HEADER_RE = re.compile(
    r"\b(Bearer|Basic)\s+([A-Za-z0-9._\-+/=]{16,})",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(
    r"(https?://)([^:@/\s]{1,64}):([^@/\s]{4,128})@",
    re.IGNORECASE,
)
_URL_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api_?key|token|access_?token|secret|secret_?key|secret_?id|sig|signature|usersig|txsecret|password|passwd|auth)=)([^&#\s]{6,})",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"""(["']?(?:api_?key|secret_?key|secret_?id|access_?token|refresh_?token|private_?key|password|passwd|usersig|txsecret|sdk_?secret_?key|authorization)["']?\s*[:=]\s*["']?)([A-Za-z0-9._\-+/=]{12,})(["']?)""",
    re.IGNORECASE,
)


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    if not low:
        return True
    if low.startswith(_PLACEHOLDER_PREFIXES):
        return True
    if set(low) <= {"*", "."}:
        return True
    return False


def _replace_auth_header(match: re.Match[str]) -> str:
    scheme, token = match.group(1), match.group(2)
    if _is_placeholder(token):
        return match.group(0)
    return f"{scheme} [REDACTED_TOKEN]"


def _replace_url_userinfo(match: re.Match[str]) -> str:
    scheme, user, password = match.group(1), match.group(2), match.group(3)
    if _is_placeholder(password):
        return match.group(0)
    return f"{scheme}{user}:[REDACTED]@"


def _replace_url_query(match: re.Match[str]) -> str:
    prefix, val = match.group(1), match.group(2)
    if _is_placeholder(val):
        return match.group(0)
    return f"{prefix}[REDACTED]"


def _replace_kv_secret(match: re.Match[str]) -> str:
    prefix, val, suffix = match.group(1), match.group(2), match.group(3)
    if _is_placeholder(val):
        return match.group(0)
    return f"{prefix}[REDACTED]{suffix}"


def redact_secrets(text: str) -> str:
    """Scrub likely API keys, tokens, private keys, and URL credentials from text."""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    out = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _KNOWN_SECRET_PREFIX_RE.sub("[REDACTED_SECRET]", out)
    out = _AUTH_HEADER_RE.sub(_replace_auth_header, out)
    out = _URL_USERINFO_RE.sub(_replace_url_userinfo, out)
    out = _URL_QUERY_SECRET_RE.sub(_replace_url_query, out)
    out = _KV_SECRET_RE.sub(_replace_kv_secret, out)
    return out


_RASTER_IMAGE_DATA_URL_RE = re.compile(
    r"^data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=_-]+$",
    re.IGNORECASE,
)


def redact_structured(value: Any) -> Any:
    """Recursively redact secrets in strings within nested dict/list/tuple structures."""
    if isinstance(value, str):
        if _RASTER_IMAGE_DATA_URL_RE.match(value):
            return value
        return redact_secrets(value)
    if isinstance(value, dict):
        changed = False
        out: dict[Any, Any] = {}
        for k, v in value.items():
            nv = redact_structured(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else value
    if isinstance(value, list):
        items = [redact_structured(v) for v in value]
        return items if any(n is not o for n, o in zip(items, value)) else value
    if isinstance(value, tuple):
        items = tuple(redact_structured(v) for v in value)
        return items if any(n is not o for n, o in zip(items, value)) else value
    return value
