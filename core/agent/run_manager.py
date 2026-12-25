# ruff: noqa
"""
Agent 异步执行与流式会话恢复管理器 (AgentRunManager)
支持：
1. 后台解耦执行（断开连接/刷新页面不会终止后台任务）
2. 运行期状态全量快照与持久事件日志 (State Snapshot & Event Buffer)
3. 刷新页面后的无感断线重连与实时流恢复 (Catch-up Replay & Live Resumption)
4. 手动停止与资源清理
"""

import asyncio
import json
import logging
import os
import socket
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from typing import Any, Callable, Dict, List, Optional

from .constants import MAX_CACHED_RUNS, RUN_TTL_SECONDS
from .questions import (
    DEFAULT_QUESTION_TIMEOUT_SECONDS,
    MAX_QUESTIONS_PER_RUN,
    QUESTION_ACTIONS,
    QuestionValidationError,
    validate_answers,
    validate_reply_text,
)
from .run_event_persister import RunEventPersister
from .run_state_store import (
    RUN_HEARTBEAT_INTERVAL_SECONDS,
    RUN_HEARTBEAT_TTL_SECONDS,
    AgentRunStateStore,
)
from ..db_pubsub import CHANNEL_RUN_COMMANDS, get_notification_hub
from ..runtime_context import (
    AuthScope,
    runtime_auth_scope,
    runtime_agent_invocation,
    runtime_openapi_env_pins,
    runtime_root_bot_id,
    runtime_is_admin,
    runtime_is_operator,
    runtime_user_id,
)

from .run_entity import (
    MAX_EVENTS_PER_RUN,
    AgentRun,
    AgentRunSubscriber,
    persist_interrupted_run_to_history,
)
from .run_workers import execute_resumed_approval_worker, execute_run_worker


class AgentRunManager:
    """全局会话运行管理器（具备防内存泄漏的自动淘汰机制）"""
    def __init__(
        self,
        max_cached_runs: int = MAX_CACHED_RUNS,
        run_ttl_seconds: int = RUN_TTL_SECONDS,
        db_path: str | None = None,
    ):
        self.runs: Dict[str, AgentRun] = {}
        self.active_bot_runs: Dict[str, str] = {}  # scoped bot/user key -> active run_id
        self.max_cached_runs = max_cached_runs
        self.run_ttl_seconds = run_ttl_seconds
        self._db_path = db_path if isinstance(db_path, str) and db_path.strip() else None
        self.worker_id = f"node-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._last_stale_reconcile_ts = 0.0
        self._lock = threading.Lock()

    def scan_resumable_checkpoints(
        self,
        *,
        bot_manager: Any | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        mgr = bot_manager if bot_manager is not None else self._manager()
        meta_store = getattr(mgr, "metadata_store", None) if mgr is not None else None
        raw_db_path = getattr(meta_store, "path", None) if meta_store is not None else None
        db_path = raw_db_path if isinstance(raw_db_path, str) and raw_db_path.strip() else self._db_path
        if not db_path:
            return []
        from .checkpoint_store import StepCheckpointStore

        return StepCheckpointStore(db_path).list_resumable_checkpoints(limit=limit)

    def reconcile_stale_runs(
        self,
        *,
        bot_manager: Any | None = None,
        stale_seconds: float = RUN_HEARTBEAT_TTL_SECONDS,
    ) -> int:
        mgr = bot_manager if bot_manager is not None else self._manager()
        meta_store = getattr(mgr, "metadata_store", None) if mgr is not None else None
        db_path = getattr(meta_store, "path", None) if bot_manager is not None else None
        store = self._state_store(db_path)
        if store is None:
            return 0
        reconciled = store.reconcile_stale_runs_with_records(stale_seconds=stale_seconds)
        for record in reconciled:
            persist_interrupted_run_to_history(mgr, record)
        with suppress(Exception):
            resumable = self.scan_resumable_checkpoints(bot_manager=mgr)
            if resumable:
                logging.getLogger(__name__).info(
                    "Discovered %d safe resumable step checkpoint(s) during stale run reconciliation.",
                    len(resumable),
                )
        return len(reconciled)

    def _maybe_reconcile_stale_runs(self) -> None:
        now_mono = time.monotonic()
        with self._lock:
            if now_mono - self._last_stale_reconcile_ts < 10.0:
                return
            self._last_stale_reconcile_ts = now_mono
        with suppress(Exception):
            self.reconcile_stale_runs()

    def _state_store(self, db_path: str | None = None) -> AgentRunStateStore | None:
        candidate = db_path
        if not (isinstance(candidate, str) and candidate.strip()):
            candidate = self._db_path
        if not (isinstance(candidate, str) and candidate.strip()):
            meta_store = getattr(self._manager(), "metadata_store", None)
            meta_path = getattr(meta_store, "path", None)
            candidate = meta_path if isinstance(meta_path, str) and meta_path.strip() else None
        if not candidate:
            return None
        return AgentRunStateStore(candidate)

    def _start_remote_control_watcher(self, run: AgentRun) -> Callable[[], None]:
        store = run._state_store
        if store is None:
            return lambda: None

        stop_evt = threading.Event()
        wake_evt = threading.Event()
        unsub = get_notification_hub(store.db_path).subscribe(
            CHANNEL_RUN_COMMANDS,
            run.run_id,
            lambda _payload: wake_evt.set(),
        )

        def _apply_pending() -> None:
            with suppress(Exception):
                commands = store.claim_pending_commands(run.run_id)
                for cmd in commands:
                    ctype = cmd.get("command_type")
                    payload = cmd.get("payload") or {}
                    if ctype == "stop":
                        run.request_stop()
                    elif ctype == "steer":
                        run.enqueue_steer(str(payload.get("message") or ""))
                    elif ctype == "follow_up":
                        run.enqueue_follow_up(str(payload.get("message") or ""))
                    elif ctype == "approval_decision":
                        run.resolve_approval(
                            str(cmd.get("target_id") or ""),
                            str(payload.get("decision") or ""),
                        )
                    elif ctype == "question_response":
                        with suppress(QuestionValidationError):
                            run.resolve_question(
                                str(cmd.get("target_id") or ""),
                                str(payload.get("action") or ""),
                                answers=payload.get("answers"),
                                text=payload.get("text"),
                            )

        def _watch_loop() -> None:
            last_hb = time.monotonic()
            try:
                _apply_pending()
                while not stop_evt.is_set() and run.status == "running":
                    wake_evt.wait(timeout=0.35)
                    wake_evt.clear()
                    if stop_evt.is_set() or run.status != "running":
                        break
                    _apply_pending()
                    now_mono = time.monotonic()
                    if now_mono - last_hb >= RUN_HEARTBEAT_INTERVAL_SECONDS:
                        last_hb = now_mono
                        with suppress(Exception):
                            store.touch_heartbeat(run.run_id, snapshot=run.to_dict())
            finally:
                with suppress(Exception):
                    unsub()

        watcher_thread = threading.Thread(
            target=_watch_loop,
            daemon=True,
            name=f"RunWatcher-{run.run_id}",
        )
        watcher_thread.start()

        def _stop() -> None:
            stop_evt.set()
            wake_evt.set()
            with suppress(Exception):
                unsub()
            watcher_thread.join(timeout=1.5)

        return _stop

    def _manager(self):
        manager = getattr(self, "_bot_manager", None)
        if manager is None:
            from .bot_manager import bot_manager as manager
        return manager

    def _run_key(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        active_scope = runtime_auth_scope.get()
        effective_user = user_id or active_scope.subject or runtime_user_id.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        manager = self._manager()
        bot = manager.get_bot(bot_id) if hasattr(manager, "get_bot") else None
        if (bot and bot.visibility == "private"
                and (bot.issuer, bot.tenant_id) == (effective_issuer, effective_tenant)):
            effective_user = str(bot.owner_id or "")
        if not effective_issuer and not effective_tenant:
            # Preserve the old key for local mode and existing integrations.
            return f"{bot_id}:{effective_user}"
        import hashlib

        identity = "\0".join(
            (str(bot_id), effective_issuer, effective_tenant, effective_user)
        )
        return f"{bot_id}:scope:{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"

    def _evict_stale_runs_unlocked(self):
        now = time.time()
        active_run_ids = set(self.active_bot_runs.values())

        # 1. 淘汰已完成且已超过 TTL (默认 1 小时) 的 Run
        to_delete = []
        for run_id, run in self.runs.items():
            if run_id in active_run_ids or run.status == "running":
                continue
            if run.end_time and (now - run.end_time) > self.run_ttl_seconds:
                to_delete.append(run_id)

        for rid in to_delete:
            self.runs.pop(rid, None)

        # 2. 如果非活跃完成任务总数仍然超出上限，按创建时间淘汰最老的非活跃 Run
        if len(self.runs) > self.max_cached_runs:
            finished_runs = [
                (rid, r.start_time)
                for rid, r in self.runs.items()
                if rid not in active_run_ids and r.status != "running"
            ]
            finished_runs.sort(key=lambda x: x[1])
            excess_count = len(self.runs) - self.max_cached_runs
            for rid, _ in finished_runs[:excess_count]:
                self.runs.pop(rid, None)

    def get_active_run(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> Optional[AgentRun]:
        with self._lock:
            run_id = self.active_bot_runs.get(
                self._run_key(bot_id, user_id, issuer, tenant_id)
            )
            if not run_id:
                return None
            run = self.runs.get(run_id)
            if run and run.status == "running":
                return run
            return None

    def list_active_runs(
        self,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool | None = None,
    ) -> Dict[str, Dict[str, Any]]:
        """获取所有当前正在运行中的智能体任务快照简述"""
        result = {}
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        manager = self._manager()

        def can_view(bot_id: str) -> bool:
            # The run key folds every same-tenant caller of a private BOT into
            # its owner, so a matching key alone does not prove access.
            bot = manager.get_bot(bot_id) if hasattr(manager, "get_bot") else None
            return bool(bot) and manager.can_access_bot(
                bot, user_id=user_id, is_admin=is_admin, issuer=effective_issuer, tenant_id=effective_tenant,
            )

        with self._lock:
            for _run_key, run_id in list(self.active_bot_runs.items()):
                run = self.runs.get(run_id)
                requested_key = self._run_key(run.bot_id, user_id, effective_issuer, effective_tenant) if run else None
                key_matches = (
                    requested_key == _run_key
                    or (
                        run is not None
                        and not hasattr(run, "_scoped_conversation_key")
                        and _run_key == run.bot_id
                    )
                )
                if (
                    run
                    and run.status == "running"
                    and (user_id is None or key_matches)
                    and run.issuer == effective_issuer
                    and run.tenant_id == effective_tenant
                    and (user_id is None or can_view(run.bot_id))
                ):
                    elapsed = (run.end_time or time.time()) - run.start_time
                    result[run.bot_id] = {
                        "run_id": run.run_id,
                        "bot_id": run.bot_id,
                        "status": run.status,
                        "stream_status": run.stream_status,
                        "start_time": run.start_time,
                        "elapsed_seconds": round(elapsed, 1),
                        "current_step": run.current_step,
                        "user_message": run.user_message[:60] if run.user_message else "",
                    }

        store = self._state_store()
        if store is not None:
            self._maybe_reconcile_stale_runs()
            with suppress(Exception):
                remote_rows = store.list_active_run_rows(
                    issuer=effective_issuer,
                    tenant_id=effective_tenant,
                )
                for row in remote_rows:
                    bot_id = row["bot_id"]
                    if bot_id in result:
                        continue
                    if user_id is not None:
                        expected_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
                        if row["run_key"] != expected_key and row["run_key"] != bot_id:
                            continue
                        if not can_view(bot_id):
                            continue
                    elapsed = (row.get("end_time") or time.time()) - row["start_time"]
                    result[bot_id] = {
                        "run_id": row["run_id"],
                        "bot_id": bot_id,
                        "status": row["status"],
                        "stream_status": row["stream_status"],
                        "start_time": row["start_time"],
                        "elapsed_seconds": round(elapsed, 1),
                        "current_step": row["current_step"],
                        "user_message": row["user_message"][:60] if row["user_message"] else "",
                    }
        return result

    def get_active_run_snapshot(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> Optional[Dict[str, Any]]:
        """获取指定智能体在任意节点上运行的最新快照。"""
        local = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if local is not None:
            return local.to_dict()
        self._maybe_reconcile_stale_runs()
        store = self._state_store()
        if store is None:
            return None
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return None
        snap = dict(row["snapshot"] or {})
        snap.setdefault("run_id", row["run_id"])
        snap.setdefault("bot_id", row["bot_id"])
        snap["last_seq"] = row["last_seq"]
        return snap

    def get_remote_active_run_info(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> Optional[Dict[str, Any]]:
        """获取跨节点正在运行的远程会话元数据（供 SSE 中继拉流）。"""
        store = self._state_store()
        if store is None:
            return None
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "bot_id": row["bot_id"],
            "db_path": store.db_path,
            "last_seq": row["last_seq"],
            "snapshot": row["snapshot"],
        }

    def resolve_approval(
        self,
        bot_id: str,
        approval_id: str,
        decision: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """为指定智能体当前的挂起操作提交决策；仅运行发起人可以审批。"""
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run:
            if user_id is not None and (run.user_id, run.issuer, run.tenant_id) != (
                str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
            ):
                return False
            return run.resolve_approval(approval_id, decision)

        store = self._state_store()
        if store is None:
            return False
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return False
        if user_id is not None and (row["user_id"], row["issuer"], row["tenant_id"]) != (
            str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
        ):
            return False
        pending = (row["snapshot"] or {}).get("pending_approval")
        if not isinstance(pending, dict) or pending.get("approval_id") != approval_id:
            return False
        normalized = str(decision or "").strip().lower()
        if normalized not in {"approve", "always", "reject"}:
            return False
        if pending.get("durable") or pending.get("durable_supported"):
            from .durable_approvals import SqliteDurableApprovalStore

            resolved_inline = SqliteDurableApprovalStore(store.db_path).mark_inline_resolved(
                approval_id,
                decision="approve" if normalized == "always" else normalized,
                decided_by=str(row["user_id"] or ""),
                run_id=row["run_id"],
            )
            if not resolved_inline:
                return False
        store.enqueue_command(
            run_id=row["run_id"],
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="approval_decision",
            target_id=approval_id,
            payload={"decision": normalized},
        )
        return True

    def resolve_question(
        self,
        bot_id: str,
        run_id: str,
        question_id: str,
        action: str,
        *,
        answers: Any = None,
        text: Any = None,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        """Submit the initiator's answer: resolved, not_found, forbidden or conflict."""
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run is not None and run.run_id == run_id:
            # Private BOT runs are keyed by owner, so a shared key does not prove
            # this caller started the run.  Only the initiator may answer.
            if (run.user_id, run.issuer, run.tenant_id) != (
                str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
            ):
                return "forbidden"
            if run.resolve_question(question_id, action, answers=answers, text=text):
                return "resolved"
            return "conflict"

        store = self._state_store()
        if store is None:
            return "not_found"
        row = store.get_run_row(run_id)
        if row is None or row["status"] != "running" or row["bot_id"] != bot_id:
            return "not_found"
        if (row["user_id"], row["issuer"], row["tenant_id"]) != (
            str(user_id or ""), str(issuer or ""), str(tenant_id or ""),
        ):
            return "forbidden"
        pending = (row["snapshot"] or {}).get("pending_question")
        if not isinstance(pending, dict) or pending.get("question_id") != question_id:
            return "conflict"
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in QUESTION_ACTIONS:
            raise QuestionValidationError("action 必须是 answer、skip 或 reply")
        if normalized_action == "answer":
            validate_answers(pending.get("questions") or [], answers)
        elif normalized_action == "reply":
            validate_reply_text(text)

        store.enqueue_command(
            run_id=run_id,
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="question_response",
            target_id=question_id,
            payload={"action": normalized_action, "answers": answers, "text": text},
        )
        return "resolved"

    def stop_run(
        self,
        bot_id: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """停止指定智能体的当前任务（支持跨节点投递停止指令）"""
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run:
            run.request_stop()
            with suppress(Exception):
                from .auto_resume_scheduler import auto_resume_scheduler

                auto_resume_scheduler.cancel_for_bot(bot_id)
            if getattr(run, "db_path", None) and getattr(run, "run_id", None):
                with suppress(Exception):
                    from .checkpoint_store import ResumeAction, StepCheckpointStore

                    StepCheckpointStore(run.db_path).annotate_failure_route(
                        str(run.run_id),
                        resume_action=ResumeAction.ON_FIX,
                        issuer=str(getattr(run, "issuer", "") or ""),
                        tenant_id=str(getattr(run, "tenant_id", "") or ""),
                        owner_subject=str(getattr(run, "user_id", "") or "local"),
                    )
            with self._lock:
                run_key = self._run_key(bot_id, user_id, issuer, tenant_id)
                if self.active_bot_runs.get(run_key) == run.run_id:
                    self.active_bot_runs.pop(run_key, None)
            return True

        store = self._state_store()
        if store is None:
            return False
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return False
        store.enqueue_command(
            run_id=row["run_id"],
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="stop",
        )
        return True

    def steer_run(
        self,
        bot_id: str,
        message: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """向运行中的会话任务注入补充/纠偏指令（支持跨节点投递）。"""
        text = str(message or "").strip()[:4000]
        if not text:
            return False
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run:
            return run.enqueue_steer(text)

        store = self._state_store()
        if store is None:
            return False
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return False
        store.enqueue_command(
            run_id=row["run_id"],
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="steer",
            payload={"message": text},
        )
        return True

    def follow_up_run(
        self,
        bot_id: str,
        message: str,
        user_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> bool:
        """向运行中的会话任务排队后续指令（本轮自然结束后执行，支持跨节点投递）。"""
        text = str(message or "").strip()[:4000]
        if not text:
            return False
        run = self.get_active_run(bot_id, user_id, issuer, tenant_id)
        if run:
            return run.enqueue_follow_up(text)

        store = self._state_store()
        if store is None:
            return False
        active_scope = runtime_auth_scope.get()
        effective_issuer = active_scope.issuer if issuer is None else str(issuer or "")
        effective_tenant = active_scope.tenant_id if tenant_id is None else str(tenant_id or "")
        run_key = self._run_key(bot_id, user_id, effective_issuer, effective_tenant)
        row = store.get_active_run_row(
            run_key,
            issuer=effective_issuer,
            tenant_id=effective_tenant,
        )
        if row is None:
            return False
        store.enqueue_command(
            run_id=row["run_id"],
            bot_id=bot_id,
            issuer=row["issuer"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            command_type="follow_up",
            payload={"message": text},
        )
        return True

    def stop_all_runs(self, bot_id: str) -> int:
        """Stop every active run for a BOT before its definition is deleted."""
        runs_to_stop: list[AgentRun] = []
        stopped_ids: set[str] = set()
        with self._lock:
            active_run_ids = {
                run_id
                for key, run_id in self.active_bot_runs.items()
                if str(key).startswith(f"{bot_id}:")
            }
            for run_id in active_run_ids:
                run = self.runs.get(run_id)
                if run and run.status == "running":
                    runs_to_stop.append(run)
                    stopped_ids.add(run.run_id)
            for key, run_id in list(self.active_bot_runs.items()):
                if run_id in active_run_ids:
                    self.active_bot_runs.pop(key, None)
        for run in runs_to_stop:
            run.request_stop()

        remote_stopped = 0
        store = self._state_store()
        if store is not None:
            with suppress(Exception):
                for row in store.list_active_run_ids_for_bot(bot_id):
                    if row["run_id"] in stopped_ids:
                        continue
                    store.enqueue_command(
                        run_id=row["run_id"],
                        bot_id=bot_id,
                        issuer=row["issuer"],
                        tenant_id=row["tenant_id"],
                        user_id=row["user_id"],
                        command_type="stop",
                    )
                    remote_stopped += 1
        return len(runs_to_stop) + remote_stopped

    def start_run(
        self,
        bot_id: str,
        user_message: str,
        engine,
        bot_manager,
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
        read_only_mode: bool = False,
        pinned_mcp_ids: Optional[List[str]] = None,
        pinned_skill_ids: Optional[List[str]] = None,
        selected_shared_kb_ids: Optional[List[str]] = None,
        include_private_kb: bool = True,
        llm_override: Optional[Dict[str, Any]] = None,
        resume_checkpoint: Optional[Dict[str, Any]] = None,
    ) -> AgentRun:
        """启动新的后台执行任务（若已有运行中的任务先中止旧任务）"""
        self._bot_manager = bot_manager
        guard = bot_manager._history_storage_lock(bot_id, user_id) if hasattr(bot_manager, "_history_storage_lock") else nullcontext()
        old_run_to_stop: Optional[AgentRun] = None
        with guard, self._lock:
            self._evict_stale_runs_unlocked()
            old_run_id = self.active_bot_runs.get(
                self._run_key(bot_id, user_id, issuer, tenant_id)
            )
            if old_run_id and old_run_id in self.runs:
                old_run = self.runs[old_run_id]
                if old_run.status == "running":
                    old_run_to_stop = old_run

            raw_db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            db_path = raw_db_path if isinstance(raw_db_path, str) and raw_db_path.strip() else self._db_path
            store = self._state_store(db_path)
            run_id = f"run_{bot_id}_{uuid.uuid4().hex}"
            run = AgentRun(
                run_id,
                bot_id,
                user_message,
                client_msg_id=client_msg_id,
                attachments=attachments,
                skip_user_append=skip_user_append,
                user_id=user_id,
                is_admin=is_admin,
                is_operator=is_operator,
                issuer=issuer,
                tenant_id=tenant_id,
                command=command,
                question_followup=question_followup,
                db_path=db_path,
                read_only_mode=bool(read_only_mode),
                pinned_mcp_ids=list(pinned_mcp_ids or []),
                pinned_skill_ids=list(pinned_skill_ids or []),
                selected_shared_kb_ids=(
                    list(selected_shared_kb_ids)
                    if selected_shared_kb_ids is not None
                    else None
                ),
                include_private_kb=bool(include_private_kb),
                llm_override=dict(llm_override) if isinstance(llm_override, dict) and llm_override else None,
                resume_checkpoint=deepcopy(resume_checkpoint) if isinstance(resume_checkpoint, dict) else None,
            )
            run._state_store = store
            self.runs[run_id] = run
            run.conversation_key = self._run_key(bot_id, user_id, issuer, tenant_id)
            run._scoped_conversation_key = True
            self.active_bot_runs[run.conversation_key] = run_id

        if old_run_to_stop is not None:
            old_run_to_stop.request_stop()
        elif store is not None:
            with suppress(Exception):
                remote_prev = store.get_active_run_row(
                    run.conversation_key,
                    issuer=str(issuer or ""),
                    tenant_id=str(tenant_id or ""),
                )
                if remote_prev is not None and remote_prev["run_id"] != run.run_id:
                    store.enqueue_command(
                        run_id=remote_prev["run_id"],
                        bot_id=bot_id,
                        issuer=remote_prev["issuer"],
                        tenant_id=remote_prev["tenant_id"],
                        user_id=remote_prev["user_id"],
                        command_type="stop",
                    )

        if store is not None:
            with suppress(Exception):
                init_snap = run.to_dict()
                init_snap["snapshot_seq"] = 0
                store.register_run(
                    run_id=run.run_id,
                    bot_id=run.bot_id,
                    run_key=run.conversation_key,
                    issuer=run.issuer,
                    tenant_id=run.tenant_id,
                    user_id=run.user_id,
                    worker_id=self.worker_id,
                    user_message=run.user_message,
                    snapshot=init_snap,
                    start_time=run.start_time,
                )

        worker = threading.Thread(
            target=self._execute_run_worker,
            args=(run, engine, bot_manager),
            daemon=True,
            name=f"Worker-{run_id}"
        )
        worker.start()
        return run

    def resume_durable_approval(
        self,
        record: Dict[str, Any],
        engine,
        bot_manager,
        *,
        user_id: str = "local",
        is_admin: bool = True,
        is_operator: bool = True,
        issuer: str = "",
        tenant_id: str = "",
        cloud_client_factory=None,
    ) -> AgentRun:
        """Deterministically execute an approved action and resume the assistant asynchronously."""
        bot_id = str(record["bot_id"])
        summary_label = str(record.get("api_id") or record.get("api_path") or "云接口")
        prompt_summary = f"已批准挂起操作 {summary_label}（{record['approval_id']}），正在自动执行并续跑。"
        self._bot_manager = bot_manager
        guard = (
            bot_manager._history_storage_lock(bot_id, user_id)
            if hasattr(bot_manager, "_history_storage_lock")
            else nullcontext()
        )
        old_run_to_stop: Optional[AgentRun] = None
        raw_db_path = getattr(getattr(bot_manager, "metadata_store", None), "path", None)
        db_path = raw_db_path if isinstance(raw_db_path, str) and raw_db_path.strip() else self._db_path
        store = self._state_store(db_path)
        with guard, self._lock:
            self._evict_stale_runs_unlocked()
            old_run_id = self.active_bot_runs.get(
                self._run_key(bot_id, user_id, issuer, tenant_id)
            )
            if old_run_id and old_run_id in self.runs:
                old_run = self.runs[old_run_id]
                if old_run.status == "running":
                    old_run_to_stop = old_run

            run_id = f"run_{bot_id}_{uuid.uuid4().hex}"
            run = AgentRun(
                run_id,
                bot_id,
                prompt_summary,
                skip_user_append=True,
                user_id=user_id,
                is_admin=is_admin,
                is_operator=is_operator,
                issuer=issuer,
                tenant_id=tenant_id,
                db_path=db_path,
                original_prompt=str(record.get("original_prompt") or ""),
            )
            run._state_store = store
            self.runs[run_id] = run
            run.conversation_key = self._run_key(bot_id, user_id, issuer, tenant_id)
            run._scoped_conversation_key = True
            self.active_bot_runs[run.conversation_key] = run_id

        if old_run_to_stop is not None:
            old_run_to_stop.request_stop()
        elif store is not None:
            with suppress(Exception):
                remote_prev = store.get_active_run_row(
                    run.conversation_key,
                    issuer=str(issuer or ""),
                    tenant_id=str(tenant_id or ""),
                )
                if remote_prev is not None and remote_prev["run_id"] != run.run_id:
                    store.enqueue_command(
                        run_id=remote_prev["run_id"],
                        bot_id=bot_id,
                        issuer=remote_prev["issuer"],
                        tenant_id=remote_prev["tenant_id"],
                        user_id=remote_prev["user_id"],
                        command_type="stop",
                    )

        if store is not None:
            with suppress(Exception):
                init_snap = run.to_dict()
                init_snap["snapshot_seq"] = 0
                store.register_run(
                    run_id=run.run_id,
                    bot_id=run.bot_id,
                    run_key=run.conversation_key,
                    issuer=run.issuer,
                    tenant_id=run.tenant_id,
                    user_id=run.user_id,
                    worker_id=self.worker_id,
                    user_message=run.user_message,
                    snapshot=init_snap,
                    start_time=run.start_time,
                )

        worker = threading.Thread(
            target=self._execute_resumed_approval_worker,
            args=(run, engine, bot_manager, dict(record), cloud_client_factory),
            daemon=True,
            name=f"ResumeWorker-{run_id}",
        )
        worker.start()
        return run

    def _execute_resumed_approval_worker(
        self,
        run: AgentRun,
        engine,
        bot_manager,
        record: Dict[str, Any],
        cloud_client_factory=None,
    ):
        """Run deterministic approved cloud call first, then wake engine to continue."""
        execute_resumed_approval_worker(
            self, run, engine, bot_manager, record, cloud_client_factory=cloud_client_factory
        )

    def _execute_run_worker(self, run: AgentRun, engine, bot_manager):
        """后台独立工作线程：执行 agent_engine 并持续分发事件"""
        execute_run_worker(self, run, engine, bot_manager)


# 单例实例
agent_run_manager = AgentRunManager()
