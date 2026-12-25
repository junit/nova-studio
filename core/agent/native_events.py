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
