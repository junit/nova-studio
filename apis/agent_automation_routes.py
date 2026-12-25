"""HTTP routes for scheduled cron automations, webhook receivers, and IM test push."""

from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from core.agent.automations import (
    DEFAULT_TIMEZONE,
    MAX_AUTOMATION_PROMPT_CHARS,
    AutomationStore,
    trigger_automation,
)
from core.agent.im_notifier import send_im_notification
from core.agent.mutation_receipts import MutationReceiptConflictError
from core.auth import CurrentUser, current_user, require_operator

from . import agent_dependencies

router = APIRouter()

MAX_WEBHOOK_BODY_BYTES = 64 * 1024


class AutomationCreatePayload(BaseModel):
    bot_id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=120)
    kind: str = Field(default="cron")
    prompt: str = Field(..., min_length=1, max_length=MAX_AUTOMATION_PROMPT_CHARS)
    enabled: bool = Field(default=True)
    schedule_expr: str = Field(default="", max_length=120)
    timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=64)
    notify_channel: str = Field(default="none", max_length=32)
    notify_url: str = Field(default="", max_length=2048)
    notify_secret: str = Field(default="", max_length=512)


class AutomationUpdatePayload(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    prompt: Optional[str] = Field(default=None, min_length=1, max_length=MAX_AUTOMATION_PROMPT_CHARS)
    enabled: Optional[bool] = Field(default=None)
    schedule_expr: Optional[str] = Field(default=None, max_length=120)
    timezone: Optional[str] = Field(default=None, max_length=64)
    notify_channel: Optional[str] = Field(default=None, max_length=32)
    notify_url: Optional[str] = Field(default=None, max_length=2048)
    notify_secret: Optional[str] = Field(default=None, max_length=512)


def _automation_store() -> AutomationStore:
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    return AutomationStore(db_path)


def _require_accessible_bot(bot_id: str) -> Any:
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot or not agent_dependencies.bot_manager.can_access_bot(bot):
        raise HTTPException(status_code=403, detail="无权访问或配置该智能体")
    return bot


def _require_owned_automation(
    store: AutomationStore,
    automation_id: str,
    user: CurrentUser,
) -> dict[str, Any]:
    record = store.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="自动化规则不存在")
    if record["issuer"] != user.issuer or record["tenant_id"] != user.tenant_id:
        raise HTTPException(status_code=403, detail="无权访问其他租户的自动化规则")
    if record["owner_subject"] != user.subject and not user.is_admin:
        raise HTTPException(status_code=403, detail="无权操作他人创建的自动化规则")
    _require_accessible_bot(record["bot_id"])
    return record


@router.get("/automations")
def list_automations(
    bot_id: Optional[str] = Query(default=None),
    user: CurrentUser = Depends(current_user),
):
    if bot_id:
        _require_accessible_bot(bot_id)
    store = _automation_store()
    items = store.list_automations(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=None if user.is_admin else user.subject,
        bot_id=bot_id,
    )
    return {"automations": items}


@router.post("/automations")
def create_automation(
    payload: AutomationCreatePayload,
    user: CurrentUser = Depends(require_operator),
):
    _require_accessible_bot(payload.bot_id)
    store = _automation_store()
    try:
        record, webhook_secret = store.create(
            bot_id=payload.bot_id,
            name=payload.name,
            kind=payload.kind,
            prompt=payload.prompt,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
            enabled=payload.enabled,
            schedule_expr=payload.schedule_expr,
            timezone_name=payload.timezone,
            notify_channel=payload.notify_channel,
            notify_url=payload.notify_url,
            notify_secret=payload.notify_secret,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    result: dict[str, Any] = {"success": True, "automation": record}
    if webhook_secret is not None:
        result["webhook_secret"] = webhook_secret
    return result


@router.put("/automations/{automation_id}")
def update_automation(
    automation_id: str,
    payload: AutomationUpdatePayload,
    user: CurrentUser = Depends(require_operator),
):
    store = _automation_store()
    _require_owned_automation(store, automation_id, user)
    try:
        updated = store.update(
            automation_id,
            name=payload.name,
            enabled=payload.enabled,
            prompt=payload.prompt,
            schedule_expr=payload.schedule_expr,
            timezone_name=payload.timezone,
            notify_channel=payload.notify_channel,
            notify_url=payload.notify_url,
            notify_secret=payload.notify_secret,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail="自动化规则不存在")
    return {"success": True, "automation": updated}


@router.post("/automations/{automation_id}/rotate-secret")
def rotate_automation_secret(
    automation_id: str,
    user: CurrentUser = Depends(require_operator),
):
    store = _automation_store()
    record = _require_owned_automation(store, automation_id, user)
    if record["kind"] != "webhook":
        raise HTTPException(status_code=400, detail="只有 Webhook 类型自动化支持轮换密钥")
    new_secret = store.rotate_webhook_secret(automation_id)
    if not new_secret:
        raise HTTPException(status_code=404, detail="自动化规则不存在")
    return {
        "success": True,
        "automation_id": automation_id,
        "webhook_secret": new_secret,
    }


@router.post("/automations/{automation_id}/run")
def run_automation_now(
    automation_id: str,
    user: CurrentUser = Depends(require_operator),
):
    store = _automation_store()
    _require_owned_automation(store, automation_id, user)
    outcome = trigger_automation(
        automation_id,
        store=store,
        trigger_source="manual",
        bot_manager=agent_dependencies.bot_manager,
        engine=agent_dependencies.agent_engine,
        run_manager=agent_dependencies.agent_run_manager,
        is_operator=bool(user.is_operator),
    )
    return {"success": True, **outcome}


@router.post("/automations/{automation_id}/test-notify")
def test_automation_notify(
    automation_id: str,
    user: CurrentUser = Depends(require_operator),
):
    store = _automation_store()
    record = _require_owned_automation(store, automation_id, user)
    if record["notify_channel"] == "none":
        raise HTTPException(status_code=400, detail="该自动化规则未配置 IM 通知渠道")
    secrets_cfg = store.get_notify_secrets(automation_id)
    if not secrets_cfg.get("webhook_url"):
        raise HTTPException(status_code=422, detail="通知 Webhook 地址为空，请重新配置并保存")
    res = send_im_notification(
        secrets_cfg["channel"],
        secrets_cfg["webhook_url"],
        title=f"[{record['name']}] 测试通知",
        content="来自 Nova Studio 智能体自动化引擎的连通性测试消息。",
        secret=secrets_cfg.get("secret", ""),
    )
    return {"success": bool(res.get("ok")), **res}


@router.delete("/automations/{automation_id}")
def delete_automation(
    automation_id: str,
    user: CurrentUser = Depends(require_operator),
):
    store = _automation_store()
    _require_owned_automation(store, automation_id, user)
    deleted = store.delete(automation_id)
    return {"success": deleted, "automation_id": automation_id}


@router.get("/automations/{automation_id}/runs")
def list_automation_runs(
    automation_id: str,
    limit: int = Query(default=30, ge=1, le=100),
    user: CurrentUser = Depends(current_user),
):
    store = _automation_store()
    _require_owned_automation(store, automation_id, user)
    return {"runs": store.list_runs(automation_id, limit=limit)}


@router.post("/hooks/{automation_id}", status_code=202)
async def receive_automation_webhook(
    automation_id: str,
    request: Request,
):
    """Public webhook trigger receiver authenticated via Bearer or X-Webhook-Secret."""
    from starlette.concurrency import run_in_threadpool

    auth_header = str(request.headers.get("authorization") or "").strip()
    bearer_secret = ""
    if auth_header.lower().startswith("bearer "):
        bearer_secret = auth_header[7:].strip()
    provided_secret = bearer_secret or str(request.headers.get("x-webhook-secret") or "").strip()

    store = _automation_store()
    verified = await run_in_threadpool(store.verify_webhook_secret, automation_id, provided_secret)
    if verified is None:
        raise HTTPException(status_code=401, detail="Webhook 触发器不存在或密钥校验失败")
    if verified.get("kind") != "webhook" or not verified.get("enabled"):
        raise HTTPException(status_code=403, detail="Webhook 触发器已暂停")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Webhook 请求体超过 64 KiB 限制")
        body.extend(chunk)
    raw_body = bytes(body)

    parsed_payload: Any = None
    if raw_body:
        text_body = raw_body.decode("utf-8", errors="replace").strip()
        if text_body:
            try:
                parsed_payload = json.loads(text_body)
            except json.JSONDecodeError:
                parsed_payload = text_body

    idempotency_key = (
        str(request.headers.get("idempotency-key") or request.headers.get("x-idempotency-key") or "")
        .strip()[:128]
        or None
    )
    try:
        outcome = await run_in_threadpool(
            trigger_automation,
            automation_id,
            store=store,
            trigger_source="webhook",
            webhook_payload=parsed_payload,
            bot_manager=agent_dependencies.bot_manager,
            engine=agent_dependencies.agent_engine,
            run_manager=agent_dependencies.agent_run_manager,
            idempotency_key=idempotency_key,
        )
    except MutationReceiptConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {
        "accepted": bool(outcome.get("accepted")),
        "status": outcome.get("status", "unknown"),
        "exec_id": outcome.get("exec_id"),
        "run_id": outcome.get("run_id"),
        **({"idempotent_replay": True} if outcome.get("idempotent_replay") else {}),
    }
