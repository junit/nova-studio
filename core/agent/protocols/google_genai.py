"""Native Google Gemini generateContent wire protocol adapter."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any

from ..llm_types import TokenUsage
from ..model_streaming import NativeModelResponse, NativeStreamDelta, NativeToolCall, NativeToolCallDelta
from .base import BaseNativeProtocolModel

_METADATA_THOUGHT_SIG = "thought_signature"
_GEMINI25_BUDGETS = {"low": 1024, "medium": 4096, "high": 16384}


def _sanitize_gemini_schema(schema: Any) -> Any:
    if isinstance(schema, list):
        return [_sanitize_gemini_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned: dict[str, Any] = {}
    for key, val in schema.items():
        if key in {"additionalProperties", "$schema"}:
            continue
        cleaned[key] = _sanitize_gemini_schema(val)
    return cleaned


def _parse_data_uri(url: str) -> tuple[str, str] | None:
    if not url.startswith("data:") or ";base64," not in url:
        return None
    header, b64_data = url.split(";base64,", 1)
    media_type = header[5:].strip() or "image/png"
    return media_type, b64_data.strip()


def _parse_args_obj(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _decode_tool_result(content: str) -> Any:
    stripped = (content or "").strip()
    if stripped and stripped[0] in "{[":
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    return content


class GoogleGenAIModel(BaseNativeProtocolModel):
    """Direct Google Gemini generateContent client with thoughtSignature replay."""

    def _strip_thinking_from_request(
        self,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> bool:
        del headers
        gen_cfg = payload.get("generationConfig")
        if isinstance(gen_cfg, dict) and "thinkingConfig" in gen_cfg:
            gen_cfg.pop("thinkingConfig", None)
            return True
        return False

    def _endpoint_url(self, *, stream: bool) -> str:
        base = (self.api_base or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
        model = self.model_id.split("/", 1)[1] if self.model_id.startswith("models/") else self.model_id
        if stream:
            return f"{base}/models/{model}:streamGenerateContent?alt=sse"
        return f"{base}/models/{model}:generateContent"

    def _build_thinking_config(self, effort: str) -> dict[str, Any] | None:
        if self._thinking_params_disabled or effort == "default":
            return None
        low_model = self.model_id.lower()
        if "gemini-3" in low_model:
            if effort in {"low", "medium", "high"}:
                return {"thinkingLevel": effort, "includeThoughts": True}
            return None
        if "gemini-2.5" in low_model or "thinking" in low_model:
            if effort == "off":
                return {"thinkingBudget": 0}
            if effort in _GEMINI25_BUDGETS:
                return {"thinkingBudget": _GEMINI25_BUDGETS[effort], "includeThoughts": True}
        return None

    def build_request(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        stream: bool = True,
        reasoning_effort_override: str | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = self._endpoint_url(stream=stream)
        effort = self._effective_reasoning_effort(reasoning_effort_override)

        system_texts: list[str] = []
        contents: list[dict[str, Any]] = []
        tool_names_by_id: dict[str, str] = {}
        open_tool_batch_idx = -1

        for msg in messages:
            role = str(msg.get("role") or "").strip().lower()
            if role == "system":
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    system_texts.append(content)
                continue

            if role == "assistant":
                parts: list[dict[str, Any]] = []
                tool_calls = [tc for tc in (msg.get("tool_calls") or []) if isinstance(tc, dict)]
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    tc_id = str(tc.get("id") or "")
                    if tc_id:
                        tool_names_by_id[tc_id] = str(fn.get("name") or "")

                text_content = msg.get("content")
                msg_meta = msg.get("_provider_metadata")
                msg_sig = (
                    str(msg_meta.get(_METADATA_THOUGHT_SIG) or "")
                    if isinstance(msg_meta, dict)
                    else ""
                )
                if (isinstance(text_content, str) and text_content) or not tool_calls:
                    p: dict[str, Any] = {"text": text_content if isinstance(text_content, str) else ""}
                    if msg_sig and not tool_calls:
                        p["thoughtSignature"] = msg_sig
                    parts.append(p)

                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    fc: dict[str, Any] = {
                        "name": str(fn.get("name") or ""),
                        "args": _parse_args_obj(fn.get("arguments")),
                    }
                    if tc.get("id"):
                        fc["id"] = str(tc["id"])
                    p = {"functionCall": fc}
                    tc_meta = tc.get("_provider_metadata")
                    if isinstance(tc_meta, dict) and tc_meta.get(_METADATA_THOUGHT_SIG):
                        p["thoughtSignature"] = str(tc_meta[_METADATA_THOUGHT_SIG])
                    parts.append(p)

                contents.append({"role": "model", "parts": parts})
                open_tool_batch_idx = -1
                continue

            if role == "tool":
                tc_id = str(msg.get("tool_call_id") or "")
                t_name = str(msg.get("name") or tool_names_by_id.get(tc_id) or "")
                raw_out = str(msg.get("content") or "")
                resp_body = (
                    {"error": raw_out}
                    if msg.get("is_error")
                    else {"result": _decode_tool_result(raw_out)}
                )
                fr: dict[str, Any] = {
                    "name": t_name,
                    "response": resp_body,
                }
                if tc_id:
                    fr["id"] = tc_id
                part = {"functionResponse": fr}
                if open_tool_batch_idx == len(contents) - 1 and open_tool_batch_idx >= 0:
                    contents[open_tool_batch_idx]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
                    open_tool_batch_idx = len(contents) - 1
                continue

            # user turn
            user_parts: list[dict[str, Any]] = []
            content = msg.get("content")
            if isinstance(content, str):
                user_parts.append({"text": content})
            elif isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "text":
                        user_parts.append({"text": str(item.get("text") or "")})
                    elif item.get("type") == "image_url":
                        img_url = str((item.get("image_url") or {}).get("url") or "")
                        parsed = _parse_data_uri(img_url)
                        if parsed is not None:
                            mime_type, b64_data = parsed
                            user_parts.append(
                                {"inlineData": {"mimeType": mime_type, "data": b64_data}}
                            )
            if not user_parts:
                user_parts.append({"text": ""})
            contents.append({"role": "user", "parts": user_parts})
            open_tool_batch_idx = -1

        generation_config: dict[str, Any] = {"temperature": self.temperature}
        thinking_cfg = self._build_thinking_config(effort)
        if thinking_cfg is not None:
            generation_config["thinkingConfig"] = thinking_cfg

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_texts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_texts)}]}

        if tools:
            decls = []
            for t in tools:
                fn = t.get("function") or {}
                decls.append(
                    {
                        "name": str(fn.get("name") or ""),
                        "description": str(fn.get("description") or ""),
                        "parameters": _sanitize_gemini_schema(
                            fn.get("parameters") or {"type": "object", "properties": {}}
                        ),
                    }
                )
            payload["tools"] = [{"functionDeclarations": decls}]
            mode = "AUTO"
            if tool_choice == "none":
                mode = "NONE"
            elif tool_choice == "required":
                mode = "ANY"
            payload["toolConfig"] = {"functionCallingConfig": {"mode": mode}}

        headers = {
            "x-goog-api-key": self.api_key,
            "content-type": "application/json",
        }
        return url, headers, payload

    def parse_sse_stream(
        self,
        events: Iterator[tuple[str, str]],
        *,
        on_chunk: Callable[[], None] | None = None,
    ) -> Iterator[NativeStreamDelta]:
        del on_chunk
        next_tool_idx = 0
        last_usage: TokenUsage | None = None
        last_finish_reason: str | None = None

        for _event_name, raw_data in events:
            try:
                data = json.loads(raw_data)
            except ValueError:
                continue

            usage = data.get("usageMetadata")
            if isinstance(usage, dict):
                last_usage = TokenUsage(
                    input_tokens=int(usage.get("promptTokenCount") or 0),
                    output_tokens=int(usage.get("candidatesTokenCount") or 0),
                    cached_input_tokens=int(usage.get("cachedContentTokenCount") or 0),
                )

            candidates = data.get("candidates") or []
            if not candidates:
                continue
            cand0 = candidates[0] or {}
            cand_finish = str(cand0.get("finishReason") or "").strip()
            if cand_finish:
                last_finish_reason = cand_finish
            parts = (cand0.get("content") or {}).get("parts") or []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                sig = str(part.get("thoughtSignature") or "")
                if part.get("thought") is True:
                    text = str(part.get("text") or "")
                    if text:
                        yield NativeStreamDelta(reasoning=text)
                elif isinstance(part.get("functionCall"), dict):
                    fc = part["functionCall"]
                    tc_idx = next_tool_idx
                    next_tool_idx += 1
                    tc_id = str(fc.get("id") or f"call_{tc_idx}_{uuid.uuid4().hex[:8]}")
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=tc_idx,
                                id=tc_id,
                                name=str(fc.get("name") or ""),
                                arguments=json.dumps(fc.get("args") or {}, ensure_ascii=False),
                                provider_metadata=({_METADATA_THOUGHT_SIG: sig} if sig else None),
                            )
                        ]
                    )
                elif "text" in part:
                    text = str(part.get("text") or "")
                    if text or sig:
                        yield NativeStreamDelta(
                            content=text,
                            provider_metadata=({_METADATA_THOUGHT_SIG: sig} if sig else None),
                        )

        if last_usage is not None or last_finish_reason is not None:
            yield NativeStreamDelta(
                token_usage=last_usage,
                finish_reason=last_finish_reason,
            )

    def parse_sync_response(self, data: dict[str, Any]) -> NativeModelResponse:
        reasoning_parts: list[str] = []
        content_parts: list[str] = []
        tool_calls: list[NativeToolCall] = []
        msg_sig = ""

        candidates = data.get("candidates") or []
        parts = (((candidates[0] or {}).get("content") or {}).get("parts") or []) if candidates else []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            sig = str(part.get("thoughtSignature") or "")
            if part.get("thought") is True:
                reasoning_parts.append(str(part.get("text") or ""))
            elif isinstance(part.get("functionCall"), dict):
                fc = part["functionCall"]
                tool_calls.append(
                    NativeToolCall(
                        id=str(fc.get("id") or f"call_{idx}_{uuid.uuid4().hex[:8]}"),
                        name=str(fc.get("name") or ""),
                        arguments=json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        provider_metadata=({_METADATA_THOUGHT_SIG: sig} if sig else None),
                    )
                )
            elif "text" in part:
                content_parts.append(str(part.get("text") or ""))
                if sig:
                    msg_sig = sig

        usage = data.get("usageMetadata") or {}
        cand_finish = (
            str((candidates[0] or {}).get("finishReason") or "").strip() or None
            if candidates
            else None
        )
        return NativeModelResponse(
            content="".join(content_parts),
            reasoning="".join(reasoning_parts),
            tool_calls=tool_calls,
            token_usage=TokenUsage(
                input_tokens=int(usage.get("promptTokenCount") or 0),
                output_tokens=int(usage.get("candidatesTokenCount") or 0),
                cached_input_tokens=int(usage.get("cachedContentTokenCount") or 0),
            ),
            provider_metadata=({_METADATA_THOUGHT_SIG: msg_sig} if msg_sig else None),
            finish_reason=cand_finish,
        )


__all__ = ["GoogleGenAIModel"]
