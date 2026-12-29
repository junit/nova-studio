"""Tests for Stage 4B: IM attachment parsing/download/ingestion and long-task/HITL broadcasts."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apis import agent_dependencies, agent_im_routes
from core.agent.im_gateway import (
    MAX_IM_INBOUND_ATTACHMENTS,
    MAX_IM_PROGRESS_UPDATES,
    ImGatewayStore,
    dispatch_im_inbound_event,
    parse_im_inbound_event,
)
from core.agent.im_openapi import (
    ImAccessTokenCache,
    download_im_attachment,
    has_attachment_download_credentials,
    has_openapi_credentials,
)
from core.auth import CurrentUser, current_user


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, delta: float) -> None:
        self.t += delta


def _make_bot_manager(tmp_path: Path):
    data_dir = tmp_path / "bot_data"
    registered: list[dict[str, Any]] = []
    reserved: list[str] = []
    released: list[str] = []

    class _FakeMeta:
        path = str(tmp_path / "meta.sqlite3")

        def reserve_file_slot(self, *, reservation_id: str, **_kw) -> bool:
            reserved.append(reservation_id)
            return True

        def release_file_slot(self, file_id: str, **_kw) -> None:
            released.append(file_id)

    class _FakeBotManager:
        metadata_store = _FakeMeta()

        def get_bot(self, bot_id: str):
            return SimpleNamespace(id=bot_id)

        def _runtime_dir(self, bot_id: str) -> str:
            path = data_dir / bot_id
            path.mkdir(parents=True, exist_ok=True)
            return str(path)

        def get_workspace_dir(self, bot_id: str, user_id: str = "local") -> str:
            path = data_dir / bot_id / "workspace" / user_id
            path.mkdir(parents=True, exist_ok=True)
            return str(path)

        def _metadata_scope(self, bot_id: str, user_id: str = "local", bot=None):
            return {"issuer": "iss", "tenant_id": "t1", "owner_subject": user_id}

        def register_bot_file(self, bot_id: str, **kwargs):
            registered.append({"bot_id": bot_id, **kwargs})

    return _FakeBotManager(), registered, reserved, released


def test_parse_im_inbound_attachments_all_channels_and_cap():
    # WeCom image & file
    wc_img = parse_im_inbound_event(
        "wecom",
        {
            "MsgType": "image",
            "FromUserName": "u1",
            "MsgId": "m_wc_1",
            "MediaId": "MED_1",
            "PicUrl": "https://example.com/a.png",
        },
    )
    assert len(wc_img.attachments) == 1
    assert wc_img.attachments[0].kind == "image"
    assert wc_img.attachments[0].media_id == "MED_1"
    assert wc_img.attachments[0].source_url == "https://example.com/a.png"

    wc_file = parse_im_inbound_event(
        "wecom",
        {
            "MsgType": "file",
            "FromUserName": "u1",
            "MsgId": "m_wc_2",
            "MediaId": "MED_2",
            "FileName": "report.csv",
        },
    )
    assert len(wc_file.attachments) == 1
    assert wc_file.attachments[0].kind == "file"
    assert wc_file.attachments[0].file_name == "report.csv"

    # Feishu image, file, post rich text
    fs_img = parse_im_inbound_event(
        "feishu",
        {
            "header": {"event_id": "ev_fs_1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}},
                "message": {
                    "chat_id": "oc_1",
                    "message_id": "om_1",
                    "message_type": "image",
                    "content": json.dumps({"image_key": "img_k1"}),
                },
            },
        },
    )
    assert len(fs_img.attachments) == 1
    assert fs_img.attachments[0].file_key == "img_k1"
    assert fs_img.attachments[0].message_id == "om_1"

    fs_post = parse_im_inbound_event(
        "feishu",
        {
            "header": {"event_id": "ev_fs_2"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}},
                "message": {
                    "chat_id": "oc_1",
                    "message_id": "om_2",
                    "message_type": "post",
                    "content": json.dumps(
                        {
                            "zh_cn": {
                                "title": "巡检截图",
                                "content": [
                                    [{"tag": "text", "text": "请看这张图"}],
                                    [{"tag": "img", "image_key": "img_post_1"}],
                                ],
                            }
                        }
                    ),
                },
            },
        },
    )
    assert "巡检截图" in fs_post.text
    assert "请看这张图" in fs_post.text
    assert [a.file_key for a in fs_post.attachments] == ["img_post_1"]

    # DingTalk picture, file, richText
    dt_pic = parse_im_inbound_event(
        "dingtalk",
        {
            "msgId": "dt_1",
            "msgtype": "picture",
            "robotCode": "ding_robot_1",
            "senderStaffId": "s1",
            "conversationId": "c1",
            "content": {"downloadCode": "DL_PIC"},
        },
    )
    assert len(dt_pic.attachments) == 1
    assert dt_pic.attachments[0].download_code == "DL_PIC"
    assert dt_pic.attachments[0].robot_code == "ding_robot_1"

    dt_rich = parse_im_inbound_event(
        "dingtalk",
        {
            "msgId": "dt_2",
            "msgtype": "richText",
            "robotCode": "ding_robot_1",
            "senderStaffId": "s1",
            "conversationId": "c1",
            "content": {
                "richText": [
                    {"text": "帮我核对表格"},
                    {"downloadCode": "DL_IMG_1"},
                    {"downloadCode": "DL_IMG_2"},
                ]
            },
        },
    )
    assert dt_rich.text == "帮我核对表格"
    assert [a.download_code for a in dt_rich.attachments] == ["DL_IMG_1", "DL_IMG_2"]

    # Cap at MAX_IM_INBOUND_ATTACHMENTS (5)
    capped = parse_im_inbound_event(
        "wecom",
        {
            "FromUserName": "u1",
            "MsgId": "m_cap",
            "content": "多图",
            "attachments": [{"kind": "file", "media_id": f"M{i}"} for i in range(9)],
        },
    )
    assert len(capped.attachments) == MAX_IM_INBOUND_ATTACHMENTS


def test_download_im_attachment_token_refresh_ssrf_and_size_limit():
    # DingTalk credentials allow download but keep has_openapi_credentials False for outbound reply
    dt_creds = {"app_id": "ding_key", "app_secret": "ding_sec"}
    assert has_attachment_download_credentials("dingtalk", dt_creds) is True
    assert has_openapi_credentials("dingtalk", dt_creds) is False

    # 1. WeCom media/get retries once on expired token (40014)
    wc_calls = {"token": 0, "media": 0}

    def _wc_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/cgi-bin/gettoken":
            wc_calls["token"] += 1
            return httpx2.Response(
                200,
                json={"errcode": 0, "access_token": f"tok_{wc_calls['token']}", "expires_in": 7200},
            )
        if request.url.path == "/cgi-bin/media/get":
            wc_calls["media"] += 1
            if wc_calls["media"] == 1:
                return httpx2.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"errcode": 40014, "errmsg": "invalid token"},
                )
            return httpx2.Response(
                200,
                headers={
                    "content-type": "text/csv",
                    "content-disposition": 'attachment; filename="metrics.csv"',
                },
                content=b"a,b\n1,2\n",
            )
        return httpx2.Response(404)

    with httpx2.Client(transport=httpx2.MockTransport(_wc_handler)) as client:
        out = download_im_attachment(
            "wecom",
            {
                "app_id": "ww1",
                "app_secret": "sec1",
                "agent_id": "100001",
                "api_base_url": "http://wecom.test",
            },
            kind="file",
            media_id="MED_OK",
            http_client=client,
            allow_http_for_tests=True,
            token_cache=ImAccessTokenCache(),
        )
    assert out["content"] == b"a,b\n1,2\n"
    assert out["file_name"] == "metrics.csv"
    assert wc_calls == {"token": 2, "media": 2}

    # 2. WeCom source_url SSRF guard blocks loopback/private IP
    with pytest.raises(ValueError):
        download_im_attachment(
            "wecom",
            {},
            kind="image",
            source_url="http://127.0.0.1/secret.png",
            allow_http_for_tests=False,
        )

    # 3. Feishu message resource download
    def _fs_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx2.Response(200, json={"code": 0, "tenant_access_token": "fs_tok", "expire": 7200})
        if request.url.path == "/open-apis/im/v1/messages/om_1/resources/fk_1":
            assert request.headers.get("authorization") == "Bearer fs_tok"
            return httpx2.Response(200, headers={"content-type": "image/png"}, content=b"\x89PNGFAKE")
        return httpx2.Response(404)

    with httpx2.Client(transport=httpx2.MockTransport(_fs_handler)) as client:
        fs_out = download_im_attachment(
            "feishu",
            {"app_id": "cli_1", "app_secret": "fs_sec", "api_base_url": "http://feishu.test"},
            kind="image",
            file_key="fk_1",
            message_id="om_1",
            http_client=client,
            allow_http_for_tests=True,
            token_cache=ImAccessTokenCache(),
        )
    assert fs_out["content"] == b"\x89PNGFAKE"
    assert fs_out["file_name"].endswith(".png")

    # 4. DingTalk downloadCode exchange + SSRF check on returned downloadUrl + size limit
    def _dt_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx2.Response(200, json={"accessToken": "dt_tok", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/messageFiles/download":
            assert request.headers.get("x-acs-dingtalk-access-token") == "dt_tok"
            return httpx2.Response(200, json={"downloadUrl": "http://files.ding.test/big.txt"})
        if request.url.host == "files.ding.test":
            return httpx2.Response(
                200,
                headers={"content-type": "text/plain"},
                content=b"x" * 64,
            )
        return httpx2.Response(404)

    with httpx2.Client(transport=httpx2.MockTransport(_dt_handler)) as client:
        with pytest.raises(ValueError, match="超过大小限制"):
            download_im_attachment(
                "dingtalk",
                {"app_id": "ding1", "app_secret": "dsec", "api_base_url": "http://ding.test"},
                kind="file",
                download_code="DL_BIG",
                max_bytes=16,
                http_client=client,
                allow_http_for_tests=True,
                token_cache=ImAccessTokenCache(),
            )

    def _dt_ssrf_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx2.Response(200, json={"accessToken": "dt_tok", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/messageFiles/download":
            return httpx2.Response(200, json={"downloadUrl": "http://169.254.169.254/latest/meta-data/"})
        raise AssertionError("SSRF URL should never be fetched")

    with httpx2.Client(transport=httpx2.MockTransport(_dt_ssrf_handler)) as client:
        with pytest.raises(ValueError):
            download_im_attachment(
                "dingtalk",
                {"app_id": "ding1", "app_secret": "dsec", "api_base_url": "https://api.dingtalk.com"},
                kind="file",
                download_code="DL_BAD",
                http_client=client,
                allow_http_for_tests=False,
                token_cache=ImAccessTokenCache(),
            )


def test_dispatch_attachment_ingest_and_default_prompt_and_outputs(tmp_path: Path):
    db_path = tmp_path / "im.sqlite3"
    store = ImGatewayStore(str(db_path))
    binding, _ = store.create_binding(
        bot_id="bot_a",
        channel="feishu",
        name="分析群",
        reply_webhook_url="http://hook.test/hook",
        progress_notify_seconds=20,
        issuer="iss",
        tenant_id="t1",
        owner_subject="alice",
        allow_http_for_tests=True,
    )
    secrets_cfg = store.get_binding_secrets(binding["binding_id"])
    bot_mgr, registered, reserved, _ = _make_bot_manager(tmp_path)
    sent: list[tuple[str, str]] = []
    engine_calls: list[dict[str, Any]] = []

    class _FakeEngine:
        def run_agent_stream(self, bot_id: str, prompt: str, **kwargs):
            engine_calls.append({"bot_id": bot_id, "prompt": prompt, **kwargs})
            yield {"event": "chunk", "data": {"delta": "已分析附件。"}}
            yield {
                "event": "done",
                "data": {
                    "status": "success",
                    "files": [
                        {
                            "name": "summary.md",
                            "size_formatted": "2.1 KB",
                            "workspace_path": "outputs/summary.md",
                        }
                    ],
                },
            }

    event = parse_im_inbound_event(
        "feishu",
        {
            "header": {"event_id": "ev_att_only"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}},
                "message": {
                    "chat_id": "oc_1",
                    "message_id": "om_att",
                    "message_type": "file",
                    "content": json.dumps({"file_key": "fk_csv", "file_name": "sales.csv"}),
                },
            },
        },
    )
    res = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=event,
        store=store,
        bot_manager=bot_mgr,
        engine=_FakeEngine(),
        run_manager=SimpleNamespace(),
        send_fn=lambda _ch, _url, *, title, content, secret="": sent.append((title, content)) or {"ok": True},
        attachment_download_fn=lambda *_a, **_kw: {
            "content": b"col1,col2\n10,20\n",
            "file_name": "sales.csv",
            "content_type": "text/csv",
        },
        run_sync=True,
    )
    assert res["status"] == "completed"
    assert len(reserved) == 1
    assert len(registered) == 1
    assert engine_calls[0]["prompt"] == "请查看并分析我发送的附件。"
    assert len(engine_calls[0]["attachments"]) == 1
    att_payload = engine_calls[0]["attachments"][0]
    assert att_payload["name"] == "sales.csv"
    assert Path(att_payload["path"]).is_file()
    assert att_payload.get("workspace_path", "").startswith("inputs/")
    assert any("outputs/summary.md" in body and "### 生成文件" in body for _, body in sent)

    # All attachments fail + no user text -> fail without running engine
    fail_event = parse_im_inbound_event(
        "feishu",
        {
            "header": {"event_id": "ev_att_fail"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}},
                "message": {
                    "chat_id": "oc_1",
                    "message_id": "om_fail",
                    "message_type": "file",
                    "content": json.dumps({"file_key": "fk_bad", "file_name": "broken.pdf"}),
                },
            },
        },
    )
    fail_res = dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=fail_event,
        store=store,
        bot_manager=bot_mgr,
        engine=_FakeEngine(),
        run_manager=SimpleNamespace(),
        send_fn=lambda _ch, _url, *, title, content, secret="": sent.append((title, content)) or {"ok": True},
        attachment_download_fn=lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("下载超时")),
        run_sync=True,
    )
    assert len(engine_calls) == 1
    assert "broken.pdf" in fail_res["reply"]
    events = store.list_events(binding["binding_id"], issuer="iss", tenant_id="t1")
    fail_row = next(e for e in events if e["external_event_id"] == "ev_att_fail")
    assert fail_row["status"] == "failed"


def test_progress_throttling_cap_and_hitl_waiting_notifications(tmp_path: Path):
    db_path = tmp_path / "im_prog.sqlite3"
    store = ImGatewayStore(str(db_path))
    binding, _ = store.create_binding(
        bot_id="bot_p",
        channel="wecom",
        name="巡检群",
        reply_webhook_url="http://hook.test/hook",
        progress_notify_seconds=10,
        issuer="iss",
        tenant_id="t1",
        owner_subject="alice",
        allow_http_for_tests=True,
    )
    secrets_cfg = store.get_binding_secrets(binding["binding_id"])
    clock = _FakeClock(100.0)
    sent: list[tuple[str, str]] = []

    class _LongEngine:
        def run_agent_stream(self, bot_id: str, prompt: str, **kwargs):
            # Short steps under interval -> no broadcast
            clock.advance(4.0)
            yield {"event": "status", "data": {"message": "初始化"}}
            # 10 steps past interval -> capped at MAX_IM_PROGRESS_UPDATES (6)
            for i in range(10):
                clock.advance(12.0)
                yield {"event": "code_start", "data": {"step": i + 1}}
            yield {"event": "message", "data": {"content": "巡检已完成"}}
            yield {"event": "done", "data": {"status": "success"}}

    ev_long = parse_im_inbound_event(
        "wecom",
        {"FromUserName": "u1", "MsgId": "m_long", "Content": "跑长巡检"},
    )
    dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=ev_long,
        store=store,
        bot_manager=SimpleNamespace(),
        engine=_LongEngine(),
        run_manager=SimpleNamespace(),
        send_fn=lambda _ch, _url, *, title, content, secret="": sent.append((title, content)) or {"ok": True},
        clock=clock,
        run_sync=True,
    )
    prog_msgs = [m for m in sent if m[0] == "任务执行进度"]
    assert len(prog_msgs) == MAX_IM_PROGRESS_UPDATES
    assert sent[-1][1] == "巡检已完成"

    # Approval required + suspended -> immediate /approve hint, waiting_approval, no final reply
    sent.clear()

    class _ApprovalEngine:
        def run_agent_stream(self, bot_id: str, prompt: str, **kwargs):
            yield {
                "event": "approval_required",
                "data": {
                    "approval_id": "appr_9981",
                    "tool_name": "DropLiveStream",
                    "risk_level": "high",
                    "description": "中断测试流",
                },
            }
            yield {"event": "suspended", "data": {"boundary_kind": "waiting_approval", "approval_id": "appr_9981"}}
            yield {"event": "done", "data": {"status": "waiting_approval"}}

    ev_appr = parse_im_inbound_event(
        "wecom",
        {"FromUserName": "u1", "MsgId": "m_appr", "Content": "执行熔断"},
    )
    dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=ev_appr,
        store=store,
        bot_manager=SimpleNamespace(),
        engine=_ApprovalEngine(),
        run_manager=SimpleNamespace(),
        send_fn=lambda _ch, _url, *, title, content, secret="": sent.append((title, content)) or {"ok": True},
        run_sync=True,
    )
    assert len(sent) == 1
    assert "/approve appr_9981" in sent[0][1]
    assert "/reject appr_9981" in sent[0][1]
    events = store.list_events(binding["binding_id"], issuer="iss", tenant_id="t1")
    assert next(e for e in events if e["external_event_id"] == "m_appr")["status"] == "waiting_approval"

    # question_required -> waiting_input
    sent.clear()

    class _QuestionEngine:
        def run_agent_stream(self, bot_id: str, prompt: str, **kwargs):
            yield {"event": "question_required", "data": {"title": "请选择目标地域"}}
            yield {"event": "suspended", "data": {"boundary_kind": "waiting_question"}}
            yield {"event": "done", "data": {"status": "waiting_question"}}

    ev_q = parse_im_inbound_event(
        "wecom",
        {"FromUserName": "u1", "MsgId": "m_q", "Content": "帮我查"},
    )
    dispatch_im_inbound_event(
        binding=binding,
        secrets_cfg=secrets_cfg,
        event=ev_q,
        store=store,
        bot_manager=SimpleNamespace(),
        engine=_QuestionEngine(),
        run_manager=SimpleNamespace(),
        send_fn=lambda _ch, _url, *, title, content, secret="": sent.append((title, content)) or {"ok": True},
        run_sync=True,
    )
    assert len(sent) == 1
    assert "Web 端" in sent[0][1]
    events = store.list_events(binding["binding_id"], issuer="iss", tenant_id="t1")
    assert next(e for e in events if e["external_event_id"] == "m_q")["status"] == "waiting_input"


def test_im_binding_routes_persist_progress_notify_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "routes.sqlite3"
    store = ImGatewayStore(str(db_path))
    monkeypatch.setattr(agent_im_routes, "_im_store", lambda: store)
    monkeypatch.setattr(agent_dependencies, "_write_agent_audit", lambda *_a, **_kw: None)

    app = FastAPI()
    app.include_router(agent_im_routes.router, prefix="/api/agent")
    app.dependency_overrides[current_user] = lambda: CurrentUser(
        "alice", frozenset({"admin"}), claims={"iss": "iss", "tenant_id": "t1"}
    )
    app.dependency_overrides[agent_dependencies.require_bot_access] = lambda: None
    client = TestClient(app)

    bad = client.post(
        "/api/agent/bots/bot_1/im-bindings",
        json={"channel": "dingtalk", "name": "bad", "progress_notify_seconds": 999},
    )
    assert bad.status_code == 422

    created = client.post(
        "/api/agent/bots/bot_1/im-bindings",
        json={"channel": "dingtalk", "name": "值班群", "progress_notify_seconds": 40},
    )
    assert created.status_code == 200
    bid = created.json()["binding"]["binding_id"]
    assert created.json()["binding"]["progress_notify_seconds"] == 40

    patched = client.patch(
        f"/api/agent/bots/bot_1/im-bindings/{bid}",
        json={"progress_notify_seconds": 0},
    )
    assert patched.status_code == 200
    assert patched.json()["binding"]["progress_notify_seconds"] == 0
