"""Declarative model capability catalog and thinking-parameter encoding.

Replaces ad-hoc provider/model substring checks with a single rule table
inspired by WeKnora's catalog/compat model while keeping Nova Studio's 5-level
UI vocabulary (`default` / `off` / `low` / `medium` / `high`).
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from urllib.parse import urlparse

logger = logging.getLogger("tim.agent.model_catalog")


ThinkingFormat = Literal[
    "none",
    "openai",
    "thinking-type",
    "enable-thinking",
    "chat-template-kwargs",
    "openrouter",
    "ollama-think",
]
ResolvedApiProtocol = Literal[
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
]
_EXPLICIT_PROTOCOLS = frozenset(
    {"openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"}
)


def resolve_api_protocol(
    provider: str | None,
    model_id: str | None = None,
    base_url: str | None = None,
    explicit_protocol: str | None = "auto",
) -> ResolvedApiProtocol:
    """Resolve the wire protocol from explicit setting, provider, or endpoint URL."""
    exp = str(explicit_protocol or "auto").strip().lower()
    if exp in _EXPLICIT_PROTOCOLS:
        return exp  # type: ignore[return-value]

    vendor = str(provider or "").strip().lower()
    raw_url = str(base_url or "").strip()
    host = ""
    path = ""
    if raw_url:
        try:
            parsed = urlparse(raw_url)
            host = (parsed.hostname or "").strip().lower()
            path = (parsed.path or "").strip().lower().rstrip("/")
        except ValueError:
            pass

    if (
        vendor == "anthropic"
        or "anthropic.com" in host
        or path.endswith("/anthropic")
        or path.endswith("/v1/messages")
        or path.endswith("/messages")
    ):
        return "anthropic-messages"
    if vendor in {"google", "gemini"} or "generativelanguage.googleapis.com" in host:
        return "google-generative-ai"
    if path.endswith("/responses"):
        return "openai-responses"
    return "openai-completions"

CANONICAL_REASONING_EFFORTS: tuple[str, ...] = ("default", "off", "low", "medium", "high")
GRADED_LADDER: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "max")

_DEFAULT_THINKING_BUDGETS: dict[str, int] = {
    "low": 1024,
    "medium": 4096,
    "high": 16384,
}


def normalize_reasoning_effort(raw: Any) -> str:
    """Normalize a configured or overridden effort into the 5 canonical levels.

    Unknown or malformed strings fall back to ``"default"`` so typos can never
    accidentally enable thinking or send invalid values to a vendor.
    """
    text = str(raw or "").strip().lower()
    if text in {"", "default", "auto"}:
        return "default"
    if text in {"off", "none", "false", "disabled"}:
        return "off"
    if text == "minimal":
        return "low"
    if text in {"xhigh", "max"}:
        return "high"
    if text in {"low", "medium", "high"}:
        return text
    return "default"


@dataclass(frozen=True)
class ThinkingLevelMap:
    """Maps protocol-neutral reasoning levels to vendor-specific wire values.

    Semantics:
    - Key absent: supported and passed through verbatim for minimal/low/medium/high;
      unsupported for xhigh/max; supported for off.
    - Key mapped to ``None``: explicitly unsupported (``clamp`` walks to the nearest
      supported graded rung; ``off: None`` marks always-on reasoning models).
    - Key mapped to a string: exact wire value expected by the vendor.
    """

    mapping: Mapping[str, str | None] = field(default_factory=dict)

    def supports(self, level: str) -> bool:
        if level in self.mapping:
            return self.mapping[level] is not None
        if level in {"xhigh", "max"}:
            return False
        return True

    def value(self, level: str) -> str:
        if level in self.mapping and self.mapping[level] is not None:
            return str(self.mapping[level])
        return level

    def clamp(self, level: str) -> str:
        if level not in GRADED_LADDER:
            return level
        if self.supports(level):
            return level
        idx = GRADED_LADDER.index(level)
        for candidate in GRADED_LADDER[idx + 1 :]:
            if self.supports(candidate):
                return candidate
        for candidate in reversed(GRADED_LADDER[:idx]):
            if self.supports(candidate):
                return candidate
        return level


@dataclass(frozen=True)
class ModelCapabilities:
    """Resolved wire-level reasoning and replay capabilities for a model."""

    thinking_format: ThinkingFormat = "none"
    thinking_enabled_value: str = "enabled"
    thinking_disable_on_non_stream: bool = False
    thinking_budget_field: str = ""
    thinking_budgets: Mapping[str, int] = field(default_factory=dict)
    thinking_budget_excludes_effort: bool = False
    supports_reasoning_effort: bool = False
    reasoning_effort_field: str = "reasoning_effort"
    thinking_levels: ThinkingLevelMap = field(default_factory=ThinkingLevelMap)
    replay_reasoning_content: bool = True
    reasoning_fields: tuple[str, ...] = ("reasoning_content", "reasoning", "reasoning_text")
    supports_prompt_cache_key: bool = False
    supports_temperature: bool = True
    fixed_temperature: float | None = None
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    supports_developer_role: bool = False
    context_window: int | None = None
    supports_vision: bool | None = None


@dataclass(frozen=True)
class _CatalogRule:
    patterns: tuple[str, ...]
    capabilities: ModelCapabilities
    providers: frozenset[str] = frozenset()


_LEGACY_NON_REASONING_CAPS = ModelCapabilities(
    thinking_format="none",
    replay_reasoning_content=False,
)

_GLM_53_CAPS = ModelCapabilities(
    thinking_format="thinking-type",
    supports_reasoning_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "off": None,
            "minimal": "low",
            "low": "low",
            "medium": "high",
            "high": "high",
            "xhigh": "max",
            "max": "max",
        }
    ),
    replay_reasoning_content=True,
    context_window=200_000,
)

_GLM_52_CAPS = ModelCapabilities(
    thinking_format="thinking-type",
    supports_reasoning_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "low": "low",
            "medium": "high",
            "high": "high",
            "xhigh": "max",
            "max": "max",
        }
    ),
    replay_reasoning_content=True,
    context_window=200_000,
)

_THINKING_TYPE_TOGGLE_CAPS = ModelCapabilities(
    thinking_format="thinking-type",
    supports_reasoning_effort=False,
    replay_reasoning_content=True,
    context_window=128_000,
)

_KIMI_K25_CAPS = ModelCapabilities(
    thinking_format="thinking-type",
    supports_reasoning_effort=False,
    replay_reasoning_content=True,
    fixed_temperature=1.0,
    context_window=256_000,
    supports_vision=True,
)

_KIMI_K2_CAPS = ModelCapabilities(
    thinking_format="thinking-type",
    supports_reasoning_effort=False,
    replay_reasoning_content=True,
    context_window=256_000,
)

_QWEN_38_CAPS = ModelCapabilities(
    thinking_format="enable-thinking",
    supports_reasoning_effort=True,
    thinking_disable_on_non_stream=True,
    thinking_budget_excludes_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "medium",
            "xhigh": "xhigh",
            "max": "xhigh",
        }
    ),
    replay_reasoning_content=True,
    context_window=131_072,
)

_QWQ_CAPS = ModelCapabilities(
    thinking_format="enable-thinking",
    thinking_budget_field="thinking_budget",
    thinking_budgets=_DEFAULT_THINKING_BUDGETS,
    thinking_disable_on_non_stream=True,
    thinking_levels=ThinkingLevelMap({"off": None}),
    replay_reasoning_content=True,
    context_window=131_072,
)

_QWEN_ENABLE_THINKING_CAPS = ModelCapabilities(
    thinking_format="enable-thinking",
    thinking_budget_field="thinking_budget",
    thinking_budgets=_DEFAULT_THINKING_BUDGETS,
    thinking_disable_on_non_stream=True,
    replay_reasoning_content=True,
    context_window=131_072,
)

_DEEPSEEK_REASONER_CAPS = ModelCapabilities(
    thinking_format="none",
    replay_reasoning_content=True,
    context_window=128_000,
)

_DEEPSEEK_V4_CAPS = ModelCapabilities(
    thinking_format="thinking-type",
    supports_reasoning_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "minimal": "high",
            "low": "high",
            "medium": "high",
            "high": "high",
            "xhigh": "max",
            "max": "max",
        }
    ),
    replay_reasoning_content=True,
    context_window=128_000,
)

_OPENAI_O_SERIES_CAPS = ModelCapabilities(
    thinking_format="openai",
    supports_reasoning_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "off": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
        }
    ),
    replay_reasoning_content=False,
    supports_temperature=False,
    max_tokens_field="max_completion_tokens",
    supports_developer_role=True,
    context_window=200_000,
)

_OPENAI_GPT5_CAPS = ModelCapabilities(
    thinking_format="openai",
    supports_reasoning_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "off": "none",
            "low": "low",
            "medium": "medium",
            "high": "high",
        }
    ),
    replay_reasoning_content=False,
    supports_temperature=False,
    max_tokens_field="max_completion_tokens",
    supports_developer_role=True,
    context_window=400_000,
    supports_vision=True,
)

_CLAUDE_CAPS = ModelCapabilities(
    thinking_format="none",
    replay_reasoning_content=True,
    context_window=200_000,
    supports_vision=True,
)

_GEMINI_CAPS = ModelCapabilities(
    thinking_format="none",
    replay_reasoning_content=True,
    context_window=1_000_000,
    supports_vision=True,
)

_GPT4_VISION_CAPS = ModelCapabilities(
    thinking_format="none",
    replay_reasoning_content=False,
    context_window=128_000,
    supports_vision=True,
)

_OLLAMA_THINK_CAPS = ModelCapabilities(
    thinking_format="ollama-think",
    replay_reasoning_content=True,
)

_OPENROUTER_CAPS = ModelCapabilities(
    thinking_format="openrouter",
    supports_reasoning_effort=True,
    replay_reasoning_content=True,
)

_CHAT_TEMPLATE_KWARGS_CAPS = ModelCapabilities(
    thinking_format="chat-template-kwargs",
    supports_reasoning_effort=False,
    replay_reasoning_content=True,
)

_DEFAULT_OPENAI_REASONING_CAPS = ModelCapabilities(
    thinking_format="openai",
    supports_reasoning_effort=True,
    thinking_levels=ThinkingLevelMap(
        {
            "off": "none",
            "low": "low",
            "medium": "medium",
            "high": "high",
        }
    ),
    replay_reasoning_content=True,
)

# Ordered from most specific to most general.
_LEGACY_RULES: tuple[_CatalogRule, ...] = (
    _CatalogRule(
        patterns=("gpt-4o*", "gpt-4.1*"),
        capabilities=_GPT4_VISION_CAPS,
    ),
    _CatalogRule(
        patterns=(
            "gpt-4-turbo*",
            "gpt-3.5*",
            "qwen2.5*",
            "qwen-long*",
            "glm-4-flash*",
            "glm-4-plus*",
            "glm-4-long*",
            "glm-4-air*",
            "moonshot-v1*",
            "llama3*",
            "mistral-large*",
        ),
        capabilities=_LEGACY_NON_REASONING_CAPS,
    ),
)

_MODEL_RULES: tuple[_CatalogRule, ...] = (
    # 1. Zhipu GLM
    _CatalogRule(
        patterns=("glm-5.3", "glm-5.3-flash", "glm-5.3*"),
        capabilities=_GLM_53_CAPS,
    ),
    _CatalogRule(
        patterns=("glm-5.2*",),
        capabilities=_GLM_52_CAPS,
    ),
    _CatalogRule(
        patterns=("glm-5*", "glm-4.5*", "glm-4.6*", "glm-4.7*", "glm-z1*"),
        capabilities=_THINKING_TYPE_TOGGLE_CAPS,
    ),
    # 2. Qwen / DashScope
    _CatalogRule(
        patterns=("qwen3.8*",),
        capabilities=_QWEN_38_CAPS,
    ),
    _CatalogRule(
        patterns=("qwq*",),
        capabilities=_QWQ_CAPS,
    ),
    _CatalogRule(
        patterns=(
            "qwen3*",
            "qwen-plus-latest",
            "qwen-max-latest",
            "qwen-turbo-latest",
            "qwen-flash*",
        ),
        capabilities=_QWEN_ENABLE_THINKING_CAPS,
    ),
    # 3. DeepSeek
    _CatalogRule(
        patterns=("*reasoner*", "*-r1*", "*:r1*"),
        capabilities=_DEEPSEEK_REASONER_CAPS,
    ),
    _CatalogRule(
        patterns=("deepseek-v4*",),
        capabilities=_DEEPSEEK_V4_CAPS,
    ),
    _CatalogRule(
        patterns=("deepseek*",),
        capabilities=_THINKING_TYPE_TOGGLE_CAPS,
    ),
    # 4. Moonshot / Kimi
    _CatalogRule(
        patterns=("kimi-k2.5*", "kimi-k2-5*"),
        capabilities=_KIMI_K25_CAPS,
    ),
    _CatalogRule(
        patterns=("kimi-k2*",),
        capabilities=_KIMI_K2_CAPS,
    ),
    # 5. OpenAI o-series & GPT-5
    _CatalogRule(
        patterns=("o1", "o1-*", "o3", "o3-*", "o4", "o4-*"),
        capabilities=_OPENAI_O_SERIES_CAPS,
    ),
    _CatalogRule(
        patterns=("gpt-5*",),
        capabilities=_OPENAI_GPT5_CAPS,
    ),
    # 6. Anthropic Claude & Google Gemini metadata
    _CatalogRule(
        patterns=("claude-*",),
        capabilities=_CLAUDE_CAPS,
    ),
    _CatalogRule(
        patterns=("gemini-2.5*", "gemini-3*", "gemini-*"),
        capabilities=_GEMINI_CAPS,
    ),
)

_PROVIDER_FALLBACK_CAPS: dict[str, ModelCapabilities] = {
    "zhipu": _THINKING_TYPE_TOGGLE_CAPS,
    "deepseek": _THINKING_TYPE_TOGGLE_CAPS,
}


def _matches_any(rule: _CatalogRule, bare_model: str, raw_model: str) -> bool:
    for pattern in rule.patterns:
        if fnmatch.fnmatchcase(bare_model, pattern) or fnmatch.fnmatchcase(raw_model, pattern):
            return True
    return False


def _extract_host(base_url: str | None) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    try:
        return (urlparse(raw).hostname or "").strip().lower()
    except ValueError:
        return ""


_OVERRIDE_CACHE_LOCK = threading.Lock()
_OVERRIDE_CACHE_KEY: tuple[str, int, int] | None = None
_OVERRIDE_CACHE_RULES: list[dict[str, Any]] = []
_OVERRIDE_WARNED_PATHS: set[str] = set()

_ALLOWED_CAPABILITY_FIELDS = frozenset(
    {
        "thinking_format",
        "thinking_enabled_value",
        "thinking_disable_on_non_stream",
        "thinking_budget_field",
        "thinking_budgets",
        "thinking_budget_excludes_effort",
        "supports_reasoning_effort",
        "reasoning_effort_field",
        "replay_reasoning_content",
        "reasoning_fields",
        "supports_prompt_cache_key",
        "supports_temperature",
        "fixed_temperature",
        "max_tokens_field",
        "supports_developer_role",
        "context_window",
        "supports_vision",
    }
)
_COMPAT_ALIAS_MAP = {
    "thinking_always_send": None,
}
_VALID_THINKING_FORMATS = frozenset(
    {
        "none",
        "openai",
        "thinking-type",
        "enable-thinking",
        "chat-template-kwargs",
        "openrouter",
        "ollama-think",
    }
)


def _resolve_overrides_path() -> str:
    from core.namespace import get_env

    explicit = str(get_env("MODEL_CATALOG_OVERRIDES_PATH") or "").strip()
    if explicit:
        return explicit
    data_dir = str(get_env("DATA_DIR") or "").strip()
    if not data_dir:
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        data_dir = os.path.join(base_dir, "data")
    return os.path.join(data_dir, "model_catalog_overrides.json")


def clear_catalog_override_cache() -> None:
    """Clear the cached external model catalog override rules (for tests/reload)."""
    global _OVERRIDE_CACHE_KEY, _OVERRIDE_CACHE_RULES
    with _OVERRIDE_CACHE_LOCK:
        _OVERRIDE_CACHE_KEY = None
        _OVERRIDE_CACHE_RULES = []
        _OVERRIDE_WARNED_PATHS.clear()


def _normalize_override_entry(raw: Any, provider_scope: str = "") -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    pattern = str(raw.get("match") or raw.get("id") or "").strip().lower()
    if not pattern:
        return None
    providers_raw = raw.get("providers")
    if isinstance(providers_raw, (list, tuple, set)):
        providers = frozenset(str(p).strip().lower() for p in providers_raw if str(p).strip())
    elif provider_scope:
        providers = frozenset({provider_scope.strip().lower()})
    else:
        providers = frozenset()

    cap_updates: dict[str, Any] = {}
    for source_key in ("capabilities", "compat"):
        block = raw.get(source_key)
        if not isinstance(block, Mapping):
            continue
        for k, v in block.items():
            key = _COMPAT_ALIAS_MAP.get(k, k)
            if key is None or key not in _ALLOWED_CAPABILITY_FIELDS:
                continue
            if key == "thinking_format" and v not in _VALID_THINKING_FORMATS:
                continue
            if key == "max_tokens_field" and v not in {"max_tokens", "max_completion_tokens"}:
                continue
            if key == "reasoning_fields" and isinstance(v, (list, tuple)):
                v = tuple(str(item) for item in v if item)
            elif key == "context_window" and v is not None:
                try:
                    v = int(v)
                    if v <= 0:
                        continue
                except (TypeError, ValueError):
                    continue
            elif key == "fixed_temperature" and v is not None:
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    continue
            cap_updates[key] = v

    levels_raw = raw.get("thinking_levels")
    levels_map: dict[str, str | None] | None = None
    if isinstance(levels_raw, Mapping):
        levels_map = {}
        for lk, lv in levels_raw.items():
            levels_map[str(lk).strip().lower()] = None if lv is None else str(lv)

    if not cap_updates and levels_map is None:
        return None
    return {
        "pattern": pattern,
        "exact": "id" in raw and "match" not in raw,
        "providers": providers,
        "cap_updates": cap_updates,
        "thinking_levels": levels_map,
    }


def _load_external_overrides() -> list[dict[str, Any]]:
    global _OVERRIDE_CACHE_KEY, _OVERRIDE_CACHE_RULES
    path = _resolve_overrides_path()
    try:
        st = os.stat(path)
    except OSError:
        with _OVERRIDE_CACHE_LOCK:
            _OVERRIDE_CACHE_KEY = None
            _OVERRIDE_CACHE_RULES = []
        return []

    cache_key = (path, st.st_mtime_ns, st.st_size)
    with _OVERRIDE_CACHE_LOCK:
        if _OVERRIDE_CACHE_KEY == cache_key:
            return _OVERRIDE_CACHE_RULES

    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception as exc:
        with _OVERRIDE_CACHE_LOCK:
            if path not in _OVERRIDE_WARNED_PATHS:
                _OVERRIDE_WARNED_PATHS.add(path)
                logger.warning("Failed to load model catalog overrides from %s: %s", path, exc)
            _OVERRIDE_CACHE_KEY = cache_key
            _OVERRIDE_CACHE_RULES = []
        return []

    parsed: list[dict[str, Any]] = []
    if isinstance(payload, Mapping):
        rules = payload.get("rules")
        if isinstance(rules, list):
            for item in rules:
                entry = _normalize_override_entry(item)
                if entry is not None:
                    parsed.append(entry)
        providers_map = payload.get("providers")
        if isinstance(providers_map, Mapping):
            for prov_name, prov_entries in providers_map.items():
                if not isinstance(prov_entries, list):
                    continue
                for item in prov_entries:
                    entry = _normalize_override_entry(item, provider_scope=str(prov_name))
                    if entry is not None:
                        parsed.append(entry)

    with _OVERRIDE_CACHE_LOCK:
        _OVERRIDE_CACHE_KEY = cache_key
        _OVERRIDE_CACHE_RULES = parsed
    return parsed


def _apply_external_overrides(
    caps: ModelCapabilities,
    vendor: str,
    prefix: str,
    bare_model: str,
    raw_model: str,
) -> ModelCapabilities:
    overrides = _load_external_overrides()
    if not overrides:
        return caps
    current = caps
    for entry in overrides:
        providers: frozenset[str] = entry["providers"]
        if providers and vendor not in providers and prefix not in providers:
            continue
        pattern = entry["pattern"]
        if entry["exact"]:
            matched = bare_model == pattern or raw_model == pattern
        else:
            matched = fnmatch.fnmatchcase(bare_model, pattern) or fnmatch.fnmatchcase(raw_model, pattern)
        if not matched:
            continue
        updates = dict(entry["cap_updates"])
        if entry["thinking_levels"] is not None:
            merged_levels = dict(current.thinking_levels.mapping)
            merged_levels.update(entry["thinking_levels"])
            updates["thinking_levels"] = ThinkingLevelMap(merged_levels)
        if updates:
            current = replace(current, **updates)
    return current


def resolve_model_capabilities(
    provider: str | None,
    model_id: str | None,
    base_url: str | None = None,
) -> ModelCapabilities:
    """Resolve thinking & replay capabilities from provider, model ID, and base URL."""
    vendor = str(provider or "").strip().lower()
    raw_model = str(model_id or "").strip().lower()
    if "/" in raw_model:
        prefix, bare_model = raw_model.split("/", 1)
    else:
        prefix, bare_model = "", raw_model
    host = _extract_host(base_url)

    def _finalize(caps: ModelCapabilities) -> ModelCapabilities:
        out = caps
        if vendor == "openai" or host == "api.openai.com":
            if any(
                fnmatch.fnmatchcase(bare_model, pat)
                for pat in ("gpt-5*", "gpt-4o*", "gpt-4.1*", "o1", "o1-*", "o3", "o3-*", "o4", "o4-*")
            ):
                out = replace(out, supports_prompt_cache_key=True)
        return _apply_external_overrides(out, vendor, prefix, bare_model, raw_model)

    # Legacy non-reasoning models take precedence so we never send thinking fields to them.
    for rule in _LEGACY_RULES:
        if _matches_any(rule, bare_model, raw_model):
            return _finalize(rule.capabilities)

    # Local/gateway runtimes whose wire dialect overrides the upstream model family.
    if vendor == "ollama":
        return _apply_external_overrides(_OLLAMA_THINK_CAPS, vendor, prefix, bare_model, raw_model)
    if vendor == "openrouter" or "openrouter.ai" in host:
        return _apply_external_overrides(_OPENROUTER_CAPS, vendor, prefix, bare_model, raw_model)
    if vendor in {"vllm", "sglang"}:
        return _apply_external_overrides(_CHAT_TEMPLATE_KWARGS_CAPS, vendor, prefix, bare_model, raw_model)

    # Declarative model rules (most specific first).
    for rule in _MODEL_RULES:
        if _matches_any(rule, bare_model, raw_model):
            return _finalize(rule.capabilities)

    # Provider/prefix fallback when model ID is custom or unrecognized.
    if vendor in _PROVIDER_FALLBACK_CAPS:
        return _apply_external_overrides(_PROVIDER_FALLBACK_CAPS[vendor], vendor, prefix, bare_model, raw_model)
    if prefix in _PROVIDER_FALLBACK_CAPS:
        return _apply_external_overrides(_PROVIDER_FALLBACK_CAPS[prefix], vendor, prefix, bare_model, raw_model)

    return _finalize(_DEFAULT_OPENAI_REASONING_CAPS)


def encode_thinking_params(
    caps: ModelCapabilities,
    reasoning_effort: str | None,
    *,
    stream: bool = True,
) -> dict[str, Any]:
    """Encode a canonical reasoning effort using the model's wire capabilities."""
    if caps.thinking_format == "none":
        return {}

    effort = normalize_reasoning_effort(reasoning_effort)
    if effort == "default":
        if not stream and caps.thinking_disable_on_non_stream and caps.thinking_levels.supports("off"):
            effort = "off"
        else:
            return {}
    elif effort != "off" and not stream and caps.thinking_disable_on_non_stream:
        if caps.thinking_levels.supports("off"):
            effort = "off"
        else:
            return {}

    enabled = effort != "off"
    if not enabled and not caps.thinking_levels.supports("off"):
        # Always-on reasoning model: vendor rejects explicit disable.
        return {}

    clamped = caps.thinking_levels.clamp(effort) if enabled else "off"
    wire_effort = (
        caps.thinking_levels.value(clamped)
        if (enabled and caps.supports_reasoning_effort)
        else ""
    )
    budget = (
        int(caps.thinking_budgets.get(clamped, 0) or 0)
        if (enabled and caps.thinking_budget_field)
        else 0
    )
    if wire_effort and caps.thinking_budget_excludes_effort:
        budget = 0

    effort_field = caps.reasoning_effort_field or "reasoning_effort"
    fmt = caps.thinking_format

    if fmt == "ollama-think":
        return {"extra_body": {"think": enabled}}

    if fmt == "openai":
        if enabled:
            return {effort_field: wire_effort} if wire_effort else {}
        off_val = caps.thinking_levels.value("off")
        return {effort_field: off_val} if off_val else {}

    if fmt == "thinking-type":
        result: dict[str, Any] = {
            "extra_body": {
                "thinking": {"type": caps.thinking_enabled_value if enabled else "disabled"}
            }
        }
        if enabled and wire_effort:
            result[effort_field] = wire_effort
        return result

    if fmt == "enable-thinking":
        extra: dict[str, Any] = {"enable_thinking": enabled}
        if budget > 0:
            extra[caps.thinking_budget_field] = budget
        result = {"extra_body": extra}
        if enabled and wire_effort:
            result[effort_field] = wire_effort
        return result

    if fmt == "chat-template-kwargs":
        result = {"extra_body": {"chat_template_kwargs": {"enable_thinking": enabled}}}
        if enabled and wire_effort:
            result[effort_field] = wire_effort
        return result

    if fmt == "openrouter":
        if enabled:
            reasoning_obj: dict[str, Any] = (
                {"effort": wire_effort} if wire_effort else {"enabled": True}
            )
            return {"extra_body": {"reasoning": reasoning_obj}}
        return {"extra_body": {"reasoning": {"enabled": False}}}

    return {}


def build_reasoning_request_params(
    provider: str | None,
    model_id: str | None,
    reasoning_effort: str | None,
    *,
    stream: bool = True,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Resolve model capabilities and translate reasoning_effort into API kwargs."""
    caps = resolve_model_capabilities(provider, model_id, base_url=base_url)
    return encode_thinking_params(caps, reasoning_effort, stream=stream)


__all__ = [
    "CANONICAL_REASONING_EFFORTS",
    "GRADED_LADDER",
    "ModelCapabilities",
    "ResolvedApiProtocol",
    "ThinkingFormat",
    "ThinkingLevelMap",
    "build_reasoning_request_params",
    "clear_catalog_override_cache",
    "encode_thinking_params",
    "normalize_reasoning_effort",
    "resolve_api_protocol",
    "resolve_model_capabilities",
]
