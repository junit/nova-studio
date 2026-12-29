"""Workbench API routes for saved request presets, business variables, and ad-hoc HTTP execution."""

from __future__ import annotations

from contextlib import suppress
import time
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core.auth import CurrentUser, require_operator
from core.persistence import SqliteAuditStore
from core.protocols.adapters import request_options_to_canonical_request
from core.protocols.drivers import OpenApiHttpDriver
from core.protocols.models import (
    ExecutionContext,
    OperationRef,
    OperationSpec,
    ResolvedCredentialProfile,
)
from core.protocols.transport import GuardedHttpTransport, HttpTransport
from core.workbench_copilot import generate_workbench_copilot_draft
from core.workbench_store import WorkbenchStore

router = APIRouter(prefix="/api/workbench", tags=["workbench"])

_ALLOWED_ADHOC_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _create_adhoc_transport() -> HttpTransport:
    """Factory hook for ad-hoc HTTP execution (monkeypatched in unit tests)."""
    return GuardedHttpTransport()


def _create_copilot_model_factory():
    """Return ``(model_factory, model_name)`` when a global LLM channel is configured."""
    with suppress(Exception):
        from apis import agent_dependencies

        mgr = getattr(agent_dependencies, "bot_manager", None)
        engine = getattr(agent_dependencies, "agent_engine", None)
        if mgr is None or engine is None or not hasattr(mgr, "get_llm_config"):
            return None, ""
        cfg = mgr.get_llm_config()
        if cfg is None or not getattr(cfg, "model_name", ""):
            return None, ""
        provider = str(getattr(cfg, "provider", "") or "").lower()
        api_key = str(getattr(cfg, "api_key", "") or "").strip()
        if provider not in {"ollama", "lmstudio", "vllm", "local"} and not api_key:
            return None, ""
        return (lambda: engine.create_model(cfg)), str(cfg.model_name)
    return None, ""


def _write_workbench_audit(
    user: CurrentUser,
    *,
    action: str,
    resource_id: str,
    outcome: str = "SUCCESS",
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        SqliteAuditStore().append(
            action=action,
            resource_type="workbench",
            resource_id=resource_id,
            outcome=outcome,
            actor_subject=user.subject,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            metadata=metadata or {},
        )
    except Exception as exc:
        import logging

        logging.getLogger("tim.workbench_routes").warning("Failed to record workbench audit: %s", exc)


class AdhocInvokeRequest(BaseModel):
    url: str
    method: str = "GET"
    dry_run: bool = False
    request_options: dict[str, Any] = Field(default_factory=dict)


class PresetSaveRequest(BaseModel):
    preset_id: str | None = None
    service_id: str
    api_id: str
    name: str
    description: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    request_options: dict[str, Any] = Field(default_factory=dict)


class VariableUpsertRequest(BaseModel):
    var_id: str | None = None
    scope_type: str = "env"  # 'env' | 'global'
    service_id: str = ""
    env_id: str = ""
    key: str
    value: str = ""
    description: str = ""
    enabled: bool = True


class WorkbenchCopilotDraftRequest(BaseModel):
    mode: Literal["single", "batch"] = "single"
    prompt: str = Field(..., min_length=1, max_length=2000)
    service_id: str = Field(default="", max_length=128)
    api_id: str = Field(default="", max_length=128)
    api_spec: dict[str, Any] = Field(default_factory=dict)
    current_draft: dict[str, Any] | None = None
    last_response: dict[str, Any] | None = None
    batch_columns: list[str] = Field(default_factory=list, max_length=100)
    batch_sample_rows: list[dict[str, Any]] = Field(default_factory=list, max_length=10)
    existing_mapping: dict[str, Any] | None = None


@router.get("/presets")
def list_presets(
    service_id: str = Query(...),
    api_id: str = Query(...),
    user: CurrentUser = Depends(require_operator),
):
    store = WorkbenchStore()
    return {
        "status": "success",
        "data": store.list_presets(user.auth_scope, service_id=service_id, api_id=api_id),
    }


@router.post("/presets")
def save_preset(
    req: PresetSaveRequest,
    user: CurrentUser = Depends(require_operator),
):
    store = WorkbenchStore()
    try:
        saved = store.save_preset(
            user.auth_scope,
            preset_id=req.preset_id,
            service_id=req.service_id,
            api_id=req.api_id,
            name=req.name,
            description=req.description,
            payload=req.payload,
            request_options=req.request_options,
            owner_subject=user.subject,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", "data": saved}


@router.delete("/presets/{preset_id}")
def delete_preset(
    preset_id: str,
    user: CurrentUser = Depends(require_operator),
):
    deleted = WorkbenchStore().delete_preset(user.auth_scope, preset_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"用例 '{preset_id}' 不存在")
    return {"status": "success", "deleted": True}


@router.get("/variables")
def list_variables(
    service_id: str = Query(""),
    env_id: str = Query(""),
    user: CurrentUser = Depends(require_operator),
):
    store = WorkbenchStore()
    return {
        "status": "success",
        "data": store.list_variables(user.auth_scope, service_id=service_id, env_id=env_id),
    }


@router.post("/variables")
def upsert_variable(
    req: VariableUpsertRequest,
    user: CurrentUser = Depends(require_operator),
):
    store = WorkbenchStore()
    try:
        saved = store.upsert_variable(
            user.auth_scope,
            var_id=req.var_id,
            scope_type=req.scope_type,
            service_id=req.service_id,
            env_id=req.env_id,
            key=req.key,
            value=req.value,
            description=req.description,
            enabled=req.enabled,
            owner_subject=user.subject,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", "data": saved}


@router.delete("/variables/{var_id}")
def delete_variable(
    var_id: str,
    user: CurrentUser = Depends(require_operator),
):
    deleted = WorkbenchStore().delete_variable(user.auth_scope, var_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"变量 '{var_id}' 不存在")
    return {"status": "success", "deleted": True}


@router.post("/adhoc-invoke")
def adhoc_invoke(
    req: AdhocInvokeRequest,
    user: CurrentUser = Depends(require_operator),
):
    method = str(req.method or "GET").strip().upper()
    if method not in _ALLOWED_ADHOC_METHODS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的 HTTP 方法: {method}，仅支持 {', '.join(sorted(_ALLOWED_ADHOC_METHODS))}",
        )

    raw_url = str(req.url or "").strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="请输入请求 URL（仅支持 http:// 或 https://）")

    parts = urlsplit(raw_url)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise HTTPException(status_code=400, detail="仅支持合法的 http:// 或 https:// URL")
    if parts.username is not None or parts.password is not None:
        raise HTTPException(status_code=400, detail="出于安全考虑，不允许在 URL 中内嵌用户名或密码")

    origin = f"{scheme}://{parts.netloc}"
    path_template = parts.path or "/"
    url_query = list(parse_qsl(parts.query, keep_blank_values=True))

    op = OperationSpec(
        ref=OperationRef(service_id="__adhoc__", operation_id="quick_http"),
        protocol_id="openapi_http",
        name="临时请求",
        http_method=method,
        path_template=path_template,
        access_level="write",
    )
    try:
        canonical_req = request_options_to_canonical_request(op, {}, req.request_options)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"请求参数不合法: {exc}") from exc

    if url_query:
        existing_pairs = set(canonical_req.query_params)
        prefix_pairs = [pair for pair in url_query if pair not in existing_pairs]
        canonical_req = canonical_req.__class__(
            path_params=canonical_req.path_params,
            query_params=[*prefix_pairs, *canonical_req.query_params],
            headers=canonical_req.headers,
            cookies=canonical_req.cookies,
            body_mode=canonical_req.body_mode,
            body_json=canonical_req.body_json,
            body_text=canonical_req.body_text,
            body_form_fields=canonical_req.body_form_fields,
            body_binary=canonical_req.body_binary,
            content_type=canonical_req.content_type,
            auth_override=canonical_req.auth_override,
            timeout=canonical_req.timeout,
        )

    profile = ResolvedCredentialProfile(
        env_id="adhoc",
        env_name="临时请求",
        env_tag="ADHOC",
        endpoint=origin,
        auth_scheme="none",
    )
    ctx = ExecutionContext(auth_scope=user.auth_scope, actor_subject=user.subject, is_operator=True)
    driver = OpenApiHttpDriver()

    try:
        preview = driver.build_preview(op, canonical_req, profile, redact_secrets=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"临时请求参数校验失败: {exc}") from exc

    if req.dry_run:
        _write_workbench_audit(
            user,
            action="workbench.adhoc_invoke",
            resource_id=f"{method} {origin}{path_template}",
            metadata={"dry_run": True, "protocol_id": "openapi_http"},
        )
        return {
            "status": "success",
            "dry_run": True,
            "api_id": "adhoc",
            "service_name": "临时请求",
            "service_type": "__adhoc__",
            "protocol": "openapi",
            "protocol_id": "openapi_http",
            "http_method": method,
            "command": path_template,
            "sent_payload": preview.body_summary if preview.body_summary is not None else {},
            "preview_url": preview.url,
            "curl_command": preview.curl_command,
            "headers": preview.headers,
            "credentials_redacted": True,
            "response": {
                "ActionStatus": "OK",
                "ErrorCode": 0,
                "ErrorInfo": "",
                "_dry_run": True,
                "_message": "【预览模式】未向目标服务端发起真实网络请求。临时请求参数校验通过，报文结构已生成。",
            },
            "cost_ms": 1,
        }

    try:
        inv_result = driver.execute(
            op,
            canonical_req,
            profile,
            _create_adhoc_transport(),
            ctx=ctx,
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=f"临时请求执行被拒绝或参数无效: {exc}") from exc

    resp = inv_result.to_legacy_dict()
    invocation_payload = inv_result.to_dict()
    _write_workbench_audit(
        user,
        action="workbench.adhoc_invoke",
        resource_id=f"{method} {origin}{path_template}",
        outcome="SUCCESS" if inv_result.ok else "FAILED",
        metadata={
            "dry_run": False,
            "protocol_id": "openapi_http",
            "http_status": inv_result.http_status,
            "error_code": inv_result.error.code if inv_result.error else None,
        },
    )
    return {
        "status": "success",
        "dry_run": False,
        "api_id": "adhoc",
        "service_name": "临时请求",
        "service_type": "__adhoc__",
        "protocol": "openapi",
        "protocol_id": "openapi_http",
        "http_method": method,
        "command": path_template,
        "sent_payload": preview.body_summary if preview.body_summary is not None else {},
        "preview_url": preview.url,
        "curl_command": preview.curl_command,
        "headers": preview.headers,
        "credentials_redacted": True,
        "response": resp,
        "invocation": invocation_payload,
        "cost_ms": resp.get("_cost_ms", inv_result.cost_ms),
    }


@router.post("/copilot/draft")
def generate_copilot_draft(
    req: WorkbenchCopilotDraftRequest,
    user: CurrentUser = Depends(require_operator),
):
    model_factory, model_name = _create_copilot_model_factory()
    result = generate_workbench_copilot_draft(
        mode=req.mode,
        prompt=req.prompt,
        api_spec=req.api_spec,
        current_draft=req.current_draft,
        last_response=req.last_response,
        batch_columns=req.batch_columns,
        batch_sample_rows=req.batch_sample_rows,
        existing_mapping=req.existing_mapping,
        model_factory=model_factory,
    )

    usage = result.get("usage")
    if isinstance(usage, dict):
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        cached_tok = int(usage.get("cached_input_tokens") or 0)
        if in_tok + out_tok > 0:
            with suppress(Exception):
                from core.agent.tenant_governance import record_tenant_token_usage

                record_tenant_token_usage(
                    issuer=user.issuer,
                    tenant_id=user.tenant_id,
                    user_id=user.subject,
                    bot_id="workbench_copilot",
                    run_id=f"wc_{req.mode}_{int(time.time() * 1000)}" if "time" in globals() else "",
                    model_name=model_name or "unknown",
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    kind="workbench_copilot",
                )

    _write_workbench_audit(
        user,
        action="workbench.copilot.draft",
        resource_id=f"{req.mode}:{req.service_id or 'unknown'}/{req.api_id or 'unknown'}",
        metadata={
            "mode": req.mode,
            "source": result["source"],
            "latency_ms": result["latency_ms"],
        },
    )
    return {
        "status": "success",
        "mode": result["mode"],
        "source": result["source"],
        "draft": result["draft"],
        "warnings": result["warnings"],
        "latency_ms": result["latency_ms"],
    }
