"""Rate-limit (AUTO_AT) auto-resume scheduler for safe step checkpoints.

When a run stops at a side-effect-safe boundary due to a transient rate limit or
overload (429/529), ``StepCheckpointStore`` marks it ``AUTO_AT`` with a
``retry_after`` delay. This scheduler arms a bounded in-process timer and also
provides a periodic DB sweep worker so due checkpoints survive process restarts
and are claimed atomically via CAS before resuming.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import anyio

from .checkpoint_store import (
    MAX_AUTO_RESUME_ATTEMPTS,
    ResumeAction,
    StepCheckpointStore,
    UncertainExecutionError,
    repair_checkpoint_state_for_resume,
)

logger = logging.getLogger("tim.agent.auto_resume")

_SCHEDULED_ACTIONS = frozenset({ResumeAction.AUTO_AT, ResumeAction.REPAIR_THEN_CONTINUE})
_BOOT_ALLOWED_ACTIONS = frozenset(
    {ResumeAction.AUTO_ON_BOOT, ResumeAction.AUTO_AT, ResumeAction.REPAIR_THEN_CONTINUE}
)
_ACTIVE_HEARTBEAT_STALE_SECONDS = 120.0
_FALLBACK_PROMPTS = {
    ResumeAction.AUTO_AT: "继续完成上次因限流中断的任务",
    ResumeAction.REPAIR_THEN_CONTINUE: "继续完成上次因上下文超限或异常修复后的任务",
    ResumeAction.AUTO_ON_BOOT: "继续完成上次因服务重启中断的任务",
}


class AutoResumeScheduler:
    """In-process timer manager + CAS sweep executor for ``AUTO_AT`` checkpoints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timers: dict[str, tuple[str, threading.Timer]] = {}

    def pending_count(self) -> int:
        with self._lock:
            return len(self._timers)

    def cancel(self, checkpoint_id: str) -> bool:
        with self._lock:
            entry = self._timers.pop(str(checkpoint_id or ""), None)
        if entry is None:
            return False
        _, timer = entry
        timer.cancel()
        return True

    def cancel_for_bot(self, bot_id: str) -> int:
        target = str(bot_id or "")
        to_cancel: list[threading.Timer] = []
        with self._lock:
            for ckpt_id, (bid, timer) in list(self._timers.items()):
                if bid == target:
                    self._timers.pop(ckpt_id, None)
                    to_cancel.append(timer)
        for timer in to_cancel:
            timer.cancel()
        return len(to_cancel)

    def schedule_for_checkpoint(
        self,
        db_path: str,
        checkpoint: Mapping[str, Any],
        *,
        bot_manager: Any,
        engine: Any,
        run_manager: Any,
    ) -> bool:
        action = str(checkpoint.get("resume_action") or "") if checkpoint else ""
        if (
            not db_path
            or not checkpoint
            or not bool(checkpoint.get("side_effect_safe"))
            or str(checkpoint.get("status") or "") != "active"
            or action not in _SCHEDULED_ACTIONS
        ):
            return False

        checkpoint_id = str(checkpoint.get("checkpoint_id") or "").strip()
        bot_id = str(checkpoint.get("bot_id") or "").strip()
        expected_version = int(checkpoint.get("version") or 1)
        if not checkpoint_id or not bot_id:
            return False

        retry_after = float(checkpoint.get("retry_after") or 0.0)
        updated_at = float(checkpoint.get("updated_at") or time.time())
        if retry_after > 0:
            delay = max(0.05, min(300.0, (updated_at + retry_after) - time.time()))
        elif action == ResumeAction.REPAIR_THEN_CONTINUE:
            delay = 1.0
        else:
            delay = 0.05

        def _fire() -> None:
            with self._lock:
                self._timers.pop(checkpoint_id, None)
            try:
                self._execute_auto_resume(
                    db_path,
                    checkpoint_id,
                    expected_version,
                    bot_manager=bot_manager,
                    engine=engine,
                    run_manager=run_manager,
                    allowed_actions=_SCHEDULED_ACTIONS,
                )
            except Exception as exc:
                logger.warning("Auto-resume failed for checkpoint %s: %s", checkpoint_id, exc)

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        timer.name = f"AutoResume-{checkpoint_id}"
        with self._lock:
            prev = self._timers.pop(checkpoint_id, None)
            self._timers[checkpoint_id] = (bot_id, timer)
        if prev is not None:
            prev[1].cancel()
        timer.start()
        return True

    def _execute_auto_resume(
        self,
        db_path: str,
        checkpoint_id: str,
        expected_version: int,
        *,
        bot_manager: Any,
        engine: Any,
        run_manager: Any,
        allowed_actions: frozenset[str] | None = None,
    ) -> bool:
        store = StepCheckpointStore(db_path)
        ckpt = store.get_by_id(checkpoint_id)
        if ckpt is None or ckpt.get("status") != "active" or not ckpt.get("side_effect_safe"):
            return False
        effective_allowed = allowed_actions if allowed_actions is not None else _SCHEDULED_ACTIONS
        resume_action = str(ckpt.get("resume_action") or "")
        if resume_action not in effective_allowed:
            return False

        bot_id = str(ckpt.get("bot_id") or "")
        owner_subject = str(ckpt.get("owner_subject") or "local")
        issuer = str(ckpt.get("issuer") or "")
        tenant_id = str(ckpt.get("tenant_id") or "")
        run_id = str(ckpt.get("run_id") or "")

        prior_attempts = int((ckpt.get("state") or {}).get("auto_resume_attempts") or 0)
        if prior_attempts >= MAX_AUTO_RESUME_ATTEMPTS:
            store.annotate_failure_route(
                run_id,
                resume_action=ResumeAction.HANDOFF,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            logger.warning(
                "Auto-resume cap (%s) reached for checkpoint %s (run %s); downgraded to HANDOFF.",
                MAX_AUTO_RESUME_ATTEMPTS,
                checkpoint_id,
                run_id,
            )
            return False

        if run_manager.get_active_run(bot_id, owner_subject, issuer, tenant_id) is not None:
            return False

        if resume_action == ResumeAction.AUTO_ON_BOOT and run_id:
            with suppress(Exception):
                from .run_state_store import AgentRunStateStore

                row = AgentRunStateStore(db_path).get_run_row(run_id)
                if (
                    isinstance(row, Mapping)
                    and str(row.get("status") or "") == "running"
                    and (time.time() - float(row.get("heartbeat_at") or 0.0))
                    < _ACTIVE_HEARTBEAT_STALE_SECONDS
                ):
                    return False

        try:
            claimed = store.claim_for_resume(checkpoint_id, expected_version)
        except UncertainExecutionError:
            return False
        if claimed is None:
            return False

        raw_state = claimed.get("state") if isinstance(claimed.get("state"), Mapping) else {}
        if resume_action == ResumeAction.REPAIR_THEN_CONTINUE:
            claimed["state"] = repair_checkpoint_state_for_resume(raw_state)
        else:
            next_state = dict(raw_state)
            next_state["auto_resume_attempts"] = prior_attempts + 1
            claimed["state"] = next_state

        fallback_prompt = _FALLBACK_PROMPTS.get(resume_action, "继续完成上次中断的任务")

        guard = (
            bot_manager._history_storage_lock(bot_id, owner_subject)
            if hasattr(bot_manager, "_history_storage_lock")
            else None
        )

        def _launch() -> None:
            last_user = (
                bot_manager.get_last_user_message(bot_id, user_id=owner_subject)
                if hasattr(bot_manager, "get_last_user_message")
                else None
            )
            resume_task = (
                str((claimed.get("state") or {}).get("task") or "").strip()
                or str((last_user or {}).get("content") or "").strip()
                or fallback_prompt
            )
            if hasattr(bot_manager, "get_history") and hasattr(bot_manager, "pop_last_assistant_message"):
                recent = bot_manager.get_history(bot_id, limit=1, user_id=owner_subject)
                if recent:
                    tail = recent[-1]
                    tail_meta = tail.get("metadata") if isinstance(tail.get("metadata"), dict) else {}
                    if (
                        tail.get("role") == "assistant"
                        and str(tail_meta.get("run_id") or "") == run_id
                        and (tail_meta.get("interrupted") or tail_meta.get("error"))
                    ):
                        bot_manager.pop_last_assistant_message(bot_id, user_id=owner_subject)

            run_manager.start_run(
                bot_id=bot_id,
                user_message=resume_task,
                engine=engine,
                bot_manager=bot_manager,
                skip_user_append=True,
                user_id=owner_subject,
                is_admin=False,
                is_operator=True,
                issuer=issuer,
                tenant_id=tenant_id,
                resume_checkpoint=claimed,
            )

        if guard is not None:
            with guard:
                _launch()
        else:
            _launch()
        logger.info(
            "Auto-resumed checkpoint %s (%s) for bot %s (run %s, attempt %s)",
            checkpoint_id,
            resume_action,
            bot_id,
            run_id,
            prior_attempts + 1,
        )
        return True

    def sweep_due_checkpoints(
        self,
        db_path: str,
        *,
        bot_manager: Any,
        engine: Any,
        run_manager: Any,
        now: float | None = None,
        limit: int = 20,
    ) -> int:
        if not db_path:
            return 0
        due_rows = StepCheckpointStore(db_path).list_due_auto_resume_checkpoints(
            now=now,
            include_boot=False,
            limit=limit,
        )
        resumed = 0
        for row in due_rows:
            with suppress(Exception):
                ok = self._execute_auto_resume(
                    db_path,
                    str(row["checkpoint_id"]),
                    int(row["version"]),
                    bot_manager=bot_manager,
                    engine=engine,
                    run_manager=run_manager,
                    allowed_actions=_SCHEDULED_ACTIONS,
                )
                if ok:
                    resumed += 1
        return resumed

    def sweep_boot_checkpoints(
        self,
        db_path: str,
        *,
        bot_manager: Any,
        engine: Any,
        run_manager: Any,
        now: float | None = None,
        max_age_seconds: float = 3600.0,
        limit: int = 20,
    ) -> int:
        """Resume recent safe ``AUTO_ON_BOOT`` (plus due scheduled) checkpoints on startup."""
        if not db_path:
            return 0
        due_rows = StepCheckpointStore(db_path).list_due_auto_resume_checkpoints(
            now=now,
            include_boot=True,
            boot_max_age_seconds=max_age_seconds,
            limit=limit,
        )
        resumed = 0
        for row in due_rows:
            with suppress(Exception):
                ok = self._execute_auto_resume(
                    db_path,
                    str(row["checkpoint_id"]),
                    int(row["version"]),
                    bot_manager=bot_manager,
                    engine=engine,
                    run_manager=run_manager,
                    allowed_actions=_BOOT_ALLOWED_ACTIONS,
                )
                if ok:
                    resumed += 1
        return resumed


auto_resume_scheduler = AutoResumeScheduler()


async def auto_resume_worker(
    db_path: str | None = None,
    *,
    poll_interval_seconds: float = 15.0,
) -> None:
    """Background worker resuming boot checkpoints once and sweeping due checkpoints periodically."""
    interval = max(2.0, float(poll_interval_seconds or 15.0))
    if os.getenv("NOVA_STUDIO_AUTO_RESUME_ON_BOOT_ENABLED", "true").lower() == "true":
        try:
            from .bot_manager import bot_manager
            from .engine import agent_engine
            from .run_manager import agent_run_manager

            effective_db = db_path or getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            if effective_db:
                await anyio.to_thread.run_sync(
                    lambda: auto_resume_scheduler.sweep_boot_checkpoints(
                        effective_db,
                        bot_manager=bot_manager,
                        engine=agent_engine,
                        run_manager=agent_run_manager,
                    )
                )
        except anyio.get_cancelled_exc_class():
            raise
        except Exception as exc:
            logger.warning("Auto-resume boot sweep failed: %s", exc)
    while True:
        try:
            from .bot_manager import bot_manager
            from .engine import agent_engine
            from .run_manager import agent_run_manager

            effective_db = db_path or getattr(getattr(bot_manager, "metadata_store", None), "path", None)
            if effective_db:
                await anyio.to_thread.run_sync(
                    lambda: auto_resume_scheduler.sweep_due_checkpoints(
                        effective_db,
                        bot_manager=bot_manager,
                        engine=agent_engine,
                        run_manager=agent_run_manager,
                    )
                )
        except anyio.get_cancelled_exc_class():
            raise
        except Exception as exc:
            logger.warning("Auto-resume sweep tick failed: %s", exc)
        await anyio.sleep(interval)


__all__ = [
    "AutoResumeScheduler",
    "auto_resume_scheduler",
    "auto_resume_worker",
]
