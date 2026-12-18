"""Run-local limits for actions that keep producing the same outcome."""

import ast
import hashlib
import threading
from typing import Any, Callable

DEFAULT_APPROVAL_DENIAL_LIMIT = 3


class ApprovalDenialBreaker:
    """Stop retrying or re-prompting high-risk calls after consecutive rejections."""

    _DENIAL_DECISIONS = frozenset({"reject", "denied", "timeout"})

    def __init__(self, limit: int = DEFAULT_APPROVAL_DENIAL_LIMIT):
        self.limit = int(limit)
        self._lock = threading.Lock()
        self._count = 0
        self._hard_stopped = False

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self.limit > 0 and self._count >= self.limit

    @property
    def hard_stopped(self) -> bool:
        with self._lock:
            return self._hard_stopped

    def record_approval(self) -> None:
        with self._lock:
            self._count = 0
            self._hard_stopped = False

    def record_denial(self, target: str = "") -> tuple[int, bool]:
        with self._lock:
            self._count += 1
            is_tripped = self.limit > 0 and self._count >= self.limit
            return self._count, is_tripped

    def mark_hard_stopped(self) -> None:
        with self._lock:
            self._hard_stopped = True

    @staticmethod
    def circuit_breaker_notice(count: int) -> str:
        return (
            f" ⛔ 安全熔断器已触发（高危操作已连续 {count} 次未获批准）："
            "严禁换参数、换路径或拆分请求继续试探高危调用。请立即停止高危尝试并如实向用户说明原因。"
        )

    def wrap_requester(self, approval_requester: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        breaker = self

        def _guarded(request: dict[str, Any]) -> Any:
            if breaker.tripped:
                breaker.mark_hard_stopped()
                return "circuit_broken"
            decision = approval_requester(request)
            if decision == "approve":
                breaker.record_approval()
            elif decision in breaker._DENIAL_DECISIONS:
                target = str((request or {}).get("api_path") or (request or {}).get("canonical_action") or "")
                breaker.record_denial(target)
            # "suspended" intentionally does not count as denial: the action is durably parked.
            return decision

        _guarded.breaker = breaker  # type: ignore[attr-defined]
        return _guarded


class RepeatedActionGuard:
    """Bound unchanged outcomes without storing raw tool output.

    Changing observations count as progress. Comments and formatting do not
    distinguish otherwise identical Python actions. Repeated errors also count
    when rewriting the action does not fix the same failure.
    """

    def __init__(self, limit: int = 3):
        self.limit = limit
        self._previous = None
        self._count = 0

    def observe(self, step) -> bool:
        error = getattr(step, "error", None)
        if getattr(step, "is_final_answer", False) and not error:
            return False
        if error:
            signature = ("error", type(error).__name__, str(error))
        else:
            action_sig = getattr(step, "action_signature", None)
            if action_sig:
                signature = ("action", str(action_sig), str(getattr(step, "observations", "")))
            else:
                code = getattr(step, "code_action", None)
                if not code:
                    self._previous, self._count = None, 0
                    return False
                try:
                    code = ast.dump(ast.parse(code), include_attributes=False)
                except SyntaxError:
                    code = code.strip()
                signature = ("action", code, str(getattr(step, "observations", "")))
        digest = hashlib.sha256(repr(signature).encode()).digest()
        self._count = self._count + 1 if digest == self._previous else 1
        self._previous = digest
        return self._count >= self.limit
