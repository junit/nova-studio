"""Run-local limits for actions that keep producing the same outcome."""

import ast
import hashlib
import re
import threading
from collections import deque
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
            if decision in {"approve", "always"}:
                breaker.record_approval()
            elif decision in breaker._DENIAL_DECISIONS:
                target = str((request or {}).get("api_path") or (request or {}).get("canonical_action") or "")
                breaker.record_denial(target)
            # "suspended" intentionally does not count as denial: the action is durably parked.
            return decision

        _guarded.breaker = breaker  # type: ignore[attr-defined]
        return _guarded


def _obs_tokens(text: str) -> set[str]:
    raw = str(text or "").lower().strip()
    if not raw:
        return set()
    tokens: set[str] = {w for w in re.findall(r"[a-z0-9_.\-]{2,}", raw)}
    for run in re.findall(r"[\u4e00-\u9fa5]+", raw):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    # Include standalone numbers/tokens if no words/CJK matched (prevents "1" vs "2" looking identical).
    if not tokens:
        tokens.update(re.findall(r"\S+", raw))
    return tokens


def _token_jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


class RepeatedActionGuard:
    """3-layer loop guard bounding unchanged, alternating, and stagnant outcomes.

    - Layer 1 (exact_repeat): consecutive identical ``(action, observation)`` or error digest.
    - Layer 2 (ping_pong_cycle): alternating ``A, B, A, B, ...`` cycle across rolling window.
    - Layer 3 (similarity_stagnation): consecutive same-action steps whose CJK-aware
      observation Jaccard similarity meets ``similarity_threshold``.
    """

    def __init__(
        self,
        limit: int = 3,
        *,
        ping_pong_limit: int = 3,
        similarity_threshold: float = 0.80,
        similarity_limit: int = 4,
    ):
        self.limit = limit
        self.ping_pong_limit = max(2, int(ping_pong_limit or 3))
        self.similarity_threshold = float(similarity_threshold)
        self.similarity_limit = max(2, int(similarity_limit or 4))
        self._previous = None
        self._count = 0
        self._history: deque[bytes] = deque(maxlen=max(12, self.ping_pong_limit * 2 + 2))
        self._prev_action_key: str | None = None
        self._prev_obs_tokens: set[str] = set()
        self._sim_count = 0
        self.last_trip_reason: str = ""

    def _detect_ping_pong(self) -> bool:
        needed = self.ping_pong_limit * 2
        if len(self._history) < needed:
            return False
        tail = list(self._history)[-needed:]
        a, b = tail[0], tail[1]
        if a == b:
            return False
        for idx, item in enumerate(tail):
            expected = a if (idx % 2 == 0) else b
            if item != expected:
                return False
        return True

    def observe(self, step) -> bool:
        error = getattr(step, "error", None)
        if getattr(step, "is_final_answer", False) and not error:
            return False
        action_key: str | None = None
        obs_text = ""
        if error:
            signature = ("error", type(error).__name__, str(error))
        else:
            obs_text = str(getattr(step, "observations", "") or "")
            action_sig = getattr(step, "action_signature", None)
            if action_sig:
                action_key = str(action_sig)
                signature = ("action", action_key, obs_text)
            else:
                code = getattr(step, "code_action", None)
                if not code:
                    self._previous, self._count = None, 0
                    self._prev_action_key, self._prev_obs_tokens, self._sim_count = None, set(), 0
                    return False
                try:
                    code = ast.dump(ast.parse(code), include_attributes=False)
                except SyntaxError:
                    code = code.strip()
                action_key = code
                signature = ("action", action_key, obs_text)
        digest = hashlib.sha256(repr(signature).encode()).digest()
        self._count = self._count + 1 if digest == self._previous else 1
        self._previous = digest
        self._history.append(digest)

        if self.limit > 0 and self._count >= self.limit:
            self.last_trip_reason = "exact_repeat"
            return True

        if self._detect_ping_pong():
            self.last_trip_reason = "ping_pong_cycle"
            return True

        if action_key is not None and obs_text.strip():
            cur_tokens = _obs_tokens(obs_text)
            if (
                self._prev_action_key == action_key
                and _token_jaccard(self._prev_obs_tokens, cur_tokens) >= self.similarity_threshold
            ):
                self._sim_count += 1
            else:
                self._sim_count = 1
            self._prev_action_key = action_key
            self._prev_obs_tokens = cur_tokens
            if self._sim_count >= self.similarity_limit:
                self.last_trip_reason = "similarity_stagnation"
                return True
        else:
            self._prev_action_key = None
            self._prev_obs_tokens = set()
            self._sim_count = 0

        return False
