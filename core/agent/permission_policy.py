"""Declarative cross-tool permission ruleset engine (inspired by opencode v2).

Supports ordered ``last-match-wins`` rule evaluation, multi-resource lattice
aggregation (``deny > ask > allow``), explicit-action protection against bare
wildcard allows, fallback saved approvals that never override ``deny``, and an
intercepting ``PermissionRulesetHook`` for ``NativeToolCallingAgent``.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from .loop_hooks import AgentLoopHook, LoopHookContext, ToolHookDecision

PermissionEffect = Literal["allow", "ask", "deny"]

_APPROVED_DECISIONS: frozenset[str] = frozenset({"approve", "approved", "always", "allow", "yes"})


def is_approval_granted(decision: Any) -> bool:
    """Return True when an approval decision authorizes execution (including ``always``)."""
    if decision is True:
        return True
    if isinstance(decision, str):
        return decision.strip().lower() in _APPROVED_DECISIONS
    if isinstance(decision, Mapping):
        if bool(decision.get("approved")):
            return True
        return str(decision.get("decision") or "").strip().lower() in _APPROVED_DECISIONS
    return False


def is_always_approval(decision: Any) -> bool:
    """Return True when an approval decision explicitly requests persistent approval."""
    if isinstance(decision, str):
        return decision.strip().lower() == "always"
    if isinstance(decision, Mapping):
        if bool(decision.get("always")):
            return True
        return str(decision.get("decision") or "").strip().lower() == "always"
    return False


_EFFECT_RANK: dict[str, int] = {
    "allow": 0,
    "ask": 1,
    "deny": 2,
}

# Sensitive actions that cannot be granted by a bare ``action="*"`` allow rule;
# callers must name the action explicitly.
EXPLICIT_ACTIONS: frozenset[str] = frozenset(
    {
        "cloud_call",
        "sandbox_shell:publish",
        "sandbox_diff:export_patch",
        "mcp:call",
        "save_script_skill",
        "delete_script_skill",
        "create_bot",
        "browser_download",
    }
)


def _wildcard_match(pattern: str, value: str, *, case_insensitive: bool = False) -> bool:
    """Match glob-style wildcards (``*``, ``?``) with ``\\`` normalized to ``/``."""
    norm_pat = str(pattern or "").replace("\\", "/")
    norm_val = str(value or "").replace("\\", "/")
    if norm_pat.endswith(" *"):
        head = re.escape(norm_pat[:-2]).replace(r"\*", ".*").replace(r"\?", ".")
        regex = f"^{head}( .*)?$"
    else:
        regex = "^" + re.escape(norm_pat).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    flags = re.DOTALL | (re.IGNORECASE if case_insensitive else 0)
    return bool(re.match(regex, norm_val, flags))


@dataclass(frozen=True)
class PermissionRule:
    action: str
    resource: str = "*"
    effect: PermissionEffect = "ask"
    reason: str = ""


@dataclass(frozen=True)
class PermissionDecision:
    effect: PermissionEffect
    matched_rule: PermissionRule | None = None
    reason: str = ""
    required: bool = False


class PermissionRuleset:
    """Immutable ordered ruleset with lattice aggregation across resources."""

    def __init__(self, rules: Sequence[PermissionRule] = ()) -> None:
        self._rules: tuple[PermissionRule, ...] = tuple(rules or ())

    @property
    def rules(self) -> tuple[PermissionRule, ...]:
        return self._rules

    def override(self, secondary: PermissionRuleset | Sequence[PermissionRule]) -> PermissionRuleset:
        extra = secondary.rules if isinstance(secondary, PermissionRuleset) else tuple(secondary or ())
        return PermissionRuleset((*self._rules, *extra))

    def evaluate_one(
        self,
        action: str,
        resource: str = "*",
        *,
        default_effect: PermissionEffect = "allow",
    ) -> PermissionDecision:
        clean_action = str(action or "").strip()
        clean_resource = str(resource or "*").strip() or "*"
        is_explicit = clean_action in EXPLICIT_ACTIONS
        matched: PermissionRule | None = None

        for rule in self._rules:
            pat_action = str(rule.action or "").strip()
            if not pat_action:
                continue
            if is_explicit and pat_action == "*" and rule.effect == "allow":
                # Bare wildcard allow must never grant EXPLICIT_ACTIONS.
                continue
            if not _wildcard_match(pat_action, clean_action):
                continue
            if not _wildcard_match(rule.resource, clean_resource):
                continue
            matched = rule

        if matched is None:
            return PermissionDecision(effect=default_effect, matched_rule=None, reason="")
        return PermissionDecision(
            effect=matched.effect,
            matched_rule=matched,
            reason=matched.reason,
        )

    def evaluate_all(
        self,
        action: str,
        resources: Sequence[str] | None = None,
        *,
        default_effect: PermissionEffect = "allow",
    ) -> PermissionDecision:
        targets = [str(r) for r in (resources or ()) if str(r or "").strip()] or ["*"]
        strongest: PermissionDecision | None = None
        for res in targets:
            decision = self.evaluate_one(action, res, default_effect=default_effect)
            if strongest is None or _EFFECT_RANK[decision.effect] > _EFFECT_RANK[strongest.effect]:
                strongest = decision
            if strongest.effect == "deny":
                return strongest
        return strongest or PermissionDecision(effect=default_effect)

    def evaluate_with_fallback(
        self,
        action: str,
        resources: Sequence[str] | None = None,
        *,
        fallback: PermissionRuleset | None = None,
        default_effect: PermissionEffect = "allow",
    ) -> PermissionDecision:
        primary = self.evaluate_all(action, resources, default_effect=default_effect)
        if primary.effect != "ask" or primary.required or fallback is None or not fallback.rules:
            return primary
        secondary = fallback.evaluate_all(action, resources, default_effect="ask")
        if secondary.effect == "allow":
            return secondary
        if secondary.effect == "deny":
            return secondary
        return primary


def extract_tool_action_and_resources(
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Map a tool invocation to canonical ``(action, resources)`` for ruleset evaluation."""
    name = str(tool_name or "").strip()
    args = arguments if isinstance(arguments, Mapping) else {}

    if name == "cloud_call":
        target = str(args.get("action_or_path") or "").strip() or "*"
        service = str(args.get("service") or "").strip().lower()
        resource = f"{service}:{target}" if service and ":" not in target else target
        return ("cloud_call", [resource])

    if name == "sandbox_shell":
        publish_files = [
            str(item).strip()
            for item in (args.get("publish_files") or [])
            if str(item or "").strip()
        ]
        if publish_files:
            return ("sandbox_shell:publish", publish_files)
        cmd = str(args.get("command") or "").strip()
        return ("sandbox_shell", [cmd or "*"])

    if name == "sandbox_diff":
        eff_action = str(args.get("action") or "diff").strip().lower()
        if eff_action == "export_patch":
            patch_name = str(args.get("patch_name") or "changes.patch").strip() or "changes.patch"
            return ("sandbox_diff:export_patch", [patch_name])
        if eff_action == "extract_archive":
            arc = str(args.get("archive_file") or "*").strip() or "*"
            return ("sandbox_diff:extract_archive", [arc])
        target = str(args.get("path") or "*").strip() or "*"
        return ("sandbox_diff", [target])

    if name in {"sandbox_ls", "sandbox_read", "sandbox_edit", "sandbox_write"}:
        target = str(args.get("path") or "*").strip() or "*"
        return (name, [target])

    if name in {"read_file", "read_file_lines", "grep_files"}:
        target = str(
            args.get("filename")
            or args.get("file_name")
            or args.get("path")
            or args.get("pattern")
            or "*"
        ).strip()
        return (name, [target or "*"])

    if name == "browser_page_action":
        act = str(args.get("action") or "*").strip().lower() or "*"
        target = str(args.get("tab_id") or "*").strip() or "*"
        return (f"browser_page_action:{act}", [target])

    if name.startswith("browser_"):
        target = str(args.get("url") or args.get("ref") or "*").strip()
        return (name, [target or "*"])

    if name == "use_mcp_connection":
        act = str(args.get("action") or "").strip().lower()
        conn_id = str(args.get("connection_id") or "").strip()
        res = str(args.get("resource") or "*").strip() or "*"
        if act == "call-tool":
            return ("mcp:call", [f"{conn_id}:{res}", res] if conn_id else [res])
        return ("mcp:read", [f"{conn_id}:{res}"] if conn_id else [res])

    if name.startswith("mcp_"):
        return ("mcp:call", [name])

    return (name, ["*"])


@dataclass
class PermissionRulesetHook(AgentLoopHook):
    """Fail-closed ``AgentLoopHook`` enforcing a unified ``PermissionRuleset``."""

    ruleset: PermissionRuleset
    fallback_ruleset: PermissionRuleset | None = None
    approval_requester: Callable[[dict[str, Any]], Any] | None = None
    default_effect: PermissionEffect = "allow"
    session_allow_rules: list[PermissionRule] = field(default_factory=list)
    on_always_allow: Callable[[PermissionRule], None] | None = None
    fail_closed: bool = True
    suspend_on_ask: bool = False
    risk_reviewer: Any | None = None
    user_intent: str = ""

    def _effective_fallback(self) -> PermissionRuleset | None:
        base = list(self.fallback_ruleset.rules) if self.fallback_ruleset is not None else []
        combined = (*base, *self.session_allow_rules)
        return PermissionRuleset(combined) if combined else None

    def _record_always_allow(self, action: str, resources: Sequence[str]) -> None:
        for res in resources:
            rule = PermissionRule(
                action=action,
                resource=res,
                effect="allow",
                reason="持久始终允许",
            )
            self.session_allow_rules.append(rule)
            if callable(self.on_always_allow):
                try:
                    self.on_always_allow(rule)
                except Exception:
                    pass

    def record_always_allow_for_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> None:
        """Persist an 'always' allow grant for the evaluated action/resources."""
        action, resources = extract_tool_action_and_resources(tool_name, arguments)
        self._record_always_allow(action, resources)

    def check_explicit_deny(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str | None:
        """Return denial reason if ``tool_name``/``arguments`` hits an explicit deny rule."""
        action, resources = extract_tool_action_and_resources(tool_name, arguments)
        decision = self.ruleset.evaluate_with_fallback(
            action,
            resources,
            fallback=self._effective_fallback(),
            default_effect=self.default_effect,
        )
        if decision.effect == "deny":
            return (
                decision.reason
                or f"权限策略拒绝执行工具 '{action}'（目标：{', '.join(resources)}）"
            )
        return None

    def on_guard_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        arguments: Mapping[str, Any],
        mutates_state: bool = False,
    ) -> ToolHookDecision | None:
        del ctx, call_id, mutates_state
        action, resources = extract_tool_action_and_resources(tool_name, arguments)
        decision = self.ruleset.evaluate_with_fallback(
            action,
            resources,
            fallback=self._effective_fallback(),
            default_effect=self.default_effect,
        )
        if decision.effect == "allow":
            return ToolHookDecision(action="allow")

        if decision.effect == "deny":
            reason = (
                decision.reason
                or f"权限策略拒绝执行工具 '{action}'（目标：{', '.join(resources)}）"
            )
            return ToolHookDecision(action="deny", reason=reason)

        # effect == "ask"
        warning = (
            decision.reason
            or f"权限策略要求确认工具调用 '{action}'（目标：{', '.join(resources)}）"
        )
        risk_assessment_dict: dict[str, Any] | None = None
        risk_level_str: str | None = None
        if self.risk_reviewer is not None and self.risk_reviewer.should_review(action):
            from core.runtime_context import is_untrusted_web_tainted

            assessment = self.risk_reviewer.review(
                action,
                resources,
                arguments,
                tool_name=tool_name,
                user_intent=self.user_intent,
                tainted=is_untrusted_web_tainted(),
            )
            if assessment.recommendation == "auto_approve":
                return ToolHookDecision(
                    action="allow",
                    reason=f"低风险智能预审放行：{assessment.reason}",
                )
            if assessment.recommendation == "deny":
                return ToolHookDecision(
                    action="deny",
                    reason=f"智能预审拦截极高风险操作：{assessment.reason}",
                )
            risk_assessment_dict = assessment.to_dict()
            risk_level_str = assessment.risk_level
        req_payload = {
            "approval_id": f"appr_{uuid.uuid4().hex}",
            "kind": "permission_rule",
            "api_path": f"permission:{action}",
            "action": action,
            "tool_name": tool_name,
            "arguments": dict(arguments or {}),
            "target_summary": list(resources[:10]),
            "warning": warning,
            "allow_always": True,
            "editable_args": True,
        }
        if risk_assessment_dict is not None:
            req_payload["risk_assessment"] = risk_assessment_dict
        if risk_level_str:
            req_payload["risk_level"] = risk_level_str
        if self.suspend_on_ask:
            return ToolHookDecision(
                action="ask",
                reason=warning,
                approval_request=req_payload,
            )

        if not callable(self.approval_requester):
            return ToolHookDecision(
                action="deny",
                reason=(
                    decision.reason
                    or f"权限策略要求人工审批工具 '{action}'（目标：{', '.join(resources)}），但当前上下文缺少审批通道"
                ),
            )

        reply = self.approval_requester(req_payload)
        if isinstance(reply, str):
            norm = reply.strip().lower()
            if norm in {"approve", "approved", "once"}:
                return ToolHookDecision(action="allow")
            if norm == "always":
                self._record_always_allow(action, resources)
                return ToolHookDecision(action="allow")
            if norm == "suspended":
                return ToolHookDecision(
                    action="deny",
                    reason=(
                        f"工具 '{action}' 已转入持久化待审批单（approval_id={req_payload['approval_id']}），"
                        "当前后台子任务已暂停该高危动作，等待用户审批。"
                    ),
                )
            return ToolHookDecision(
                action="deny",
                reason=decision.reason or f"用户拒绝执行工具 '{action}'（目标：{', '.join(resources)}）",
            )

        if isinstance(reply, Mapping):
            if reply.get("approved"):
                if reply.get("always"):
                    self._record_always_allow(action, resources)
                return ToolHookDecision(action="allow")
            user_msg = str(reply.get("message") or reply.get("reason") or "").strip()
            if user_msg:
                return ToolHookDecision(
                    action="deny",
                    reason=f"用户拒绝执行 '{action}' 并反馈：{user_msg}",
                )
        return ToolHookDecision(
            action="deny",
            reason=decision.reason or f"用户拒绝执行工具 '{action}'（目标：{', '.join(resources)}）",
        )


PERMISSION_POLICY_SETTINGS_KEY = "agent.permission_ruleset.v1"
MAX_PERMISSION_RULES = 200
_VALID_EFFECTS = frozenset({"allow", "ask", "deny"})


def serialize_permission_policy(
    ruleset: PermissionRuleset,
    *,
    default_effect: PermissionEffect = "allow",
) -> dict[str, Any]:
    eff_default: PermissionEffect = (
        default_effect if default_effect in _VALID_EFFECTS else "allow"  # type: ignore[assignment]
    )
    return {
        "default_effect": eff_default,
        "rules": [
            {
                "action": r.action,
                "resource": r.resource,
                "effect": r.effect,
                "reason": r.reason,
            }
            for r in ruleset.rules
        ],
        "explicit_actions": sorted(EXPLICIT_ACTIONS),
    }


def parse_permission_policy(
    raw: Mapping[str, Any] | None,
) -> tuple[PermissionRuleset, PermissionEffect]:
    if not isinstance(raw, Mapping):
        return PermissionRuleset(), "allow"
    raw_default = str(raw.get("default_effect") or "allow").strip().lower()
    default_effect: PermissionEffect = (
        raw_default if raw_default in _VALID_EFFECTS else "allow"  # type: ignore[assignment]
    )
    parsed_rules: list[PermissionRule] = []
    for item in (raw.get("rules") or [])[:MAX_PERMISSION_RULES]:
        if not isinstance(item, Mapping):
            continue
        action = str(item.get("action") or "").strip()[:120]
        if not action:
            continue
        resource = str(item.get("resource") or "*").strip()[:240] or "*"
        raw_eff = str(item.get("effect") or "ask").strip().lower()
        effect: PermissionEffect = (
            raw_eff if raw_eff in _VALID_EFFECTS else "ask"  # type: ignore[assignment]
        )
        reason = str(item.get("reason") or "").strip()[:300]
        parsed_rules.append(
            PermissionRule(action=action, resource=resource, effect=effect, reason=reason)
        )
    return PermissionRuleset(parsed_rules), default_effect


def load_permission_policy(
    db_path: str | None = None,
    *,
    issuer: str = "",
    tenant_id: str = "",
) -> tuple[PermissionRuleset, PermissionEffect]:
    """Load declarative cross-tool permission policy from settings store."""
    try:
        from core.persistence import SqliteAppSettingsStore

        store = SqliteAppSettingsStore(db_path) if db_path else SqliteAppSettingsStore()
        row = store.get(PERMISSION_POLICY_SETTINGS_KEY, issuer=issuer, tenant_id=tenant_id)
        if not row and (issuer or tenant_id):
            row = store.get(PERMISSION_POLICY_SETTINGS_KEY, issuer="", tenant_id="")
        if row and isinstance(row.get("value"), Mapping):
            return parse_permission_policy(row["value"])
    except Exception:
        pass
    return PermissionRuleset(), "allow"


def save_permission_policy(
    raw_policy: Mapping[str, Any],
    *,
    actor_subject: str,
    issuer: str = "",
    tenant_id: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Validate and persist declarative cross-tool permission policy."""
    from core.persistence import SqliteAppSettingsStore

    ruleset, default_effect = parse_permission_policy(raw_policy)
    persisted = serialize_permission_policy(ruleset, default_effect=default_effect)
    # Persist canonical config without derived metadata.
    store_value = {
        "default_effect": persisted["default_effect"],
        "rules": persisted["rules"],
    }
    store = SqliteAppSettingsStore(db_path) if db_path else SqliteAppSettingsStore()
    store.set(
        PERMISSION_POLICY_SETTINGS_KEY,
        store_value,
        issuer=issuer,
        tenant_id=tenant_id,
        updated_by=actor_subject,
    )
    return persisted


PERMISSION_ALWAYS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_permission_always_allows (
    rule_id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    bot_id TEXT NOT NULL DEFAULT '*',
    action TEXT NOT NULL,
    resource TEXT NOT NULL DEFAULT '*',
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_perm_always_scope
    ON agent_permission_always_allows(issuer, tenant_id, owner_subject, bot_id, action, resource);

CREATE INDEX IF NOT EXISTS idx_agent_perm_always_lookup
    ON agent_permission_always_allows(issuer, tenant_id, owner_subject, bot_id, updated_at DESC);
"""

_perm_always_schema_lock = threading.RLock()
_PERM_ALWAYS_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_permission_always_schema_cache() -> None:
    with _perm_always_schema_lock:
        _PERM_ALWAYS_INITIALIZED_SCHEMAS.clear()


def _ensure_permission_always_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _perm_always_schema_lock:
            if stamp not in _PERM_ALWAYS_INITIALIZED_SCHEMAS:
                connection.executescript(PERMISSION_ALWAYS_SCHEMA_SQL)
                commit_if_needed(connection)
                _PERM_ALWAYS_INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_always_allow_row(row: Any) -> dict[str, Any]:
    return {
        "rule_id": str(row["rule_id"]),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "bot_id": str(row["bot_id"] or "*"),
        "action": str(row["action"] or ""),
        "resource": str(row["resource"] or "*"),
        "reason": str(row["reason"] or ""),
        "created_by": str(row["created_by"] or ""),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class PermissionAlwaysAllowStore:
    """Durable store for user-granted ``always`` permission allow rules.

    Persisted grants are evaluated strictly as fallback rules for ``ask``
    decisions, so they can never override explicit ``deny`` rules, and bare
    ``action="*"`` wildcard grants are refused to preserve ``EXPLICIT_ACTIONS``
    protection.
    """

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def grant(
        self,
        action: str,
        resource: str = "*",
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        bot_id: str = "*",
        reason: str = "持久始终允许",
        created_by: str = "",
    ) -> dict[str, Any] | None:
        clean_action = str(action or "").strip()[:120]
        if not clean_action or clean_action == "*":
            return None
        clean_resource = str(resource or "*").strip()[:240] or "*"
        clean_reason = str(reason or "持久始终允许").strip()[:300]
        clean_issuer = str(issuer or "")
        clean_tenant = str(tenant_id or "")
        clean_owner = str(owner_subject or "local")
        clean_bot = str(bot_id or "*").strip() or "*"
        clean_actor = str(created_by or clean_owner)
        now = time.time()

        conn = _ensure_permission_always_schema(self.db_path)
        try:
            existing = conn.execute(
                """
                SELECT * FROM agent_permission_always_allows
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND bot_id = ? AND action = ? AND resource = ?
                LIMIT 1
                """,
                (clean_issuer, clean_tenant, clean_owner, clean_bot, clean_action, clean_resource),
            ).fetchone()
            if existing is not None:
                rule_id = str(existing["rule_id"])
                conn.execute(
                    """
                    UPDATE agent_permission_always_allows
                    SET reason = ?, created_by = ?, updated_at = ?
                    WHERE rule_id = ?
                    """,
                    (clean_reason, clean_actor, now, rule_id),
                )
            else:
                rule_id = f"palw_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO agent_permission_always_allows (
                        rule_id, issuer, tenant_id, owner_subject, bot_id,
                        action, resource, reason, created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rule_id,
                        clean_issuer,
                        clean_tenant,
                        clean_owner,
                        clean_bot,
                        clean_action,
                        clean_resource,
                        clean_reason,
                        clean_actor,
                        now,
                        now,
                    ),
                )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_permission_always_allows WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            return _decode_always_allow_row(saved) if saved is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_grants(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        bot_id: str | None = None,
        include_global: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        conn = _ensure_permission_always_schema(self.db_path)
        try:
            clauses = ["issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            if bot_id is not None:
                clean_bot = str(bot_id or "*").strip() or "*"
                if include_global and clean_bot != "*":
                    clauses.append("bot_id IN (?, '*')")
                    params.append(clean_bot)
                else:
                    clauses.append("bot_id = ?")
                    params.append(clean_bot)
            params.append(max(1, min(int(limit or 200), 500)))
            rows = conn.execute(
                f"SELECT * FROM agent_permission_always_allows WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_always_allow_row(row) for row in rows]
        finally:
            conn.close()

    def load_fallback_ruleset(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        bot_id: str = "*",
    ) -> PermissionRuleset:
        grants = self.list_grants(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            bot_id=bot_id,
            include_global=True,
        )
        rules = [
            PermissionRule(
                action=g["action"],
                resource=g["resource"],
                effect="allow",
                reason=g["reason"] or "持久始终允许",
            )
            for g in grants
            if g.get("action") and g.get("action") != "*"
        ]
        return PermissionRuleset(rules)

    def revoke(
        self,
        rule_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> bool:
        conn = _ensure_permission_always_schema(self.db_path)
        try:
            clauses = ["rule_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(rule_id or ""), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            cursor = conn.execute(
                f"DELETE FROM agent_permission_always_allows WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def clear_all(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        bot_id: str | None = None,
    ) -> int:
        conn = _ensure_permission_always_schema(self.db_path)
        try:
            clauses = ["issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            if bot_id is not None:
                clauses.append("bot_id = ?")
                params.append(str(bot_id or "*").strip() or "*")
            cursor = conn.execute(
                f"DELETE FROM agent_permission_always_allows WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "EXPLICIT_ACTIONS",
    "MAX_PERMISSION_RULES",
    "PERMISSION_ALWAYS_SCHEMA_SQL",
    "PERMISSION_POLICY_SETTINGS_KEY",
    "PermissionAlwaysAllowStore",
    "PermissionDecision",
    "PermissionEffect",
    "PermissionRule",
    "PermissionRuleset",
    "PermissionRulesetHook",
    "extract_tool_action_and_resources",
    "is_always_approval",
    "is_approval_granted",
    "load_permission_policy",
    "parse_permission_policy",
    "reset_permission_always_schema_cache",
    "save_permission_policy",
    "serialize_permission_policy",
]
