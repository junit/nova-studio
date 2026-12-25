"""Unified model registry: channels (reusable credentials), registered models, and role defaults.

Supports lossless idempotent migration from legacy provider-profile configs
and keeps legacy ``LLMConfig`` fields synchronized so existing runtime paths
(engine, RAG embeddings/rerank, VLM vision bridge, historical tests) work unchanged.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from .model_catalog import resolve_model_capabilities
from .models import (
    BotConfig,
    EmbeddingConfig,
    LLMConfig,
    ModelChannel,
    ModelKind,
    ModelRoleDefaults,
    ProviderProfile,
    RegisteredModel,
    RerankConfig,
    VisionConfig,
)
from .providers import SUPPORTED_PROVIDERS, get_provider_spec

_EMBEDDING_RE = re.compile(
    r"(?:embed|bge-(?:m3|large|small|base)|e5-|jina-embeddings|nomic-embed|mxbai-embed|gte-large|gte-base|text-embedding)",
    re.IGNORECASE,
)
_RERANK_RE = re.compile(
    r"(?:rerank|bge-reranker|gte-rerank|jina-reranker|cohere-rerank)",
    re.IGNORECASE,
)
_VISION_ONLY_RE = re.compile(
    r"(?:^|[-_/:])(?:vl|vision|pixtral|llava|cogvlm|internvl|glm-4v|glm-4\.6v|qwen[\d.]*-vl)(?:$|[-_/:])",
    re.IGNORECASE,
)
_MULTIMODAL_CHAT_RE = re.compile(
    r"(?:gpt-4o|gpt-4\.1|gpt-5|claude-3|claude-4|claude-sonnet|claude-opus|claude-haiku|gemini|glm-4v|glm-4\.5v|glm-4\.6v|qwen.*vl|vl-|vision)",
    re.IGNORECASE,
)
_REASONING_RE = re.compile(
    r"(?:^|[-_/:])(?:o1|o3|o4|r1|qwq|reasoner|thinking|deepseek-r|gemini-2\.5|gemini-3|claude-(?:3\.7|4|sonnet-4|opus-4)|glm-4\.5|glm-5|gpt-5)(?:$|[-_/:.])",
    re.IGNORECASE,
)


def _short_hash(text: str, length: int = 10) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def make_model_id(channel_id: str, kind: str, model_name: str) -> str:
    """Build a deterministic model ID for migration and deduplication."""
    norm_ch = str(channel_id or "").strip().lower()
    norm_kind = str(kind or "chat").strip().lower()
    norm_name = str(model_name or "").strip().lower()
    digest = _short_hash(f"{norm_ch}|{norm_kind}|{norm_name}", 12)
    return f"mdl_{norm_kind}_{digest}"


def _mask_secret(value: str) -> str:
    key = str(value or "")
    if not key:
        return ""
    if len(key) > 8:
        return key[:3] + "..." + key[-4:]
    return "***"


def infer_model_metadata(model_name: str, provider_type: str = "") -> dict[str, Any]:
    """Infer model kind, multimodal/reasoning capability flags, and context window."""
    raw = str(model_name or "").strip()
    kind: ModelKind = "chat"
    if _RERANK_RE.search(raw):
        kind = "rerank"
    elif _EMBEDDING_RE.search(raw):
        kind = "embedding"

    caps = None
    try:
        caps = resolve_model_capabilities(provider_type or None, raw or None)
    except Exception:
        caps = None

    supports_vision = False
    if kind == "vision":
        supports_vision = True
    elif caps is not None and caps.supports_vision is not None:
        supports_vision = bool(caps.supports_vision)
    elif kind == "chat" and (_MULTIMODAL_CHAT_RE.search(raw) or _VISION_ONLY_RE.search(raw)):
        supports_vision = True

    supports_reasoning = False
    if kind == "chat":
        if caps is not None and caps.thinking_format not in {"none", ""}:
            supports_reasoning = True
        elif _REASONING_RE.search(raw):
            supports_reasoning = True

    context_window: int | None = None
    if caps is not None and getattr(caps, "context_window", None):
        context_window = int(caps.context_window)

    return {
        "kind": kind,
        "supports_vision": supports_vision,
        "supports_reasoning": supports_reasoning,
        "context_window": context_window,
    }


def _provider_display_name(provider_id: str) -> str:
    pid = str(provider_id or "").strip().lower()
    spec = get_provider_spec(pid)
    if spec is not None:
        return spec.name
    return provider_id or "自定义渠道"


def _is_builtin_provider(provider_id: str) -> bool:
    pid = str(provider_id or "").strip().lower()
    spec = get_provider_spec(pid)
    return bool(spec is not None and spec.ui_visible)


def _find_or_create_channel(
    channels_by_id: dict[str, ModelChannel],
    *,
    preferred_id: str,
    name: str,
    provider_type: str,
    base_url: str,
    api_key: str,
    api_protocol: str = "auto",
    is_builtin: bool = False,
) -> ModelChannel:
    cid = preferred_id.strip() or "custom"
    existing = channels_by_id.get(cid)
    if existing is not None:
        if not existing.base_url and base_url:
            existing.base_url = base_url
        if not existing.api_key and api_key:
            existing.api_key = api_key
        if existing.api_protocol == "auto" and api_protocol and api_protocol != "auto":
            existing.api_protocol = api_protocol  # type: ignore[assignment]
        return existing
    spec = get_provider_spec(provider_type)
    resolved_base = (base_url or (spec.default_base_url if spec else "")).strip()
    channel = ModelChannel(
        id=cid,
        name=name or _provider_display_name(provider_type),
        provider_type=provider_type or "custom",
        base_url=resolved_base,
        api_key=api_key or "",
        api_protocol=(api_protocol or "auto"),  # type: ignore[arg-type]
        is_builtin=is_builtin,
    )
    channels_by_id[cid] = channel
    return channel


def _upsert_model(
    models_by_key: dict[tuple[str, str, str], RegisteredModel],
    *,
    channel_id: str,
    model_name: str,
    kind: ModelKind,
    provider_type: str = "",
    api_protocol: str = "",
    display_name: str = "",
) -> RegisteredModel | None:
    clean_name = str(model_name or "").strip()
    if not clean_name:
        return None
    key = (channel_id.lower(), kind, clean_name.lower())
    existing = models_by_key.get(key)
    if existing is not None:
        return existing
    inferred = infer_model_metadata(clean_name, provider_type)
    supports_vision = True if kind == "vision" else bool(inferred["supports_vision"])
    supports_reasoning = bool(inferred["supports_reasoning"]) if kind == "chat" else False
    model = RegisteredModel(
        id=make_model_id(channel_id, kind, clean_name),
        channel_id=channel_id,
        model_name=clean_name,
        display_name=display_name,
        kind=kind,
        enabled=True,
        context_window=inferred["context_window"],
        supports_vision=supports_vision,
        supports_reasoning=supports_reasoning,
        api_protocol=(api_protocol or ""),  # type: ignore[arg-type]
    )
    models_by_key[key] = model
    return model


def _migrate_sub_model(
    sub_cfg: Any,
    kind: ModelKind,
    channels_by_id: dict[str, ModelChannel],
    models_by_key: dict[tuple[str, str, str], RegisteredModel],
    active_channel_id: str,
    global_base_url: str,
    global_api_key: str,
) -> str:
    if sub_cfg is None:
        return ""
    model_name = str(getattr(sub_cfg, "model_name", "") or "").strip()
    if not model_name:
        return ""
    sub_provider = str(getattr(sub_cfg, "provider", "") or "").strip()
    sub_base = str(getattr(sub_cfg, "base_url", "") or "").strip()
    sub_key = str(getattr(sub_cfg, "api_key", "") or "").strip()
    sub_proto = str(getattr(sub_cfg, "api_protocol", "auto") or "auto").strip()

    target_ch: ModelChannel | None = None
    if sub_provider and sub_provider.lower() != "custom":
        # Reuse existing provider channel if present (case-insensitive)
        for existing_id, ch in channels_by_id.items():
            if existing_id.lower() == sub_provider.lower():
                target_ch = ch
                break
        if target_ch is None:
            target_ch = _find_or_create_channel(
                channels_by_id,
                preferred_id=sub_provider,
                name=_provider_display_name(sub_provider),
                provider_type=sub_provider,
                base_url=sub_base,
                api_key=sub_key,
                api_protocol=sub_proto,
                is_builtin=_is_builtin_provider(sub_provider),
            )
    elif sub_base and sub_base.rstrip("/") != global_base_url.rstrip("/"):
        # Dedicated custom endpoint for embedding/rerank/vision
        cid = f"gw_{kind}_{_short_hash(sub_base.rstrip('/').lower(), 8)}"
        label_map = {"embedding": "向量网关", "rerank": "重排网关", "vision": "视觉网关", "chat": "自定义网关"}
        target_ch = _find_or_create_channel(
            channels_by_id,
            preferred_id=cid,
            name=f"{label_map.get(kind, '自定义网关')}",
            provider_type="custom",
            base_url=sub_base,
            api_key=sub_key,
            api_protocol=sub_proto,
            is_builtin=False,
        )
    elif active_channel_id in channels_by_id:
        target_ch = channels_by_id[active_channel_id]
        if sub_key and not target_ch.api_key and not global_api_key:
            target_ch.api_key = sub_key
    else:
        target_ch = _find_or_create_channel(
            channels_by_id,
            preferred_id="custom",
            name=_provider_display_name("custom"),
            provider_type="custom",
            base_url=sub_base or global_base_url,
            api_key=sub_key or global_api_key,
            api_protocol=sub_proto,
            is_builtin=True,
        )

    item = _upsert_model(
        models_by_key,
        channel_id=target_ch.id,
        model_name=model_name,
        kind=kind,
        provider_type=target_ch.provider_type,
        api_protocol=sub_proto if sub_proto != "auto" else "",
    )
    return item.id if item is not None else ""


def ensure_model_registry(cfg: LLMConfig) -> LLMConfig:
    """Return an ``LLMConfig`` with populated v3 model registry fields.

    Idempotently migrates legacy ``provider`` / ``provider_profiles`` /
    ``embedding`` / ``rerank`` / ``vision`` fields ONLY when ``model_channels``
    is empty so explicit admin deletions in v3 are never resurrected.
    """
    existing_channels = list(getattr(cfg, "model_channels", None) or [])
    if existing_channels:
        return cfg

    channels_by_id: dict[str, ModelChannel] = {}
    models_by_key: dict[tuple[str, str, str], RegisteredModel] = {}

    # 1. Saved provider_profiles
    raw_profiles = getattr(cfg, "provider_profiles", None) or {}
    for pid, profile in raw_profiles.items():
        clean_pid = str(pid or "").strip()
        if not clean_pid:
            continue
        p_base = str(getattr(profile, "base_url", "") or "").strip()
        p_key = str(getattr(profile, "api_key", "") or "").strip()
        p_model = str(getattr(profile, "model_name", "") or "").strip()
        p_proto = str(getattr(profile, "api_protocol", "auto") or "auto").strip()
        # Only migrate profiles that are active, have a key, have a base_url (for custom/ollama), or match active provider
        is_active = clean_pid.lower() == str(cfg.provider or "").strip().lower()
        if not (is_active or p_key or (clean_pid.lower() in {"ollama", "custom"} and p_base)):
            continue
        ch = _find_or_create_channel(
            channels_by_id,
            preferred_id=clean_pid,
            name=_provider_display_name(clean_pid),
            provider_type=clean_pid,
            base_url=p_base,
            api_key=p_key,
            api_protocol=p_proto,
            is_builtin=_is_builtin_provider(clean_pid),
        )
        if p_model:
            _upsert_model(
                models_by_key,
                channel_id=ch.id,
                model_name=p_model,
                kind="chat",
                provider_type=ch.provider_type,
            )
        p_summary = str(getattr(profile, "summary_model_name", "") or "").strip()
        if p_summary:
            _upsert_model(
                models_by_key,
                channel_id=ch.id,
                model_name=p_summary,
                kind="chat",
                provider_type=ch.provider_type,
            )
        for fb in getattr(profile, "fallback_models", None) or []:
            _upsert_model(
                models_by_key,
                channel_id=ch.id,
                model_name=str(fb),
                kind="chat",
                provider_type=ch.provider_type,
            )

    # 2. Active top-level provider & model
    active_pid = str(cfg.provider or "deepseek").strip() or "deepseek"
    active_ch = _find_or_create_channel(
        channels_by_id,
        preferred_id=active_pid,
        name=_provider_display_name(active_pid),
        provider_type=active_pid,
        base_url=str(cfg.base_url or "").strip(),
        api_key=str(cfg.api_key or "").strip(),
        api_protocol=str(getattr(cfg, "api_protocol", "auto") or "auto").strip(),
        is_builtin=_is_builtin_provider(active_pid),
    )
    active_model_item = _upsert_model(
        models_by_key,
        channel_id=active_ch.id,
        model_name=str(cfg.model_name or "").strip(),
        kind="chat",
        provider_type=active_ch.provider_type,
    )
    summary_model_item = _upsert_model(
        models_by_key,
        channel_id=active_ch.id,
        model_name=str(getattr(cfg, "summary_model_name", "") or "").strip(),
        kind="chat",
        provider_type=active_ch.provider_type,
    )
    fallback_ids: list[str] = []
    for fb in getattr(cfg, "fallback_models", None) or []:
        fb_item = _upsert_model(
            models_by_key,
            channel_id=active_ch.id,
            model_name=str(fb),
            kind="chat",
            provider_type=active_ch.provider_type,
        )
        if fb_item is not None and fb_item.id not in fallback_ids:
            fallback_ids.append(fb_item.id)

    # 3. Legacy embedding / rerank / vision sub-models
    global_base = str(cfg.base_url or "").strip()
    global_key = str(cfg.api_key or "").strip()
    emb_id = _migrate_sub_model(
        getattr(cfg, "embedding", None), "embedding", channels_by_id, models_by_key, active_ch.id, global_base, global_key
    )
    rerank_id = _migrate_sub_model(
        getattr(cfg, "rerank", None), "rerank", channels_by_id, models_by_key, active_ch.id, global_base, global_key
    )
    vision_id = _migrate_sub_model(
        getattr(cfg, "vision", None), "vision", channels_by_id, models_by_key, active_ch.id, global_base, global_key
    )

    role_defaults = ModelRoleDefaults(
        chat_model_id=active_model_item.id if active_model_item else "",
        summary_model_id=summary_model_item.id if summary_model_item else "",
        fallback_model_ids=fallback_ids[:5],
        embedding_model_id=emb_id,
        rerank_model_id=rerank_id,
        vision_model_id=vision_id,
    )

    return cfg.model_copy(
        update={
            "model_channels": list(channels_by_id.values()),
            "registered_models": list(models_by_key.values()),
            "role_defaults": role_defaults,
        }
    )


def resolve_registered_model(
    cfg: LLMConfig,
    model_id: str,
) -> tuple[RegisteredModel, ModelChannel] | None:
    """Resolve ``(RegisteredModel, ModelChannel)`` by ID from the registry."""
    target = str(model_id or "").strip()
    if not target:
        return None
    normalized = ensure_model_registry(cfg)
    channels = {ch.id: ch for ch in (normalized.model_channels or [])}
    for item in normalized.registered_models or []:
        if item.id == target:
            ch = channels.get(item.channel_id)
            if ch is not None:
                return item, ch
            return None
    return None


def sync_legacy_fields_from_registry(cfg: LLMConfig) -> LLMConfig:
    """Synchronize legacy ``LLMConfig`` top-level and sub-model fields from registry state."""
    channels = {ch.id: ch for ch in (cfg.model_channels or [])}
    models = {m.id: m for m in (cfg.registered_models or [])}
    defaults = getattr(cfg, "role_defaults", None) or ModelRoleDefaults()

    updates: dict[str, Any] = {}

    # 1. Primary chat model
    chat_model = models.get(defaults.chat_model_id) if defaults.chat_model_id else None
    if chat_model is not None and chat_model.channel_id in channels:
        chat_ch = channels[chat_model.channel_id]
        updates["provider"] = chat_ch.provider_type if chat_ch.is_builtin else chat_ch.id
        updates["model_name"] = chat_model.model_name
        updates["base_url"] = chat_ch.base_url
        updates["api_key"] = chat_ch.api_key
        updates["api_protocol"] = chat_model.api_protocol or chat_ch.api_protocol or "auto"

    # 2. Summary model
    if defaults.summary_model_id and defaults.summary_model_id in models:
        updates["summary_model_name"] = models[defaults.summary_model_id].model_name
    else:
        updates["summary_model_name"] = ""

    # 3. Fallback models (preserve names for legacy same-channel fallback logic)
    fallback_names: list[str] = []
    primary_name = str(updates.get("model_name") or cfg.model_name or "").strip().lower()
    for fb_id in defaults.fallback_model_ids or []:
        fb_m = models.get(fb_id)
        if fb_m is None or not fb_m.model_name:
            continue
        if fb_m.model_name.strip().lower() == primary_name:
            continue
        if fb_m.model_name not in fallback_names:
            fallback_names.append(fb_m.model_name)
        if len(fallback_names) >= 5:
            break
    updates["fallback_models"] = fallback_names

    # 4. Sync provider_profiles from channels + their first enabled chat model
    profiles: dict[str, ProviderProfile] = {
        pid: prof.model_copy(deep=True)
        for pid, prof in (getattr(cfg, "provider_profiles", None) or {}).items()
    }
    first_chat_by_channel: dict[str, RegisteredModel] = {}
    for m in cfg.registered_models or []:
        if m.kind == "chat" and m.enabled and m.channel_id not in first_chat_by_channel:
            first_chat_by_channel[m.channel_id] = m
    for ch in cfg.model_channels or []:
        pid = ch.provider_type if ch.is_builtin else ch.id
        ch_chat = (
            chat_model
            if (chat_model is not None and chat_model.channel_id == ch.id)
            else first_chat_by_channel.get(ch.id)
        )
        prev_prof = profiles.get(pid)
        profiles[pid] = ProviderProfile(
            model_name=ch_chat.model_name if ch_chat else (prev_prof.model_name if prev_prof else ""),
            base_url=ch.base_url,
            api_key=ch.api_key,
            summary_model_name=str(updates.get("summary_model_name") or "") if (chat_model and chat_model.channel_id == ch.id) else (prev_prof.summary_model_name if prev_prof else ""),
            fallback_models=list(fallback_names) if (chat_model and chat_model.channel_id == ch.id) else (list(prev_prof.fallback_models) if prev_prof else []),
            reasoning_effort=getattr(cfg, "reasoning_effort", "default") or "default",
            api_protocol=(ch_chat.api_protocol if (ch_chat and ch_chat.api_protocol) else ch.api_protocol) or "auto",
        )
    updates["provider_profiles"] = profiles

    # 5. Embedding / Rerank / Vision
    prev_emb = getattr(cfg, "embedding", None) or EmbeddingConfig()
    emb_m = models.get(defaults.embedding_model_id) if defaults.embedding_model_id else None
    if emb_m is not None and emb_m.channel_id in channels:
        emb_ch = channels[emb_m.channel_id]
        updates["embedding"] = EmbeddingConfig(
            enabled=bool(prev_emb.enabled),
            provider=emb_ch.provider_type if emb_ch.is_builtin else emb_ch.id,
            model_name=emb_m.model_name,
            base_url=emb_ch.base_url,
            api_key=emb_ch.api_key,
        )
    elif not defaults.embedding_model_id:
        updates["embedding"] = EmbeddingConfig(
            enabled=False,
            provider="",
            model_name="",
            base_url="",
            api_key="",
        )

    prev_rerank = getattr(cfg, "rerank", None) or RerankConfig()
    rerank_m = models.get(defaults.rerank_model_id) if defaults.rerank_model_id else None
    if rerank_m is not None and rerank_m.channel_id in channels:
        rerank_ch = channels[rerank_m.channel_id]
        updates["rerank"] = RerankConfig(
            enabled=bool(prev_rerank.enabled),
            provider=rerank_ch.provider_type if rerank_ch.is_builtin else rerank_ch.id,
            model_name=rerank_m.model_name,
            base_url=rerank_ch.base_url,
            api_key=rerank_ch.api_key,
            top_n=int(getattr(prev_rerank, "top_n", 4) or 4),
        )
    elif not defaults.rerank_model_id:
        updates["rerank"] = RerankConfig(
            enabled=False,
            provider="",
            model_name="",
            base_url="",
            api_key="",
            top_n=int(getattr(prev_rerank, "top_n", 4) or 4),
        )

    prev_vision = getattr(cfg, "vision", None) or VisionConfig()
    vis_m = models.get(defaults.vision_model_id) if defaults.vision_model_id else None
    if vis_m is not None and vis_m.channel_id in channels:
        vis_ch = channels[vis_m.channel_id]
        updates["vision"] = VisionConfig(
            enabled=bool(prev_vision.enabled),
            provider=vis_ch.provider_type if vis_ch.is_builtin else vis_ch.id,
            model_name=vis_m.model_name,
            base_url=vis_ch.base_url,
            api_key=vis_ch.api_key,
            api_protocol=(vis_m.api_protocol or vis_ch.api_protocol or "auto"),  # type: ignore[arg-type]
        )
    elif not defaults.vision_model_id:
        updates["vision"] = VisionConfig(
            enabled=False,
            provider="",
            model_name="",
            base_url="",
            api_key="",
            api_protocol="auto",
        )

    return cfg.model_copy(update=updates)


def _model_role_labels(defaults: ModelRoleDefaults, model_id: str) -> list[str]:
    roles: list[str] = []
    if defaults.chat_model_id == model_id:
        roles.append("默认对话")
    if defaults.summary_model_id == model_id:
        roles.append("摘要压缩")
    if model_id in (defaults.fallback_model_ids or []):
        roles.append("故障降级")
    if defaults.embedding_model_id == model_id:
        roles.append("知识库向量")
    if defaults.rerank_model_id == model_id:
        roles.append("知识库重排")
    if defaults.vision_model_id == model_id:
        roles.append("视觉旁路")
    return roles


def check_model_usage(
    cfg: LLMConfig,
    model_id: str,
    bots: list[BotConfig],
) -> dict[str, Any]:
    """Check whether a registered model is referenced by global defaults or any bot."""
    normalized = ensure_model_registry(cfg)
    defaults = normalized.role_defaults or ModelRoleDefaults()
    roles = _model_role_labels(defaults, model_id)

    target_pair = resolve_registered_model(normalized, model_id)
    target_provider = ""
    target_name = ""
    if target_pair is not None:
        tm, tch = target_pair
        target_provider = (tch.provider_type if tch.is_builtin else tch.id).strip().lower()
        target_ch_id = tch.id.strip().lower()
        target_name = tm.model_name.strip().lower()
    else:
        target_ch_id = ""

    referencing_bots: list[dict[str, str]] = []
    for bot in bots or []:
        ov = bot.model_override
        if not isinstance(ov, dict):
            continue
        ov_id = str(ov.get("model_id") or "").strip()
        ov_prov = str(ov.get("provider") or "").strip().lower()
        ov_name = str(ov.get("model_name") or "").strip().lower()
        matched = False
        if ov_id and ov_id == model_id:
            matched = True
        elif not ov_id and target_name and ov_name == target_name:
            if not ov_prov or ov_prov in {target_provider, target_ch_id}:
                matched = True
        if matched:
            referencing_bots.append({"id": bot.id, "name": bot.name})

    return {
        "in_use": bool(roles or referencing_bots),
        "roles": roles,
        "bots": referencing_bots,
    }


def build_masked_registry_snapshot(cfg: LLMConfig) -> dict[str, Any]:
    """Return a strictly secret-redacted snapshot of the unified model registry."""
    normalized = ensure_model_registry(cfg)
    defaults = normalized.role_defaults or ModelRoleDefaults()
    channels = list(normalized.model_channels or [])
    models = list(normalized.registered_models or [])

    channel_counts: dict[str, int] = {}
    for m in models:
        channel_counts[m.channel_id] = channel_counts.get(m.channel_id, 0) + 1

    channel_map = {ch.id: ch for ch in channels}
    masked_channels = [
        {
            "id": ch.id,
            "name": ch.name,
            "provider_type": ch.provider_type,
            "base_url": ch.base_url,
            "api_key": "",
            "api_key_masked": _mask_secret(ch.api_key),
            "has_api_key": bool(ch.api_key),
            "api_protocol": ch.api_protocol or "auto",
            "is_builtin": bool(ch.is_builtin),
            "models_count": channel_counts.get(ch.id, 0),
        }
        for ch in channels
    ]

    masked_models = []
    for m in models:
        ch = channel_map.get(m.channel_id)
        masked_models.append(
            {
                "id": m.id,
                "channel_id": m.channel_id,
                "channel_name": ch.name if ch else m.channel_id,
                "provider_type": ch.provider_type if ch else "custom",
                "model_name": m.model_name,
                "display_name": m.display_name or "",
                "kind": m.kind,
                "enabled": bool(m.enabled),
                "context_window": m.context_window,
                "supports_vision": bool(m.supports_vision),
                "supports_reasoning": bool(m.supports_reasoning),
                "api_protocol": m.api_protocol or "",
                "description": m.description or "",
                "default_roles": _model_role_labels(defaults, m.id),
            }
        )

    emb = getattr(normalized, "embedding", None) or EmbeddingConfig()
    rerank = getattr(normalized, "rerank", None) or RerankConfig()
    vis = getattr(normalized, "vision", None) or VisionConfig()

    return {
        "channels": masked_channels,
        "models": masked_models,
        "role_defaults": {
            "chat_model_id": defaults.chat_model_id or "",
            "summary_model_id": defaults.summary_model_id or "",
            "fallback_model_ids": list(defaults.fallback_model_ids or []),
            "embedding_model_id": defaults.embedding_model_id or "",
            "embedding_enabled": bool(getattr(emb, "enabled", False)),
            "rerank_model_id": defaults.rerank_model_id or "",
            "rerank_enabled": bool(getattr(rerank, "enabled", False)),
            "rerank_top_n": int(getattr(rerank, "top_n", 4) or 4),
            "vision_model_id": defaults.vision_model_id or "",
            "vision_enabled": bool(getattr(vis, "enabled", False)),
        },
        "runtime_params": {
            "temperature": normalized.temperature,
            "reasoning_effort": getattr(normalized, "reasoning_effort", "default") or "default",
            "max_steps": normalized.max_steps,
            "context_budget": normalized.context_budget,
            "max_context_turns": normalized.max_context_turns,
            "topic_idle_timeout_minutes": normalized.topic_idle_timeout_minutes,
        },
        "provider_presets": SUPPORTED_PROVIDERS,
    }


def build_available_chat_models_snapshot(cfg: LLMConfig) -> dict[str, Any]:
    """Build sanitized available-chat-models payload for session & bot selectors."""
    normalized = ensure_model_registry(cfg)
    defaults = normalized.role_defaults or ModelRoleDefaults()
    channel_map = {ch.id: ch for ch in (normalized.model_channels or [])}

    chat_models: list[dict[str, Any]] = []
    grouped: dict[str, dict[str, Any]] = {}

    for m in normalized.registered_models or []:
        if not m.enabled or m.kind != "chat":
            continue
        ch = channel_map.get(m.channel_id)
        if ch is None:
            continue
        is_default = m.id == defaults.chat_model_id
        provider_key = ch.provider_type if ch.is_builtin else ch.id
        entry = {
            "id": m.id,
            "channel_id": ch.id,
            "channel_name": ch.name,
            "provider": provider_key,
            "provider_type": ch.provider_type,
            "model_name": m.model_name,
            "display_name": m.display_name or "",
            "context_window": m.context_window,
            "supports_vision": bool(m.supports_vision),
            "supports_reasoning": bool(m.supports_reasoning),
            "is_default": is_default,
        }
        chat_models.append(entry)

        bucket = grouped.get(ch.id)
        if bucket is None:
            bucket = {
                "channel_id": ch.id,
                "provider": provider_key,
                "provider_name": ch.name,
                "model_name": m.model_name,
                "models": [],
                "reasoning_effort": getattr(normalized, "reasoning_effort", "default") or "default",
                "has_api_key": bool(ch.api_key),
                "is_default": False,
            }
            grouped[ch.id] = bucket
        if m.model_name not in bucket["models"]:
            bucket["models"].append(m.model_name)
        if is_default:
            bucket["is_default"] = True
            bucket["model_name"] = m.model_name

    chat_models.sort(
        key=lambda item: (
            0 if item["is_default"] else 1,
            str(item["channel_name"]).lower(),
            str(item["display_name"] or item["model_name"]).lower(),
        )
    )
    profiles = list(grouped.values())
    profiles.sort(key=lambda item: (0 if item["is_default"] else 1, str(item["provider_name"]).lower()))

    return {
        "active_model_id": defaults.chat_model_id or "",
        "active_provider": normalized.provider,
        "active_model": normalized.model_name,
        "active_reasoning_effort": getattr(normalized, "reasoning_effort", "default") or "default",
        "models": chat_models,
        "profiles": profiles,
    }
