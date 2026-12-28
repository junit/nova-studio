"""Native Anthropic Messages (/v1/messages) wire protocol adapter."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

from ..llm_types import TokenUsage
from ..model_streaming import NativeModelResponse, NativeStreamDelta, NativeToolCall, NativeToolCallDelta
from .base import (
    BaseNativeProtocolModel,
    StreamEarlyError,
    is_cache_control_unsupported,
    is_extended_ttl_unsupported,
)

_ANTHROPIC_VERSION = "2023-06-01"
_INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"
_BUDGET_TOKENS_MAP = {"low": 2048, "medium": 8192, "high": 16384}
_ADAPTIVE_MARKERS = ("opus-4-6", "opus-4.6", "sonnet-4-6", "sonnet-4.6", "opus-4-7", "opus-4.7")
_METADATA_THINKING_BLOCKS = "anthropic_thinking_blocks"


def _anthropic_messages_url(api_base: str) -> str:
    clean = (api_base or "https://api.anthropic.com").strip().rstrip("/")
    low = clean.lower()
    if low.endswith("/messages"):
        return clean
    if low.endswith("/v1"):
        return f"{clean}/messages"
    return f"{clean}/v1/messages"


def _is_adaptive_model(model_id: str) -> bool:
    low = (model_id or "").lower()
    return any(marker in low for marker in _ADAPTIVE_MARKERS)


def _parse_data_uri(url: str) -> tuple[str, str] | None:
    if not url.startswith("data:") or ";base64," not in url:
        return None
    header, b64_data = url.split(";base64,", 1)
    media_type = header[5:].strip() or "image/png"
    return media_type, b64_data.strip()


def _parse_tool_input_obj(raw_args: Any) -> dict[str, Any]:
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


class AnthropicMessagesModel(BaseNativeProtocolModel):
    """Direct Anthropic Messages API client with 3-point Prompt Cache & thinking signature replay."""

    def _strip_thinking_from_request(
        self,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> bool:
        changed = False
        if "thinking" in payload:
            payload.pop("thinking", None)
            changed = True
        if "output_config" in payload:
            payload.pop("output_config", None)
            changed = True
        if headers.get("anthropic-beta") == _INTERLEAVED_THINKING_BETA:
            headers.pop("anthropic-beta", None)
            changed = True
        return changed

    @staticmethod
    def _convert_tool_result_content(raw_content: Any) -> Any:
        if isinstance(raw_content, list):
            blocks: list[dict[str, Any]] = []
            for part in raw_content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    blocks.append({"type": "text", "text": str(part.get("text") or "")})
                elif part.get("type") == "image_url":
                    img_obj = part.get("image_url") or {}
                    img_url = str(img_obj.get("url") or "")
                    parsed = _parse_data_uri(img_url)
                    if parsed is not None:
                        media_type, b64_data = parsed
                        blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": b64_data,
                                },
                            }
                        )
                    elif img_url:
                        blocks.append(
                            {
                                "type": "image",
                                "source": {"type": "url", "url": img_url},
                            }
                        )
            return blocks or ""
        return str(raw_content or "")

    def build_request(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        stream: bool = True,
        reasoning_effort_override: str | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = _anthropic_messages_url(self.api_base)
        effort = self._effective_reasoning_effort(reasoning_effort_override)
        adaptive = _is_adaptive_model(self.model_id)

        thinking_obj: dict[str, Any] | None = None
        output_config: dict[str, Any] | None = None
        thinking_enabled = False
        budget_tokens = 0
        if not self._thinking_params_disabled:
            if effort == "off":
                if adaptive:
                    thinking_obj = {"type": "disabled"}
            elif effort in {"low", "medium", "high"}:
                thinking_enabled = True
                if adaptive:
                    thinking_obj = {"type": "adaptive", "display": "summarized"}
                    output_config = {"effort": effort}
                else:
                    budget_tokens = _BUDGET_TOKENS_MAP[effort]
                    thinking_obj = {"type": "enabled", "budget_tokens": budget_tokens}

        system_blocks: list[dict[str, Any]] = []
        wire_messages: list[dict[str, Any]] = []

        for msg in messages:
            role = str(msg.get("role") or "").strip().lower()
            if role == "system":
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    system_blocks.append({"type": "text", "text": content})
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                            system_blocks.append({"type": "text", "text": part["text"]})
                continue

            if role == "assistant":
                blocks: list[dict[str, Any]] = []
                meta = msg.get("_provider_metadata")
                if isinstance(meta, dict) and isinstance(meta.get(_METADATA_THINKING_BLOCKS), list):
                    for blk in meta[_METADATA_THINKING_BLOCKS]:
                        if isinstance(blk, dict) and blk.get("type") in {"thinking", "redacted_thinking"}:
                            blocks.append(dict(blk))
                content = msg.get("content")
                if isinstance(content, str) and content:
                    blocks.append({"type": "text", "text": content})
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                            blocks.append({"type": "text", "text": part["text"]})
                for tc in msg.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(tc.get("id") or ""),
                            "name": str(fn.get("name") or ""),
                            "input": _parse_tool_input_obj(fn.get("arguments")),
                        }
                    )
                if not blocks:
                    blocks.append({"type": "text", "text": ""})
                wire_messages.append({"role": "assistant", "content": blocks})
                continue

            if role == "tool":
                tool_block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": str(msg.get("tool_call_id") or ""),
                    "content": self._convert_tool_result_content(msg.get("content")),
                }
                if msg.get("is_error"):
                    tool_block["is_error"] = True
                if wire_messages and wire_messages[-1]["role"] == "user" and isinstance(wire_messages[-1]["content"], list):
                    wire_messages[-1]["content"].append(tool_block)
                else:
                    wire_messages.append({"role": "user", "content": [tool_block]})
                continue

            # user turn
            user_blocks: list[dict[str, Any]] = []
            content = msg.get("content")
            if isinstance(content, str):
                user_blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        user_blocks.append({"type": "text", "text": str(part.get("text") or "")})
                    elif part.get("type") == "image_url":
                        img_obj = part.get("image_url") or {}
                        img_url = str(img_obj.get("url") or "")
                        parsed = _parse_data_uri(img_url)
                        if parsed is not None:
                            media_type, b64_data = parsed
                            user_blocks.append(
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": media_type,
                                        "data": b64_data,
                                    },
                                }
                            )
                        elif img_url:
                            user_blocks.append(
                                {
                                    "type": "image",
                                    "source": {"type": "url", "url": img_url},
                                }
                            )
            if not user_blocks:
                user_blocks.append({"type": "text", "text": ""})
            if wire_messages and wire_messages[-1]["role"] == "user" and isinstance(wire_messages[-1]["content"], list):
                wire_messages[-1]["content"].extend(user_blocks)
            else:
                wire_messages.append({"role": "user", "content": user_blocks})

        # 3-point Prompt Cache breakpoints: system end, tools end, last user message end.
        use_cache_control = (
            self._cache_retention != "none"
            and not self._cache_control_disabled
            and not is_cache_control_unsupported(self.api_base, self.model_id)
        )
        if (
            self._cache_retention == "long"
            and not self._extended_ttl_disabled
            and not is_extended_ttl_unsupported(self.api_base, self.model_id)
            and "claude" in self.model_id.lower()
        ):
            cache_marker: dict[str, Any] = {"type": "ephemeral", "ttl": "1h"}
        else:
            cache_marker = {"type": "ephemeral"}
        if use_cache_control and system_blocks:
            system_blocks[-1]["cache_control"] = dict(cache_marker)

        wire_tools: list[dict[str, Any]] = []
        for t in tools or []:
            fn = t.get("function") or {}
            wire_tools.append(
                {
                    "name": str(fn.get("name") or ""),
                    "description": str(fn.get("description") or ""),
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        if use_cache_control and wire_tools:
            wire_tools[-1]["cache_control"] = dict(cache_marker)

        if use_cache_control:
            for msg_item in reversed(wire_messages):
                if msg_item["role"] == "user" and isinstance(msg_item.get("content"), list) and msg_item["content"]:
                    msg_item["content"][-1]["cache_control"] = dict(cache_marker)
                    break

        max_tokens = max(8192, budget_tokens + 4096) if budget_tokens > 0 else 8192
        payload: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": max_tokens,
            "messages": wire_messages,
            "stream": stream,
        }
        if system_blocks:
            payload["system"] = system_blocks
        if wire_tools:
            payload["tools"] = wire_tools
            if tool_choice == "none":
                payload["tool_choice"] = {"type": "none"}
            elif tool_choice == "required":
                payload["tool_choice"] = {"type": "any"}
            elif isinstance(tool_choice, str) and tool_choice and tool_choice != "auto":
                payload["tool_choice"] = {"type": "tool", "name": tool_choice}
            elif tool_choice == "auto":
                payload["tool_choice"] = {"type": "auto"}
        if thinking_obj is not None:
            payload["thinking"] = thinking_obj
        if output_config is not None:
            payload["output_config"] = output_config
        if not thinking_enabled:
            payload["temperature"] = self.temperature

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        if thinking_enabled and not adaptive and wire_tools:
            headers["anthropic-beta"] = _INTERLEAVED_THINKING_BETA

        return url, headers, payload

    def parse_sse_stream(
        self,
        events: Iterator[tuple[str, str]],
        *,
        on_chunk: Callable[[], None] | None = None,
    ) -> Iterator[NativeStreamDelta]:
        del on_chunk
        active_blocks: dict[int, dict[str, Any]] = {}
        thinking_blocks: list[dict[str, Any]] = []
        next_tool_idx = 0
        tool_idx_by_block: dict[int, int] = {}
        input_tokens = 0
        output_tokens = 0
        cached_input_tokens = 0
        cache_creation_tokens = 0
        stop_reason: str | None = None

        emitted_any = False

        for event_name, raw_data in events:
            try:
                data = json.loads(raw_data)
            except ValueError:
                continue
            etype = str(data.get("type") or event_name)

            if etype == "error":
                err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
                err_type = str(err_obj.get("type") or "")
                err_msg = str(err_obj.get("message") or data.get("message") or json.dumps(data, ensure_ascii=False))
                full_msg = f"{err_type}: {err_msg}" if err_type and err_type not in err_msg else err_msg
                if not emitted_any:
                    raise StreamEarlyError(full_msg, error_type=err_type)
                raise RuntimeError(full_msg)

            if etype == "message_start":
                usage = (data.get("message") or {}).get("usage") or {}
                input_tokens = int(usage.get("input_tokens") or 0)
                cached_input_tokens = int(usage.get("cache_read_input_tokens") or 0)
                cache_creation_tokens = int(usage.get("cache_creation_input_tokens") or 0)
                input_tokens += cached_input_tokens + cache_creation_tokens

            elif etype == "content_block_start":
                idx = int(data.get("index") or 0)
                blk = data.get("content_block") or {}
                btype = str(blk.get("type") or "")
                if btype == "thinking":
                    active_blocks[idx] = {
                        "type": "thinking",
                        "thinking": str(blk.get("thinking") or ""),
                        "signature": str(blk.get("signature") or ""),
                    }
                    if active_blocks[idx]["thinking"]:
                        emitted_any = True
                        yield NativeStreamDelta(reasoning=active_blocks[idx]["thinking"])
                elif btype == "redacted_thinking":
                    thinking_blocks.append(
                        {"type": "redacted_thinking", "data": str(blk.get("data") or "")}
                    )
                elif btype == "tool_use":
                    tc_idx = next_tool_idx
                    next_tool_idx += 1
                    tool_idx_by_block[idx] = tc_idx
                    emitted_any = True
                    yield NativeStreamDelta(
                        tool_calls=[
                            NativeToolCallDelta(
                                index=tc_idx,
                                id=str(blk.get("id") or ""),
                                name=str(blk.get("name") or ""),
                                arguments="",
                            )
                        ]
                    )
                elif btype == "text":
                    initial_text = str(blk.get("text") or "")
                    if initial_text:
                        emitted_any = True
                        yield NativeStreamDelta(content=initial_text)

            elif etype == "content_block_delta":
                idx = int(data.get("index") or 0)
                delta = data.get("delta") or {}
                dtype = str(delta.get("type") or "")
                if dtype == "thinking_delta":
                    piece = str(delta.get("thinking") or "")
                    if piece:
                        if idx in active_blocks:
                            active_blocks[idx]["thinking"] += piece
                        emitted_any = True
                        yield NativeStreamDelta(reasoning=piece)
                elif dtype == "signature_delta":
                    sig = str(delta.get("signature") or "")
                    if sig and idx in active_blocks:
                        active_blocks[idx]["signature"] += sig
                elif dtype == "text_delta":
                    piece = str(delta.get("text") or "")
                    if piece:
                        emitted_any = True
                        yield NativeStreamDelta(content=piece)
                elif dtype == "input_json_delta":
                    partial = str(delta.get("partial_json") or "")
                    if partial and idx in tool_idx_by_block:
                        emitted_any = True
                        yield NativeStreamDelta(
                            tool_calls=[
                                NativeToolCallDelta(
                                    index=tool_idx_by_block[idx],
                                    arguments=partial,
                                )
                            ]
                        )

            elif etype == "content_block_stop":
                idx = int(data.get("index") or 0)
                blk = active_blocks.pop(idx, None)
                if blk is not None and blk.get("type") == "thinking":
                    thinking_blocks.append(blk)

            elif etype == "message_delta":
                delta = data.get("delta")
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    stop_reason = str(delta.get("stop_reason")).strip() or stop_reason
                usage = data.get("usage") or {}
                if "output_tokens" in usage:
                    output_tokens = int(usage.get("output_tokens") or 0)

            elif etype == "message_stop":
                meta: dict[str, Any] = {}
                if thinking_blocks:
                    meta[_METADATA_THINKING_BLOCKS] = thinking_blocks
                if cache_creation_tokens > 0:
                    meta["cache_creation_input_tokens"] = cache_creation_tokens
                yield NativeStreamDelta(
                    token_usage=TokenUsage(
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cached_input_tokens=cached_input_tokens,
                    ),
                    provider_metadata=meta or None,
                    finish_reason=stop_reason,
                )
                return

        if (
            input_tokens
            or output_tokens
            or cached_input_tokens
            or cache_creation_tokens
            or thinking_blocks
            or stop_reason
        ):
            meta = {}
            if thinking_blocks:
                meta[_METADATA_THINKING_BLOCKS] = thinking_blocks
            if cache_creation_tokens > 0:
                meta["cache_creation_input_tokens"] = cache_creation_tokens
            yield NativeStreamDelta(
                token_usage=TokenUsage(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                ),
                provider_metadata=meta or None,
                finish_reason=stop_reason,
            )

    def parse_sync_response(self, data: dict[str, Any]) -> NativeModelResponse:
        if isinstance(data, dict) and str(data.get("type") or "") == "error":
            err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
            err_type = str(err_obj.get("type") or "")
            err_msg = str(err_obj.get("message") or data.get("message") or json.dumps(data, ensure_ascii=False))
            full_msg = f"{err_type}: {err_msg}" if err_type and err_type not in err_msg else err_msg
            raise RuntimeError(full_msg)
        reasoning_parts: list[str] = []
        content_parts: list[str] = []
        tool_calls: list[NativeToolCall] = []
        thinking_blocks: list[dict[str, Any]] = []

        for blk in data.get("content") or []:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype == "thinking":
                text = str(blk.get("thinking") or "")
                reasoning_parts.append(text)
                thinking_blocks.append(
                    {
                        "type": "thinking",
                        "thinking": text,
                        "signature": str(blk.get("signature") or ""),
                    }
                )
            elif btype == "redacted_thinking":
                thinking_blocks.append(
                    {"type": "redacted_thinking", "data": str(blk.get("data") or "")}
                )
            elif btype == "text":
                content_parts.append(str(blk.get("text") or ""))
            elif btype == "tool_use":
                tool_calls.append(
                    NativeToolCall(
                        id=str(blk.get("id") or ""),
                        name=str(blk.get("name") or ""),
                        arguments=json.dumps(blk.get("input") or {}, ensure_ascii=False),
                    )
                )

        usage = data.get("usage") or {}
        cached = int(usage.get("cache_read_input_tokens") or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        input_tokens = int(usage.get("input_tokens") or 0) + cached + cache_creation
        output_tokens = int(usage.get("output_tokens") or 0)
        meta: dict[str, Any] = {}
        if thinking_blocks:
            meta[_METADATA_THINKING_BLOCKS] = thinking_blocks
        if cache_creation > 0:
            meta["cache_creation_input_tokens"] = cache_creation
        return NativeModelResponse(
            content="".join(content_parts),
            reasoning="".join(reasoning_parts),
            tool_calls=tool_calls,
            token_usage=TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached,
            ),
            provider_metadata=meta or None,
            finish_reason=(str(data.get("stop_reason") or "").strip() or None),
        )


__all__ = ["AnthropicMessagesModel"]
