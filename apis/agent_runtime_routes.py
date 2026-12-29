"""智能体运行配置、能力策略和模型探测路由。"""

from __future__ import annotations

import re
import uuid
from typing import Any, Dict, Optional

import httpx2
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response

from core.agent import model_url_guard
from core.agent.capabilities import (
    CapabilityConflict,
    CapabilityPolicyError,
    describe_capabilities,
    load_capability_snapshot,
    update_capability_policy,
)
from core.agent.constants import (
    BOT_PRESET_TEMPLATES,
    DEFAULT_STREAM_MAX_STEPS,
    DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES,
    DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    DEFAULT_WORKING_MEMORY_TURNS,
    HIGH_RISK_API_KEYWORDS,
    SUPPORTED_PROVIDERS,
)
from core.agent.durable_approvals import (
    ApprovalPolicyConfig,
    load_approval_policy,
    save_approval_policy,
)
from core.agent.models import (
    BotConfig,
    EmbeddingConfig,
    LLMConfig,
    ModelChannel,
    ModelRoleDefaults,
    ProviderProfile,
    RegisteredModel,
    RerankConfig,
    VisionConfig,
)
from core.agent.model_registry import (
    build_available_chat_models_snapshot,
    build_masked_registry_snapshot,
    check_model_usage,
    ensure_model_registry,
    infer_model_metadata,
    make_model_id,
    resolve_registered_model,
    sync_legacy_fields_from_registry,
)
from core.agent.sandbox import probe_sandbox_status, save_sandbox_runtime_settings
from core.auth import CurrentUser, current_user, require_admin
from core.network_settings import (
    NetworkConfigurationError,
    NetworkSettingsConflict,
    PrivateOrigins,
    deployment_view,
    save_deployment_network,
)

from . import agent_dependencies
from .agent_schemas import (
    BatchRegisterModelsPayload,
    CapabilityPolicyPayload,
    ChannelDiscoverPayload,
    ChannelTestPayload,
    DeploymentNetworkPayload,
    FetchModelsPayload,
    HighRiskKeywordsPayload,
    LLMConfigPayload,
    MAX_MODEL_NAME_CHARS,
    ModelChannelPayload,
    ModelDefaultsPayload,
    RegisteredModelPayload,
    SandboxRuntimeSettingsPayload,
    TestLLMConfigPayload,
    TestRagModelPayload,
    TracingConfigPayload,
    TracingTestPayload,
    WebSearchConfigPayload,
    WebSearchTestPayload,
)


router = APIRouter()


@router.get("/capabilities")
def get_capability_catalog(
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    try:
        result = describe_capabilities(
            load_capability_snapshot(agent_dependencies.bot_manager)
        )
        result["deployment_network"] = (
            deployment_view(agent_dependencies.bot_manager.settings_store)
            if _user.is_network_admin
            else None
        )
        response.headers["Cache-Control"] = "no-store"
        return result
    except (CapabilityPolicyError, NetworkConfigurationError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put("/capabilities")
def set_capability_policy(
    payload: CapabilityPolicyPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    try:
        deployment = (
            deployment_view(agent_dependencies.bot_manager.settings_store)
            if user.is_network_admin
            else None
        )
        snapshot = update_capability_policy(
            agent_dependencies.bot_manager,
            payload.disabled_ids,
            expected_version=payload.expected_version,
            catalog_version=payload.catalog_version,
            enabled_ids=payload.enabled_ids,
            web_fetch=payload.web_fetch,
            extension_network=payload.extension_network,
            browser=payload.browser,
        )
    except CapabilityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CapabilityPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except NetworkConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    agent_dependencies._write_agent_audit(
        user,
        action="agent.capabilities.update",
        bot_id="capability_policy",
        metadata={
            "version": snapshot.version,
            "disabled_ids": sorted(snapshot.disabled_ids),
            "enabled_ids": sorted(snapshot.enabled_ids),
            "web_fetch": snapshot.web_fetch.model_dump(mode="json"),
            "extension_network": snapshot.extension_network.model_dump(mode="json"),
            "catalog_version": snapshot.catalog_version,
        },
    )
    result = describe_capabilities(snapshot)
    result["deployment_network"] = deployment
    response.headers["Cache-Control"] = "no-store"
    return result


@router.put("/network/deployment")
def update_deployment_network(
    payload: DeploymentNetworkPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    if not user.is_network_admin:
        raise HTTPException(
            status_code=403,
            detail="需要部署网络管理员权限；普通管理员不能修改全服务私网例外",
        )
    response.headers["Cache-Control"] = "no-store"
    try:
        policy = PrivateOrigins.model_validate(
            payload.model_dump(exclude={"expected_version"})
        )
        result = save_deployment_network(
            agent_dependencies.bot_manager.settings_store,
            policy,
            expected_version=payload.expected_version,
            updated_by="\0".join((user.issuer, user.tenant_id, user.subject)),
        )
    except NetworkSettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except NetworkConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    agent_dependencies._write_agent_audit(
        user,
        action="network.deployment.update",
        bot_id="network_policy",
        metadata={
            "version": result["version"],
            "extension_origin_count": len(policy.extension_private_origins),
            "extension_trusted_network_count": len(policy.extension_trusted_networks),
            "web_origin_count": len(policy.web_private_origins),
            "allow_proxy_fake_ip": bool(policy.allow_proxy_fake_ip),
            "local_model_allowed_ports": policy.local_model_allowed_ports,
            "private_model_host_count": len(policy.private_model_hosts),
        },
    )
    return result


@router.get("/config")
def get_llm_config(_user=Depends(require_admin)):
    """获取大模型配置（API Key 脱敏）与支持的供应商列表。"""
    return {
        "config": agent_dependencies.bot_manager.get_masked_llm_config(),
        "providers": SUPPORTED_PROVIDERS,
    }


@router.get("/templates")
def list_bot_templates():
    """获取预设智能体角色模板。"""
    return {"success": True, "templates": BOT_PRESET_TEMPLATES}


@router.get("/security/high-risk-keywords")
def get_high_risk_keywords():
    """获取高危破坏性接口安全拦截规则与关键词。"""
    return {
        "success": True,
        "keywords": agent_dependencies.bot_manager.get_high_risk_keywords(),
        "default_keywords": HIGH_RISK_API_KEYWORDS,
    }


@router.post("/security/high-risk-keywords")
def update_high_risk_keywords(
    payload: HighRiskKeywordsPayload,
    user: CurrentUser = Depends(require_admin),
):
    """更新高危破坏性接口拦截关键词。"""
    updated = agent_dependencies.bot_manager.set_high_risk_keywords(
        payload.keywords,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
    )
    return {"success": True, "keywords": updated}


@router.get("/security/approval-policy")
def get_approval_policy(user: CurrentUser = Depends(current_user)):
    """获取高危审批的短等原地继续时间与持久化有效期全局策略。"""
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    policy = load_approval_policy(
        db_path, issuer=user.issuer, tenant_id=user.tenant_id
    )
    return {"success": True, "policy": policy.model_dump(mode="json")}


@router.put("/security/approval-policy")
def update_approval_policy(
    payload: ApprovalPolicyConfig,
    user: CurrentUser = Depends(require_admin),
):
    """更新高危审批全局策略（短等秒数与持久有效期小时数，0 表示永不过期）。"""
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    save_approval_policy(
        payload,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        db_path=db_path,
    )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.approval_policy.update",
        bot_id="approval_policy",
        metadata=payload.model_dump(mode="json"),
    )
    return {"success": True, "policy": payload.model_dump(mode="json")}


@router.get("/security/permission-policy")
def get_permission_policy(user: CurrentUser = Depends(current_user)):
    """获取跨工具声明式权限规则格配置（deny > ask > allow）。"""
    from core.agent.permission_policy import load_permission_policy, serialize_permission_policy

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    ruleset, default_effect = load_permission_policy(
        db_path, issuer=user.issuer, tenant_id=user.tenant_id
    )
    return {
        "success": True,
        "policy": serialize_permission_policy(ruleset, default_effect=default_effect),
    }


@router.put("/security/permission-policy")
def update_permission_policy(
    payload: dict[str, Any],
    user: CurrentUser = Depends(require_admin),
):
    """更新跨工具声明式权限规则格配置。"""
    from core.agent.permission_policy import save_permission_policy

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    saved = save_permission_policy(
        payload,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        db_path=db_path,
    )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.permission_policy.update",
        bot_id="permission_policy",
        metadata={
            "default_effect": saved["default_effect"],
            "rules_count": len(saved["rules"]),
        },
    )
    return {"success": True, "policy": saved}


@router.get("/security/permission-always-allows")
def list_permission_always_allows(
    bot_id: str | None = Query(default=None, max_length=128),
    all_users: bool = False,
    user: CurrentUser = Depends(current_user),
):
    """查询已持久化的「始终允许」权限授权记录。"""
    from core.agent.permission_policy import PermissionAlwaysAllowStore

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    owner_filter = None if (all_users and user.is_admin) else user.subject
    grants = PermissionAlwaysAllowStore(db_path).list_grants(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
        bot_id=bot_id,
        include_global=True,
    )
    return {"success": True, "grants": grants}


@router.delete("/security/permission-always-allows/{rule_id}")
def revoke_permission_always_allow(
    rule_id: str,
    user: CurrentUser = Depends(current_user),
):
    """撤销一条已持久化的「始终允许」权限授权记录。"""
    from core.agent.permission_policy import PermissionAlwaysAllowStore

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    owner_filter = None if user.is_admin else user.subject
    revoked = PermissionAlwaysAllowStore(db_path).revoke(
        rule_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
    )
    if not revoked:
        raise HTTPException(status_code=404, detail="未找到对应的「始终允许」授权记录")
    agent_dependencies._write_agent_audit(
        user,
        action="agent.permission_always_allow.revoke",
        bot_id="permission_policy",
        metadata={"rule_id": rule_id},
    )
    return {"success": True, "rule_id": rule_id}


@router.get("/security/risk-reviewer")
def get_risk_reviewer_policy(user: CurrentUser = Depends(current_user)):
    """获取高危操作 LLM 智能预审策略配置。"""
    from core.agent.risk_reviewer import load_risk_reviewer_policy, serialize_risk_reviewer_policy

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    policy = load_risk_reviewer_policy(
        db_path, issuer=user.issuer, tenant_id=user.tenant_id
    )
    return {
        "success": True,
        "policy": serialize_risk_reviewer_policy(policy),
    }


@router.put("/security/risk-reviewer")
def update_risk_reviewer_policy(
    payload: dict[str, Any],
    user: CurrentUser = Depends(require_admin),
):
    """更新高危操作 LLM 智能预审策略配置（仅管理员）。"""
    from core.agent.risk_reviewer import save_risk_reviewer_policy

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    saved = save_risk_reviewer_policy(
        payload,
        actor_subject=user.subject,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        db_path=db_path,
    )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.risk_reviewer_policy.update",
        bot_id="risk_reviewer",
        metadata={
            "enabled": saved["enabled"],
            "auto_approve_low_risk": saved["auto_approve_low_risk"],
            "auto_deny_critical": saved["auto_deny_critical"],
            "timeout_seconds": saved["timeout_seconds"],
            "review_actions_count": len(saved["review_actions"]),
        },
    )
    return {"success": True, "policy": saved}


@router.get("/runtime/lanes")
def get_runtime_command_lanes(user: CurrentUser = Depends(current_user)):
    """查询双层并发车道实时占用与排队指标。"""
    del user
    from core.agent.command_lanes import command_lane_scheduler

    return {"success": True, "lanes": command_lane_scheduler.snapshot_stats()}


@router.post("/config")
def save_llm_config(
    payload: LLMConfigPayload,
    _user=Depends(require_admin),
):
    """保存大模型连接配置（支持按厂商独立保存档案，可选是否设为全局默认）。"""
    existing = agent_dependencies.bot_manager.get_llm_config()
    profiles: dict[str, ProviderProfile] = {
        pid: profile.model_copy(deep=True)
        for pid, profile in (getattr(existing, "provider_profiles", None) or {}).items()
    }
    # 确保切换前正在生效的厂商档案被完整留存，避免切换后丢失密钥或地址
    if existing.provider:
        profiles[existing.provider] = ProviderProfile(
            model_name=existing.model_name,
            base_url=existing.base_url,
            api_key=existing.api_key,
            summary_model_name=getattr(existing, "summary_model_name", ""),
            fallback_models=list(getattr(existing, "fallback_models", None) or []),
            reasoning_effort=getattr(existing, "reasoning_effort", "default") or "default",
            api_protocol=getattr(existing, "api_protocol", "auto") or "auto",
        )

    target_provider = payload.provider.strip()
    prev_profile = profiles.get(target_provider)
    api_key = payload.api_key.strip() if payload.api_key is not None else ""
    if not api_key and prev_profile and prev_profile.api_key:
        api_key = prev_profile.api_key

    primary_model_name = payload.model_name.strip()
    if payload.fallback_models is not None:
        cleaned_fallbacks: list[str] = []
        seen_fallbacks: set[str] = {primary_model_name.lower()}
        for raw_fb in payload.fallback_models:
            fb_name = str(raw_fb or "").strip()[:MAX_MODEL_NAME_CHARS]
            if not fb_name:
                continue
            low = fb_name.lower()
            if low in seen_fallbacks:
                continue
            seen_fallbacks.add(low)
            cleaned_fallbacks.append(fb_name)
            if len(cleaned_fallbacks) >= 5:
                break
    else:
        source_fallbacks = prev_profile.fallback_models if prev_profile else []
        cleaned_fallbacks = [
            name
            for name in (source_fallbacks or [])
            if str(name or "").strip().lower() != primary_model_name.lower()
        ][:5]

    resolved_summary_model = (
        payload.summary_model_name.strip()
        if payload.summary_model_name is not None
        else (prev_profile.summary_model_name if prev_profile else "")
    )

    resolved_reasoning_effort = (
        payload.reasoning_effort
        if payload.reasoning_effort is not None
        else (getattr(prev_profile, "reasoning_effort", "default") if prev_profile else "default")
    )
    resolved_api_protocol = (
        payload.api_protocol
        if payload.api_protocol is not None
        else (getattr(prev_profile, "api_protocol", "auto") if prev_profile else "auto")
    )

    target_profile = ProviderProfile(
        model_name=primary_model_name,
        base_url=payload.base_url.strip(),
        api_key=api_key,
        summary_model_name=resolved_summary_model,
        fallback_models=cleaned_fallbacks,
        reasoning_effort=resolved_reasoning_effort,
        api_protocol=resolved_api_protocol,
    )
    profiles[target_provider] = target_profile

    prev_emb = getattr(existing, "embedding", None) or EmbeddingConfig()
    if payload.embedding is not None:
        emb_provider = payload.embedding.provider.strip()
        emb_key = payload.embedding.api_key.strip() if payload.embedding.api_key is not None else ""
        if not emb_key and prev_emb.api_key and (not emb_provider or emb_provider == getattr(prev_emb, "provider", "")):
            emb_key = prev_emb.api_key
        resolved_embedding = EmbeddingConfig(
            enabled=bool(payload.embedding.enabled),
            provider=emb_provider,
            model_name=payload.embedding.model_name.strip(),
            base_url=payload.embedding.base_url.strip(),
            api_key=emb_key,
        )
    else:
        resolved_embedding = prev_emb.model_copy(deep=True)

    prev_rerank = getattr(existing, "rerank", None) or RerankConfig()
    if payload.rerank is not None:
        rerank_provider = payload.rerank.provider.strip()
        rerank_key = payload.rerank.api_key.strip() if payload.rerank.api_key is not None else ""
        if not rerank_key and prev_rerank.api_key and (not rerank_provider or rerank_provider == getattr(prev_rerank, "provider", "")):
            rerank_key = prev_rerank.api_key
        resolved_rerank = RerankConfig(
            enabled=bool(payload.rerank.enabled),
            provider=rerank_provider,
            model_name=payload.rerank.model_name.strip(),
            base_url=payload.rerank.base_url.strip(),
            api_key=rerank_key,
            top_n=int(payload.rerank.top_n),
        )
    else:
        resolved_rerank = prev_rerank.model_copy(deep=True)

    prev_vision = getattr(existing, "vision", None) or VisionConfig()
    if payload.vision is not None:
        vis_provider = payload.vision.provider.strip()
        vis_key = payload.vision.api_key.strip() if payload.vision.api_key is not None else ""
        if not vis_key and prev_vision.api_key and (not vis_provider or vis_provider == getattr(prev_vision, "provider", "")):
            vis_key = prev_vision.api_key
        resolved_vision = VisionConfig(
            enabled=bool(payload.vision.enabled),
            provider=vis_provider,
            model_name=payload.vision.model_name.strip(),
            base_url=payload.vision.base_url.strip(),
            api_key=vis_key,
            api_protocol=payload.vision.api_protocol or "auto",
        )
    else:
        resolved_vision = prev_vision.model_copy(deep=True)

    shared_runtime = {
        "temperature": payload.temperature,
        "max_steps": (
            payload.max_steps
            if payload.max_steps is not None
            else DEFAULT_STREAM_MAX_STEPS
        ),
        "context_budget": (
            payload.context_budget
            if payload.context_budget is not None
            else DEFAULT_WORKING_MEMORY_CHAR_BUDGET
        ),
        "max_context_turns": (
            payload.max_context_turns
            if payload.max_context_turns is not None
            else DEFAULT_WORKING_MEMORY_TURNS
        ),
        "topic_idle_timeout_minutes": (
            payload.topic_idle_timeout_minutes
            if payload.topic_idle_timeout_minutes is not None
            else getattr(existing, "topic_idle_timeout_minutes", DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES)
        ),
        "embedding": resolved_embedding,
        "rerank": resolved_rerank,
        "vision": resolved_vision,
    }

    if payload.activate or target_provider == existing.provider:
        new_config = LLMConfig(
            provider=target_provider,
            model_name=target_profile.model_name,
            base_url=target_profile.base_url,
            api_key=target_profile.api_key,
            summary_model_name=target_profile.summary_model_name,
            fallback_models=target_profile.fallback_models,
            reasoning_effort=target_profile.reasoning_effort,
            api_protocol=target_profile.api_protocol,
            provider_profiles=profiles,
            **shared_runtime,
        )
    else:
        new_config = LLMConfig(
            provider=existing.provider,
            model_name=existing.model_name,
            base_url=existing.base_url,
            api_key=existing.api_key,
            summary_model_name=getattr(existing, "summary_model_name", ""),
            fallback_models=list(getattr(existing, "fallback_models", None) or []),
            reasoning_effort=getattr(existing, "reasoning_effort", "default") or "default",
            api_protocol=getattr(existing, "api_protocol", "auto") or "auto",
            provider_profiles=profiles,
            **shared_runtime,
        )

    # Preserve existing v3 registry items if present, while updating the edited channel/primary model in place
    if getattr(existing, "model_channels", None):
        reg_channels = [ch.model_copy(deep=True) for ch in existing.model_channels]
        reg_models = [m.model_copy(deep=True) for m in (existing.registered_models or [])]
        reg_defaults = (existing.role_defaults or ModelRoleDefaults()).model_copy(deep=True)
        matched_ch = next(
            (ch for ch in reg_channels if ch.id == target_provider or (ch.is_builtin and ch.provider_type == target_provider)),
            None,
        )
        if matched_ch is not None:
            matched_ch.base_url = target_profile.base_url
            matched_ch.api_key = target_profile.api_key
            matched_ch.api_protocol = target_profile.api_protocol
        else:
            from core.agent.providers import get_provider_spec
            spec = get_provider_spec(target_provider)
            matched_ch = ModelChannel(
                id=target_provider,
                name=spec.name if spec else target_provider,
                provider_type=target_provider,
                base_url=target_profile.base_url,
                api_key=target_profile.api_key,
                api_protocol=target_profile.api_protocol,
                is_builtin=bool(spec and spec.ui_visible),
            )
            reg_channels.append(matched_ch)
        if target_profile.model_name:
            matched_m = next(
                (m for m in reg_models if m.channel_id == matched_ch.id and m.kind == "chat" and m.model_name.lower() == target_profile.model_name.lower()),
                None,
            )
            if matched_m is None:
                inferred = infer_model_metadata(target_profile.model_name, matched_ch.provider_type)
                matched_m = RegisteredModel(
                    id=make_model_id(matched_ch.id, "chat", target_profile.model_name),
                    channel_id=matched_ch.id,
                    model_name=target_profile.model_name,
                    kind="chat",
                    enabled=True,
                    context_window=inferred["context_window"],
                    supports_vision=bool(inferred["supports_vision"]),
                    supports_reasoning=bool(inferred["supports_reasoning"]),
                )
                reg_models.append(matched_m)
            if payload.activate or target_provider == existing.provider:
                reg_defaults.chat_model_id = matched_m.id
        new_config = new_config.model_copy(
            update={
                "model_channels": reg_channels,
                "registered_models": reg_models,
                "role_defaults": reg_defaults,
            }
        )

    agent_dependencies.bot_manager.save_llm_config(new_config)
    return {
        "success": True,
        "config": agent_dependencies.bot_manager.get_masked_llm_config(),
    }


@router.get("/models/available")
def list_available_models_sanitized(_user: CurrentUser = Depends(current_user)):
    """返回已启用的可用对话模型目录（严格脱敏，不包含 API Key 或私有 Base URL）。"""
    saved = agent_dependencies.bot_manager.get_llm_config()
    return build_available_chat_models_snapshot(saved)


@router.post("/config/test-rag")
def test_rag_model_connection(
    payload: TestRagModelPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """测试 Embedding 或 Rerank 检索模型连通性。"""
    from core.agent.rag_embeddings import (
        embed_texts,
        rerank_documents,
        resolve_rag_endpoint_credentials,
    )

    saved = agent_dependencies.bot_manager.get_llm_config()
    saved_sub = getattr(saved, payload.kind, None)
    saved_sub_base = str(getattr(saved_sub, "base_url", "") or "").strip()
    saved_sub_key = str(getattr(saved_sub, "api_key", "") or "").strip()
    global_base = str(getattr(saved, "base_url", "") or "").strip()
    global_key = str(getattr(saved, "api_key", "") or "").strip()

    req_provider = (payload.provider or "").strip()
    req_base = payload.base_url.strip()
    req_key = (payload.api_key or "").strip()
    has_user_key = bool(req_key and "..." not in req_key)

    if req_provider and req_provider.lower() != "custom":
        # Reuse selected saved provider profile (or active global provider if matching)
        virtual_sub = type(
            "_RagSub",
            (),
            {
                "provider": req_provider,
                "base_url": req_base,
                "api_key": req_key if has_user_key else "",
            },
        )()
        target_base, target_key = resolve_rag_endpoint_credentials(saved, virtual_sub)
    else:
        target_base = req_base or ("" if req_provider.lower() == "custom" else (saved_sub_base or global_base))
        norm_target = target_base.rstrip("/")
        if has_user_key:
            target_key = req_key
        elif saved_sub_key and norm_target and norm_target == saved_sub_base.rstrip("/"):
            target_key = saved_sub_key
        elif global_key and norm_target and norm_target == global_base.rstrip("/"):
            target_key = global_key
        else:
            target_key = ""

    if not target_base:
        return {"success": False, "error": "连接失败: Base URL 不能为空"}
    target_model = payload.model_name.strip()
    if not target_model:
        return {"success": False, "error": "连接失败: 请先填写模型标识"}

    db_path = getattr(getattr(agent_dependencies.bot_manager, "settings_store", None), "path", None)
    try:
        if payload.kind == "vision":
            from core.agent.vision_bridge import test_vlm_connection

            probe_vision_cfg = VisionConfig(
                enabled=True,
                provider=req_provider,
                model_name=target_model,
                base_url=target_base,
                api_key=target_key,
                api_protocol=payload.api_protocol or "auto",
            )
            return test_vlm_connection(saved, probe_vision_cfg)
        if payload.kind == "embedding":
            vecs = embed_texts(
                ["Nova Studio embedding connectivity ping"],
                model_name=target_model,
                base_url=target_base,
                api_key=target_key,
                db_path=db_path,
                timeout=15.0,
            )
            dim = len(vecs[0]) if vecs else 0
            return {"success": True, "message": f"Embedding 连接成功（向量维度 {dim}）"}
        rerank_documents(
            "ping",
            ["alpha", "beta"],
            model_name=target_model,
            base_url=target_base,
            api_key=target_key,
            top_n=2,
            db_path=db_path,
            timeout=15.0,
        )
        return {"success": True, "message": "Rerank 重排模型连接成功！"}
    except Exception as exc:
        return {"success": False, "error": f"连接失败: {exc}"}


@router.post("/config/test")
def test_llm_connection(
    payload: Optional[TestLLMConfigPayload] = None,
    _user=Depends(require_admin),
):
    """测试当前默认或指定厂商档案的大模型连通性。"""
    saved = agent_dependencies.bot_manager.get_llm_config()
    if payload is not None and any(
        value is not None
        for value in (payload.provider, payload.model_name, payload.base_url, payload.api_key)
    ):
        target_provider = (payload.provider or saved.provider).strip()
        profiles = getattr(saved, "provider_profiles", None) or {}
        saved_profile = profiles.get(target_provider)
        if saved_profile is None and target_provider == saved.provider:
            saved_profile = ProviderProfile(
                model_name=saved.model_name,
                base_url=saved.base_url,
                api_key=saved.api_key,
                summary_model_name=getattr(saved, "summary_model_name", ""),
                fallback_models=list(getattr(saved, "fallback_models", None) or []),
            )
        target_base_url = (
            payload.base_url
            if payload.base_url is not None
            else (saved_profile.base_url if saved_profile else "")
        ).strip()
        target_model = (
            payload.model_name
            if payload.model_name is not None
            else (saved_profile.model_name if saved_profile else "")
        ).strip()
        if not target_base_url:
            return {"success": False, "error": "连接失败: Base URL 不能为空"}
        if not target_model:
            return {"success": False, "error": "连接失败: 请先填写或选择模型标识"}
        _validate_model_base_url(target_base_url)
        requested_key = (payload.api_key or "").strip()
        has_user_key = bool(requested_key and "..." not in requested_key)
        saved_base = (saved_profile.base_url if saved_profile else "").strip().rstrip("/")
        if has_user_key:
            target_api_key = requested_key
        elif (
            saved_profile
            and saved_profile.api_key
            and (payload.base_url is None or target_base_url.rstrip("/") == saved_base)
        ):
            target_api_key = saved_profile.api_key
        else:
            target_api_key = ""
        config = LLMConfig(
            provider=target_provider,
            model_name=target_model,
            base_url=target_base_url,
            api_key=target_api_key,
            temperature=saved.temperature,
            reasoning_effort=(
                getattr(saved_profile, "reasoning_effort", "default")
                if saved_profile is not None
                else getattr(saved, "reasoning_effort", "default")
            )
            or "default",
            api_protocol=(
                payload.api_protocol
                or (
                    getattr(saved_profile, "api_protocol", "auto")
                    if saved_profile is not None
                    else getattr(saved, "api_protocol", "auto")
                )
                or "auto"
            ),
        )
    else:
        config = saved
    model = None
    try:
        model = agent_dependencies.agent_engine.create_model(config)
        response = model([{"role": "user", "content": "Ping"}])
        text = str(response) if hasattr(response, "__str__") else "OK"
        return {
            "success": True,
            "message": "大模型连接成功！",
            "response": text[:100],
        }
    except Exception as exc:
        return {"success": False, "error": f"连接失败: {exc}"}
    finally:
        if model is not None:
            if hasattr(model, "fallback_specs") and callable(getattr(model, "close", None)):
                try:
                    model.close()
                except Exception:
                    pass
            elif getattr(model, "_owns_client", False):
                client = getattr(model, "client", None)
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass


def _validate_model_base_url(base_url: str) -> str:
    """校验模型出站地址并转换为 HTTP 异常。"""
    try:
        settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
        db_path = getattr(settings_store, "path", None)
        return model_url_guard.validate_model_base_url(base_url, db_path=db_path)
    except model_url_guard.UnsafeModelUrlError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _is_local_model_base_url(base_url: str) -> bool:
    return model_url_guard.is_local_model_base_url(base_url)


def _is_official_model_base_url(provider: str, base_url: str) -> bool:
    return model_url_guard.is_official_model_base_url(provider, base_url)


def _validate_model_override_for_persistence(
    model_override: Optional[Dict[str, Any]],
    user: CurrentUser,
) -> Optional[Dict[str, Any]]:
    """持久化智能体前校验自定义模型地址和 API Key。"""
    if not model_override:
        return model_override
    base_url = str(model_override.get("base_url") or "").strip()
    if not base_url:
        return model_override
    _validate_model_base_url(base_url)
    provider = str(
        model_override.get("provider")
        or agent_dependencies.bot_manager.get_llm_config().provider
        or ""
    ).lower()
    trusted_target = _is_local_model_base_url(base_url) or _is_official_model_base_url(
        provider,
        base_url,
    )
    if not user.is_admin and not trusted_target:
        api_key = str(model_override.get("api_key") or "").strip()
        if not api_key or "..." in api_key:
            raise HTTPException(
                status_code=403,
                detail="普通用户使用自定义模型地址时必须在智能体模型配置中提供自己的 API Key",
            )
    return model_override


@router.post("/models")
@router.get("/models")
def fetch_available_models(
    payload: Optional[FetchModelsPayload] = None,
    user: CurrentUser = Depends(current_user),
):
    """探测模型提供商的可用模型列表。"""
    config = agent_dependencies.bot_manager.get_llm_config()
    rag_kind = getattr(payload, "rag_kind", None) if payload else None
    provider = (payload.provider if payload and payload.provider else config.provider) or "deepseek"

    profiles_map = getattr(config, "provider_profiles", None) or {}
    saved_profile = profiles_map.get(provider)
    if saved_profile is None:
        prov_low = str(provider or "").strip().lower()
        for pk, pv in profiles_map.items():
            if str(pk or "").strip().lower() == prov_low:
                saved_profile = pv
                break

    if payload and payload.base_url is not None and payload.base_url.strip():
        base_url = payload.base_url.strip()
    elif rag_kind and saved_profile is not None and str(getattr(saved_profile, "base_url", "") or "").strip():
        base_url = str(saved_profile.base_url).strip()
    elif payload and payload.base_url is not None:
        base_url = payload.base_url.strip()
    else:
        base_url = (config.base_url or "").strip()

    requested_key = payload.api_key.strip() if payload and payload.api_key is not None else ""
    has_user_key = bool(requested_key and "..." not in requested_key)
    config_provider = str(getattr(config, "provider", "") or "").strip().lower()
    effective_provider = str(provider or "").strip().lower()
    config_base_url = str(getattr(config, "base_url", "") or "").strip().rstrip("/")
    requested_base_url = base_url.rstrip("/")
    saved_profile_base = (
        str(saved_profile.base_url or "").strip().rstrip("/") if saved_profile else ""
    )
    saved_rag_sub = getattr(config, rag_kind, None) if rag_kind in {"embedding", "rerank", "vision"} else None
    saved_rag_base = str(getattr(saved_rag_sub, "base_url", "") or "").strip().rstrip("/")
    saved_rag_key = str(getattr(saved_rag_sub, "api_key", "") or "").strip()
    if has_user_key:
        api_key = requested_key
    elif (
        effective_provider == config_provider
        and (
            not payload
            or payload.base_url is None
            or not requested_base_url
            or requested_base_url == config_base_url
        )
    ):
        api_key = config.api_key
    elif (
        user.is_admin
        and saved_profile is not None
        and saved_profile.api_key
        and (
            not payload
            or payload.base_url is None
            or not requested_base_url
            or requested_base_url == saved_profile_base
        )
    ):
        api_key = saved_profile.api_key
    elif (
        user.is_admin
        and saved_rag_key
        and requested_base_url
        and requested_base_url == saved_rag_base
    ):
        api_key = saved_rag_key
    else:
        api_key = ""

    from core.agent.providers import get_provider_spec, model_discovery_urls

    spec = get_provider_spec(provider)
    rag_presets = {
        "embedding": [
            "text-embedding-3-small",
            "text-embedding-3-large",
            "BAAI/bge-m3",
            "Pro/BAAI/bge-m3",
            "Qwen/Qwen3-Embedding-8B",
            "nomic-embed-text",
        ],
        "rerank": [
            "BAAI/bge-reranker-v2-m3",
            "Pro/BAAI/bge-reranker-v2-m3",
            "Qwen/Qwen3-Reranker-8B",
            "gte-rerank-v2",
            "rerank-v3.5",
        ],
        "vision": [
            "gpt-4o-mini",
            "glm-4v-flash",
            "qwen2.5-vl-7b-instruct",
            "gemini-2.5-flash",
            "Pro/Qwen/Qwen2.5-VL-7B-Instruct",
        ],
    }
    preset_models = list(rag_presets[rag_kind]) if rag_kind in rag_presets else (list(spec.models) if spec else [])

    is_official_target = not base_url or _is_official_model_base_url(provider, base_url)
    if not user.is_admin and base_url and not is_official_target and not has_user_key:
        return {
            "success": True,
            "models": preset_models,
            "source": "preset",
            "message": "普通用户探测自定义或本地地址需要管理员权限，已返回推荐模型列表",
        }
    if not user.is_admin and base_url and _is_local_model_base_url(base_url):
        return {
            "success": True,
            "models": preset_models,
            "source": "preset",
            "message": "普通用户不能探测本地回环地址，已返回推荐模型列表",
        }

    if not base_url:
        return {
            "success": True,
            "models": preset_models,
            "source": "preset",
            "message": "Base URL 为空，返回该提供商默认推荐模型列表",
        }

    normalized_base = _validate_model_base_url(base_url)
    candidates = model_discovery_urls(provider, normalized_base)

    low_base = normalized_base.lower()
    requested_protocol = str(getattr(payload, "api_protocol", "") or "").strip().lower()
    if (
        requested_protocol == "anthropic-messages"
        or effective_provider == "anthropic"
        or "anthropic.com" in low_base
    ):
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
    elif (
        requested_protocol == "google-generative-ai"
        or effective_provider in {"google", "gemini"}
        or "generativelanguage.googleapis.com" in low_base
    ):
        headers = {"x-goog-api-key": api_key} if api_key else {}
    else:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    found_models = []
    last_error = None

    with model_url_guard.create_guarded_httpx_client(timeout=httpx2.Timeout(6.0, connect=3.0)) as client:
        for url in candidates:
            try:
                response = client.get(url, headers=headers)
                if response.status_code == 200:
                    data = response.json()
                    items = []
                    if isinstance(data, dict):
                        if isinstance(data.get("data"), list):
                            items = data["data"]
                        elif isinstance(data.get("models"), list):
                            items = data["models"]
                    elif isinstance(data, list):
                        items = data

                    for item in items:
                        if isinstance(item, dict):
                            model_id = item.get("id") or item.get("name") or item.get("model")
                            if model_id and isinstance(model_id, str):
                                if effective_provider in {"google", "gemini"} and model_id.startswith("models/"):
                                    model_id = model_id.split("/", 1)[1]
                                found_models.append(model_id)
                        elif isinstance(item, str):
                            found_models.append(item)
                    if found_models:
                        break
                else:
                    last_error = f"HTTP {response.status_code}: {response.text[:100]}"
            except Exception as exc:
                last_error = str(exc)

    if found_models:
        seen = set()
        deduped = []
        for model in found_models:
            if model not in seen:
                seen.add(model)
                deduped.append(model)
        if rag_kind == "embedding":
            emb_re = re.compile(
                r"(?:embed|bge-m3|bge-large|bge-small|bge-base|e5-|jina-embeddings|nomic-embed|mxbai-embed|gte-)",
                re.IGNORECASE,
            )
            deduped.sort(key=lambda m: (0 if emb_re.search(m) else 1, m.lower()))
        elif rag_kind == "rerank":
            rerank_re = re.compile(
                r"(?:rerank|bge-reranker|gte-rerank|jina-reranker)",
                re.IGNORECASE,
            )
            deduped.sort(key=lambda m: (0 if rerank_re.search(m) else 1, m.lower()))
        elif rag_kind == "vision":
            vision_re = re.compile(
                r"(?:vl|vision|4o|gemini|claude|glm-4v|glm-4\.6v|qwen.*vl)",
                re.IGNORECASE,
            )
            deduped.sort(key=lambda m: (0 if vision_re.search(m) else 1, m.lower()))
        return {
            "success": True,
            "models": deduped,
            "source": "remote",
            "message": f"成功从远程探测到 {len(deduped)} 个可用模型",
        }

    return {
        "success": False,
        "models": preset_models,
        "source": "fallback",
        "error": last_error or "未探测到模型列表",
        "message": f"远程探测未响应（{last_error or '接口无返回'}），已呈现官方推荐常用模型",
    }


# ---------------------------------------------------------------------------
# Unified Model Registry (v3): Channels, Registered Models, Role Defaults
# ---------------------------------------------------------------------------


def _discover_models_for_endpoint(
    provider_type: str,
    base_url: str,
    api_key: str,
    api_protocol: str = "auto",
) -> tuple[bool, list[str], str]:
    """Fetch remote model IDs from an endpoint with SSRF protection."""
    from core.agent.providers import get_provider_spec, model_discovery_urls

    clean_base = str(base_url or "").strip()
    spec = get_provider_spec(provider_type)
    presets = list(spec.models) if spec else []
    if not clean_base:
        return False, presets, "Base URL 为空，无法探测远程模型"

    normalized_base = _validate_model_base_url(clean_base)
    candidates = model_discovery_urls(provider_type, normalized_base)
    low_base = normalized_base.lower()
    eff_provider = str(provider_type or "").strip().lower()
    req_proto = str(api_protocol or "auto").strip().lower()

    if (
        req_proto == "anthropic-messages"
        or eff_provider == "anthropic"
        or "anthropic.com" in low_base
    ):
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
    elif (
        req_proto == "google-generative-ai"
        or eff_provider in {"google", "gemini"}
        or "generativelanguage.googleapis.com" in low_base
    ):
        headers = {"x-goog-api-key": api_key} if api_key else {}
    else:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    found_models: list[str] = []
    last_error = ""
    with model_url_guard.create_guarded_httpx_client(timeout=httpx2.Timeout(6.0, connect=3.0)) as client:
        for url in candidates:
            try:
                response = client.get(url, headers=headers)
                if response.status_code == 200:
                    data = response.json()
                    items = []
                    if isinstance(data, dict):
                        if isinstance(data.get("data"), list):
                            items = data["data"]
                        elif isinstance(data.get("models"), list):
                            items = data["models"]
                    elif isinstance(data, list):
                        items = data
                    for item in items:
                        if isinstance(item, dict):
                            mid = item.get("id") or item.get("name") or item.get("model")
                            if mid and isinstance(mid, str):
                                if eff_provider in {"google", "gemini"} and mid.startswith("models/"):
                                    mid = mid.split("/", 1)[1]
                                found_models.append(mid.strip())
                        elif isinstance(item, str) and item.strip():
                            found_models.append(item.strip())
                    if found_models:
                        break
                else:
                    last_error = f"HTTP {response.status_code}: {response.text[:100]}"
            except Exception as exc:
                last_error = str(exc)

    if found_models:
        deduped: list[str] = []
        seen: set[str] = set()
        for name in found_models:
            if name and name.lower() not in seen:
                seen.add(name.lower())
                deduped.append(name)
        deduped.sort(key=lambda m: m.lower())
        return True, deduped, f"成功从远程探测到 {len(deduped)} 个可用模型"
    return False, presets, f"远程探测未响应（{last_error or '接口无返回'}）"


def _probe_single_registered_model(
    saved: LLMConfig,
    reg_model: RegisteredModel,
    reg_channel: ModelChannel,
) -> dict[str, Any]:
    """Run a live connectivity probe tailored to the model's kind."""
    kind = reg_model.kind
    eff_provider = reg_channel.provider_type if reg_channel.is_builtin else reg_channel.id
    eff_proto = reg_model.api_protocol or reg_channel.api_protocol or "auto"
    if not reg_channel.base_url.strip():
        return {"success": False, "error": "连接失败: 所属渠道 Base URL 为空"}
    _validate_model_base_url(reg_channel.base_url)

    if kind == "embedding":
        from core.agent.rag_embeddings import embed_texts

        vecs = embed_texts(
            ["ping"],
            base_url=reg_channel.base_url,
            api_key=reg_channel.api_key,
            model_name=reg_model.model_name,
            timeout=10.0,
        )
        if vecs and vecs[0]:
            return {"success": True, "message": f"向量模型连通成功（维度 {len(vecs[0])}）"}
        return {"success": False, "error": "向量接口未返回有效向量"}

    if kind == "rerank":
        from core.agent.rag_embeddings import rerank_documents

        ranked = rerank_documents(
            "ping",
            ["alpha", "ping"],
            base_url=reg_channel.base_url,
            api_key=reg_channel.api_key,
            model_name=reg_model.model_name,
            top_n=2,
            timeout=10.0,
        )
        if ranked:
            return {"success": True, "message": f"重排模型连通成功（返回 {len(ranked)} 条）"}
        return {"success": False, "error": "重排接口未返回有效结果"}

    if kind == "vision":
        from core.agent.vision_bridge import test_vlm_connection

        probe_vision_cfg = VisionConfig(
            enabled=True,
            provider="custom",
            model_name=reg_model.model_name,
            base_url=reg_channel.base_url,
            api_key=reg_channel.api_key,
            api_protocol=eff_proto,  # type: ignore[arg-type]
        )
        return test_vlm_connection(saved, probe_vision_cfg)

    probe_cfg = LLMConfig(
        provider=eff_provider,
        model_name=reg_model.model_name,
        base_url=reg_channel.base_url,
        api_key=reg_channel.api_key,
        temperature=saved.temperature,
        reasoning_effort="off" if reg_model.supports_reasoning else "default",
        api_protocol=eff_proto,  # type: ignore[arg-type]
    )
    model_client = None
    try:
        model_client = agent_dependencies.agent_engine.create_model(probe_cfg)
        response = model_client([{"role": "user", "content": "Ping"}])
        text = str(response) if hasattr(response, "__str__") else "OK"
        return {"success": True, "message": "对话模型连通成功！", "response": text[:100]}
    except Exception as exc:
        return {"success": False, "error": f"连接失败: {exc}"}
    finally:
        if model_client is not None:
            if hasattr(model_client, "fallback_specs") and callable(getattr(model_client, "close", None)):
                try:
                    model_client.close()
                except Exception:
                    pass
            elif getattr(model_client, "_owns_client", False):
                client = getattr(model_client, "client", None)
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass


@router.get("/models/registry")
def get_model_registry(_user: CurrentUser = Depends(require_admin)):
    """获取统一模型库快照（渠道、已注册模型、默认角色、运行参数，严格脱敏）。"""
    saved = agent_dependencies.bot_manager.get_llm_config()
    return build_masked_registry_snapshot(saved)


@router.post("/models/channels")
def create_model_channel(
    payload: ModelChannelPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """新增模型渠道或内置厂商凭证档案。"""
    from core.agent.providers import get_provider_spec

    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    provider_type = (payload.provider_type or "custom").strip().lower() or "custom"
    spec = get_provider_spec(provider_type)
    base_url = (payload.base_url or (spec.default_base_url if spec else "")).strip()
    if base_url:
        _validate_model_base_url(base_url)

    raw_id = (payload.id or "").strip()
    channels = [ch.model_copy(deep=True) for ch in (saved.model_channels or [])]
    existing_ids = {ch.id.lower() for ch in channels}

    if raw_id:
        channel_id = raw_id
        if channel_id.lower() in existing_ids:
            raise HTTPException(status_code=409, detail=f"渠道 ID「{channel_id}」已存在")
    elif provider_type != "custom" and provider_type not in existing_ids and spec is not None and spec.ui_visible:
        channel_id = provider_type
    else:
        channel_id = f"gw_{uuid.uuid4().hex[:8]}"

    is_builtin = bool(spec is not None and spec.ui_visible and channel_id.lower() == provider_type)
    raw_key = (payload.api_key or "").strip()
    if "..." in raw_key:
        raw_key = ""

    new_channel = ModelChannel(
        id=channel_id,
        name=payload.name.strip(),
        provider_type=provider_type,
        base_url=base_url,
        api_key=raw_key,
        api_protocol=payload.api_protocol or "auto",
        is_builtin=is_builtin,
    )
    channels.append(new_channel)
    updated = sync_legacy_fields_from_registry(saved.model_copy(update={"model_channels": channels}))
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "channel_id": new_channel.id,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.put("/models/channels/{channel_id}")
def update_model_channel(
    channel_id: str,
    payload: ModelChannelPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """更新模型渠道（留空 API Key 保持原密钥，clear_api_key=True 显式清空）。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    channels = [ch.model_copy(deep=True) for ch in (saved.model_channels or [])]
    target = next((ch for ch in channels if ch.id == channel_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    base_url = payload.base_url.strip()
    if base_url:
        _validate_model_base_url(base_url)

    target.name = payload.name.strip()
    if not target.is_builtin:
        target.provider_type = (payload.provider_type or target.provider_type or "custom").strip().lower()
    target.base_url = base_url
    target.api_protocol = payload.api_protocol or "auto"
    if payload.clear_api_key:
        target.api_key = ""
    elif payload.api_key is not None:
        new_key = payload.api_key.strip()
        if new_key and "..." not in new_key:
            target.api_key = new_key

    updated = sync_legacy_fields_from_registry(saved.model_copy(update={"model_channels": channels}))
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "channel_id": target.id,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.delete("/models/channels/{channel_id}")
def delete_model_channel(
    channel_id: str,
    _user: CurrentUser = Depends(require_admin),
):
    """删除模型渠道（若仍有模型归属该渠道则返回 409）。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    channels = [ch.model_copy(deep=True) for ch in (saved.model_channels or [])]
    target = next((ch for ch in channels if ch.id == channel_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    bound = [m for m in (saved.registered_models or []) if m.channel_id == channel_id]
    if bound:
        names = "、".join((m.display_name or m.model_name) for m in bound[:5])
        suffix = f" 等 {len(bound)} 个模型" if len(bound) > 5 else ""
        raise HTTPException(
            status_code=409,
            detail=f"渠道下仍有模型绑定（{names}{suffix}），请先移除这些模型后再删除渠道",
        )

    remaining = [ch for ch in channels if ch.id != channel_id]
    updated = sync_legacy_fields_from_registry(saved.model_copy(update={"model_channels": remaining}))
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.post("/models/channels/discover")
def discover_draft_channel_models(
    payload: ChannelDiscoverPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """对尚未保存的草稿渠道探测远程可用模型。"""
    ok, names, message = _discover_models_for_endpoint(
        provider_type=payload.provider_type,
        base_url=payload.base_url,
        api_key=(payload.api_key or "").strip(),
        api_protocol=payload.api_protocol,
    )
    items = [
        {
            "model_name": name,
            **infer_model_metadata(name, payload.provider_type),
            "already_registered": False,
        }
        for name in names
    ]
    return {
        "success": ok,
        "models": items,
        "message": message,
    }


@router.post("/models/channels/{channel_id}/discover")
def discover_channel_models(
    channel_id: str,
    _user: CurrentUser = Depends(require_admin),
):
    """从已保存渠道远程拉取模型并标注推断类型与已注册状态。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    ch = next((item for item in (saved.model_channels or []) if item.id == channel_id), None)
    if ch is None:
        raise HTTPException(status_code=404, detail="渠道不存在")

    ok, names, message = _discover_models_for_endpoint(
        provider_type=ch.provider_type,
        base_url=ch.base_url,
        api_key=ch.api_key,
        api_protocol=ch.api_protocol,
    )
    registered_keys = {
        (m.model_name.strip().lower(), m.kind)
        for m in (saved.registered_models or [])
        if m.channel_id == ch.id
    }
    registered_names = {
        m.model_name.strip().lower()
        for m in (saved.registered_models or [])
        if m.channel_id == ch.id
    }
    items = []
    for name in names:
        meta = infer_model_metadata(name, ch.provider_type)
        items.append(
            {
                "model_name": name,
                **meta,
                "already_registered": (name.lower(), meta["kind"]) in registered_keys or name.lower() in registered_names,
            }
        )
    return {
        "success": ok,
        "models": items,
        "message": message,
    }


@router.post("/models/channels/{channel_id}/test")
def test_model_channel(
    channel_id: str,
    payload: Optional[ChannelTestPayload] = None,
    _user: CurrentUser = Depends(require_admin),
):
    """测试渠道连通性（优先用指定模型或该渠道下首个对话模型，否则探测模型列表）。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    ch = next((item for item in (saved.model_channels or []) if item.id == channel_id), None)
    if ch is None:
        raise HTTPException(status_code=404, detail="渠道不存在")
    if not ch.base_url.strip():
        return {"success": False, "error": "连接失败: 渠道 Base URL 不能为空"}
    _validate_model_base_url(ch.base_url)

    req_model = (payload.model_name or "").strip() if payload else ""
    if not req_model:
        first_chat = next(
            (m for m in (saved.registered_models or []) if m.channel_id == ch.id and m.kind == "chat"),
            None,
        )
        req_model = first_chat.model_name if first_chat else ""

    if req_model:
        temp_model = RegisteredModel(
            id="_probe",
            channel_id=ch.id,
            model_name=req_model,
            kind="chat",
        )
        return _probe_single_registered_model(saved, temp_model, ch)

    ok, names, message = _discover_models_for_endpoint(
        provider_type=ch.provider_type,
        base_url=ch.base_url,
        api_key=ch.api_key,
        api_protocol=ch.api_protocol,
    )
    if ok:
        return {"success": True, "message": message}
    return {"success": False, "error": message}


def _is_channel_usable_without_key(ch) -> bool:
    if ch is None:
        return False
    if str(getattr(ch, "provider_type", "") or "").lower() == "ollama":
        return True
    base = str(getattr(ch, "base_url", "") or "").strip()
    return bool(base) and _is_local_model_base_url(base)


def _channel_has_auth(ch) -> bool:
    if ch is None:
        return False
    return bool(str(getattr(ch, "api_key", "") or "").strip()) or _is_channel_usable_without_key(ch)


def _should_auto_assign_chat_default(defaults, models, channels) -> bool:
    if not defaults.chat_model_id:
        return True
    current = next((m for m in models if m.id == defaults.chat_model_id), None)
    if current is None:
        return True
    if not getattr(current, "enabled", True):
        return True
    current_ch = next((c for c in channels if c.id == current.channel_id), None)
    return not _channel_has_auth(current_ch)


@router.post("/models/items")
def create_registered_model(
    payload: RegisteredModelPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """向模型库添加单个模型。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    ch = next((item for item in (saved.model_channels or []) if item.id == payload.channel_id), None)
    if ch is None:
        raise HTTPException(status_code=404, detail="所属渠道不存在")

    clean_name = payload.model_name.strip()
    models = [m.model_copy(deep=True) for m in (saved.registered_models or [])]
    dup = next(
        (
            m for m in models
            if m.channel_id == ch.id and m.kind == payload.kind and m.model_name.strip().lower() == clean_name.lower()
        ),
        None,
    )
    if dup is not None:
        raise HTTPException(status_code=409, detail=f"该渠道下已存在同名 {payload.kind} 模型：{clean_name}")

    model_id = make_model_id(ch.id, payload.kind, clean_name)
    if any(m.id == model_id for m in models):
        model_id = f"mdl_{payload.kind}_{uuid.uuid4().hex[:10]}"

    new_item = RegisteredModel(
        id=model_id,
        channel_id=ch.id,
        model_name=clean_name,
        display_name=payload.display_name.strip(),
        kind=payload.kind,
        enabled=bool(payload.enabled),
        context_window=payload.context_window,
        supports_vision=bool(payload.supports_vision or payload.kind == "vision"),
        supports_reasoning=bool(payload.supports_reasoning) if payload.kind == "chat" else False,
        api_protocol=payload.api_protocol or "",
        description=payload.description.strip(),
    )
    models.append(new_item)
    defaults = (saved.role_defaults or ModelRoleDefaults()).model_copy(deep=True)
    if new_item.kind == "chat" and new_item.enabled and (
        payload.set_as_default_chat is True
        or (
            payload.set_as_default_chat is None
            and _channel_has_auth(ch)
            and _should_auto_assign_chat_default(defaults, saved.registered_models or [], saved.model_channels or [])
        )
    ):
        defaults.chat_model_id = new_item.id

    updated = sync_legacy_fields_from_registry(
        saved.model_copy(update={"registered_models": models, "role_defaults": defaults})
    )
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "model_id": new_item.id,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.post("/models/items/batch")
def batch_create_registered_models(
    payload: BatchRegisterModelsPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """从指定渠道批量勾选导入多个模型（按 channel_id + model_name + kind 去重）。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    ch = next((item for item in (saved.model_channels or []) if item.id == payload.channel_id), None)
    if ch is None:
        raise HTTPException(status_code=404, detail="所属渠道不存在")

    models = [m.model_copy(deep=True) for m in (saved.registered_models or [])]
    existing_keys = {
        (m.channel_id.lower(), m.kind, m.model_name.strip().lower())
        for m in models
    }
    existing_ids = {m.id for m in models}
    created = 0
    skipped = 0
    first_new_chat_id = ""

    for raw in payload.items:
        clean_name = raw.model_name.strip()
        if not clean_name:
            skipped += 1
            continue
        key = (ch.id.lower(), raw.kind, clean_name.lower())
        if key in existing_keys:
            skipped += 1
            continue
        existing_keys.add(key)
        model_id = make_model_id(ch.id, raw.kind, clean_name)
        if model_id in existing_ids:
            model_id = f"mdl_{raw.kind}_{uuid.uuid4().hex[:10]}"
        existing_ids.add(model_id)
        item = RegisteredModel(
            id=model_id,
            channel_id=ch.id,
            model_name=clean_name,
            display_name=raw.display_name.strip(),
            kind=raw.kind,
            enabled=True,
            context_window=raw.context_window,
            supports_vision=bool(raw.supports_vision or raw.kind == "vision"),
            supports_reasoning=bool(raw.supports_reasoning) if raw.kind == "chat" else False,
            api_protocol=raw.api_protocol or "",
        )
        models.append(item)
        created += 1
        if not first_new_chat_id and item.kind == "chat":
            first_new_chat_id = item.id

    defaults = (saved.role_defaults or ModelRoleDefaults()).model_copy(deep=True)
    if first_new_chat_id and (
        payload.set_as_default_chat is True
        or (
            payload.set_as_default_chat is None
            and _channel_has_auth(ch)
            and _should_auto_assign_chat_default(defaults, saved.registered_models or [], saved.model_channels or [])
        )
    ):
        defaults.chat_model_id = first_new_chat_id

    updated = sync_legacy_fields_from_registry(
        saved.model_copy(update={"registered_models": models, "role_defaults": defaults})
    )
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "created": created,
        "skipped": skipped,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.put("/models/items/{model_id}")
def update_registered_model(
    model_id: str,
    payload: RegisteredModelPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """编辑模型库中的单个模型。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    ch = next((item for item in (saved.model_channels or []) if item.id == payload.channel_id), None)
    if ch is None:
        raise HTTPException(status_code=404, detail="所属渠道不存在")

    models = [m.model_copy(deep=True) for m in (saved.registered_models or [])]
    target = next((m for m in models if m.id == model_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="模型不存在")

    clean_name = payload.model_name.strip()
    dup = next(
        (
            m for m in models
            if m.id != model_id
            and m.channel_id == ch.id
            and m.kind == payload.kind
            and m.model_name.strip().lower() == clean_name.lower()
        ),
        None,
    )
    if dup is not None:
        raise HTTPException(status_code=409, detail=f"该渠道下已存在同名 {payload.kind} 模型：{clean_name}")

    target.channel_id = ch.id
    target.model_name = clean_name
    target.display_name = payload.display_name.strip()
    target.kind = payload.kind
    target.enabled = bool(payload.enabled)
    target.context_window = payload.context_window
    target.supports_vision = bool(payload.supports_vision or payload.kind == "vision")
    target.supports_reasoning = bool(payload.supports_reasoning) if payload.kind == "chat" else False
    target.api_protocol = payload.api_protocol or ""
    target.description = payload.description.strip()

    updated = sync_legacy_fields_from_registry(saved.model_copy(update={"registered_models": models}))
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "model_id": target.id,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.delete("/models/items/{model_id}")
def delete_registered_model(
    model_id: str,
    _user: CurrentUser = Depends(require_admin),
):
    """删除模型库中的模型（若被默认角色或智能体引用则返回 409 与占用明细）。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    models = [m.model_copy(deep=True) for m in (saved.registered_models or [])]
    target = next((m for m in models if m.id == model_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="模型不存在")

    all_bots = []
    for raw_bot in agent_dependencies.bot_manager.metadata_store.list_bots():
        try:
            all_bots.append(BotConfig(**raw_bot))
        except Exception:
            continue
    usage = check_model_usage(saved, model_id, all_bots)
    if usage["in_use"]:
        parts: list[str] = []
        if usage["roles"]:
            parts.append(f"默认角色（{'、'.join(usage['roles'])}）")
        if usage["bots"]:
            bot_names = "、".join(item["name"] for item in usage["bots"][:5])
            parts.append(f"智能体（{bot_names}）")
        return JSONResponse(
            status_code=409,
            content={
                "detail": f"该模型正被 {' 和 '.join(parts)} 使用，请先更换引用后再删除",
                "usage": usage,
            },
        )

    remaining = [m for m in models if m.id != model_id]
    updated = sync_legacy_fields_from_registry(saved.model_copy(update={"registered_models": remaining}))
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "registry": build_masked_registry_snapshot(updated),
    }


@router.post("/models/items/{model_id}/test")
def test_registered_model(
    model_id: str,
    _user: CurrentUser = Depends(require_admin),
):
    """按模型类型执行单模型实测（chat / embedding / rerank / vision）。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    pair = resolve_registered_model(saved, model_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="模型不存在或所属渠道缺失")
    reg_model, reg_channel = pair
    return _probe_single_registered_model(saved, reg_model, reg_channel)


@router.put("/models/defaults")
def update_model_defaults(
    payload: ModelDefaultsPayload,
    _user: CurrentUser = Depends(require_admin),
):
    """更新默认角色槽位（对话/摘要/降级池/Embedding/Rerank/VLM）与全局运行参数。"""
    saved = ensure_model_registry(agent_dependencies.bot_manager.get_llm_config())
    model_map = {m.id: m for m in (saved.registered_models or [])}
    defaults = (saved.role_defaults or ModelRoleDefaults()).model_copy(deep=True)

    def _validate_slot(slot_value: Optional[str], expected_kind: str, label: str) -> Optional[str]:
        if slot_value is None:
            return None
        clean = slot_value.strip()
        if not clean:
            return ""
        m = model_map.get(clean)
        if m is None:
            raise HTTPException(status_code=400, detail=f"{label}所选模型不存在")
        if expected_kind == "vision":
            if m.kind not in {"vision", "chat"} or (m.kind == "chat" and not m.supports_vision):
                raise HTTPException(status_code=400, detail=f"{label}需要视觉模型或支持多模态的对话模型")
        elif m.kind != expected_kind:
            raise HTTPException(status_code=400, detail=f"{label}需要 {expected_kind} 类型模型")
        return clean

    chat_id = _validate_slot(payload.chat_model_id, "chat", "默认对话模型")
    if chat_id is not None:
        defaults.chat_model_id = chat_id

    summary_id = _validate_slot(payload.summary_model_id, "chat", "摘要压缩模型")
    if summary_id is not None:
        defaults.summary_model_id = summary_id

    if payload.fallback_model_ids is not None:
        cleaned_fb: list[str] = []
        seen_fb: set[str] = {defaults.chat_model_id} if defaults.chat_model_id else set()
        for raw_id in payload.fallback_model_ids:
            cid = str(raw_id or "").strip()
            if not cid or cid in seen_fb:
                continue
            m = model_map.get(cid)
            if m is None or m.kind != "chat":
                raise HTTPException(status_code=400, detail="故障降级模型池只能选择已注册的对话模型")
            seen_fb.add(cid)
            cleaned_fb.append(cid)
            if len(cleaned_fb) >= 5:
                break
        defaults.fallback_model_ids = cleaned_fb

    emb_id = _validate_slot(payload.embedding_model_id, "embedding", "向量模型")
    if emb_id is not None:
        defaults.embedding_model_id = emb_id

    rerank_id = _validate_slot(payload.rerank_model_id, "rerank", "重排模型")
    if rerank_id is not None:
        defaults.rerank_model_id = rerank_id

    vision_id = _validate_slot(payload.vision_model_id, "vision", "视觉旁路模型")
    if vision_id is not None:
        defaults.vision_model_id = vision_id

    prev_emb = (getattr(saved, "embedding", None) or EmbeddingConfig()).model_copy(deep=True)
    if not defaults.embedding_model_id:
        prev_emb.enabled = False
    elif payload.embedding_enabled is not None:
        prev_emb.enabled = bool(payload.embedding_enabled)
    prev_rerank = (getattr(saved, "rerank", None) or RerankConfig()).model_copy(deep=True)
    if not defaults.rerank_model_id:
        prev_rerank.enabled = False
    elif payload.rerank_enabled is not None:
        prev_rerank.enabled = bool(payload.rerank_enabled)
    if payload.rerank_top_n is not None:
        prev_rerank.top_n = int(payload.rerank_top_n)
    prev_vision = (getattr(saved, "vision", None) or VisionConfig()).model_copy(deep=True)
    if not defaults.vision_model_id:
        prev_vision.enabled = False
    elif payload.vision_enabled is not None:
        prev_vision.enabled = bool(payload.vision_enabled)

    updates: dict[str, Any] = {
        "role_defaults": defaults,
        "embedding": prev_emb,
        "rerank": prev_rerank,
        "vision": prev_vision,
    }
    if payload.temperature is not None:
        updates["temperature"] = float(payload.temperature)
    if payload.reasoning_effort is not None:
        updates["reasoning_effort"] = payload.reasoning_effort
    if payload.max_steps is not None:
        updates["max_steps"] = int(payload.max_steps)
    if payload.context_budget is not None:
        updates["context_budget"] = int(payload.context_budget)
    if payload.max_context_turns is not None:
        updates["max_context_turns"] = int(payload.max_context_turns)
    if payload.topic_idle_timeout_minutes is not None:
        updates["topic_idle_timeout_minutes"] = int(payload.topic_idle_timeout_minutes)

    updated = sync_legacy_fields_from_registry(saved.model_copy(update=updates))
    agent_dependencies.bot_manager.save_llm_config(updated)
    return {
        "success": True,
        "registry": build_masked_registry_snapshot(updated),
        "config": agent_dependencies.bot_manager.get_masked_llm_config(),
    }


@router.get("/sandbox/status")
def get_sandbox_status(
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    """查看容器/远程沙箱当前运行状态、部署配额与轻量运行时设置（不返回密钥）。"""
    response.headers["Cache-Control"] = "no-store"
    return probe_sandbox_status(
        getattr(agent_dependencies.bot_manager, "settings_store", None),
        run_smoke_test=False,
    )


@router.post("/sandbox/probe")
def run_sandbox_probe(
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    """在真实隔离沙箱中执行轻量自检并返回耗时、UID、Python 版本与时区。"""
    response.headers["Cache-Control"] = "no-store"
    result = probe_sandbox_status(
        getattr(agent_dependencies.bot_manager, "settings_store", None),
        run_smoke_test=True,
    )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.sandbox.probe",
        bot_id="sandbox_runtime",
        metadata={
            "backend": (result.get("deployment") or {}).get("backend"),
            "ok": bool((result.get("smoke_test") or {}).get("ok")),
            "latency_ms": (result.get("smoke_test") or {}).get("latency_ms"),
        },
    )
    return result


@router.put("/sandbox/settings")
def update_sandbox_settings(
    payload: SandboxRuntimeSettingsPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    """保存管理员可调的轻量沙箱运行时配额（超时与时区）。"""
    settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
    if settings_store is None:
        raise HTTPException(status_code=503, detail="设置存储不可用")
    try:
        saved = save_sandbox_runtime_settings(
            settings_store,
            code_timeout_seconds=payload.code_timeout_seconds,
            skill_timeout_seconds=payload.skill_timeout_seconds,
            timezone=payload.timezone,
            browser_display_mode=payload.browser_display_mode,
            browser_warm_pool_size=payload.browser_warm_pool_size,
            browser_idle_ttl_seconds=payload.browser_idle_ttl_seconds,
            coding_egress_domains=payload.coding_egress_domains,
            coding_egress_max_mb=payload.coding_egress_max_mb,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        from core.agent.browser.session import close_browser_warm_pool, get_browser_warm_pool
        from core.agent.sandbox.settings import effective_browser_container_config

        bcfg, _ = effective_browser_container_config(settings_store)
        if bcfg.warm_pool_size > 0:
            pool = get_browser_warm_pool(bcfg)
            if pool is not None:
                pool.warm_up()
        else:
            close_browser_warm_pool()
    except Exception:
        pass
    agent_dependencies._write_agent_audit(
        user,
        action="agent.sandbox.settings.update",
        bot_id="sandbox_runtime",
        metadata=saved.to_dict(),
    )
    response.headers["Cache-Control"] = "no-store"
    return probe_sandbox_status(settings_store, run_smoke_test=False)


@router.post("/sandbox/browser/close-all")
def close_all_live_browser_sessions(
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    """管理员一键回收全部常驻保活的隔离浏览器容器。"""
    from core.agent.browser.remote_client import close_all_browser_sessions

    if user.is_network_admin:
        closed = int(close_all_browser_sessions())
    else:
        closed = int(
            close_all_browser_sessions(
                issuer=user.issuer,
                tenant_id=user.tenant_id,
            )
        )
    agent_dependencies._write_agent_audit(
        user,
        action="agent.browser.close_all",
        bot_id="sandbox_runtime",
        metadata={"closed": closed},
    )
    response.headers["Cache-Control"] = "no-store"
    status = probe_sandbox_status(
        getattr(agent_dependencies.bot_manager, "settings_store", None),
        run_smoke_test=False,
    )
    return {"closed": closed, "status": status}


@router.get("/web-search/config")
def get_web_search_config(
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    """获取联网搜索配置（API Key 脱敏）与支持的搜索引擎列表。"""
    from core.agent.web_search import WEB_SEARCH_PROVIDERS, masked_web_search_config

    response.headers["Cache-Control"] = "no-store"
    return {
        "config": masked_web_search_config(
            getattr(agent_dependencies.bot_manager, "settings_store", None)
        ),
        "providers": WEB_SEARCH_PROVIDERS,
    }


@router.put("/web-search/config")
def update_web_search_config(
    payload: WebSearchConfigPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    """保存联网搜索配置到数据库 app_settings。"""
    from core.agent.web_search import (
        WEB_SEARCH_PROVIDERS,
        WebSearchError,
        masked_web_search_config,
        save_web_search_config,
    )

    settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
    if settings_store is None:
        raise HTTPException(status_code=503, detail="设置存储不可用")
    try:
        saved = save_web_search_config(
            settings_store,
            provider=payload.provider,
            base_url=payload.base_url,
            api_key=payload.api_key,
            clear_api_key=payload.clear_api_key,
            max_results=payload.max_results,
            timeout_seconds=payload.timeout_seconds,
            updated_by="\0".join((user.issuer, user.tenant_id, user.subject)),
        )
    except (WebSearchError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    agent_dependencies._write_agent_audit(
        user,
        action="agent.web_search.config.update",
        bot_id="web_search_config",
        metadata={
            "provider": saved.provider,
            "base_url": saved.base_url,
            "has_api_key": bool(saved.api_key),
            "max_results": saved.max_results,
            "timeout_seconds": saved.timeout_seconds,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "config": masked_web_search_config(settings_store),
        "providers": WEB_SEARCH_PROVIDERS,
    }


@router.post("/web-search/test")
def test_web_search_connection(
    payload: WebSearchTestPayload,
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    """使用传入或已保存的配置发起一次真实联网搜索连通性测试。"""
    import time
    from core.agent.web_search import (
        WebSearchConfig,
        WebSearchError,
        execute_web_search,
        load_web_search_config,
    )

    response.headers["Cache-Control"] = "no-store"
    settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
    base_cfg = load_web_search_config(settings_store)
    target_provider = (payload.provider or base_cfg.provider)
    target_base_url = payload.base_url if payload.base_url is not None else base_cfg.base_url
    incoming_key = (payload.api_key or "").strip() if payload.api_key is not None else ""
    reuse_stored_key = not incoming_key or "..." in incoming_key or incoming_key in {"[redacted]", "***"}
    if reuse_stored_key:
        from core.agent.security_guardrails import assert_safe_secret_reuse_url

        settings_db_path = getattr(settings_store, "path", None) or getattr(settings_store, "db_path", None)
        try:
            assert_safe_secret_reuse_url(
                WebSearchConfig(provider=target_provider, base_url=target_base_url).effective_base_url(),  # type: ignore[arg-type]
                base_cfg.effective_base_url(),
                using_stored_secret=bool(base_cfg.api_key),
                label="搜索引擎地址",
                db_path=str(settings_db_path) if settings_db_path else None,
            )
        except ValueError as exc:
            return {
                "success": False,
                "latency_ms": 0,
                "count": 0,
                "sample_titles": [],
                "error": str(exc),
            }
        final_key = base_cfg.api_key
    else:
        final_key = incoming_key
    try:
        test_cfg = WebSearchConfig(
            provider=target_provider,  # type: ignore[arg-type]
            base_url=target_base_url,
            api_key=final_key,
            max_results=payload.max_results or base_cfg.max_results,
            timeout_seconds=payload.timeout_seconds or base_cfg.timeout_seconds,
        )
    except ValueError as exc:
        return {"success": False, "latency_ms": 0, "count": 0, "sample_titles": [], "error": str(exc)}

    started = time.monotonic()
    try:
        result = execute_web_search(payload.query or "Nova Studio", config=test_cfg, max_results=3)
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "success": True,
            "latency_ms": latency_ms,
            "count": result["count"],
            "sample_titles": [item.get("title", "") for item in result["results"][:3]],
            "error": None,
        }
    except (WebSearchError, ValueError) as exc:
        return {
            "success": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "count": 0,
            "sample_titles": [],
            "error": str(exc),
        }


@router.get("/tracing/status")
def get_agent_tracing_status(
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    """返回 Langfuse / OTLP 链路导出器状态（严格脱敏，不包含密钥或鉴权 Header）。"""
    from core.agent.tracing import get_tracing_status

    response.headers["Cache-Control"] = "no-store"
    settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
    return get_tracing_status(settings_store)


@router.put("/tracing/config")
def update_agent_tracing_config(
    payload: TracingConfigPayload,
    response: Response,
    user: CurrentUser = Depends(require_admin),
):
    """保存 Langfuse / OTLP 可观测链路导出配置到数据库 app_settings。"""
    from core.agent.tracing import get_tracing_status, save_tracing_config

    settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
    if settings_store is None:
        raise HTTPException(status_code=503, detail="设置存储不可用")
    try:
        saved = save_tracing_config(
            settings_store,
            enabled=payload.enabled,
            otlp_enabled=payload.otlp_enabled,
            otlp_endpoint=payload.otlp_endpoint,
            otlp_service_name=payload.otlp_service_name,
            otlp_headers=payload.otlp_headers,
            clear_otlp_headers=payload.clear_otlp_headers,
            langfuse_enabled=payload.langfuse_enabled,
            langfuse_host=payload.langfuse_host,
            langfuse_public_key=payload.langfuse_public_key,
            langfuse_secret_key=payload.langfuse_secret_key,
            clear_langfuse_secret=payload.clear_langfuse_secret,
            updated_by="\0".join((user.issuer, user.tenant_id, user.subject)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    agent_dependencies._write_agent_audit(
        user,
        action="agent.tracing.config.update",
        bot_id="tracing_config",
        metadata={
            "enabled": saved.enabled,
            "otlp_enabled": saved.otlp_enabled,
            "otlp_endpoint": saved.otlp_endpoint,
            "otlp_service_name": saved.otlp_service_name,
            "otlp_headers_configured": bool(saved.otlp_headers),
            "langfuse_enabled": saved.langfuse_enabled,
            "langfuse_host": saved.langfuse_host,
            "langfuse_secret_configured": bool(saved.langfuse_secret_key),
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return get_tracing_status(settings_store)


@router.post("/tracing/test")
def test_agent_tracing_connection(
    payload: TracingTestPayload,
    response: Response,
    _user: CurrentUser = Depends(require_admin),
):
    """使用传入或已保存的脱敏凭据向 OTLP / Langfuse 发送探测 Trace 测试连通性。"""
    from core.agent.tracing import (
        TracingConfig,
        _is_masked_secret,
        _parse_headers,
        _validate_http_url,
        load_tracing_stored_settings,
        test_tracing_connection,
    )

    response.headers["Cache-Control"] = "no-store"
    settings_store = getattr(agent_dependencies.bot_manager, "settings_store", None)
    stored, _ = load_tracing_stored_settings(settings_store)
    db_path = getattr(settings_store, "path", None) or getattr(settings_store, "db_path", None)
    clean_db_path = str(db_path) if db_path else None

    target = payload.target
    test_otlp = (target == "otlp") or (target == "all" and payload.otlp_enabled)
    test_langfuse = (target == "langfuse") or (target == "all" and payload.langfuse_enabled)

    try:
        otlp_ep = (
            _validate_http_url(payload.otlp_endpoint, "OTLP 端点地址", db_path=clean_db_path)
            if test_otlp
            else ""
        )
        lf_host = (
            _validate_http_url(payload.langfuse_host, "Langfuse Host 地址", db_path=clean_db_path)
            if test_langfuse
            else ""
        )
    except ValueError as exc:
        return {"ok": False, "target": target, "latency_ms": 0, "results": {}, "error": str(exc)}

    if target == "otlp" and not otlp_ep:
        return {
            "ok": False,
            "target": "otlp",
            "latency_ms": 0,
            "results": {},
            "error": "请先填写 OTLP 端点地址",
        }

    if payload.clear_otlp_headers:
        headers_raw = ""
    elif payload.otlp_headers is None or _is_masked_secret(payload.otlp_headers):
        from core.agent.security_guardrails import assert_safe_secret_reuse_url

        if test_otlp and stored is not None and stored.otlp_headers and otlp_ep:
            try:
                assert_safe_secret_reuse_url(
                    otlp_ep,
                    stored.otlp_endpoint or "",
                    using_stored_secret=True,
                    label="OTLP 端点地址",
                    db_path=clean_db_path,
                )
            except ValueError as exc:
                return {"ok": False, "target": target, "latency_ms": 0, "results": {}, "error": str(exc)}
        headers_raw = stored.otlp_headers if stored is not None else ""
    else:
        headers_raw = payload.otlp_headers

    if payload.clear_langfuse_secret:
        lf_secret = ""
    elif payload.langfuse_secret_key is None or _is_masked_secret(payload.langfuse_secret_key):
        from core.agent.security_guardrails import assert_safe_secret_reuse_url

        if test_langfuse and stored is not None and stored.langfuse_secret_key and lf_host:
            try:
                assert_safe_secret_reuse_url(
                    lf_host,
                    stored.langfuse_host or "",
                    using_stored_secret=True,
                    label="Langfuse Host 地址",
                    db_path=clean_db_path,
                )
            except ValueError as exc:
                return {"ok": False, "target": target, "latency_ms": 0, "results": {}, "error": str(exc)}
        lf_secret = stored.langfuse_secret_key if stored is not None else ""
    else:
        lf_secret = payload.langfuse_secret_key.strip()

    lf_pk = (payload.langfuse_public_key or "").strip() if test_langfuse else ""
    if target == "langfuse" and (not lf_host or not lf_pk or not lf_secret):
        return {
            "ok": False,
            "target": "langfuse",
            "latency_ms": 0,
            "results": {},
            "error": "请先填写完整的 Langfuse Host、Public Key 与 Secret Key",
        }

    cfg = TracingConfig(
        otlp_endpoint=otlp_ep,
        otlp_headers=_parse_headers(headers_raw) if test_otlp else {},
        otlp_service_name=(payload.otlp_service_name or "nova-studio").strip() or "nova-studio",
        langfuse_host=lf_host,
        langfuse_public_key=lf_pk,
        langfuse_secret_key=lf_secret if test_langfuse else "",
    )
    res = test_tracing_connection(cfg)
    return {**res, "target": target}


__all__ = [
    "_is_local_model_base_url",
    "_is_official_model_base_url",
    "_validate_model_base_url",
    "_validate_model_override_for_persistence",
    "fetch_available_models",
    "get_agent_tracing_status",
    "get_capability_catalog",
    "get_high_risk_keywords",
    "get_llm_config",
    "get_sandbox_status",
    "list_bot_templates",
    "run_sandbox_probe",
    "save_llm_config",
    "set_capability_policy",
    "test_llm_connection",
    "update_deployment_network",
    "update_high_risk_keywords",
    "update_sandbox_settings",
]
