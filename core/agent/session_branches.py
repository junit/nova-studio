"""Non-destructive conversation session branching / forking (inspired by pi-mono).

Stores alternate conversation branches in ``agent_session_branches`` so users
can fork from any historical message without discarding the original timeline,
switch back and forth cleanly, and optionally pair forks with a shadow Git
workspace tree ID.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

SESSION_BRANCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_session_branches (
    branch_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    name TEXT NOT NULL DEFAULT 'main',
    parent_branch_id TEXT NOT NULL DEFAULT '',
    fork_message_id TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 0,
    messages_json TEXT NOT NULL DEFAULT '[]',
    message_count INTEGER NOT NULL DEFAULT 0,
    workspace_tree_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_session_branches_scope
    ON agent_session_branches(issuer, tenant_id, owner_subject, bot_id, updated_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_session_branch_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_branch_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _INITIALIZED_SCHEMAS:
                connection.executescript(SESSION_BRANCH_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_messages(raw_json: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(raw_json or "[]")
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)]


def _encode_messages(messages: Sequence[Mapping[str, Any]]) -> str:
    return json.dumps([dict(m) for m in messages], ensure_ascii=False, default=str)


def _branch_summary(row: Any, *, live_message_count: int | None = None) -> dict[str, Any]:
    is_active = bool(int(row["is_active"] or 0))
    count = (
        int(live_message_count)
        if (is_active and live_message_count is not None)
        else int(row["message_count"] or 0)
    )
    return {
        "branch_id": str(row["branch_id"]),
        "bot_id": str(row["bot_id"]),
        "name": str(row["name"] or "main"),
        "parent_branch_id": str(row["parent_branch_id"] or ""),
        "fork_message_id": str(row["fork_message_id"] or ""),
        "is_active": is_active,
        "message_count": count,
        "workspace_tree_id": str(row["workspace_tree_id"] or ""),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class SessionBranchStore:
    """Durable store for non-destructive conversation branches."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def ensure_main_branch(
        self,
        bot_id: str,
        *,
        current_messages: Sequence[Mapping[str, Any]] = (),
        workspace_tree_id: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        conn = _ensure_branch_schema(self.db_path)
        try:
            existing = conn.execute(
                """
                SELECT * FROM agent_session_branches
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                  AND is_active = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)),
            ).fetchone()
            if existing is not None:
                return _branch_summary(existing, live_message_count=len(current_messages) if current_messages else None)

            now = time.time()
            branch_id = f"br_{uuid.uuid4().hex[:16]}"
            msgs = [dict(m) for m in current_messages]
            conn.execute(
                """
                INSERT INTO agent_session_branches (
                    branch_id, bot_id, issuer, tenant_id, owner_subject,
                    name, parent_branch_id, fork_message_id, is_active,
                    messages_json, message_count, workspace_tree_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'main', '', '', 1, ?, ?, ?, ?, ?)
                """,
                (
                    branch_id,
                    str(bot_id),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    _encode_messages(msgs),
                    len(msgs),
                    str(workspace_tree_id or ""),
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_session_branches WHERE branch_id = ?",
                (branch_id,),
            ).fetchone()
            return _branch_summary(saved)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_branches(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        live_message_count: int | None = None,
    ) -> list[dict[str, Any]]:
        conn = _ensure_branch_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_session_branches
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                ORDER BY is_active DESC, updated_at DESC
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)),
            ).fetchall()
            return [_branch_summary(row, live_message_count=live_message_count) for row in rows]
        finally:
            conn.close()

    def fork_from_message(
        self,
        bot_id: str,
        *,
        current_messages: Sequence[Mapping[str, Any]],
        from_message_id: str,
        name: str = "",
        workspace_tree_id: str = "",
        include_target: bool = True,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        msgs = [dict(m) for m in current_messages]
        target_id = str(from_message_id or "").strip()
        cut_idx = -1
        for idx, msg in enumerate(msgs):
            if str(msg.get("id") or "") == target_id:
                cut_idx = idx
                break
        if cut_idx < 0:
            raise KeyError(f"未找到指定的消息 ID: {target_id}")

        prefix = msgs[: cut_idx + 1] if include_target else msgs[:cut_idx]
        clean_issuer = str(issuer or "")
        clean_tenant = str(tenant_id or "")
        clean_owner = str(owner_subject or "local")
        clean_bot = str(bot_id)
        now = time.time()

        conn = _ensure_branch_schema(self.db_path)
        try:
            count_row = conn.execute(
                """
                SELECT COUNT(*) FROM agent_session_branches
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                """,
                (clean_issuer, clean_tenant, clean_owner, clean_bot),
            ).fetchone()
            existing_count = int(count_row[0] if count_row is not None else 0)

            active_row = conn.execute(
                """
                SELECT * FROM agent_session_branches
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                  AND is_active = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_issuer, clean_tenant, clean_owner, clean_bot),
            ).fetchone()

            if active_row is None:
                parent_id = f"br_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO agent_session_branches (
                        branch_id, bot_id, issuer, tenant_id, owner_subject,
                        name, parent_branch_id, fork_message_id, is_active,
                        messages_json, message_count, workspace_tree_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'main', '', '', 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        parent_id,
                        clean_bot,
                        clean_issuer,
                        clean_tenant,
                        clean_owner,
                        _encode_messages(msgs),
                        len(msgs),
                        str(workspace_tree_id or ""),
                        now,
                        now,
                    ),
                )
                next_branch_num = existing_count + 1
            else:
                parent_id = str(active_row["branch_id"])
                parent_tree = (
                    str(workspace_tree_id)
                    if workspace_tree_id
                    else str(active_row["workspace_tree_id"] or "")
                )
                conn.execute(
                    """
                    UPDATE agent_session_branches
                    SET messages_json = ?, message_count = ?, workspace_tree_id = ?,
                        is_active = 0, updated_at = ?
                    WHERE branch_id = ?
                    """,
                    (_encode_messages(msgs), len(msgs), parent_tree, now, parent_id),
                )
                next_branch_num = existing_count

            new_branch_id = f"br_{uuid.uuid4().hex[:16]}"
            clean_name = str(name or "").strip()[:80] or f"分支-{next_branch_num}"
            conn.execute(
                """
                INSERT INTO agent_session_branches (
                    branch_id, bot_id, issuer, tenant_id, owner_subject,
                    name, parent_branch_id, fork_message_id, is_active,
                    messages_json, message_count, workspace_tree_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    new_branch_id,
                    clean_bot,
                    clean_issuer,
                    clean_tenant,
                    clean_owner,
                    clean_name,
                    parent_id,
                    target_id,
                    _encode_messages(prefix),
                    len(prefix),
                    str(workspace_tree_id or ""),
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_session_branches WHERE branch_id = ?",
                (new_branch_id,),
            ).fetchone()
            return _branch_summary(saved), prefix
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def switch_branch(
        self,
        bot_id: str,
        *,
        target_branch_id: str,
        current_messages: Sequence[Mapping[str, Any]],
        current_workspace_tree_id: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        msgs = [dict(m) for m in current_messages]
        clean_issuer = str(issuer or "")
        clean_tenant = str(tenant_id or "")
        clean_owner = str(owner_subject or "local")
        clean_bot = str(bot_id)
        now = time.time()

        conn = _ensure_branch_schema(self.db_path)
        try:
            target_row = conn.execute(
                """
                SELECT * FROM agent_session_branches
                WHERE branch_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND bot_id = ?
                LIMIT 1
                """,
                (str(target_branch_id), clean_issuer, clean_tenant, clean_owner, clean_bot),
            ).fetchone()
            if target_row is None:
                raise KeyError(f"未找到指定的会话分支: {target_branch_id}")

            if bool(int(target_row["is_active"] or 0)):
                next_tree = (
                    str(current_workspace_tree_id)
                    if current_workspace_tree_id
                    else str(target_row["workspace_tree_id"] or "")
                )
                conn.execute(
                    """
                    UPDATE agent_session_branches
                    SET messages_json = ?, message_count = ?, workspace_tree_id = ?, updated_at = ?
                    WHERE branch_id = ?
                    """,
                    (_encode_messages(msgs), len(msgs), next_tree, now, str(target_branch_id)),
                )
                commit_if_needed(conn)
                refreshed = conn.execute(
                    "SELECT * FROM agent_session_branches WHERE branch_id = ?",
                    (str(target_branch_id),),
                ).fetchone()
                return _branch_summary(refreshed), msgs

            active_row = conn.execute(
                """
                SELECT * FROM agent_session_branches
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ? AND bot_id = ?
                  AND is_active = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_issuer, clean_tenant, clean_owner, clean_bot),
            ).fetchone()
            if active_row is not None:
                prev_tree = (
                    str(current_workspace_tree_id)
                    if current_workspace_tree_id
                    else str(active_row["workspace_tree_id"] or "")
                )
                conn.execute(
                    """
                    UPDATE agent_session_branches
                    SET messages_json = ?, message_count = ?, workspace_tree_id = ?,
                        is_active = 0, updated_at = ?
                    WHERE branch_id = ?
                    """,
                    (
                        _encode_messages(msgs),
                        len(msgs),
                        prev_tree,
                        now,
                        str(active_row["branch_id"]),
                    ),
                )

            conn.execute(
                """
                UPDATE agent_session_branches
                SET is_active = 1, updated_at = ?
                WHERE branch_id = ?
                """,
                (now, str(target_branch_id)),
            )
            commit_if_needed(conn)
            updated_target = conn.execute(
                "SELECT * FROM agent_session_branches WHERE branch_id = ?",
                (str(target_branch_id),),
            ).fetchone()
            target_messages = _decode_messages(str(updated_target["messages_json"] or "[]"))
            return _branch_summary(updated_target), target_messages
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def delete_branch(
        self,
        bot_id: str,
        *,
        branch_id: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> bool:
        conn = _ensure_branch_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT branch_id, is_active FROM agent_session_branches
                WHERE branch_id = ? AND issuer = ? AND tenant_id = ?
                  AND owner_subject = ? AND bot_id = ?
                LIMIT 1
                """,
                (str(branch_id), str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local"), str(bot_id)),
            ).fetchone()
            if row is None:
                return False
            if bool(int(row["is_active"] or 0)):
                raise ValueError("不能删除当前激活的会话分支，请先切换到其他分支")
            cursor = conn.execute(
                "DELETE FROM agent_session_branches WHERE branch_id = ?",
                (str(branch_id),),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "SESSION_BRANCH_SCHEMA_SQL",
    "SessionBranchStore",
    "reset_session_branch_schema_cache",
]
