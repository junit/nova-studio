"""HTTP routes for bidirectional IM gateway bindings and inbound callbacks."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from core.agent.im_gateway import (
    MAX_IM_WEBHOOK_BODY_BYTES,
    ImGatewayStore,
    decrypt_feishu_payload,
    decrypt_wecom_payload,
    dispatch_im_inbound_event,
    im_webhook_rate_limiter,
    parse_im_inbound_event,
    parse_wecom_xml,
    verify_im_request,
)
from core.auth import CurrentUser, current_user

from . import agent_dependencies
from .agent_dependencies import require_bot_access

router = APIRouter()


class CreateImBindingPayload(BaseModel):
    channel: str = Field(..., min_length=1, max_length=32)
    name: str = Field(default="", max_length=120)
    signing_secret: str = Field(default="", max_length=256)
    encoding_aes_key: str = Field(default="", max_length=256)
    encrypt_key: str = Field(default="", max_length=256)
    receive_id: str = Field(default="", max_length=128)
    app_id: str = Field(default="", max_length=128)
    app_secret: str = Field(default="", max_length=256)
    agent_id: str = Field(default="", max_length=32)
    api_base_url: str = Field(default="", max_length=512)
    reply_webhook_url: str = Field(default="", max_length=2048)
    reply_secret: str = Field(default="", max_length=256)
    allowed_senders: list[str] = Field(default_factory=list, max_length=100)
    allow_approvals: bool = True
    read_only_mode: bool = False
    progress_notify_seconds: int = Field(default=25, ge=0, le=600)


class UpdateImBindingPayload(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    enabled: bool | None = None
    encoding_aes_key: str | None = Field(default=None, max_length=256)
    encrypt_key: str | None = Field(default=None, max_length=256)
    receive_id: str | None = Field(default=None, max_length=128)
    app_id: str | None = Field(default=None, max_length=128)
    app_secret: str | None = Field(default=None, max_length=256)
    agent_id: str | None = Field(default=None, max_length=32)
    api_base_url: str | None = Field(default=None, max_length=512)
    reply_webhook_url: str | None = Field(default=None, max_length=2048)
    reply_secret: str | None = Field(default=None, max_length=256)
    allowed_senders: list[str] | None = Field(default=None, max_length=100)
    allow_approvals: bool | None = None
    read_only_mode: bool | None = None
    progress_notify_seconds: int | None = Field(default=None, ge=0, le=600)


def _im_store() -> ImGatewayStore:
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    return ImGatewayStore(db_path)


@router.get(
    "/bots/{bot_id}/im-bindings",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_im_bindings(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    owner_filter = None if user.is_admin else user.subject
    bindings = _im_store().list_bindings(
        bot_id=bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
    )
    return {"success": True, "bindings": bindings}


@router.post(
    "/bots/{bot_id}/im-bindings",
    dependencies=[Depends(require_bot_access)],
)
def create_bot_im_binding(
    bot_id: str,
    payload: CreateImBindingPayload,
    user: CurrentUser = Depends(current_user),
):
    try:
        binding, signing_secret = _im_store().create_binding(
            bot_id=bot_id,
            channel=payload.channel,
            name=payload.name,
            signing_secret=payload.signing_secret,
            encoding_aes_key=payload.encoding_aes_key,
            encrypt_key=payload.encrypt_key or payload.encoding_aes_key,
            receive_id=payload.receive_id,
            app_id=payload.app_id,
            app_secret=payload.app_secret,
            agent_id=payload.agent_id,
            api_base_url=payload.api_base_url,
            reply_webhook_url=payload.reply_webhook_url,
            reply_secret=payload.reply_secret,
            allowed_senders=payload.allowed_senders,
            allow_approvals=payload.allow_approvals,
            read_only_mode=payload.read_only_mode,
            progress_notify_seconds=payload.progress_notify_seconds,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    agent_dependencies._write_agent_audit(
        user,
        action="agent.im_binding.create",
        bot_id=bot_id,
        metadata={"binding_id": binding["binding_id"], "channel": binding["channel"]},
    )
    return {"success": True, "binding": binding, "signing_secret": signing_secret}


@router.patch(
    "/bots/{bot_id}/im-bindings/{binding_id}",
    dependencies=[Depends(require_bot_access)],
)
def update_bot_im_binding(
    bot_id: str,
    binding_id: str,
    payload: UpdateImBindingPayload,
    user: CurrentUser = Depends(current_user),
):
    store = _im_store()
    owner_filter = None if user.is_admin else user.subject
    existing = store.get_binding(
        binding_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
    )
    if existing is None or existing.get("bot_id") != bot_id:
        raise HTTPException(status_code=404, detail="未找到指定的 IM 通道绑定")
    try:
        updated = store.update_binding(
            binding_id,
            enabled=payload.enabled,
            name=payload.name,
            encoding_aes_key=payload.encoding_aes_key,
            encrypt_key=payload.encrypt_key,
            receive_id=payload.receive_id,
            app_id=payload.app_id,
            app_secret=payload.app_secret,
            agent_id=payload.agent_id,
            api_base_url=payload.api_base_url,
            reply_webhook_url=payload.reply_webhook_url,
            reply_secret=payload.reply_secret,
            allowed_senders=payload.allowed_senders,
            allow_approvals=payload.allow_approvals,
            read_only_mode=payload.read_only_mode,
            progress_notify_seconds=payload.progress_notify_seconds,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=owner_filter,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, "binding": updated}


@router.delete(
    "/bots/{bot_id}/im-bindings/{binding_id}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_im_binding(
    bot_id: str,
    binding_id: str,
    user: CurrentUser = Depends(current_user),
):
    store = _im_store()
    owner_filter = None if user.is_admin else user.subject
    existing = store.get_binding(
        binding_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
    )
    if existing is None or existing.get("bot_id") != bot_id:
        raise HTTPException(status_code=404, detail="未找到指定的 IM 通道绑定")
    ok = store.delete_binding(
        binding_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="未找到指定的 IM 通道绑定")
    return {"success": True, "binding_id": binding_id}


@router.get(
    "/bots/{bot_id}/im-bindings/{binding_id}/events",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_im_events(
    bot_id: str,
    binding_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    user: CurrentUser = Depends(current_user),
):
    store = _im_store()
    owner_filter = None if user.is_admin else user.subject
    existing = store.get_binding(
        binding_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
    )
    if existing is None or existing.get("bot_id") != bot_id:
        raise HTTPException(status_code=404, detail="未找到指定的 IM 通道绑定")
    events = store.list_events(
        binding_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=owner_filter,
        limit=limit,
    )
    return {"success": True, "events": events}


@router.get("/hooks/im/{binding_id}")
async def verify_im_gateway_webhook(binding_id: str, request: Request):
    """Public GET verification handshake (supports encrypted WeCom echostr)."""
    if not im_webhook_rate_limiter.allow(binding_id):
        raise HTTPException(status_code=429, detail="IM 回调请求过于频繁，请稍后重试")
    store = _im_store()
    binding = await run_in_threadpool(store.get_binding, binding_id)
    if binding is None:
        raise HTTPException(status_code=404, detail="IM 通道绑定不存在")
    secrets_cfg = await run_in_threadpool(store.get_binding_secrets, binding_id)
    ok, reason = verify_im_request(
        channel=binding["channel"],
        signing_secret=secrets_cfg.get("signing_secret", ""),
        headers=dict(request.headers),
        query_params=dict(request.query_params),
        raw_body=b"",
        parsed_body=None,
    )
    if not ok:
        raise HTTPException(status_code=401, detail=f"IM 回调签名校验失败: {reason}")
    event = parse_im_inbound_event(
        binding["channel"],
        {},
        query_params=dict(request.query_params),
    )
    challenge_text = event.challenge or "ok"
    if (
        binding["channel"] == "wecom"
        and event.challenge
        and secrets_cfg.get("encoding_aes_key")
    ):
        try:
            challenge_text = decrypt_wecom_payload(
                event.challenge,
                secrets_cfg["encoding_aes_key"],
                expected_receive_id=secrets_cfg.get("receive_id", ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"企业微信 echostr 解密失败: {exc}") from None
    return PlainTextResponse(challenge_text)


@router.post("/hooks/im/{binding_id}")
async def receive_im_gateway_event(binding_id: str, request: Request):
    """Public POST inbound IM event receiver authenticated by channel signature/token."""
    if not im_webhook_rate_limiter.allow(binding_id):
        raise HTTPException(status_code=429, detail="IM 回调请求过于频繁，请稍后重试")
    store = _im_store()
    binding = await run_in_threadpool(store.get_binding, binding_id)
    if binding is None:
        raise HTTPException(status_code=404, detail="IM 通道绑定不存在")
    if not binding.get("enabled"):
        raise HTTPException(status_code=403, detail="IM 通道绑定已停用")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_IM_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="IM 回调请求体超过 128 KiB 限制")
        body.extend(chunk)
    raw_body = bytes(body)

    parsed_body: Any = {}
    if raw_body:
        text_body = raw_body.decode("utf-8", errors="replace").strip()
        if text_body.startswith("<"):
            try:
                parsed_body = parse_wecom_xml(text_body)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"IM XML 回调解析失败: {exc}") from None
        elif text_body:
            try:
                parsed_body = json.loads(text_body)
            except ValueError:
                parsed_body = {"content": text_body}

    secrets_cfg = await run_in_threadpool(store.get_binding_secrets, binding_id)
    ok, reason = verify_im_request(
        channel=binding["channel"],
        signing_secret=secrets_cfg.get("signing_secret", ""),
        headers=dict(request.headers),
        query_params=dict(request.query_params),
        raw_body=raw_body,
        parsed_body=parsed_body,
    )
    if not ok:
        raise HTTPException(status_code=401, detail=f"IM 回调签名校验失败: {reason}")

    if isinstance(parsed_body, dict):
        if binding["channel"] == "wecom" and parsed_body.get("Encrypt"):
            aes_key = secrets_cfg.get("encoding_aes_key", "")
            if not aes_key:
                raise HTTPException(status_code=400, detail="收到企业微信加密回调，但绑定未配置 EncodingAESKey")
            try:
                plain_text = decrypt_wecom_payload(
                    str(parsed_body["Encrypt"]),
                    aes_key,
                    expected_receive_id=secrets_cfg.get("receive_id", ""),
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"企业微信消息解密失败: {exc}") from None
            stripped = plain_text.strip()
            if stripped.startswith("<"):
                try:
                    parsed_body = parse_wecom_xml(stripped)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"企业微信内层 XML 解析失败: {exc}") from None
            else:
                try:
                    parsed_body = json.loads(stripped)
                except ValueError:
                    parsed_body = {"content": stripped}
        elif binding["channel"] == "feishu" and parsed_body.get("encrypt"):
            enc_key = secrets_cfg.get("encrypt_key") or secrets_cfg.get("encoding_aes_key") or ""
            if not enc_key:
                raise HTTPException(status_code=400, detail="收到飞书加密回调，但绑定未配置 Encrypt Key")
            try:
                plain_text = decrypt_feishu_payload(str(parsed_body["encrypt"]), enc_key)
                parsed_body = json.loads(plain_text)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"飞书消息解密失败: {exc}") from None

    event = parse_im_inbound_event(
        binding["channel"],
        parsed_body,
        query_params=dict(request.query_params),
    )
    if event.kind == "challenge":
        return {"challenge": event.challenge}

    try:
        outcome = await run_in_threadpool(
            dispatch_im_inbound_event,
            binding=binding,
            secrets_cfg=secrets_cfg,
            event=event,
            store=store,
            bot_manager=agent_dependencies.bot_manager,
            engine=agent_dependencies.agent_engine,
            run_manager=agent_dependencies.agent_run_manager,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    return outcome


__all__ = [
    "CreateImBindingPayload",
    "UpdateImBindingPayload",
    "router",
]
