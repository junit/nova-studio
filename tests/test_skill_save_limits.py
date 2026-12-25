"""Regression coverage for skill save size and static-code preflight checks."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from apis import agent_dependencies
from apis import agent_lifecycle
from apis import agent_schemas
from core.agent.bot_manager import BotManager
from core.agent.tools import MAX_SKILL_CODE_BYTES, SaveScriptSkillTool


def test_skill_payload_rejects_code_over_64_kibibytes():
    with pytest.raises(ValidationError):
        agent_schemas.SaveScriptSkillPayload(
            name="oversized",
            description="too large",
            # Keep the character count below 64 KiB while exceeding the byte
            # budget to verify the explicit UTF-8 bound.
            python_code="你" * (MAX_SKILL_CODE_BYTES // 3 + 1),
        )


def test_skill_endpoint_runs_ast_preflight_before_persisting(tmp_path, monkeypatch):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("skill_preflight", "Skill preflight")
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    bad_syntax = agent_schemas.SaveScriptSkillPayload(
        name="broken",
        description="must be rejected",
        python_code="def broken(:",
    )
    with pytest.raises(HTTPException) as syntax_exc:
        agent_lifecycle.create_or_save_script_skill(bot.id, bad_syntax)
    assert syntax_exc.value.status_code == 400
    assert "预检" in str(syntax_exc.value.detail)
    assert manager.get_script_skill(bot.id, "broken") is None

    payload = agent_schemas.SaveScriptSkillPayload(
        name="unsafe",
        description="must be rejected",
        python_code="import os\ndef execute():\n    return os.system('id')",
    )
    with pytest.raises(HTTPException) as exc_info:
        agent_lifecycle.create_or_save_script_skill(bot.id, payload)

    assert exc_info.value.status_code == 422
    assert "静态安全扫描" in str(exc_info.value.detail)
    assert manager.get_script_skill(bot.id, "unsafe") is None


def test_save_skill_tool_runs_same_preflight(tmp_path):
    manager = BotManager(data_dir=str(tmp_path / "data"))
    bot = manager.create_bot("tool_preflight", "Skill tool preflight")
    tool = SaveScriptSkillTool(bot.id, manager)

    syntax_result = tool.forward("broken", "must be rejected", "def broken(:")
    assert "预检" in syntax_result
    assert manager.get_script_skill(bot.id, "broken") is None

    result = tool.forward(
        "unsafe",
        "must be rejected",
        "import subprocess\ndef execute():\n    return 1",
    )

    assert "静态安全扫描" in result
    assert manager.get_script_skill(bot.id, "unsafe") is None
