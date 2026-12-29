"""Delegated subtask runner extracted from ``core/agent/engine.py``.

Resolves monkeypatchable engine-level symbols through ``core.agent.engine`` at
call time so tests patching ``core.agent.engine.NativeToolCallingAgent`` or
``core.agent.engine.load_delegation_limits`` continue to work identically.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from contextlib import nullcontext, suppress
from typing import Any

from ..runtime_context import (
    is_read_only_mode,
    read_only_mode_scope,
    runtime_agent_invocation,
    runtime_auth_scope,
    runtime_capability_cancelled,
    runtime_delegation_id,
    runtime_is_admin,
    runtime_root_bot_id,
    runtime_user_id,
    untrusted_web_taint_scope,
)
from .capabilities import (
    CapabilityContext,
    CapabilitySession,
    bot_allowed_services,
    is_lightweight_scope,
    load_capability_snapshot,
)
from .constants import (
    AUTHORIZED_IMPORTS,
    DEFAULT_MAX_PRINT_OUTPUTS_LENGTH,
    DEFAULT_SUBTASK_MAX_STEPS,
)


def execute_subtask_batch(
    engine: Any,
    caller_bot_id: str,
    tasks: list[dict[str, Any]],
    *,
    call_chain: list[str] | None = None,
    approval_requester: Any | None = None,
    orchestration_recorder: Any | None = None,
    capability_snapshot: Any = None,
    max_concurrency: int = 4,
    require_batch_approval: bool = False,
) -> list[dict[str, Any]]:
    """Run independent delegated subtasks concurrently with shared PrefixCacheGate."""
    from .collab import PrefixCacheGate, run_delegation_batch

    gate = PrefixCacheGate()

    def _dispatch(idx: int, item: dict[str, Any], shared_gate: PrefixCacheGate) -> dict[str, Any]:
        target_id = str(item.get("target_bot_id") or "").strip()
        task_text = str(item.get("task") or "").strip()
        schema = item.get("output_schema") if isinstance(item.get("output_schema"), dict) else None
        use_gate = item.get("use_prefix_gate", True)
        budget = int(item.get("token_budget") or 0)
        extra_kwargs: dict[str, Any] = {}
        if budget > 0:
            extra_kwargs["token_budget"] = budget
        meta = engine.execute_subtask(
            caller_bot_id=caller_bot_id,
            target_bot_id=target_id,
            task=task_text,
            call_chain=call_chain,
            approval_requester=approval_requester,
            orchestration_recorder=orchestration_recorder,
            capability_snapshot=capability_snapshot,
            isolated_session=True,
            output_schema=schema,
            prefix_gate=shared_gate if use_gate else None,
            return_meta=True,
            **extra_kwargs,
        )
        if isinstance(meta, dict):
            return {
                "index": idx,
                "target_bot_id": target_id,
                "agent_name": str(item.get("agent_name") or target_id),
                "status": "success",
                **meta,
            }
        return {
            "index": idx,
            "target_bot_id": target_id,
            "agent_name": str(item.get("agent_name") or target_id),
            "status": "success",
            "result": str(meta),
        }

    return run_delegation_batch(
        tasks,
        _dispatch,
        max_concurrency=max_concurrency,
        prefix_gate=gate,
        approval_requester=approval_requester,
        require_batch_approval=require_batch_approval,
    )


def followup_delegation(
    engine: Any,
    caller_bot_id: str,
    delegation_id: str,
    message: str,
    *,
    call_chain: list[str] | None = None,
    approval_requester: Any | None = None,
    orchestration_recorder: Any | None = None,
    capability_snapshot: Any = None,
    output_schema: dict[str, Any] | None = None,
    return_meta: bool = True,
) -> Any:
    """Continue a previously completed isolated delegation session."""
    from .collab import DelegationSessionStore

    db_path = getattr(getattr(engine.manager, "metadata_store", None), "path", None)
    if not db_path:
        raise RuntimeError("未配置持久化存储，无法续聊委派会话")
    active_scope = runtime_auth_scope.get()
    current_user_id = runtime_user_id.get()
    session_store = DelegationSessionStore(db_path)
    session = session_store.load_session(
        delegation_id,
        issuer=active_scope.issuer,
        tenant_id=active_scope.tenant_id,
        owner_subject=current_user_id,
    )
    if session is None:
        raise PermissionError(f"未找到可续聊的委派会话: {delegation_id}")
    target_bot_id = str(session["target_bot_id"])
    return engine.execute_subtask(
        caller_bot_id=caller_bot_id,
        target_bot_id=target_bot_id,
        task=message,
        call_chain=call_chain,
        approval_requester=approval_requester,
        orchestration_recorder=orchestration_recorder,
        capability_snapshot=capability_snapshot,
        isolated_session=True,
        delegation_session_id=delegation_id,
        prior_messages=list(session.get("messages") or []),
        output_schema=output_schema or session.get("output_schema"),
        return_meta=return_meta,
    )


def _narrow_ephemeral_service_scope(caller_scope: str, requested_scope: str | None) -> str:
    """Ensure an ephemeral subagent can never escalate service scope beyond its caller."""
    caller = str(caller_scope or "none").strip().lower() or "none"
    req = str(requested_scope or "").strip().lower()
    if caller == "none":
        return "none"
    if not req:
        return caller
    if req == "none":
        return "none"
    if caller == "all":
        return req
    return caller if req == caller else "none"


def _build_ephemeral_bot(caller_bot: Any, spec: Mapping[str, Any]) -> tuple[Any, bool, int]:
    """Construct an in-memory ephemeral BotConfig strictly bounded by caller permissions."""
    from .models import BotConfig

    role_name = str(spec.get("role_name") or spec.get("name") or "临时子助手").strip()[:80] or "临时子助手"
    instructions = str(spec.get("instructions") or spec.get("system_prompt") or "").strip()[:8000]
    read_only = bool(spec.get("read_only", True))
    raw_max_steps = spec.get("max_steps")
    try:
        parsed_steps = int(raw_max_steps) if raw_max_steps is not None else DEFAULT_SUBTASK_MAX_STEPS
    except (TypeError, ValueError):
        parsed_steps = DEFAULT_SUBTASK_MAX_STEPS
    max_steps = max(1, min(DEFAULT_SUBTASK_MAX_STEPS, parsed_steps))
    scope = _narrow_ephemeral_service_scope(
        getattr(caller_bot, "service_scope", "none"),
        spec.get("service_scope"),
    )
    bot_cfg = BotConfig(
        id=f"ephemeral_{uuid.uuid4().hex[:10]}",
        name=role_name,
        description=f"临时派生子角色：{role_name}",
        base_prompt=instructions or f"你是临时派生的专业子助手「{role_name}」，请专注、严谨地完成当前委派任务。",
        owner_id=str(getattr(caller_bot, "owner_id", "local") or "local"),
        issuer=str(getattr(caller_bot, "issuer", "") or ""),
        tenant_id=str(getattr(caller_bot, "tenant_id", "") or ""),
        visibility=str(getattr(caller_bot, "visibility", "private") or "private"),
        service_scope=scope,
        llm_provider=getattr(caller_bot, "llm_provider", None),
        llm_model=getattr(caller_bot, "llm_model", None),
        can_create_bots=False,
        readonly_definition=True,
    )
    return bot_cfg, read_only, max_steps


def execute_subtask(
    engine: Any,
    caller_bot_id: str,
    target_bot_id: str,
    task: str,
    call_chain: list[str] | None = None,
    approval_requester: Any | None = None,
    orchestration_recorder: Any | None = None,
    capability_snapshot: Any = None,
    resources: Any = None,
    *,
    isolated_session: bool = False,
    delegation_session_id: str | None = None,
    prior_messages: list[dict[str, Any]] | None = None,
    output_schema: dict[str, Any] | None = None,
    prefix_gate: Any | None = None,
    token_budget: int = 0,
    ephemeral_spec: Mapping[str, Any] | None = None,
    steer_drainer: Any | None = None,
    return_meta: bool = False,
) -> Any:
    """为协同调度执行子任务 (同步返回目标智能体的最终输出或结构化元信息)。"""
    from . import engine as _engine_mod

    if resources is not None:
        resources.enter_context(untrusted_web_taint_scope(inherit=True))
    limits = _engine_mod.load_delegation_limits()
    chain = tuple(call_chain or (caller_bot_id,))
    parent_invocation = runtime_agent_invocation.get()
    root_run_id = parent_invocation[0] if parent_invocation else f"delegate_{uuid.uuid4().hex}"
    parent_delegation_id = runtime_delegation_id.get() or ""
    active_scope = runtime_auth_scope.get()
    current_user_id = runtime_user_id.get()
    db_path = getattr(getattr(engine.manager, "metadata_store", None), "path", None)
    delegation_store = _engine_mod.DelegationStore(db_path) if db_path else None

    if len(chain) > limits.max_depth or target_bot_id in chain:
        if delegation_store is not None:
            refusal = delegation_store.admit_delegation(
                root_run_id=root_run_id,
                parent_delegation_id=parent_delegation_id,
                caller_bot_id=caller_bot_id,
                target_bot_id=target_bot_id,
                chain=chain,
                task=task,
                issuer=active_scope.issuer,
                tenant_id=active_scope.tenant_id,
                owner_subject=current_user_id,
                limits=limits,
            )
            return refusal.message
        if target_bot_id in chain:
            return f"⚠️ 检测到循环协同调用（{' -> '.join(chain)} -> {target_bot_id}），已自动阻断以避免死锁。"
        return f"⚠️ 检测到协同调用深度超过安全限制（{' -> '.join(chain)}），已自动阻断以避免级联递归。"

    sanitized_task = "".join(
        ch for ch in str(task or "") if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127)
    ).strip()
    if len(sanitized_task) > 16000:
        sanitized_task = sanitized_task[:16000] + "\n…[已截断超长委派文本]"
    task = sanitized_task or "请协助处理当前协同子任务。"

    caller_bot = engine.manager.get_bot(caller_bot_id)
    if (
        not caller_bot
        or not engine.manager.bot_scope_matches(
            caller_bot,
            issuer=active_scope.issuer,
            tenant_id=active_scope.tenant_id,
        )
        or not (
            runtime_is_admin.get()
            or caller_bot.visibility == "public"
            or caller_bot.owner_id == current_user_id
        )
    ):
        raise PermissionError("当前智能体不属于当前认证范围或无权发起协同")

    is_ephemeral = ephemeral_spec is not None
    ephemeral_read_only = False
    ephemeral_max_steps = DEFAULT_SUBTASK_MAX_STEPS
    if is_ephemeral:
        target_bot, ephemeral_read_only, ephemeral_max_steps = _build_ephemeral_bot(
            caller_bot, ephemeral_spec  # type: ignore[arg-type]
        )
        target_bot_id = target_bot.id
        capability_bot_id = caller_bot_id
        if resources is not None and (ephemeral_read_only or is_read_only_mode()):
            resources.enter_context(read_only_mode_scope(True))
    else:
        target_bot = engine.manager.get_bot(target_bot_id)
        if not target_bot:
            raise ValueError(f"目标智能体 '{target_bot_id}' 不存在")
        if not engine.manager.bot_scope_matches(
            target_bot,
            issuer=active_scope.issuer,
            tenant_id=active_scope.tenant_id,
        ):
            raise PermissionError("目标智能体不属于当前认证范围")
        if not (
            runtime_is_admin.get()
            or target_bot.visibility == "public"
            or target_bot.owner_id == current_user_id
        ):
            raise PermissionError("无权委派到目标智能体")
        capability_bot_id = target_bot_id
    caller_name = caller_bot.name if caller_bot else caller_bot_id

    admission = (
        delegation_store.admit_delegation(
            root_run_id=root_run_id,
            parent_delegation_id=parent_delegation_id,
            caller_bot_id=caller_bot_id,
            target_bot_id=target_bot_id,
            chain=chain,
            task=task,
            issuer=active_scope.issuer,
            tenant_id=active_scope.tenant_id,
            owner_subject=current_user_id,
            limits=limits,
        )
        if delegation_store is not None
        else None
    )
    if admission is not None and not admission.admitted:
        return admission.message

    root_bot_token = runtime_root_bot_id.set(
        runtime_root_bot_id.get() or (parent_invocation[1] if parent_invocation else caller_bot_id)
    )
    invocation_token = runtime_agent_invocation.set((root_run_id, target_bot_id))
    delegation_token = (
        runtime_delegation_id.set(admission.delegation_id)
        if admission is not None
        else None
    )
    commit_guard = _engine_mod._active_commit_guard_var.get() or (lambda: nullcontext(True))
    use_isolated = bool(isolated_session or delegation_session_id or is_ephemeral)
    session_id = str(
        delegation_session_id
        or (admission.delegation_id if admission is not None else f"ds_{uuid.uuid4().hex[:12]}")
    )
    session_store = None
    if use_isolated and db_path:
        from .collab import DelegationSessionStore

        session_store = DelegationSessionStore(db_path)
    user_recorded = False
    agent: Any | None = None
    gate_route_key: str | None = None
    try:
        if not use_isolated:
            with engine.manager._history_storage_lock(target_bot_id), commit_guard() as can_commit:
                _engine_mod._model_streaming.check_model_cancellation()
                if not can_commit:
                    raise RuntimeError("协同任务已取消")
                engine.manager.append_history(
                    target_bot_id,
                    "user",
                    f"【来自智能体 @{caller_name} 的协同委派任务】: {task}",
                )
            user_recorded = True

        llm_cfg = engine.get_effective_llm_config(target_bot)
        is_gate_leader = False
        if prefix_gate is not None:
            gate_route_key = (
                f"{getattr(llm_cfg, 'provider', '')}:"
                f"{getattr(llm_cfg, 'model_name', '')}:"
                f"{getattr(llm_cfg, 'base_url', '')}:"
                f"{target_bot.id}"
            )
            if hasattr(prefix_gate, "acquire_role"):
                is_leader_acquire, _ev = prefix_gate.acquire_role(gate_route_key)
                if is_leader_acquire:
                    is_gate_leader = True
                elif not _ev.is_set():
                    deadline = time.monotonic() + 8.0
                    while not _ev.is_set():
                        _engine_mod._model_streaming.check_model_cancellation()
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        _ev.wait(timeout=min(0.05, rem))
            else:
                prefix_gate.wait_if_follower(gate_route_key)
        model = engine._invoke_create_model(
            llm_cfg,
            prompt_cache_key=f"nova:{target_bot.id}",
            cache_retention="short",
        )
        resources.callback(_engine_mod._close_model_client, model)
        if callable(getattr(model, "cancel", None)):
            resources.callback(model.cancel)
        if is_gate_leader and prefix_gate is not None and gate_route_key:
            _real_model = model
            _gate_ref = prefix_gate
            _route_ref = gate_route_key
            _warmed_once = {"done": False}

            def _signal_warmed() -> None:
                if not _warmed_once["done"]:
                    _warmed_once["done"] = True
                    with suppress(Exception):
                        _gate_ref.notify_warmed(_route_ref)

            class _WarmNotifyingModelProxy:
                def __getattr__(self, name: str) -> Any:
                    return getattr(_real_model, name)

                def generate_native_stream(self, *args: Any, **kwargs: Any):
                    for chunk in _real_model.generate_native_stream(*args, **kwargs):
                        _signal_warmed()
                        yield chunk
                    _signal_warmed()

                def generate_native(self, *args: Any, **kwargs: Any):
                    try:
                        return _real_model.generate_native(*args, **kwargs)
                    finally:
                        _signal_warmed()

                def generate_stream(self, *args: Any, **kwargs: Any):
                    for chunk in _real_model.generate_stream(*args, **kwargs):
                        _signal_warmed()
                        yield chunk
                    _signal_warmed()

                def generate(self, *args: Any, **kwargs: Any):
                    try:
                        return _real_model.generate(*args, **kwargs)
                    finally:
                        _signal_warmed()

                def __call__(self, *args: Any, **kwargs: Any):
                    try:
                        return _real_model(*args, **kwargs)
                    finally:
                        _signal_warmed()

            model = _WarmNotifyingModelProxy()
        new_chain = chain + (target_bot_id,)
        delegated_approval_requester = approval_requester
        if approval_requester:

            def delegated_approval_request(request: dict[str, Any]) -> Any:
                enriched = dict(request)
                enriched.update(
                    {
                        "caller_bot_id": caller_bot_id,
                        "caller_bot_name": caller_name,
                        "target_bot_id": target_bot_id,
                        "target_bot_name": target_bot.name,
                        "delegation_chain": list(new_chain),
                    }
                )
                return approval_requester(enriched)

            delegated_approval_requester = delegated_approval_request

        base_snapshot = capability_snapshot or load_capability_snapshot(engine.manager)
        snapshot = _engine_mod._scope_capability_snapshot_for_bot(base_snapshot, target_bot)
        snapshot.validate_scope(engine.manager)
        use_sandbox = not is_lightweight_scope(target_bot)
        sandbox_cfg = None
        eff_template = "analytics"
        code_timeout = _engine_mod._executor_runtime.DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS
        if use_sandbox:
            try:
                from .sandbox import effective_sandbox_config, resolve_bot_sandbox_template

                eff_template = resolve_bot_sandbox_template(target_bot, snapshot, kind="delegate")
                sandbox_cfg, sandbox_rt = effective_sandbox_config(
                    getattr(engine.manager, "settings_store", None),
                    template=eff_template,
                )
                code_timeout = sandbox_rt.code_timeout_seconds
            except Exception:
                sandbox_cfg = None
        executor = (
            _engine_mod._executor_runtime._create_code_executor(
                AUTHORIZED_IMPORTS,
                max_print_outputs_length=DEFAULT_MAX_PRINT_OUTPUTS_LENGTH,
                timeout_seconds=code_timeout,
                **({"config": sandbox_cfg} if sandbox_cfg is not None else {}),
            )
            if use_sandbox
            else None
        )
        if executor is not None:
            resources.callback(executor.close)
        child_terminators = _engine_mod._active_child_terminators_var.get()
        if child_terminators is not None:

            def terminate_subtask() -> None:
                try:
                    cancel_fn = getattr(model, "cancel", None)
                    if callable(cancel_fn):
                        cancel_fn()
                finally:
                    if executor is not None:
                        executor.terminate()

            with child_terminators[0]:
                if child_terminators[2].is_set():
                    terminate_subtask()
                    raise RuntimeError("协同任务已取消")
                child_terminators[1].append(terminate_subtask)

            def _detach_subtask_terminator() -> None:
                with child_terminators[0]:
                    with suppress(ValueError):
                        child_terminators[1].remove(terminate_subtask)

            resources.callback(_detach_subtask_terminator)
        delegated_tool_approval_requester = (
            executor.approval_requester(delegated_approval_requester)
            if executor is not None
            else delegated_approval_requester
        )
        delegated_tool_orchestration_recorder = (
            executor.orchestration_recorder(orchestration_recorder)
            if executor is not None
            else orchestration_recorder
        )

        capabilities = CapabilitySession(
            CapabilityContext(
                capability_bot_id,
                engine.manager,
                engine.tim_client,
                cloud_client=engine.cloud_client,
                engine=engine,
                call_chain=list(new_chain),
                approval_requester=delegated_tool_approval_requester,
                orchestration_recorder=delegated_tool_orchestration_recorder,
                kind="delegate",
                snapshot=snapshot,
                allowed_services=bot_allowed_services(target_bot),
                include_sandbox_exports=use_sandbox,
                sandbox_template=eff_template,
            ),
            tools_builder=_engine_mod.build_bot_tools,
        )
        resources.callback(capabilities.close)
        tools = capabilities.tools
        system_prompt = (
            engine.assemble_system_prompt(target_bot, capability_snapshot=snapshot, kind="delegate")
            + "\n\n"
            + capabilities.prompt_description()
        )

        task_prompt = (
            f"【协同调度任务】:\n"
            f"你正作为专业智能体接受来自智能体 @{caller_name} 的协同任务委托。\n"
            f"需求内容: {task}\n"
            f"请充分发挥你的专业定位与专属工具，高效完成该需求并给出结构化结论与关键数据。"
        )

        allocated_steps = admission.allocated_steps if admission is not None else DEFAULT_SUBTASK_MAX_STEPS
        effective_max_steps = min(allocated_steps, ephemeral_max_steps) if is_ephemeral else allocated_steps
        agent_ctor_kwargs: dict[str, Any] = {
            "tools": tools,
            "model": model,
            "instructions": system_prompt,
            "additional_authorized_imports": AUTHORIZED_IMPORTS if use_sandbox else [],
            "max_print_outputs_length": DEFAULT_MAX_PRINT_OUTPUTS_LENGTH,
            "max_steps": effective_max_steps,
            "executor": executor,
            "spill_dir": getattr(getattr(getattr(capabilities, "context", None), "files", None), "work_dir", None),
        }
        if int(token_budget or 0) > 0:
            import inspect as _inspect

            try:
                _sig = _inspect.signature(_engine_mod.NativeToolCallingAgent)
                if "max_total_tokens" in _sig.parameters or any(
                    p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                ):
                    agent_ctor_kwargs["max_total_tokens"] = int(token_budget)
            except (TypeError, ValueError):
                pass
        if callable(steer_drainer):
            import inspect as _inspect

            try:
                _sig = _inspect.signature(_engine_mod.NativeToolCallingAgent)
                if "steer_drainer" in _sig.parameters or any(
                    p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                ):
                    agent_ctor_kwargs["steer_drainer"] = steer_drainer
            except (TypeError, ValueError):
                pass
        if isinstance(db_path, str) and db_path.strip():
            try:
                import inspect as _inspect
                from .permission_policy import (
                    PermissionAlwaysAllowStore,
                    PermissionRulesetHook,
                    load_permission_policy,
                )

                perm_ruleset, perm_default_effect = load_permission_policy(
                    db_path,
                    issuer=active_scope.issuer,
                    tenant_id=active_scope.tenant_id,
                )
                if perm_ruleset.rules or perm_default_effect != "allow":
                    always_store = PermissionAlwaysAllowStore(db_path)
                    fallback_ruleset = always_store.load_fallback_ruleset(
                        issuer=active_scope.issuer,
                        tenant_id=active_scope.tenant_id,
                        owner_subject=current_user_id,
                        bot_id=target_bot_id,
                    )

                    def _persist_child_always_allow(rule: Any) -> None:
                        always_store.grant(
                            rule.action,
                            rule.resource,
                            issuer=active_scope.issuer,
                            tenant_id=active_scope.tenant_id,
                            owner_subject=current_user_id,
                            bot_id=target_bot_id,
                            reason=rule.reason or "持久始终允许",
                            created_by=current_user_id,
                        )

                    _sig = _inspect.signature(_engine_mod.NativeToolCallingAgent)
                    if "hooks" in _sig.parameters or any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                    ):
                        agent_ctor_kwargs["hooks"] = [
                            PermissionRulesetHook(
                                ruleset=perm_ruleset,
                                fallback_ruleset=fallback_ruleset,
                                default_effect=perm_default_effect,
                                approval_requester=delegated_tool_approval_requester,
                                on_always_allow=_persist_child_always_allow,
                            )
                        ]
            except Exception as perm_exc:
                logger.debug("Subtask PermissionRulesetHook load skipped: %s", perm_exc)
        agent = _engine_mod.NativeToolCallingAgent(**agent_ctor_kwargs)

        if executor is not None:
            _engine_mod._executor_runtime._install_sandbox_scope(agent, capabilities.scope)
            from .tool_coding import _BaseSandboxCodingTool
            from .tool_runtime import _register_tool_deps
            from .tool_workspace import SandboxShellTool

            for _t in tools:
                if isinstance(_t, (SandboxShellTool, _BaseSandboxCodingTool)):
                    _register_tool_deps(
                        _t,
                        executor_getter=lambda _ag=agent: getattr(_ag, "python_executor", None),
                    )

        if prior_messages and hasattr(agent, "memory") and hasattr(agent.memory, "steps"):
            from types import SimpleNamespace as _SNS

            agent.memory.steps.append(
                _SNS(background_summary="", messages=list(prior_messages))
            )

        if prior_messages:
            resp = agent.run(task_prompt, reset=False)
        else:
            resp = agent.run(task_prompt)
        final_answer = str(resp) if resp is not None else "任务已处理。"
        cleaned_ans, _ = _engine_mod._response_formatting.clean_final_answer(final_answer)

        parsed_output: Any = None
        schema_valid: bool | None = None
        schema_retried = False
        schema_errors: tuple[str, ...] = ()
        if output_schema and isinstance(output_schema, dict):
            from .collab import run_with_schema_retry

            def _retry_schema(err_prompt: str) -> str:
                try:
                    return str(agent.run(err_prompt, reset=False) or "")
                except TypeError:
                    return str(agent.run(err_prompt) or "")

            cleaned_ans, parsed_output, schema_retried, schema_errors = run_with_schema_retry(
                cleaned_ans,
                output_schema,
                _retry_schema,
            )
            schema_valid = not schema_errors

        if use_isolated:
            with commit_guard() as can_commit:
                _engine_mod._model_streaming.check_model_cancellation()
                if not can_commit:
                    raise RuntimeError("协同任务已取消")
                if session_store is not None:
                    session_store.append_turn(
                        delegation_id=session_id,
                        root_run_id=root_run_id,
                        caller_bot_id=caller_bot_id,
                        target_bot_id=target_bot_id,
                        user_message=task,
                        assistant_message=cleaned_ans or "协同任务已执行完毕。",
                        issuer=active_scope.issuer,
                        tenant_id=active_scope.tenant_id,
                        owner_subject=current_user_id,
                        output_schema=output_schema,
                    )
        else:
            with engine.manager._history_storage_lock(target_bot_id), commit_guard() as can_commit:
                _engine_mod._model_streaming.check_model_cancellation()
                if not can_commit:
                    raise RuntimeError("协同任务已取消")
                engine.manager.append_history(
                    target_bot_id,
                    "assistant",
                    cleaned_ans or "协同任务已执行完毕。",
                    metadata={
                        "delegated_by": caller_bot_id,
                        "attachments": capabilities.files,
                        "artifacts": capabilities.files,
                    },
                )

        if delegation_store is not None and admission is not None:
            steps_used = max(1, int(getattr(agent, "_current_step_number", 0) or 1))
            delegation_store.settle_delegation(
                admission.delegation_id,
                status="completed",
                outcome="done",
                steps_used=steps_used,
                result_preview=cleaned_ans or "协同任务已完成。",
            )

        result_text = cleaned_ans or "协同任务已完成。"
        if return_meta:
            raw_stop = str(getattr(agent, "last_stop_reason", "") or "")
            stop_map = {
                "repeated_action": "loop_capped",
                "token_budget_exceeded": "budget_exceeded",
                "max_steps_reached": "max_steps_reached",
            }
            child_status = stop_map.get(raw_stop, "completed")
            usage_in = 0
            usage_cached = 0
            usage_out = 0
            monitor = getattr(agent, "monitor", None)
            if monitor is not None and callable(getattr(monitor, "get_total_token_counts", None)):
                with suppress(Exception):
                    counts = monitor.get_total_token_counts()
                    usage_in = int(getattr(counts, "input_tokens", 0) or 0)
                    usage_cached = int(getattr(counts, "cached_input_tokens", 0) or 0)
                    usage_out = int(getattr(counts, "output_tokens", 0) or 0)
            if (usage_in + usage_out) > 0:
                with suppress(Exception):
                    raw_usage_db = getattr(getattr(engine.manager, "metadata_store", None), "path", None)
                    if isinstance(raw_usage_db, str) and raw_usage_db.strip():
                        from .tenant_governance import record_tenant_token_usage

                        usage_scope = runtime_auth_scope.get()
                        record_tenant_token_usage(
                            db_path=raw_usage_db,
                            issuer=usage_scope.issuer,
                            tenant_id=usage_scope.tenant_id,
                            owner_subject=usage_scope.subject or runtime_user_id.get(),
                            bot_id=target_bot_id,
                            run_id=str(session_id or ""),
                            model_name=str(getattr(llm_cfg, "model_name", "") or ""),
                            provider=str(getattr(llm_cfg, "provider", "") or ""),
                            input_tokens=usage_in,
                            cached_input_tokens=usage_cached,
                            output_tokens=usage_out,
                            kind="subagent",
                        )
            artifacts = list(getattr(capabilities, "files", None) or [])
            return {
                "delegation_id": session_id,
                "child_status": child_status,
                "result": result_text,
                "parsed_output": parsed_output,
                "schema_valid": schema_valid,
                "retried": schema_retried,
                "token_usage": {
                    "input_tokens": usage_in,
                    "cached_input_tokens": usage_cached,
                    "output_tokens": usage_out,
                    "total_tokens": usage_in + usage_out,
                },
                "artifacts": artifacts,
                **({"ephemeral": True, "role_name": target_bot.name} if is_ephemeral else {}),
                **({"schema_errors": list(schema_errors)} if schema_errors else {}),
            }
        return result_text
    except Exception as exc:
        cancelled = runtime_capability_cancelled.get()
        was_cancelled = bool((cancelled and cancelled()) or "已取消" in str(exc))
        if delegation_store is not None and admission is not None:
            steps_used = int(getattr(agent, "_current_step_number", 0) or 0) if agent is not None else 0
            with suppress(Exception):
                delegation_store.settle_delegation(
                    admission.delegation_id,
                    status="cancelled" if was_cancelled else "failed",
                    outcome="stopped" if was_cancelled else "error",
                    steps_used=steps_used,
                    error_message=str(exc),
                )
        if user_recorded and not use_isolated:
            with engine.manager._history_storage_lock(target_bot_id), commit_guard() as can_commit:
                if can_commit and not (cancelled and cancelled()):
                    engine.manager.append_history(
                        target_bot_id,
                        "assistant",
                        "[异常] 协同任务执行失败。",
                        metadata={"delegated_by": caller_bot_id},
                    )
        raise
    finally:
        if prefix_gate is not None and gate_route_key:
            with suppress(Exception):
                prefix_gate.notify_warmed(gate_route_key)
        if delegation_token is not None:
            runtime_delegation_id.reset(delegation_token)
        runtime_agent_invocation.reset(invocation_token)
        runtime_root_bot_id.reset(root_bot_token)


__all__ = [
    "_narrow_ephemeral_service_scope",
    "execute_subtask",
    "execute_subtask_batch",
    "followup_delegation",
]
