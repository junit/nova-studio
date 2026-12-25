"""Tests for skill distillation and draft security scan endpoints."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_lifecycle
from core.agent.bot_manager import BotManager
from core.agent.skill_distill import distill_script_skill_draft
from core.auth import CurrentUser, current_user


def test_distill_script_skill_draft_extracts_api_params_and_redacts_secrets():
    out = distill_script_skill_draft(
        user_prompt="查询推流域名 push.example.com 的在线流，密钥 AKID1234567890ABCDEFGHIJ",
        assistant_content="已拉取线上流列表。",
        code_blocks=[
            {
                "step": 1,
                "status": "error",
                "code": "broken syntax should be ignored",
            },
            {
                "step": 2,
                "status": "success",
                "code": (
                    "res = live_call('DescribeLiveStreamOnlineList', {'DomainName': 'push.example.com', 'AppName': 'live'})\n"
                    "token = 'sk-live-secret999999999999'\n"
                    "print(res)"
                ),
            },
        ],
        existing_names={"skill_describe_live_stream_online_list"},
    )
    draft = out["draft"]
    assert draft["name"] == "skill_describe_live_stream_online_list_2"
    assert "DomainName" in draft["input_schema"]
    assert "AppName" in draft["input_schema"]
    assert "def execute(**kwargs):" in draft["python_code"]
    assert "broken syntax should be ignored" not in draft["python_code"]
    assert "AKID1234567890ABCDEFGHIJ" not in draft["description"]
    assert "sk-live-secret999999999999" not in draft["python_code"]
    assert out["source_blocks_used"] == 1
    assert out["ast_error"] is None
    assert out["security_scan"]["verdict"] == "safe"


def test_distill_flags_destructive_caution_and_text_only_fallback():
    caution = distill_script_skill_draft(
        user_prompt="清理测试群",
        code_blocks=[
            {
                "step": 1,
                "status": "success",
                "code": "res = im_call('group_open_http_svc/destroy_group', {'GroupId': '@TGS#1'})\nprint(res)",
            }
        ],
        high_risk_keywords=("destroy_group",),
    )
    assert caution["security_scan"]["verdict"] == "caution"
    assert "GroupId" in caution["draft"]["input_schema"]

    text_only = distill_script_skill_draft(
        user_prompt="排查群消息发送失败",
        assistant_content="检查发送者是否在群内，若不在需先加入。",
        code_blocks=[],
    )
    assert text_only["source_blocks_used"] == 0
    assert "def execute(**kwargs):" in text_only["draft"]["python_code"]
    assert text_only["ast_error"] is None


def test_draft_scan_and_distill_http_routes(tmp_path, monkeypatch: pytest.MonkeyPatch):
    manager = BotManager(data_dir=str(tmp_path))
    manager.create_bot("bot_distill", name="技能提炼测试")
    manager.save_script_skill(
        "bot_distill",
        "skill_get_group_info",
        "已有技能",
        "def execute(**kwargs):\n    return {'ok': True}\n",
    )
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    app = FastAPI()
    app.include_router(agent_lifecycle.router, prefix="/api/agent")
    admin = CurrentUser(subject="alice", roles=frozenset({"admin"}))
    app.dependency_overrides[current_user] = lambda: admin

    with TestClient(app) as client:
        # 1. Draft security scan: safe, caution, dangerous, and AST syntax error
        r_safe = client.post(
            "/api/agent/bots/bot_distill/script-skills/security-scan-draft",
            json={"python_code": "def execute(**kwargs):\n    return kwargs\n"},
        )
        assert r_safe.status_code == 200
        assert r_safe.json()["ast_error"] is None
        assert r_safe.json()["security_scan"]["verdict"] == "safe"

        r_caution = client.post(
            "/api/agent/bots/bot_distill/script-skills/security-scan-draft",
            json={"python_code": "def execute(gid=''):\n    return im_call('group_open_http_svc/destroy_group', GroupId=gid)\n"},
        )
        assert r_caution.status_code == 200
        assert r_caution.json()["security_scan"]["verdict"] == "caution"

        r_danger = client.post(
            "/api/agent/bots/bot_distill/script-skills/security-scan-draft",
            json={"python_code": "import subprocess\ndef execute():\n    return subprocess.run(['id'])\n"},
        )
        assert r_danger.status_code == 200
        assert r_danger.json()["ast_error"] is None
        assert r_danger.json()["security_scan"]["verdict"] == "dangerous"

        r_syntax = client.post(
            "/api/agent/bots/bot_distill/script-skills/security-scan-draft",
            json={"python_code": "def broken(:\n    pass\n"},
        )
        assert r_syntax.status_code == 200
        assert r_syntax.json()["ast_error"] is not None

        # 2. Distill endpoint deduplicates against saved skill_get_group_info
        r_distill = client.post(
            "/api/agent/bots/bot_distill/script-skills/distill",
            json={
                "user_prompt": "获取群资料",
                "assistant_content": "完成查询",
                "code_blocks": [
                    {
                        "step": 1,
                        "status": "success",
                        "code": "res = im_call('group_open_http_svc/get_group_info', {'GroupId': '@TGS#1'})\nprint(res)",
                    }
                ],
            },
        )
        assert r_distill.status_code == 200
        body = r_distill.json()
        assert body["success"] is True
        assert body["draft"]["name"] == "skill_get_group_info_2"
        assert body["ast_error"] is None
        assert body["security_scan"]["verdict"] == "safe"
