"""Native OpenAI Responses (/responses) wire protocol adapter."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from typing import Any

from ..llm_types import TokenUsage
from ..model_catalog import resolve_model_capabilities
from ..model_streaming import NativeModelResponse, NativeStreamDelta, NativeToolCall, NativeToolCallDelta
from .base import BaseNativeProtocolModel, is_extended_ttl_unsupported

_METADATA_REASONING_ITEMS = "openai_responses_reasoning"
_METADATA_ITEM_ID = "openai_responses_item_id"
_O_SERIES_RE = re.compile(r"(?:^|/)o[134](?:[-_.]|$)", re.IGNORECASE)


def _responses_url(api_base: str) -> str:
    clean = (api_base or "https://api.openai.com/v1").strip().rstrip("/")
    if clean.lower().endswith("/responses"):
        return clean
    return f"{clean}/responses"


def _responses_finish_reason(event_type: str, resp: dict[str, Any]) -> str | None:
    status = str(resp.get("status") or "").strip().lower()
    if event_type == "response.incomplete" or status == "incomplete":
        details = resp.get("incomplete_details")
        reason = (
            str(details.get("reason") or "").strip().lower()
            if isinstance(details, dict)
            else ""
        )
        if reason in {"", "max_output_tokens", "max_tokens", "length"}:
            return "length"
        return reason
    if status == "completed":
        return "stop"
    return None


class OpenAIResponsesModel(BaseNativeProtocolModel):
    """Direct OpenAI Responses API client with encrypted reasoning item replay."""

    def _strip_thinking_from_request(
        self,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> bool:
        del headers
        changed = False
        if "reasoning" in payload:
            payload.pop("reasoning", None)
            changed = True
        include = payload.get("include")
        if isinstance(include, list) and "reasoning.encrypted_content" in include:
            next_include = [item for item in include if item != "reasoning.encrypted_content"]
            if next_include:
                payload["include"] = next_include
            else:
                payload.pop("include", None)
            changed = True
        return changed

    def build_request(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        stream: bool = True,
        reasoning_effort_override: str | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = _responses_url(self.api_base)
        effort = self._effective_reasoning_effort(reasoning_effort_override)
        instructions: list[str] = []
        items: list[dict[str, Any]] = []

        for msg in messages:
            role = str(msg.get("role") or "").strip().lower()
            if role == "system":
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    instructions.append(content)
                continue

            if role == "assistant":
                meta = msg.get("_provider_metadata")
                if isinstance(meta, dict) and isinstance(meta.get(_METADATA_REASONING_ITEMS), list):
                    for r_item in meta[_METADATA_REASONING_ITEMS]:
                        if isinstance(r_item, dict):
                            items.append(dict(r_item))
                content = msg.get("content")
                tool_calls = [tc for tc in (msg.get("tool_calls") or []) if isinstance(tc, dict)]
                if (isinstance(content, str) and content) or not tool_calls:
                    items.append(
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": content if isinstance(content, str) else ""}
                            ],
                        }
                    )
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    fc_item: dict[str, Any] = {
                        "type": "function_call",
                        "call_id": str(tc.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    }
                    tc_meta = tc.get("_provider_metadata")
                    if isinstance(tc_meta, dict) and tc_meta.get(_METADATA_ITEM_ID):
                        fc_item["id"] = str(tc_meta[_METADATA_ITEM_ID])
                    items.append(fc_item)
                continue

            if role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": str(msg.get("tool_call_id") or ""),
                        "output": str(msg.get("content") or ""),
                    }
                )
                continue

            # user turn
            content = msg.get("content")
            if isinstance(content, list):
                parts: list[dict[str, Any]] = []
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        parts.append({"type": "input_text", "text": str(part.get("text") or "")})
                    elif part.get("type") == "image_url":
                        img_obj = part.get("image_url") or {}
                        parts.append(
                            {
                                "type": "input_image",
                                "image_url": str(img_obj.get("url") or ""),
                                "detail": str(img_obj.get("detail") or "auto"),
                            }
                        )
                items.append({"type": "message", "role": "user", "content": parts})
            else:
                items.append({"type": "message", "role": "user", "content": str(content or "")})

        payload: dict[str, Any] = {
            "model": self.model_id,
            "input": items,
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "stream": stream,
        }
        if instructions:
            payload["instructions"] = "\n\n".join(instructions)
        if self._prompt_cache_key and self._cache_retention != "none":
            payload["prompt_cache_key"] = self._prompt_cache_key
            if (
                self._cache_retention == "long"
                and not self._extended_ttl_disabled
                and not is_extended_ttl_unsupported(self.api_base, self.model_id)
            ):
                payload["prompt_cache_retention"] = "24h"

        is_o_series = bool(_O_SERIES_RE.search(self.model_id))
        is_gpt5 = "gpt-5" in self.model_id.lower()
        caps = resolve_model_capabilities(self._provider, self.model_id, base_url=self.api_base)
        reasoning_active = False
        if not self._thinking_params_disabled:
            if effort == "off":
                payload["reasoning"] = {"effort": "low" if is_o_series else "none"}
                reasoning_active = is_o_series
            elif effort in {"low", "medium", "high"}:
                payload["reasoning"] = {"effort": effort, "summary": "auto"}
                reasoning_active = True
        else:
            payload.pop("include", None)
        if not (is_o_series or (is_gpt5 and reasoning_active)) and caps.supports_temperature:
            payload["temperature"] = (
                caps.fixed_temperature if caps.fixed_temperature is not None else self.temperature
            )

        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": str((t.get("function") or {}).get("name") or ""),
                    "description": str((t.get("function") or {}).get("description") or ""),
                    "parameters": (t.get("function") or {}).get("parameters")
                    or {"type": "object", "properties": {}},
                }
                for t in tools
            ]
            if tool_choice in {"auto", "none", "required"}:
                payload["tool_choice"] = tool_choice

        headers = {
            "Authorization": f"Bearer {self.api_key}",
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
        tool_idx_by_output: dict[int, int] = {}
        next_tool_idx = 0
        reasoning_items: list[dict[str, Any]] = []

        for event_name, raw_data in events:
            try:
                data = json.loads(raw_data)
            except ValueError:
                continue
            etype = str(data.get("type") or event_name)

            if etype == "response.reasoning_summary_text.delta":
                delta = str(data.get("delta") or "")
                if delta:
                    yield NativeStreamDelta(reasoning=delta)

            elif etype == "response.output_text.delta":
                delta = str(data.get("delta") or "")
                if delta:
                    yield NativeStreamDelta(content=delta)

            elif etype == "response.output_item.added":
                item = data.get("item") or {}
                if item.get("type") == "function_call":
                    out_idx = int(data.get("output_index") or 0)
                    tc_idx = next_tool_idx
                    next_tool_idx += 1
                    tool_idx_by_output[out_idx] = tc_idx
                    item_id = str(item.get("id") or "")
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=tc_idx,
                                id=str(item.get("call_id") or ""),
                                name=str(item.get("name") or ""),
                                arguments="",
                                provider_metadata=({_METADATA_ITEM_ID: item_id} if item_id else None),
                            )
                        ]
                    )

            elif etype == "response.function_call_arguments.delta":
                out_idx = int(data.get("output_index") or 0)
                delta = str(data.get("delta") or "")
                if delta and out_idx in tool_idx_by_output:
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=tool_idx_by_output[out_idx],
                                arguments=delta,
                            )
                        ]
                    )

            elif etype == "response.output_item.done":
                item = data.get("item") or {}
                if item.get("type") == "reasoning":
                    reasoning_items.append(dict(item))

            elif etype in {"response.completed", "response.incomplete"}:
                resp = data.get("response") or {}
                usage = resp.get("usage") or {}
                details = usage.get("input_tokens_details") or {}
                yield NativeStreamDelta(
                    token_usage=TokenUsage(
                        input_tokens=int(usage.get("input_tokens") or 0),
                        output_tokens=int(usage.get("output_tokens") or 0),
                        cached_input_tokens=int(details.get("cached_tokens") or 0),
                    ),
                    provider_metadata=(
                        {_METADATA_REASONING_ITEMS: reasoning_items} if reasoning_items else None
                    ),
                    finish_reason=_responses_finish_reason(etype, resp),
                )
                return

        if reasoning_items:
            yield NativeStreamDelta(
                provider_metadata={_METADATA_REASONING_ITEMS: reasoning_items}
            )

    def parse_sync_response(self, data: dict[str, Any]) -> NativeModelResponse:
        reasoning_parts: list[str] = []
        content_parts: list[str] = []
        tool_calls: list[NativeToolCall] = []
        reasoning_items: list[dict[str, Any]] = []

        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype == "reasoning":
                reasoning_items.append(dict(item))
                for summary in item.get("summary") or []:
                    if isinstance(summary, dict) and summary.get("text"):
                        reasoning_parts.append(str(summary["text"]))
            elif itype == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        content_parts.append(str(part.get("text") or ""))
            elif itype == "function_call":
                item_id = str(item.get("id") or "")
                tool_calls.append(
                    NativeToolCall(
                        id=str(item.get("call_id") or ""),
                        name=str(item.get("name") or ""),
                        arguments=str(item.get("arguments") or "{}"),
                        provider_metadata=({_METADATA_ITEM_ID: item_id} if item_id else None),
                    )
                )

        usage = data.get("usage") or {}
        details = usage.get("input_tokens_details") or {}
        return NativeModelResponse(
            content="".join(content_parts),
            reasoning="".join(reasoning_parts),
            tool_calls=tool_calls,
            token_usage=TokenUsage(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cached_input_tokens=int(details.get("cached_tokens") or 0),
            ),
            provider_metadata=(
                {_METADATA_REASONING_ITEMS: reasoning_items} if reasoning_items else None
            ),
            finish_reason=_responses_finish_reason("", data),
        )


__all__ = ["OpenAIResponsesModel"]
