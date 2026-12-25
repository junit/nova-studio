"""Tests for dual-layer Knowledge Bases (private per-bot KB + top-level shared KB pool)."""

from __future__ import annotations

from pathlib import Path

from core.agent.bot_manager import BotManager
from core.agent.rag_manager import RagManager
from core.agent.shared_kb import SharedKnowledgeService
from core.agent.tools import SearchKnowledgeTool
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_user_id


def test_shared_kb_crud_link_and_merged_search(tmp_path: Path):
    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    shared = SharedKnowledgeService(rag)

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot_a = manager.create_bot("kb_bot_a", "Bot A", avatar="🤖", description="a", base_prompt="p", service_scope="all")
        bot_b = manager.create_bot("kb_bot_b", "Bot B", avatar="🤖", description="b", base_prompt="p", service_scope="all")

        # Create shared KB and upload a shared runbook once.
        kb = shared.create_kb("公司安全规范", description="通用安全手册", owner_subject="local")
        doc = shared.add_document(
            kb["kb_id"],
            "security-sop.md",
            "# 安全规范\n遇到高危操作必须双人复核并填写工单编号。".encode("utf-8"),
            owner_subject="local",
        )
        assert doc["chunks_count"] >= 1

        # Add a private doc only to bot_a.
        rag.add_document(
            bot_a.id,
            "bot-a-notes.md",
            "# Bot A 私有备注\n遇到高危操作请联系值班同学小王。".encode("utf-8"),
        )

        # Link shared KB only to bot_a (not bot_b).
        linked = shared.link_kb_to_bot(bot_a.id, kb["kb_id"], issuer="", tenant_id="", owner_subject="")
        assert kb["kb_id"] in linked

        # bot_a sees BOTH private doc and shared KB doc with distinct kb_scope/citations.
        hits_a = rag.search(bot_a.id, "高危操作", top_k=6)
        scopes_a = {h["kb_scope"] for h in hits_a}
        assert "private" in scopes_a
        assert "shared" in scopes_a
        shared_hit = next(h for h in hits_a if h["kb_scope"] == "shared")
        assert shared_hit["kb_name"] == "公司安全规范"
        assert "共享库:公司安全规范" in shared_hit["citation"]

        # SearchKnowledgeTool surfaces source tags cleanly.
        tool = SearchKnowledgeTool(bot_a.id, rag_mgr=rag)
        rendered = tool.forward("高危操作")
        assert "(共享库·公司安全规范)" in rendered
        assert "(私有库)" in rendered

        # bot_b does NOT see the unlinked shared KB.
        assert rag.search(bot_b.id, "双人复核", top_k=4) == []

        # Deleting shared KB cascades links and removes docs.
        assert shared.delete_kb(kb["kb_id"]) is True
        assert shared.get_kb(kb["kb_id"]) is None
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


def test_chat_payload_selected_shared_kb_ids_validation():
    from apis.agent_schemas import ChatPayload

    p_default = ChatPayload(message="hi")
    assert p_default.selected_shared_kb_ids is None
    assert p_default.include_private_kb is True

    p_empty = ChatPayload(message="hi", selected_shared_kb_ids=[], include_private_kb=False)
    assert p_empty.selected_shared_kb_ids == []
    assert p_empty.include_private_kb is False

    p_clean = ChatPayload(
        message="hi",
        selected_shared_kb_ids=[" kb_1 ", "kb_1", "", "bad\nctrl", "kb_2"],
    )
    assert p_clean.selected_shared_kb_ids == ["kb_1", "kb_2"]


def test_session_dynamic_shared_kb_selection_and_prompt(tmp_path: Path):
    from core.agent.engine import AgentEngine

    data_dir = str(tmp_path / "data")
    manager = BotManager(data_dir=data_dir)
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    shared = SharedKnowledgeService(rag)

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        bot = manager.create_bot(
            "kb_dyn_bot", "Dyn Bot", avatar="🤖", description="d", base_prompt="p", service_scope="all"
        )
        kb_linked = shared.create_kb("默认运维库", description="默认", owner_subject="local")
        shared.add_document(
            kb_linked["kb_id"],
            "ops.md",
            "# 运维手册\n数据库连接超时请联系默认DBA团队。".encode("utf-8"),
            owner_subject="local",
        )
        shared.link_kb_to_bot(bot.id, kb_linked["kb_id"], issuer="", tenant_id="", owner_subject="")

        kb_extra = shared.create_kb("财务制度库", description="未挂载", owner_subject="local")
        shared.add_document(
            kb_extra["kb_id"],
            "finance.md",
            "# 报销制度\n差旅住宿上限每日600元，需附电子发票。".encode("utf-8"),
            owner_subject="local",
        )

        rag.add_document(
            bot.id,
            "private.md",
            "# 私有备忘\n差旅报销前先找主管阿明审批。".encode("utf-8"),
        )

        # Cross-tenant KB must NOT be reachable even if caller passes its kb_id.
        other_kb = shared.create_kb(
            "外租户机密库",
            description="secret",
            owner_subject="other",
            issuer="https://other.example",
            tenant_id="other_tenant",
        )
        shared.add_document(
            other_kb["kb_id"],
            "secret.md",
            "# 机密\n差旅住宿上限99999元。".encode("utf-8"),
            owner_subject="other",
            issuer="https://other.example",
            tenant_id="other_tenant",
        )

        # 1. Dynamically select unlinked kb_extra + cross-tenant id (ignored) + include private.
        hits = rag.search(
            bot.id,
            "差旅住宿",
            top_k=6,
            shared_kb_ids=[kb_extra["kb_id"], other_kb["kb_id"], "nonexistent_kb"],
            include_private=True,
        )
        kb_names = {h.get("kb_name") for h in hits}
        assert "财务制度库" in kb_names
        assert "外租户机密库" not in kb_names
        assert "默认运维库" not in kb_names

        # 2. Explicit empty shared_kb_ids excludes linked shared KB.
        hits_no_shared = rag.search(
            bot.id,
            "数据库连接超时",
            top_k=6,
            shared_kb_ids=[],
            include_private=True,
        )
        assert all(h.get("kb_scope") != "shared" for h in hits_no_shared)

        # 3. include_private=False excludes private doc.
        hits_only_extra = rag.search(
            bot.id,
            "差旅报销",
            top_k=6,
            shared_kb_ids=[kb_extra["kb_id"]],
            include_private=False,
        )
        assert all(h.get("kb_scope") == "shared" for h in hits_only_extra)
        assert any(h.get("kb_name") == "财务制度库" for h in hits_only_extra)

        # 4. SearchKnowledgeTool respects session-level disable & dynamic selection.
        tool_disabled = SearchKnowledgeTool(
            bot.id, rag_mgr=rag, selected_shared_kb_ids=[], include_private_kb=False
        )
        assert "已临时关闭所有知识库检索" in tool_disabled.forward("差旅")

        tool_extra = SearchKnowledgeTool(
            bot.id, rag_mgr=rag, selected_shared_kb_ids=[kb_extra["kb_id"]], include_private_kb=False
        )
        out = tool_extra.forward("差旅住宿")
        assert "(共享库·财务制度库)" in out
        assert "(私有库)" not in out
        assert "私有库" not in out

        # 5. System prompt reflects dynamically selected KB (using patched global rag_manager).
        import core.agent.rag_manager as rag_mod

        orig_rag = rag_mod.rag_manager
        rag_mod.rag_manager = rag
        try:
            engine = AgentEngine(manager)
            prompt_default = engine.assemble_system_prompt(bot)
            assert "默认运维库" in prompt_default
            assert "财务制度库" not in prompt_default

            prompt_extra = engine.assemble_system_prompt(
                bot,
                selected_shared_kb_ids=[kb_linked["kb_id"], kb_extra["kb_id"]],
                include_private_kb=False,
            )
            assert "默认运维库" in prompt_extra
            assert "财务制度库" in prompt_extra
            assert "本会话临时选用" in prompt_extra
            assert "private.md" not in prompt_extra

            prompt_none = engine.assemble_system_prompt(
                bot, selected_shared_kb_ids=[], include_private_kb=False
            )
            assert "默认运维库" not in prompt_none
            assert "财务制度库" not in prompt_none
            assert "private.md" not in prompt_none
        finally:
            rag_mod.rag_manager = orig_rag

        # Permanent bot link table was NEVER mutated.
        assert shared.list_bot_linked_kb_ids(bot.id, issuer="", tenant_id="", owner_subject="") == [kb_linked["kb_id"]]
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)


def test_shared_kb_config_manual_faq_chunks_reparse_and_batch(tmp_path: Path):
    rag = RagManager(data_root=str(tmp_path / "data" / "bots"))
    shared = SharedKnowledgeService(rag)

    scope = AuthScope("", "", "local")
    t1 = runtime_auth_scope.set(scope)
    t2 = runtime_user_id.set("local")
    try:
        # 1. Create & update KB with kb_type and chunking config.
        kb = shared.create_kb(
            "排障问答库",
            description="测试高级知识库能力",
            tags=["运维", "FAQ"],
            kb_type="faq",
            chunk_size=300,
            chunk_overlap_lines=1,
            owner_subject="local",
        )
        assert kb["kb_type"] == "faq"
        assert kb["chunk_size"] == 300
        assert kb["chunk_overlap_lines"] == 1

        kb_updated = shared.update_kb(kb["kb_id"], chunk_size=220, chunk_overlap_lines=0)
        assert kb_updated is not None
        assert kb_updated["kb_type"] == "faq"
        assert kb_updated["chunk_size"] == 220
        assert kb_updated["chunk_overlap_lines"] == 0

        # 2. Manual Markdown create, detail, and update.
        long_lines = "\n".join(f"第{i}行：数据库连接池告警阈值与排查步骤。" for i in range(1, 25))
        manual_doc = shared.create_manual_document(
            kb["kb_id"],
            "连接池手册",
            long_lines,
            owner_subject="local",
        )
        assert manual_doc["source_type"] == "manual"
        assert manual_doc["chunks_count"] >= 2

        detail = shared.get_document_detail(kb["kb_id"], manual_doc["id"])
        assert detail is not None
        assert detail["editable"] is True
        assert len(detail["chunks"]) == manual_doc["chunks_count"]

        updated_doc = shared.update_manual_document(
            kb["kb_id"],
            manual_doc["id"],
            title="连接池手册v2",
            content="# 连接池说明\n请执行 pg_stat_activity 排查长事务阻塞。\n",
        )
        assert updated_doc is not None
        assert updated_doc["name"] == "连接池手册v2.md"
        assert shared.search_kb(kb["kb_id"], "pg_stat_activity")

        # 3. Chunk edit updates tokens & disabling chunk excludes it from search.
        chunk0 = shared.update_chunk(
            kb["kb_id"],
            manual_doc["id"],
            0,
            title="自定义切片标题",
            content="遇到慢查询请先检查索引与执行计划 EXPLAIN_TOKEN_XYZ。",
        )
        assert chunk0 is not None
        assert chunk0["title"] == "自定义切片标题"
        assert shared.search_kb(kb["kb_id"], "EXPLAIN_TOKEN_XYZ")

        disabled_chunk = shared.update_chunk(kb["kb_id"], manual_doc["id"], 0, enabled=False)
        assert disabled_chunk is not None and disabled_chunk["enabled"] is False
        assert shared.search_kb(kb["kb_id"], "EXPLAIN_TOKEN_XYZ") == []

        # 4. Reparse restores chunks according to current KB chunk_size.
        reparsed = shared.reparse_document(kb["kb_id"], manual_doc["id"])
        assert reparsed is not None
        assert reparsed["chunks_count"] >= 1
        assert shared.search_kb(kb["kb_id"], "pg_stat_activity")

        # 5. FAQ entry with similar questions is searchable cleanly.
        faq_docs = shared.add_faq_entries(
            kb["kb_id"],
            [
                {
                    "question": "如何申请生产只读账号",
                    "similar_questions": ["线上查数权限怎么开"],
                    "answer": "在内部工单系统提交 DBA 只读审批单。",
                }
            ],
            owner_subject="local",
        )
        assert len(faq_docs) == 1
        assert faq_docs[0]["source_type"] == "faq"
        assert shared.search_kb(kb["kb_id"], "线上查数权限")

        # 6. File download path resolves strictly inside the KB files dir.
        fp = shared.get_document_file_path(kb["kb_id"], manual_doc["id"])
        assert fp is not None
        assert Path(fp[0]).is_file()
        assert fp[1] == "连接池手册v2.md"

        # 7. Batch toggle & batch delete.
        ids = [manual_doc["id"], faq_docs[0]["id"]]
        assert shared.batch_toggle_documents(kb["kb_id"], ids, False) == 2
        assert shared.search_kb(kb["kb_id"], "线上查数权限") == []
        assert shared.batch_toggle_documents(kb["kb_id"], ids, True) == 2
        assert shared.search_kb(kb["kb_id"], "线上查数权限")
        assert shared.batch_delete_documents(kb["kb_id"], ids) == 2
        assert shared.list_documents(kb["kb_id"]) == []
    finally:
        runtime_user_id.reset(t2)
        runtime_auth_scope.reset(t1)
