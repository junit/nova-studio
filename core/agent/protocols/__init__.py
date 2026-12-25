"""Factory and exports for native multi-protocol LLM adapters."""

from __future__ import annotations

from typing import Any

import httpx2

from .anthropic_messages import AnthropicMessagesModel
from .base import BaseNativeProtocolModel, NativeProtocolHTTPError, iter_sse_events
from .google_genai import GoogleGenAIModel
from .openai_responses import OpenAIResponsesModel


def create_native_protocol_model(
    *,
    protocol: str,
    model_id: str,
    api_base: str,
    api_key: str,
    temperature: float = 0.2,
    provider: str | None = None,
    reasoning_effort: str = "default",
    prompt_cache_key: str = "",
    cache_retention: str = "short",
    http_client: httpx2.Client | None = None,
    **kwargs: Any,
) -> BaseNativeProtocolModel:
    """Instantiate the native protocol client matching ``protocol``."""
    norm = str(protocol or "").strip().lower()
    common = dict(
        model_id=model_id,
        api_base=api_base,
        api_key=api_key,
        temperature=temperature,
        provider=provider,
        reasoning_effort=reasoning_effort,
        prompt_cache_key=prompt_cache_key,
        cache_retention=cache_retention,
        http_client=http_client,
        **kwargs,
    )
    if norm == "anthropic-messages":
        return AnthropicMessagesModel(**common)
    if norm == "google-generative-ai":
        return GoogleGenAIModel(**common)
    if norm == "openai-responses":
        return OpenAIResponsesModel(**common)
    raise ValueError(f"不支持的原生模型协议: {protocol}")


__all__ = [
    "AnthropicMessagesModel",
    "BaseNativeProtocolModel",
    "GoogleGenAIModel",
    "NativeProtocolHTTPError",
    "OpenAIResponsesModel",
    "create_native_protocol_model",
    "iter_sse_events",
]
