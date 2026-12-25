"""LLM configuration resolution and model client factory helpers.

Extracted from ``core/agent/engine.py``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import httpx2

from . import model_streaming as _model_streaming
from .constants import PROVIDER_DEFAULTS
from .models import BotConfig, LLMConfig

DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS = 60.0


def close_model_client(model: Any) -> None:
    """Close underlying httpx2 client(s) created by AgentEngine.create_model."""
    if model is None:
        return
    if hasattr(model, "fallback_specs") and callable(getattr(model, "close", None)):
        with suppress(Exception):
            model.close()
        return
    if not getattr(model, "_owns_client", False):
        return
    client = getattr(model, "client", None)
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        with suppress(Exception):
            close_fn()


def get_effective_llm_config(manager: Any, bot: BotConfig) -> LLMConfig:
    """获取智能体生效的 LLM 配置（智能体级别覆盖 > 全局配置）"""
    global_cfg = manager.get_llm_config()
    if bot.model_override:
        from core.agent.model_registry import resolve_registered_model

        data = global_cfg.model_dump()
        override = {
            k: v
            for k, v in bot.model_override.items()
            if v is not None and v != ""
        }
        override_model_id = str(override.get("model_id") or "").strip()
        resolved_pair = (
            resolve_registered_model(global_cfg, override_model_id)
            if override_model_id
            else None
        )
        if resolved_pair is not None:
            reg_model, reg_channel = resolved_pair
            data["provider"] = reg_channel.provider_type if reg_channel.is_builtin else reg_channel.id
            data["model_name"] = reg_model.model_name
            data["base_url"] = reg_channel.base_url
            data["api_key"] = reg_channel.api_key
            data["api_protocol"] = reg_model.api_protocol or reg_channel.api_protocol or "auto"
            if "reasoning_effort" in override:
                data["reasoning_effort"] = override["reasoning_effort"]
            if "temperature" in override:
                data["temperature"] = override["temperature"]
            if "max_steps" in override:
                data["max_steps"] = override["max_steps"]
            if "context_budget" in override:
                data["context_budget"] = override["context_budget"]
            if "max_context_turns" in override:
                data["max_context_turns"] = override["max_context_turns"]
            data["fallback_models"] = []
            return LLMConfig(**data)

        override_provider = str(
            override.get("provider") or global_cfg.provider or ""
        ).strip().lower()
        global_provider = str(global_cfg.provider or "").strip().lower()
        global_base = (
            str(global_cfg.base_url or "").strip()
            or str(PROVIDER_DEFAULTS.get(global_provider, {}).get("base_url") or "")
        ).rstrip("/")
        override_base = str(override.get("base_url") or "").strip().rstrip("/")
        profiles = getattr(global_cfg, "provider_profiles", None) or {}
        saved_profile = profiles.get(override_provider)
        if saved_profile is None:
            for p_key, p_val in profiles.items():
                if str(p_key or "").strip().lower() == override_provider:
                    saved_profile = p_val
                    break
        if saved_profile is None:
            for ch in getattr(global_cfg, "model_channels", None) or []:
                if ch.id.strip().lower() == override_provider or (
                    ch.is_builtin and ch.provider_type.strip().lower() == override_provider
                ):
                    saved_profile = ch
                    break

        if override_provider != global_provider or (
            override_base and override_base != global_base
        ):
            saved_profile_base = (
                str(getattr(saved_profile, "base_url", "") or "").strip().rstrip("/")
                if saved_profile is not None
                else ""
            )
            can_inherit_profile = (
                saved_profile is not None
                and bot.model_override.get("api_key") != ""
                and (not override_base or override_base == saved_profile_base)
            )
            if can_inherit_profile:
                data["base_url"] = getattr(saved_profile, "base_url", "") or ""
                data["api_key"] = getattr(saved_profile, "api_key", "") or ""
                data["api_protocol"] = getattr(saved_profile, "api_protocol", "auto") or "auto"
                data["summary_model_name"] = getattr(saved_profile, "summary_model_name", "") or ""
                if "fallback_models" not in override:
                    data["fallback_models"] = list(getattr(saved_profile, "fallback_models", None) or [])
            else:
                # Never forward global admin credentials or incompatible fallback model names
                # to a different provider or base URL.
                data["api_key"] = ""
                if "fallback_models" not in override:
                    data["fallback_models"] = []

        data.update(override)
        raw_override_key = str(override.get("api_key") or "").strip()
        if (
            not raw_override_key
            or "..." in raw_override_key
            or raw_override_key in {"[redacted]", "***"}
        ):
            if bot.model_override.get("api_key") == "":
                data["api_key"] = ""
            else:
                saved_bot_key = manager.get_bot_model_api_key(bot.id)
                if saved_bot_key:
                    data["api_key"] = saved_bot_key
        return LLMConfig(**data)
    return global_cfg


def create_single_model(
    llm_cfg: LLMConfig,
    *,
    prompt_cache_key: str | None = None,
    cache_retention: str | None = None,
) -> Any:
    """根据配置实例化单个模型客户端（OpenAI 兼容或原生 Anthropic / Gemini / OpenAI Responses）。"""
    from core.agent.model_catalog import resolve_api_protocol
    from core.agent.providers import resolve_provider_connection

    provider, base_url, model_name, api_key = resolve_provider_connection(
        llm_cfg.provider,
        llm_cfg.base_url,
        llm_cfg.model_name,
        llm_cfg.api_key,
        allow_localhost_no_key=True,
    )

    # 出站前统一走共享 SSRF 守卫（含历史存量配置的兜底校验）
    if base_url:
        from core.agent.model_url_guard import (
            UnsafeModelUrlError,
            validate_model_base_url,
        )

        try:
            base_url = validate_model_base_url(base_url)
        except UnsafeModelUrlError as exc:
            raise ValueError(f"模型 Base URL 被安全策略拒绝：{exc}") from exc

    if not api_key:
        raise ValueError(
            f"大模型 API Key 尚未配置。请在 Nova Studio 的「系统配置 → 模型配置」中配置 [{llm_cfg.provider}] 的 API Key 或接入 Ollama 本地模型。"
        )

    from core.agent.model_url_guard import create_guarded_httpx_client

    http_client = create_guarded_httpx_client(
        timeout=httpx2.Timeout(
            DEFAULT_MODEL_REQUEST_TIMEOUT_SECONDS,
            connect=5.0,
        ),
    )
    api_protocol = resolve_api_protocol(
        provider,
        model_name,
        base_url,
        getattr(llm_cfg, "api_protocol", "auto"),
    )
    if api_protocol in {"anthropic-messages", "google-generative-ai", "openai-responses"}:
        from core.agent.protocols import create_native_protocol_model

        model = create_native_protocol_model(
            protocol=api_protocol,
            model_id=model_name,
            api_base=base_url or "",
            api_key=api_key,
            temperature=llm_cfg.temperature,
            provider=provider,
            reasoning_effort=getattr(llm_cfg, "reasoning_effort", "default") or "default",
            prompt_cache_key=prompt_cache_key or "",
            cache_retention=cache_retention or "short",
            http_client=http_client,
        )
        model._owns_client = True
        return model

    model = _model_streaming.RobustStreamingOpenAIServerModel(
        model_id=model_name,
        api_base=base_url,
        api_key=api_key,
        temperature=llm_cfg.temperature,
        provider=provider,
        reasoning_effort=getattr(llm_cfg, "reasoning_effort", "default") or "default",
        prompt_cache_key=prompt_cache_key or "",
        cache_retention=cache_retention or "short",
        # A request whose response has not arrived cannot be closed yet.
        # Bound transport inactivity and leave retries to the cancellable
        # model wrapper instead of hidden SDK retries.
        client_kwargs={
            "http_client": http_client,
            "max_retries": 0,
        },
    )
    model._owns_client = True
    return model


def invoke_create_model(
    factory: Callable[..., Any],
    llm_cfg: LLMConfig,
    *,
    prompt_cache_key: str | None = None,
    cache_retention: str | None = None,
) -> Any:
    """Call a model factory while forwarding cache kwargs only if supported."""
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(factory)
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if prompt_cache_key and ("prompt_cache_key" in sig.parameters or accepts_var_kw):
            kwargs["prompt_cache_key"] = prompt_cache_key
        if cache_retention and ("cache_retention" in sig.parameters or accepts_var_kw):
            kwargs["cache_retention"] = cache_retention
    except (TypeError, ValueError):
        pass
    if kwargs:
        return factory(llm_cfg, **kwargs)
    return factory(llm_cfg)


def create_model(
    llm_cfg: LLMConfig,
    *,
    single_model_fn: Callable[..., Any],
    prompt_cache_key: str | None = None,
    cache_retention: str | None = None,
) -> Any:
    """根据配置构造主模型或带粘滞降级链的 FallbackModelProxy。"""
    primary_model = single_model_fn(
        llm_cfg,
        prompt_cache_key=prompt_cache_key,
        cache_retention=cache_retention,
    )
    raw_fallbacks = getattr(llm_cfg, "fallback_models", None) or []
    cleaned_fallbacks: list[str] = []
    seen = {str(getattr(primary_model, "model_id", "") or llm_cfg.model_name or "").strip().lower()}
    for item in raw_fallbacks:
        fb_name = str(item or "").strip()
        if not fb_name or fb_name.lower() in seen:
            continue
        seen.add(fb_name.lower())
        cleaned_fallbacks.append(fb_name)
    if not cleaned_fallbacks:
        return primary_model
    fallback_specs = [
        (
            fb_name,
            lambda name=fb_name: single_model_fn(
                llm_cfg.model_copy(update={"model_name": name, "fallback_models": []}),
                prompt_cache_key=prompt_cache_key,
                cache_retention=cache_retention,
            ),
        )
        for fb_name in cleaned_fallbacks
    ]
    return _model_streaming.FallbackModelProxy(primary_model, fallback_specs)


def create_summary_model(
    invoke_fn: Callable[..., Any],
    llm_cfg: LLMConfig,
) -> Any:
    """构造用于后台语义压缩的独立低温模型实例。"""
    override_name = (getattr(llm_cfg, "summary_model_name", "") or "").strip()
    summary_cfg = llm_cfg.model_copy(
        update={
            "model_name": override_name or llm_cfg.model_name,
            "temperature": 0.1,
            "reasoning_effort": "off",
        }
    )
    return invoke_fn(summary_cfg, prompt_cache_key=None, cache_retention="none")
