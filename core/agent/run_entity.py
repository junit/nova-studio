# ruff: noqa
"""Agent run entity, subscriber buffer, and interrupted-run persistence.

Extracted from ``core/agent/run_manager.py`` to keep run state transitions and
manager orchestration cleanly separated.
"""

import asyncio
import json
import logging
import threading
import time
from collections import deque
from contextlib import contextmanager, suppress
from copy import deepcopy
from typing import Any, Dict, List, Optional

from .questions import (
    DEFAULT_QUESTION_TIMEOUT_SECONDS,
    MAX_QUESTIONS_PER_RUN,
    QUESTION_ACTIONS,
    QuestionValidationError,
    validate_answers,
    validate_reply_text,
)
from .run_event_persister import RunEventPersister
from .run_state_store import AgentRunStateStore
from ..runtime_context import (
    AuthScope,
    runtime_auth_scope,
    runtime_user_id,
)

MAX_EVENTS_PER_RUN = 2000


def persist_interrupted_run_to_history(bot_manager: Any, record: dict[str, Any]) -> bool:
    """Persist a stale/interrupted run's partial progress into conversation history idempotently."""
    run_id = str(record.get("run_id") or "").strip()
    bot_id = str(record.get("bot_id") or "").strip()
    if not run_id or not bot_id or bot_manager is None:
        return False
    issuer = str(record.get("issuer") or "")
    tenant_id = str(record.get("tenant_id") or "")
    user_id = str(record.get("user_id") or "local")
    snapshot = record.get("snapshot") if isinstance(record.get("snapshot"), dict) else {}

    scope_token = runtime_auth_scope.set(
        AuthScope(issuer=issuer, tenant_id=tenant_id, subject=user_id)
    )
    user_token = runtime_user_id.set(user_id)
    try:
        if hasattr(bot_manager, "get_bot") and bot_manager.get_bot(bot_id) is None:
            return False
        with bot_manager._history_storage_lock(bot_id, user_id):
            recent = bot_manager.get_history(bot_id, limit=8, user_id=user_id)
            if any(
                msg.get("role") == "assistant"
                and (msg.get("metadata") or {}).get("run_id") == run_id
                for msg in recent
            ):
                return False

            thought = str(snapshot.get("thought") or "")
            raw_blocks = list(snapshot.get("code_blocks") or [])
            code_blocks = [
                {**b, "status": ("error" if b.get("status") == "running" else b.get("status"))}
                for b in raw_blocks
                if isinstance(b, dict)
            ]
            raw_logs = list(snapshot.get("execution_logs") or [])
            execution_logs = [
                {**l, "status": ("error" if l.get("status") == "running" else l.get("status"))}
                for l in raw_logs
                if isinstance(l, dict)
            ]
            partial_content = str(snapshot.get("content") or "").strip()
            error_msg = str(snapshot.get("error") or "执行节点失联，任务已中断")
            steps_done = max(len(execution_logs), len(code_blocks))
            suffix = (
                f"（已保留中断前的 {steps_done} 步执行记录，可展开上方执行过程查看，或点击下方「重试」继续）"
                if steps_done > 0
                else "（可点击下方「重试」重新执行）"
            )
            if partial_content:
                content = f"{partial_content}\n\n---\n⚠️ **任务执行中断**：{error_msg}{suffix}"
            else:
                content = f"⚠️ **任务执行中断**：{error_msg}{suffix}"

            start_time = float(record.get("start_time") or snapshot.get("start_time") or time.time())
            end_time = float(record.get("end_time") or snapshot.get("end_time") or time.time())
            elapsed = round(max(0.0, end_time - start_time), 1)
            resumable_meta: dict[str, Any] = {}
            meta_db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            if isinstance(meta_db_path, str) and meta_db_path.strip():
                with suppress(Exception):
                    from .checkpoint_store import StepCheckpointStore

                    ckpt = StepCheckpointStore(meta_db_path).get_latest(
                        run_id,
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=user_id,
                    )
                    if (
                        ckpt is not None
                        and ckpt.get("status") == "active"
                        and ckpt.get("side_effect_safe")
                    ):
                        resumable_meta = {
                            "resumable": True,
                            "checkpoint_step": int(ckpt.get("step_number") or 0),
                        }
            bot_manager.append_history(
                bot_id,
                "assistant",
                content,
                metadata={
                    "thought": thought,
                    "code_blocks": code_blocks,
                    "execution_logs": execution_logs,
                    "interactions": list(snapshot.get("interactions") or []),
                    "run_id": run_id,
                    "interrupted": True,
                    "error": error_msg,
                    **resumable_meta,
                    "code_count": len(code_blocks),
                    "metrics": {
                        "elapsed_seconds": elapsed,
                        "code_executions": len(code_blocks),
                    },
                },
                user_id=user_id,
            )
            return True
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Failed to persist interrupted run %s: %s", run_id, exc
        )
        return False
    finally:
        runtime_user_id.reset(user_token)
        runtime_auth_scope.reset(scope_token)


class AgentRunSubscriber:
    """线程安全的异步事件队列订阅者"""
    def __init__(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop):
        self.queue = queue
        self.loop = loop
        self.needs_sync = False
        self.generation = 0
        self._lock = threading.Lock()
        self._pending_events: deque[tuple[dict, int]] = deque()
        self._flush_scheduled = False

    def _flush(self):
        with self._lock:
            while self._pending_events:
                event, generation = self._pending_events.popleft()
                self._enqueue(event, generation)
            self._flush_scheduled = False

    def reset_backlog(self):
        """Called synchronously on the consumer loop at the run snapshot boundary."""
        with self._lock:
            self.generation += 1
            self.needs_sync = False
            self._pending_events.clear()
            while True:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def _enqueue(self, event: dict, generation: int):
        if generation != self.generation:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            # A slow client must not be able to grow memory without bound.
            # Its next read replaces dropped deltas with a fresh snapshot.
            self.needs_sync = True

    def put_event(self, event_name: str, data: Dict[str, Any]):
        evt = {"event": event_name, "data": data, "timestamp": time.time()}
        with self._lock:
            # Queue capacity only applies after the event loop runs. Bound
            # the producer backlog too, and schedule a single drain callback.
            if len(self._pending_events) >= (self.queue.maxsize or MAX_EVENTS_PER_RUN):
                self.needs_sync = True
            else:
                self._pending_events.append((evt, self.generation))
            if not self._flush_scheduled:
                self._flush_scheduled = True
                try:
                    self.loop.call_soon_threadsafe(self._flush)
                except Exception:
                    self._flush_scheduled = False
                    self._pending_events.clear()


class AgentRun:
    """单个智能体执行任务实体"""
    def __init__(
        self,
        run_id: str,
        bot_id: str,
        user_message: str,
        client_msg_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        skip_user_append: bool = False,
        user_id: str = "local",
        is_admin: bool = True,
        is_operator: bool = True,
        issuer: str = "",
        tenant_id: str = "",
        command: Optional[Dict[str, Any]] = None,
        question_followup: Optional[Dict[str, Any]] = None,
        db_path: Optional[str] = None,
        original_prompt: Optional[str] = None,
        read_only_mode: bool = False,
        pinned_mcp_ids: Optional[List[str]] = None,
        pinned_skill_ids: Optional[List[str]] = None,
        selected_shared_kb_ids: Optional[List[str]] = None,
        include_private_kb: bool = True,
        llm_override: Optional[Dict[str, Any]] = None,
        resume_checkpoint: Optional[Dict[str, Any]] = None,
    ):
        self.run_id = run_id
        self.bot_id = bot_id
        self.user_message = user_message
        self.original_prompt = str(original_prompt or user_message or "")
        self.read_only_mode = bool(read_only_mode)
        self.pinned_mcp_ids = list(pinned_mcp_ids or [])
        self.pinned_skill_ids = list(pinned_skill_ids or [])
        self.selected_shared_kb_ids = (
            list(selected_shared_kb_ids)
            if selected_shared_kb_ids is not None
            else None
        )
        self.include_private_kb = bool(include_private_kb)
        self.llm_override = dict(llm_override) if isinstance(llm_override, dict) and llm_override else None
        self.resume_checkpoint = deepcopy(resume_checkpoint) if isinstance(resume_checkpoint, dict) else None
        self.attachments = attachments or []
        self.skip_user_append = skip_user_append
        self.command = json.loads(json.dumps(command)) if command else None
        self.question_followup = json.loads(json.dumps(question_followup)) if question_followup else None
        self.db_path = db_path
        self.user_id = user_id
        self.issuer = str(issuer or "")
        self.tenant_id = str(tenant_id or "")
        # Keep a stable key on the run itself. Older callers may still
        # populate ``active_bot_runs`` with the historical bare bot id.
        self.conversation_key = f"{bot_id}:{user_id}"
        self.is_admin = is_admin
        self.is_operator = is_operator
        now_ts = int(time.time() * 1000)
        self.user_msg_id = f"usr-{now_ts}"
        self.assistant_msg_id = client_msg_id or f"ast-{now_ts}"
        self.status = "running"  # running, done, error, stopped
        self.stream_status = "thinking"  # thinking, executing, answering, done, error
        self.start_time = time.time()
        self.end_time: Optional[float] = None

        self.thought = ""
        self.code_blocks: List[Dict[str, Any]] = []
        self.execution_logs: List[Dict[str, Any]] = []
        self.content = ""
        self.message_id: Optional[str] = None
        self.interactions: List[Dict[str, Any]] = []
        self.orchestrations: List[Dict[str, Any]] = []
        self.plan: List[Dict[str, Any]] = []
        self.metrics: Optional[Dict[str, Any]] = None
        self.browser_events: List[Dict[str, Any]] = []
        self.error: Optional[str] = None
        self.current_step = 1

        self.events: List[Dict[str, Any]] = []
        self.subscribers: List[AgentRunSubscriber] = []
        self._stop_requested = False
        self._execution_terminator: Any | None = None
        self.pending_approval: Optional[Dict[str, Any]] = None
        self._approval_event: Optional[threading.Event] = None
        self._approval_decision: Optional[str] = None
        self._approval_consumed = False
        self.pending_question: Optional[Dict[str, Any]] = None
        self._question_event: Optional[threading.Event] = None
        self._question_response: Optional[Dict[str, Any]] = None
        self._question_consumed = False
        self._questions_closed = False
        self.question_count = 0
        self._steer_queue: List[str] = []
        self._follow_up_queue: List[str] = []
        self._state_store: AgentRunStateStore | None = None
        self._persister = RunEventPersister(self.run_id)
        self._commit_lock = threading.Lock()
        self._lock = threading.Lock()

    def enqueue_steer(self, message: str) -> bool:
        """Queue a user steering instruction for injection at the next step boundary."""
        text = str(message or "").strip()[:4000]
        if not text:
            return False
        with self._lock:
            if self.status != "running" or self._stop_requested:
                return False
            self._steer_queue.append(text)
        self.dispatch_event("steer_queued", {"message": text, "timestamp": time.time()})
        return True

    def drain_steers(self) -> List[str]:
        """Atomically drain queued steering instructions."""
        with self._lock:
            if not self._steer_queue:
                return []
            items = list(self._steer_queue)
            self._steer_queue.clear()
            return items

    def enqueue_follow_up(self, message: str) -> bool:
        """Queue a follow-up instruction to run after the current turn completes naturally."""
        text = str(message or "").strip()[:4000]
        if not text:
            return False
        with self._lock:
            if self.status != "running" or self._stop_requested:
                return False
            self._follow_up_queue.append(text)
        self.dispatch_event("follow_up_queued", {"message": text, "timestamp": time.time()})
        return True

    def drain_follow_ups(self, *, one_at_a_time: bool = True) -> List[str]:
        """Atomically drain queued follow-up instructions (FIFO, one per turn by default)."""
        with self._lock:
            if not self._follow_up_queue:
                return []
            if one_at_a_time:
                return [self._follow_up_queue.pop(0)]
            items = list(self._follow_up_queue)
            self._follow_up_queue.clear()
            return items

    @contextmanager
    def commit_guard(self):
        """Serialize local persistence with stop; never enclose provider work."""
        with self._commit_lock:
            with self._lock:
                allowed = not self._stop_requested and self.status == "running"
            yield allowed

    def request_stop(self):
        """请求中断执行"""
        from .durable_approvals import SqliteDurableApprovalStore

        terminator = None
        pending_durable_id = ""
        with self._commit_lock, self._lock:
            if self.status != "running":
                return
            self._stop_requested = True
            if self.pending_approval and (
                self.pending_approval.get("durable")
                or self.pending_approval.get("durable_supported")
            ):
                pending_durable_id = str(self.pending_approval.get("approval_id") or "")
            # Close cards and unfinished code in the same critical section
            # as the stop flag. Executor teardown may take time, and a
            # reconnect during that wait must already see a terminal snapshot.
            self._update_internal_state("done", {"status": "stopped"})
            approval_event = self._approval_event
            self._approval_decision = "rejected"
            self._approval_consumed = True
            self.pending_approval = None
            question_event = self._question_event
            self._question_response = None
            self._question_consumed = True
            self.pending_question = None
            terminator = self._execution_terminator
        if pending_durable_id:
            with suppress(Exception):
                SqliteDurableApprovalStore(self.db_path).cancel_pending(
                    pending_durable_id, reason="cancelled"
                )
        if approval_event:
            approval_event.set()
        if question_event:
            question_event.set()
        if terminator:
            with suppress(Exception):
                terminator()
        self.dispatch_event("done", {"status": "stopped"})

    def set_execution_terminator(self, terminator: Any | None) -> None:
        """Register the kill hook for the current process-bound code executor."""
        terminate_now = False
        with self._lock:
            self._execution_terminator = terminator
            terminate_now = self._stop_requested and terminator is not None
        if terminate_now:
            with suppress(Exception):
                terminator()

    def request_approval(self, approval_data: Dict[str, Any]) -> str:
        """挂起当前执行线程，短等后未决议则自动转入 SQLite 持久异步等待。"""
        from .durable_approvals import SqliteDurableApprovalStore, load_approval_policy

        policy = load_approval_policy(
            self.db_path, issuer=self.issuer, tenant_id=self.tenant_id
        )
        explicit_timeout = approval_data.get("timeout_seconds")
        timeout_sec = (
            float(explicit_timeout)
            if explicit_timeout is not None
            else float(policy.inline_wait_seconds)
        )
        durable_supported = bool(
            approval_data.get("durable_supported") and approval_data.get("approval_id")
        )
        event_payload = dict(approval_data)
        event_payload["timeout_seconds"] = timeout_sec
        expires_at: float | None = None

        with self._lock:
            if self._stop_requested or self.status != "running":
                return "rejected"
            if self.pending_approval is not None or self.pending_question is not None:
                return "rejected"
            context_snapshot = (self.content or self.thought or "")[:2000]
            prompt_snapshot = (self.original_prompt or self.user_message or "")[:4096]
            event = threading.Event()
            if durable_supported:
                stored = SqliteDurableApprovalStore(self.db_path).create_pending(
                    approval_id=str(approval_data["approval_id"]),
                    bot_id=self.bot_id,
                    run_id=self.run_id,
                    issuer=self.issuer,
                    tenant_id=self.tenant_id,
                    owner_subject=self.user_id,
                    kind=str(approval_data.get("kind") or "cloud_api"),
                    api_path=str(approval_data.get("api_path") or ""),
                    api_id=str(approval_data.get("api_id") or ""),
                    canonical_action=str(approval_data.get("canonical_action") or ""),
                    service=str(approval_data.get("service") or ""),
                    payload=(
                        approval_data.get("payload")
                        if isinstance(approval_data.get("payload"), dict)
                        else {}
                    ),
                    environment_id=str(approval_data.get("environment_id") or ""),
                    warning=str(approval_data.get("warning") or ""),
                    target_summary=str(approval_data.get("target_summary") or ""),
                    original_prompt=prompt_snapshot,
                    context_summary=context_snapshot,
                    ttl_hours=policy.ttl_hours,
                )
                expires_at = stored.get("expires_at")
                event_payload["durable"] = True
                event_payload["expires_at"] = expires_at
                event_payload["ttl_hours"] = policy.ttl_hours
                event_payload["status"] = "PENDING"
            self.pending_approval = event_payload
            self._approval_decision = None
            self._approval_consumed = False
            self._approval_event = event
            self.stream_status = "waiting_approval"

        # 分发 approval_required 事件给前端
        self.dispatch_event("approval_required", event_payload)

        # 短等窗口内等待即时授权；超时后按 Option 2 转入持久化异步等待
        signaled = event.wait(timeout=timeout_sec)

        with self._lock:
            decision = self._approval_decision
            if self._approval_event is event:
                self.pending_approval = None
                self._approval_consumed = True
                self._approval_event = None
            if self._stop_requested or self.status != "running":
                decision = "rejected"
            elif decision is None:
                # A decision accepted before we reacquire the lock wins over
                # an expired wait, just as it does for question responses.
                if signaled:
                    decision = "rejected"
                elif durable_supported:
                    decision = "suspended"
                else:
                    decision = "timeout"
            if self.status == "running":
                self.stream_status = "executing"

        if durable_supported:
            store = SqliteDurableApprovalStore(self.db_path)
            approval_id = str(approval_data["approval_id"])
            if decision == "suspended":
                if not store.mark_suspended(approval_id):
                    # Race recovery: an inline approval/rejection may have landed just before timeout.
                    latest = store.get(approval_id)
                    if isinstance(latest, dict):
                        latest_status = str(latest.get("status") or "").upper()
                        latest_dec = str(latest.get("decision") or "").lower()
                        if latest_status == "APPROVED" or latest_dec == "approve":
                            decision = "approve"
                        elif latest_status == "REJECTED" or latest_dec == "reject":
                            decision = "reject"
            elif decision in {"approve", "always", "reject"}:
                store.mark_inline_resolved(
                    approval_id,
                    decision="approve" if decision == "always" else decision,
                    decided_by=self.user_id,
                    run_id=self.run_id,
                )
            else:
                store.cancel_pending(approval_id, reason=decision or "cancelled")

        resolved_payload: Dict[str, Any] = {
            "approval_id": approval_data.get("approval_id"),
            "decision": decision,
        }
        if durable_supported:
            resolved_payload["durable"] = True
            resolved_payload["expires_at"] = expires_at
        self.dispatch_event("approval_resolved", resolved_payload)
        return decision

    def resolve_approval(self, approval_id: str, decision: str) -> bool:
        """接收用户在前端提交的决策 (approve 或 reject) 并唤醒工作线程"""
        from .durable_approvals import SqliteDurableApprovalStore

        with self._lock:
            if (
                self._stop_requested
                or self.status != "running"
                or self._approval_consumed
                or not self.pending_approval
                or self.pending_approval.get("approval_id") != approval_id
            ):
                return False
            normalized_decision = decision.lower().strip()
            if normalized_decision not in {"approve", "always", "reject"}:
                return False
            pending_durable = bool(
                self.pending_approval.get("durable")
                or self.pending_approval.get("durable_supported")
            )
            if pending_durable:
                SqliteDurableApprovalStore(self.db_path).mark_inline_resolved(
                    approval_id,
                    decision="approve" if normalized_decision == "always" else normalized_decision,
                    decided_by=self.user_id,
                    run_id=self.run_id,
                )
            self._approval_decision = normalized_decision
            # Consume the pending approval before waking the worker.  A
            # concurrent/replayed request must not overwrite the first
            # decision while the execution thread is reacquiring the lock.
            self._approval_consumed = True
            self.pending_approval = None
            if self._approval_event:
                self._approval_event.set()
            return True

    def request_question(self, question_data: Dict[str, Any]) -> Dict[str, Any]:
        """Block the agent thread until the run initiator answers, skips or replies.

        Returns ``{"status": answered|skipped|replied|timeout|cancelled|unavailable, ...}``.
        """
        timeout_sec = float(question_data.get("timeout_seconds") or DEFAULT_QUESTION_TIMEOUT_SECONDS)
        with self._lock:
            if self._stop_requested or self.status != "running":
                return {"status": "cancelled"}
            if self._questions_closed:
                return {
                    "status": "unavailable",
                    "message": "本轮提问已超时或被跳过，不能重复追问；未回答事项仍待确认，用户在后续新运行补答后可继续访谈。",
                }
            if self.pending_question is not None or self.pending_approval is not None:
                return {"status": "unavailable", "message": "已有待处理的提问或审批，请先处理待办；未回答事项仍待确认，不能据此定案。"}
            if self.question_count >= MAX_QUESTIONS_PER_RUN:
                return {
                    "status": "unavailable",
                    "message": (
                        f"本轮提问次数已达上限（{MAX_QUESTIONS_PER_RUN} 次）。"
                        "未回答事项仍待确认，本次只能汇总事实与带有明确假设的草案，不能据此定案；后续新运行补答后可继续访谈。"
                    ),
                }
            self.question_count += 1
            event = threading.Event()
            now = time.time()
            pending = {
                "question_id": question_data["question_id"],
                "questions": question_data["questions"],
                "timeout_seconds": timeout_sec,
                "asked_at": now,
                "expires_at": now + timeout_sec,
            }
            self.pending_question = pending
            self._question_event = event
            self._question_response = None
            self._question_consumed = False
            self.stream_status = "waiting_input"
            event_payload = self._question_view_unlocked(pending)

        self.dispatch_event("question_required", event_payload)
        event.wait(timeout=timeout_sec)

        with self._lock:
            response = self._question_response
            if self._question_event is event:
                self.pending_question = None
                self._question_consumed = True
                self._question_event = None
            if self._stop_requested:
                response = {"status": "cancelled"}
            elif response is None:
                # An answer accepted just as the wait expired still wins: the
                # browser has already been told the submission succeeded.
                response = {"status": "timeout"}
            if response["status"] in {"timeout", "skipped"}:
                self._questions_closed = True
            if self.status == "running":
                self.stream_status = "executing"

        self.dispatch_event("question_resolved", {
            "question_id": question_data["question_id"],
            "status": response["status"],
            "answers": response.get("answers") or [],
            "text": response.get("text"),
        })
        return response

    def resolve_question(
        self,
        question_id: str,
        action: str,
        *,
        answers: Any = None,
        text: Any = None,
    ) -> bool:
        """Record the first valid answer for the pending question and wake the agent.

        Invalid answers raise ``QuestionValidationError`` without consuming the
        question, so the user can correct them before the deadline.
        """
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in QUESTION_ACTIONS:
            raise QuestionValidationError("action 必须是 answer、skip 或 reply")
        with self._lock:
            pending = self.pending_question
            if self._question_consumed or not pending or pending.get("question_id") != question_id:
                return False
            if normalized_action == "answer":
                response = {"status": "answered", "answers": validate_answers(pending["questions"], answers)}
            elif normalized_action == "reply":
                response = {"status": "replied", "text": validate_reply_text(text)}
            else:
                response = {"status": "skipped"}
            # Consume before waking the worker so a concurrent or replayed
            # submission cannot replace the first accepted answer.
            self._question_response = response
            self._question_consumed = True
            self.pending_question = None
            event = self._question_event
        if event:
            event.set()
        return True

    def _question_view_unlocked(self, pending: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not pending:
            return None
        # Browser clocks may differ from the server; send the remaining budget
        # so a reconnecting client renders the same deadline.
        remaining = max(0.0, float(pending["expires_at"]) - time.time())
        return {
            "run_id": self.run_id,
            "question_id": pending["question_id"],
            "questions": pending["questions"],
            "timeout_seconds": pending["timeout_seconds"],
            "remaining_seconds": round(remaining, 1),
        }

    @property
    def is_stopped(self) -> bool:
        return self._stop_requested

    def register_subscriber(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop) -> tuple:
        """线程安全注册订阅者并原子获取当前快照，确保无事件漏发与重复"""
        with self._lock:
            sub = AgentRunSubscriber(queue, loop)
            self.subscribers.append(sub)
            snapshot = self._to_dict_unlocked()
        return sub, snapshot

    def unregister_subscriber(self, sub: AgentRunSubscriber):
        with self._lock:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    def resync_subscriber(self, sub: AgentRunSubscriber) -> Dict[str, Any]:
        """Replace an overflowed reader's backlog at an atomic snapshot boundary."""
        with self._lock:
            sub.reset_backlog()
            # The scheduled drain holds no old payloads after the reset;
            # future dispatches cannot interleave with this snapshot.
            return self._to_dict_unlocked()

    def dispatch_event(self, event_name: str, data: Dict[str, Any]):
        """分发事件给所有活跃订阅者并同步更新内存及共享数据库状态"""
        now_ts = time.time()
        evt = {"event": event_name, "data": data, "timestamp": now_ts}
        seq = 0
        snapshot_for_db: Dict[str, Any] | None = None
        cur_status: str | None = None
        cur_stream_status: str | None = None
        cur_step: int | None = None
        end_time_val: float | None = None
        store = self._state_store

        with self._lock:
            # The worker's stop check and its dispatch are separate calls.
            # Reject late progress at the mutation boundary as well, so it
            # cannot restore executing/answering after stop was acknowledged.
            if self._stop_requested and not (
                event_name in {"question_resolved", "approval_resolved"}
                or (event_name == "done" and data.get("status") == "stopped")
            ):
                return
            # A request can be stopped after reserving its wait slot but
            # before reaching this dispatch. Never publish a new pending
            # interaction on a terminal stream; resolved cleanup may follow.
            if event_name in {"question_required", "approval_required"} and (
                self._stop_requested or self.status != "running"
            ):
                return
            self.events.append(evt)
            if len(self.events) > MAX_EVENTS_PER_RUN:
                del self.events[:-MAX_EVENTS_PER_RUN]
            self._update_internal_state(event_name, data)
            cur_status = self.status
            cur_stream_status = self.stream_status
            cur_step = self.current_step
            end_time_val = self.end_time
            seq, db_ops, snapshot_for_db = self._persister.prepare(
                store=store,
                event_name=event_name,
                data=data,
                now_ts=now_ts,
                cur_status=cur_status,
                cur_stream_status=cur_stream_status,
                cur_step=cur_step,
                snapshot_builder=self._to_dict_unlocked,
            )
            # put_event only schedules a nonblocking queue write. Keep that
            # scheduling in event-log order so a concurrent done cannot reach
            # subscribers before an already accepted required event.
            for sub in self.subscribers:
                sub.put_event(event_name, data)

        self._persister.flush(
            store=store,
            db_ops=db_ops,
            event_name=event_name,
            cur_status=cur_status,
            cur_stream_status=cur_stream_status,
            snapshot_for_db=snapshot_for_db,
            fallback_snapshot_builder=self.to_dict,
            end_time_val=float(end_time_val or now_ts),
        )

    def _update_internal_state(self, event_name: str, data: Dict[str, Any]):
        if event_name == "question_required":
            question_id = data.get("question_id")
            if question_id and not any(item["question_id"] == question_id for item in self.interactions):
                self.interactions.append({
                    "kind": "question", "question_id": question_id,
                    "questions": deepcopy(data.get("questions", [])),
                    "status": "pending", "answers": [], "text": None,
                })
                del self.interactions[:-MAX_QUESTIONS_PER_RUN]
        elif event_name == "question_resolved":
            for item in self.interactions:
                if item["question_id"] == data.get("question_id"):
                    item.update(status=data.get("status", "closed"),
                                answers=deepcopy(data.get("answers") or []), text=data.get("text"))
                    break
        elif event_name == "orchestration":
            if isinstance(data, dict):
                orch_id = str(data.get("orchestration_id") or "").strip()
                item = deepcopy(data)
                if orch_id:
                    idx = next(
                        (
                            i
                            for i, existing in enumerate(self.orchestrations)
                            if str(existing.get("orchestration_id") or "").strip() == orch_id
                        ),
                        -1,
                    )
                    if idx >= 0:
                        self.orchestrations[idx] = {**self.orchestrations[idx], **item}
                    else:
                        self.orchestrations.append(item)
                else:
                    self.orchestrations.append(item)
        elif event_name == "plan_updated":
            todos = data.get("todos")
            if isinstance(todos, list):
                self.plan = deepcopy(todos)
        elif event_name == "thought_chunk":
            delta = data.get("delta", "")
            self.thought += delta
            self.stream_status = "thinking"
        elif event_name == "status":
            next_status = data.get("stream_status")
            if next_status in {"thinking", "coding", "executing", "answering"}:
                self.stream_status = next_status
        elif event_name == "thought":
            c = data.get("content", "").strip()
            if c:
                self.thought = (self.thought + "\n\n" if self.thought else "") + c
        elif event_name == "code_start":
            self.stream_status = "executing"
            step = data.get("step", 1)
            self.current_step = step
            item = {"step": step, "code": data.get("code", ""), "status": "running"}
            idx = next((i for i, b in enumerate(self.code_blocks) if b.get("step") == step), -1)
            if idx >= 0:
                self.code_blocks[idx] = item
            else:
                self.code_blocks.append(item)
        elif event_name == "execution_chunk":
            step = data.get("step", 1)
            delta = str(data.get("delta") or "")
            if delta:
                idx = next((i for i, l in enumerate(self.execution_logs) if l.get("step") == step), -1)
                if idx >= 0:
                    existing_out = str(self.execution_logs[idx].get("output") or "")
                    self.execution_logs[idx] = {
                        **self.execution_logs[idx],
                        "output": (existing_out + delta)[-16000:],
                        "status": "running",
                    }
                else:
                    self.execution_logs.append(
                        {"step": step, "output": delta[-16000:], "status": "running"}
                    )
        elif event_name == "execution_result":
            step = data.get("step", 1)
            status = "error" if data.get("status") == "error" else "success"
            log_item = {"step": step, "output": data.get("output", ""), "status": status}
            if isinstance(data.get("kind"), str) and data["kind"]:
                log_item["kind"] = data["kind"]
            idx = next((i for i, l in enumerate(self.execution_logs) if l.get("step") == step), -1)
            if idx >= 0:
                self.execution_logs[idx] = log_item
            else:
                self.execution_logs.append(log_item)
            for b in self.code_blocks:
                if b.get("step") == step and b.get("status") == "running":
                    b["status"] = status
        elif event_name == "answer_start":
            self.stream_status = "answering"
            if data.get("reset"):
                self.content = ""
            for b in self.code_blocks:
                if b.get("status") == "running":
                    b["status"] = "success"
        elif event_name == "chunk":
            self.stream_status = "answering"
            self.content += data.get("delta", "")
        elif event_name == "browser_event":
            if isinstance(data, dict):
                self.browser_events.append(deepcopy(data))
                if len(self.browser_events) > 50:
                    del self.browser_events[:-50]
        elif event_name == "message":
            self.stream_status = "answering"
            self.content = data.get("content", "") or self.content
        elif event_name == "done":
            if isinstance(data.get("message_id"), str):
                self.message_id = data["message_id"]
            if isinstance(data.get("orchestrations"), list):
                self.orchestrations = deepcopy(data["orchestrations"])
            if isinstance(data.get("plan"), list):
                self.plan = deepcopy(data["plan"])
            if isinstance(data.get("metrics"), dict):
                self.metrics = deepcopy(data["metrics"])
            terminal_status = data.get("status")
            if terminal_status == "stopped":
                self.status = "stopped"
                self.stream_status = "done"
            elif self.status == "error" or terminal_status == "error":
                self.status = "error"
                self.stream_status = "error"
            else:
                self.status = "done"
                self.stream_status = "done"
            self.end_time = time.time()
            if data.get("attachments"):
                self.attachments = data.get("attachments")
            elif data.get("files"):
                self.attachments = data.get("files")
            for b in self.code_blocks:
                if b.get("status") == "running":
                    b["status"] = "error" if self.status in ("error", "stopped") else "success"
        elif event_name == "error":
            self.status = "error"
            self.stream_status = "error"
            self.end_time = time.time()
            self.error = data.get("error", "未知错误")
            for b in self.code_blocks:
                if b.get("status") == "running":
                    b["status"] = "error"
        if event_name in ("done", "error"):
            for item in self.interactions:
                if item["status"] == "pending":
                    item["status"] = "cancelled" if self.status == "stopped" else "closed"

    def _to_dict_unlocked(self) -> Dict[str, Any]:
        elapsed = (self.end_time or time.time()) - self.start_time
        return {
            "run_id": self.run_id,
            "bot_id": self.bot_id,
            "user_msg_id": self.user_msg_id,
            "assistant_msg_id": self.assistant_msg_id,
            "message_id": self.message_id,
            "user_message": self.user_message,
            "attachments": self.attachments,
            "command": self.command,
            "question_followup": self.question_followup,
            "status": self.status,
            "stream_status": self.stream_status,
            "start_time": self.start_time,
            "elapsed_seconds": round(elapsed, 1),
            "thought": self.thought,
            "code_blocks": [dict(b) for b in self.code_blocks],
            "execution_logs": [dict(l) for l in self.execution_logs],
            "content": self.content,
            "current_step": self.current_step,
            "pending_approval": self.pending_approval,
            "pending_question": self._question_view_unlocked(self.pending_question),
            "interactions": deepcopy(self.interactions),
            "orchestrations": deepcopy(self.orchestrations),
            "plan": deepcopy(self.plan),
            "browser_events": deepcopy(self.browser_events),
            "error": self.error,
            **({"metrics": deepcopy(self.metrics)} if self.metrics is not None else {}),
        }

    def to_dict(self) -> Dict[str, Any]:
        """导出当前快照（包含思维链、代码块、执行结果与文本）"""
        with self._lock:
            return self._to_dict_unlocked()
