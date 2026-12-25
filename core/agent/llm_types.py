"""Self-owned LLM message, streaming delta, and token usage primitives."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class MessageRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL_CALL = "tool-call"
    TOOL_RESPONSE = "tool-response"


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return int(self.input_tokens or 0) + int(self.output_tokens or 0)

    def dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass
class ChatMessageToolCallStreamDelta:
    index: int
    id: str | None = None
    type: str | None = None
    function: Any = None


@dataclass
class ChatMessageStreamDelta:
    content: str | None = None
    tool_calls: list[ChatMessageToolCallStreamDelta] | None = None
    token_usage: TokenUsage | None = None


@dataclass
class ChatMessage:
    role: str | MessageRole
    content: Any = None
    tool_calls: list[Any] | None = None
    raw: Any = None
    token_usage: TokenUsage | None = None

    def dict(self) -> dict[str, Any]:
        role_val = self.role.value if isinstance(self.role, MessageRole) else str(self.role)
        out: dict[str, Any] = {"role": role_val, "content": self.content}
        if self.tool_calls is not None:
            out["tool_calls"] = self.tool_calls
        return out

    def model_dump(self) -> dict[str, Any]:
        return self.dict()


REMOVE_PARAMETER = object()


class AgentParsingError(ValueError):
    """Raised when model output cannot be parsed into executable code or actions."""


def remove_content_after_stop_sequences(
    content: str,
    stop_sequences: list[str] | None,
) -> str:
    """Truncate text at the earliest occurrence of any configured stop sequence."""
    if not content or not stop_sequences:
        return content
    earliest: int | None = None
    for stop in stop_sequences:
        if not stop:
            continue
        idx = content.find(stop)
        if idx != -1 and (earliest is None or idx < earliest):
            earliest = idx
    return content if earliest is None else content[:earliest]


__all__ = [
    "AgentParsingError",
    "ChatMessage",
    "ChatMessageStreamDelta",
    "ChatMessageToolCallStreamDelta",
    "MessageRole",
    "REMOVE_PARAMETER",
    "TokenUsage",
    "remove_content_after_stop_sequences",
]
