"""VLM (Vision-Language Model) side-channel bridge for non-vision main models and image inspection."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx2

from .model_url_guard import (
    UnsafeModelUrlError,
    create_guarded_httpx_client,
    validate_model_base_url,
)
from .secret_redaction import redact_secrets
from .multimodal import build_image_content_parts
from .rag_embeddings import resolve_rag_endpoint_credentials
from .tool_base import BaseTool as Tool
from .tool_runtime import _get_tool_dep, _register_tool_deps

logger = logging.getLogger("tim.agent.vision_bridge")

_TINY_PNG_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_DATA_URL_RE = re.compile(r"^data:([^;]+);base64,(.+)$", re.DOTALL)


def _resolve_vision_protocol(base_url: str, protocol: str | None) -> str:
    explicit = str(protocol or "auto").strip().lower()
    if explicit in {"openai-completions", "anthropic-messages", "google-generative-ai"}:
        return explicit
    low = str(base_url or "").strip().lower()
    if "anthropic" in low or low.endswith("/messages"):
        return "anthropic-messages"
    if "generativelanguage.googleapis.com" in low or ":generatecontent" in low:
        return "google-generative-ai"
    return "openai-completions"


def _parse_data_url(url: str) -> tuple[str, str] | None:
    match = _DATA_URL_RE.match(str(url or "").strip())
    if not match:
        return None
    return match.group(1).strip(), match.group(2).strip()


def _extract_image_urls(image_parts: list[dict[str, Any]]) -> list[str]:
    urls: list[str] = []
    for part in image_parts or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "image_url":
            obj = part.get("image_url")
            url = obj.get("url") if isinstance(obj, dict) else (obj if isinstance(obj, str) else "")
            if url:
                urls.append(str(url))
    return urls


def _build_vision_instruction(prompt_hint: str) -> str:
    hint = str(prompt_hint or "").strip()
    base = (
        "你是一个严谨的技术图像解析助手。请准确提取图片中的全部关键信息，包括："
        "报错文案与堆栈、关键指标数值、监控曲线异常时间点与趋势、表格字段、控制台界面状态与按钮/标签名称。"
        "只陈述图像中可见的事实，不要臆造看不清的内容。"
    )
    if hint:
        return f"{base}\n\n用户当前关注的问题：{hint[:1000]}"
    return base


def describe_images_with_vlm(
    llm_cfg: Any,
    image_parts: list[dict[str, Any]],
    *,
    prompt_hint: str = "",
    timeout: float = 35.0,
    vision_cfg_override: Any | None = None,
) -> tuple[str | None, str | None]:
    """Call configured VLM to convert image content parts into structured text description.

    Returns ``(description, error_message)`` and never raises uncaught network errors.
    """
    vision_cfg = vision_cfg_override if vision_cfg_override is not None else getattr(llm_cfg, "vision", None)
    if vision_cfg is None or not bool(getattr(vision_cfg, "enabled", False)):
        return None, "未启用 VLM 旁路读图桥接"
    model_name = str(getattr(vision_cfg, "model_name", "") or "").strip()
    if not model_name:
        return None, "未配置 VLM 视觉模型标识"

    image_urls = _extract_image_urls(image_parts)
    if not image_urls:
        return None, "未找到可解析的图片内容"

    base_url, api_key = resolve_rag_endpoint_credentials(llm_cfg, vision_cfg)
    if not base_url:
        return None, "未解析到有效的 VLM Base URL"
    try:
        validate_model_base_url(base_url)
    except Exception as exc:
        return None, f"VLM Base URL 未通过安全校验: {exc}"

    protocol = _resolve_vision_protocol(base_url, getattr(vision_cfg, "api_protocol", "auto"))
    instruction = _build_vision_instruction(prompt_hint)
    clean_base = base_url.strip().rstrip("/")

    try:
        with create_guarded_httpx_client(timeout=timeout) as client:
            if protocol == "anthropic-messages":
                endpoint = (
                    clean_base
                    if clean_base.lower().endswith("/messages")
                    else (f"{clean_base}/messages" if clean_base.lower().endswith("/v1") else f"{clean_base}/v1/messages")
                )
                content_blocks: list[dict[str, Any]] = []
                for url in image_urls:
                    parsed = _parse_data_url(url)
                    if parsed:
                        mime, b64 = parsed
                        content_blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": mime,
                                    "data": b64,
                                },
                            }
                        )
                if not content_blocks:
                    return None, "Anthropic VLM 仅支持 Base64 图片输入"
                content_blocks.append({"type": "text", "text": instruction})
                headers = {
                    "Content-Type": "application/json",
                    "anthropic-version": "2023-06-01",
                }
                if api_key:
                    headers["x-api-key"] = api_key
                resp = client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": model_name,
                        "max_tokens": 1200,
                        "messages": [{"role": "user", "content": content_blocks}],
                    },
                )
                if resp.status_code >= 400:
                    return None, f"VLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}"
                data = resp.json()
                texts = [
                    str(block.get("text") or "")
                    for block in (data.get("content") or [])
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                result = "\n".join(t.strip() for t in texts if t.strip()).strip()
                return (result, None) if result else (None, "VLM 返回为空")

            if protocol == "google-generative-ai":
                if ":generatecontent" in clean_base.lower():
                    endpoint = clean_base
                elif "/v1beta" in clean_base.lower():
                    endpoint = f"{clean_base}/models/{model_name}:generateContent"
                else:
                    endpoint = f"{clean_base}/v1beta/models/{model_name}:generateContent"
                parts: list[dict[str, Any]] = []
                for url in image_urls:
                    parsed = _parse_data_url(url)
                    if parsed:
                        mime, b64 = parsed
                        parts.append({"inlineData": {"mimeType": mime, "data": b64}})
                if not parts:
                    return None, "Gemini VLM 仅支持 Base64 内联图片"
                parts.append({"text": instruction})
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["x-goog-api-key"] = api_key
                resp = client.post(
                    endpoint,
                    headers=headers,
                    json={"contents": [{"role": "user", "parts": parts}]},
                )
                if resp.status_code >= 400:
                    return None, f"VLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}"
                data = resp.json()
                candidates = data.get("candidates") or []
                out_parts = (
                    (candidates[0].get("content") or {}).get("parts") or []
                    if candidates and isinstance(candidates[0], dict)
                    else []
                )
                result = "\n".join(
                    str(p.get("text") or "").strip()
                    for p in out_parts
                    if isinstance(p, dict) and p.get("text")
                ).strip()
                return (result, None) if result else (None, "VLM 返回为空")

            # Default: OpenAI-compatible chat/completions
            endpoint = (
                clean_base
                if clean_base.lower().endswith("/chat/completions")
                else (
                    f"{clean_base}/chat/completions"
                    if clean_base.lower().endswith("/v1")
                    else f"{clean_base}/v1/chat/completions"
                )
            )
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            user_content: list[dict[str, Any]] = [{"type": "text", "text": instruction}]
            for url in image_urls:
                user_content.append({"type": "image_url", "image_url": {"url": url}})
            resp = client.post(
                endpoint,
                headers=headers,
                json={
                    "model": model_name,
                    "temperature": 0.1,
                    "max_tokens": 1200,
                    "messages": [{"role": "user", "content": user_content}],
                },
            )
            if resp.status_code >= 400:
                return None, f"VLM 请求失败 (HTTP {resp.status_code}): {resp.text[:240]}"
            data = resp.json()
            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                return None, "VLM 响应缺少 choices"
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, list):
                text = "\n".join(
                    str(item.get("text") or "").strip()
                    for item in content
                    if isinstance(item, dict) and item.get("text")
                ).strip()
            else:
                text = str(content or "").strip()
            return (text, None) if text else (None, "VLM 返回为空")
    except Exception as exc:
        safe_err = redact_secrets(str(exc))
        logger.warning("VLM vision bridge call failed: %s", safe_err)
        return None, f"VLM 调用异常: {safe_err}"


def test_vlm_connection(llm_cfg: Any, vision_cfg: Any) -> dict[str, Any]:
    """Send a minimal 1x1 PNG probe to verify real multimodal VLM reachability."""
    started = time.monotonic()
    probe_cfg = vision_cfg.model_copy(update={"enabled": True}) if hasattr(vision_cfg, "model_copy") else vision_cfg
    text, err = describe_images_with_vlm(
        llm_cfg,
        [{"type": "image_url", "image_url": {"url": _TINY_PNG_DATA_URL}}],
        prompt_hint="这是一个连通性检测像素图，请简短回复 OK。",
        timeout=20.0,
        vision_cfg_override=probe_cfg,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    if text:
        return {
            "success": True,
            "latency_ms": latency_ms,
            "preview": text[:160],
            "message": f"VLM 视觉模型连通正常（耗时 {latency_ms}ms）",
        }
    return {
        "success": False,
        "latency_ms": latency_ms,
        "preview": "",
        "message": err or "VLM 视觉模型检测失败",
    }


class InspectImageTool(Tool):
    name = "inspect_image"
    concurrent_safe = True
    description = (
        "使用系统配置的 VLM 旁路视觉模型解析工作区中的图片附件、报错截图或沙箱生成的图表，"
        "提取其中的文字、报错堆栈、指标数值、曲线趋势与异常点。"
    )
    inputs = {
        "filename": {
            "type": "string",
            "description": "工作区内的图片文件名（由 list_files 返回）",
        },
        "question": {
            "type": "string",
            "nullable": True,
            "description": "可选：希望视觉模型重点检查或回答的问题",
        },
    }
    output_type = "object"

    def __init__(self, bot_id: str, bot_manager: Any) -> None:
        super().__init__()
        _register_tool_deps(self, bot_id=bot_id, bot_manager=bot_manager)

    def forward(self, filename: str, question: str | None = None) -> dict[str, Any]:
        import os

        bot_manager = _get_tool_dep(self, "bot_manager")
        bot_id = _get_tool_dep(self, "bot_id")
        uploads_dir = bot_manager.get_uploads_dir(bot_id)
        requested = str(filename or "").strip()
        target_basename = os.path.basename(requested)
        attachment: dict[str, Any] = {"name": requested, "category": "image"}
        if requested and not os.path.isfile(os.path.join(uploads_dir, target_basename)):
            list_fn = getattr(bot_manager, "list_bot_files", None)
            if callable(list_fn):
                try:
                    files = list(list_fn(bot_id) or [])
                except Exception:
                    files = []
                for entry in reversed(files):
                    if not isinstance(entry, dict):
                        continue
                    candidates = {
                        str(entry.get("name") or "").strip(),
                        str(entry.get("filename") or "").strip(),
                        str(entry.get("saved_name") or "").strip(),
                    }
                    if requested in candidates or target_basename in candidates:
                        saved_name = str(entry.get("saved_name") or "").strip()
                        if saved_name:
                            attachment["saved_name"] = saved_name
                        break
        image_parts = build_image_content_parts(
            [attachment],
            uploads_dir,
        )
        if not image_parts:
            return {
                "ok": False,
                "filename": str(filename or ""),
                "error": f"未找到图片文件或格式不支持: {filename}",
            }
        llm_cfg = bot_manager.get_llm_config()
        description, err = describe_images_with_vlm(
            llm_cfg,
            image_parts,
            prompt_hint=str(question or ""),
        )
        if not description:
            return {
                "ok": False,
                "filename": str(filename or ""),
                "error": err or "未能解析图片",
                "hint": "请在「系统配置 → 模型配置 → 视觉旁路模型（VLM 读图桥接）」中启用并配置支持视觉的模型。",
            }
        return {
            "ok": True,
            "filename": str(filename or ""),
            "analysis": description,
        }


__all__ = [
    "InspectImageTool",
    "describe_images_with_vlm",
    "test_vlm_connection",
]
