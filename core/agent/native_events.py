"""Streaming event dataclasses and lightweight state containers for NativeToolCallingAgent.

Extracted verbatim from ``core/agent/native_agent.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .llm_types import TokenUsage


@dataclass
class ReasoningDelta:
    delta: str


@dataclass
class AnswerStart:
    reset: bool = False


@dataclass
class AnswerDelta:
    delta: str


@dataclass
class ToolCallPreparing:
    step: int
    tool_name: str
    arg_chars: int = 0


@dataclass
class ToolCallStart:
    step: int
    tool_name: str
    call_id: str
    arguments: dict[str, Any]
    display_code: str


@dataclass
class ToolCallOutputDelta:
    step: int
    tool_name: str
    call_id: str
    delta: str


@dataclass
class ToolCallResult:
    step: int
    tool_name: str
    call_id: str
    output: str
    is_error: bool = False


@dataclass
class SteerInjected:
    step: int
    message: str


@dataclass
class FollowUpInjected:
    step: int
    message: str


@dataclass
class StepCompleted:
    step_number: int
    thought: str
    action_signature: str
    code_action: str | None
    observations: str
    error: Exception | None = None
    is_final_answer: bool = False
    ttft_ms: int | None = None
    llm_ms: int = 0
    tool_ms: int = 0
    prompt_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    prefix_diverged_at: str | None = None


@dataclass
class FinalAnswerEvent:
    content: str
    streamed: bool = False
    is_max_steps_reached: bool = False
    stop_reason: str = ""


class HITLSuspendException(Exception):
    """Raised by non-blocking approval/OAuth hooks to freeze execution at BlockedIndex."""

    def __init__(self, request: dict[str, Any], *, boundary_kind: str | None = None) -> None:
        self.request = dict(request or {})
        kind = str(self.request.get("kind") or "").strip().lower()
        self.boundary_kind = boundary_kind or (
            "waiting_oauth" if kind == "mcp_oauth" else "waiting_approval"
        )
        super().__init__(
            str(
                self.request.get("warning")
                or f"Execution suspended ({self.boundary_kind})"
            )
        )


@dataclass
class RunSuspendedEvent:
    step_number: int
    boundary_kind: str
    blocked_index: int
    assistant_message: dict[str, Any]
    completed_tool_messages: list[dict[str, Any]]
    blocked_call_id: str
    blocked_tool_name: str
    blocked_args: dict[str, Any]
    request: dict[str, Any]
    thought: str = ""
    observations: str = ""


class _SimpleMonitor:
    """Minimal token usage tracker compatible with AgentEngine metrics."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.last_prompt_tokens = 0

    def reset(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.last_prompt_tokens = 0

    def record(self, usage: TokenUsage | None) -> None:
        if not usage:
            return
        raw_in = getattr(usage, "input_tokens", 0) or 0
        raw_out = getattr(usage, "output_tokens", 0) or 0
        raw_cached = getattr(usage, "cached_input_tokens", 0) or 0
        if raw_in:
            self.last_prompt_tokens = int(raw_in)
        self.input_tokens += int(raw_in)
        self.output_tokens += int(raw_out)
        self.cached_input_tokens += int(raw_cached)

    def get_total_token_counts(self) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_input_tokens=self.cached_input_tokens,
        )


class _SimpleMemory:
    """Minimal conversation & step store for NativeToolCallingAgent."""

    def __init__(self) -> None:
        self.steps: list[Any] = []

    def reset(self) -> None:
        self.steps.clear()
