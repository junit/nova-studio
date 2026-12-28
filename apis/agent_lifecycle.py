"""Memory, guideline, and script-skill lifecycle routes for agent bots."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core.agent.bot_manager import ResourceQuotaExceeded
from core.agent.risk import matching_confirmation_paths, resolve_api
from core.agent.tools import RunScriptSkillTool, _validate_skill_ast
from core.auth import CurrentUser, current_user, require_operator
from core.tim_client import TimClient

from . import agent_dependencies
from .agent_dependencies import (
    require_bot_access,
    require_bot_definition_editor,
)
from .agent_schemas import (
    BatchDeleteGuidelinesPayload,
    BatchDeleteMemoriesPayload,
    DistillScriptSkillPayload,
    ExperienceCommitPayload,
    ExperienceDistillPayload,
    GuidelineCreatePayload,
    GuidelineReplacePayload,
    MemoryPayload,
    RollbackSkillPayload,
    RunScriptSkillPayload,
    SaveScriptSkillPayload,
    ScanScriptSkillDraftPayload,
)

router = APIRouter()


@router.get(
    "/bots/{bot_id}/memory",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_memories(bot_id: str):
    """获取指定智能体的长期记忆"""
    return {
        "memories": [
            item.model_dump()
            for item in agent_dependencies.bot_manager.list_memories(bot_id)
        ]
    }


@router.post(
    "/bots/{bot_id}/memory",
    dependencies=[Depends(require_bot_access)],
)
def add_or_update_memory(
    bot_id: str,
    payload: MemoryPayload,
):
    """保存或更新长期记忆"""
    try:
        item = agent_dependencies.bot_manager.save_memory(
            bot_id,
            payload.key,
            payload.content,
        )
    except ResourceQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return {"success": True, "memory": item.model_dump()}


@router.get(
    "/bots/{bot_id}/memory/tombstones",
    dependencies=[Depends(require_bot_access)],
)
def list_memory_tombstones(bot_id: str):
    """获取当前智能体已遗忘屏蔽的记忆墓碑列表（防自动重加记录）。"""
    return {
        "success": True,
        "tombstones": agent_dependencies.bot_manager.list_memory_tombstones(bot_id),
    }


@router.delete(
    "/bots/{bot_id}/memory/tombstones/{key}",
    dependencies=[Depends(require_bot_access)],
)
def clear_memory_tombstone(
    bot_id: str,
    key: str,
    user: CurrentUser = Depends(current_user),
):
    """解除指定记忆键的遗忘屏蔽（误删后允许助手重新记住该信息）。"""
    cleared = agent_dependencies.bot_manager.clear_memory_tombstone(bot_id, key)
    if not cleared:
        raise HTTPException(status_code=404, detail="未找到对应的已遗忘记忆记录")
    agent_dependencies._write_agent_audit(
        user,
        action="agent.memory.tombstone_clear",
        bot_id=bot_id,
        metadata={"key": key},
    )
    return {"success": True, "cleared": True, "key": key}


@router.delete(
    "/bots/{bot_id}/memory/{key}",
    dependencies=[Depends(require_bot_access)],
)
def delete_memory(bot_id: str, key: str):
    """删除长期记忆"""
    removed = agent_dependencies.bot_manager.delete_memory(bot_id, key)
    return {"success": removed}



@router.post(
    "/bots/{bot_id}/memories/batch-delete",
    dependencies=[Depends(require_bot_access)],
)
def batch_delete_memories(
    bot_id: str,
    payload: BatchDeleteMemoriesPayload,
    user: CurrentUser = Depends(current_user),
):
    """批量删除长期事实记忆"""
    requested = list(dict.fromkeys(str(k).strip() for k in payload.keys if str(k).strip()))
    deleted_keys: list[str] = []
    not_found_keys: list[str] = []
    for k in requested:
        if agent_dependencies.bot_manager.delete_memory(bot_id, k):
            deleted_keys.append(k)
        else:
            not_found_keys.append(k)
    agent_dependencies._write_agent_audit(
        user,
        action="agent.memory.batch_delete",
        bot_id=bot_id,
        metadata={"requested_count": len(requested), "deleted_count": len(deleted_keys)},
    )
    return {
        "success": True,
        "deleted_keys": deleted_keys,
        "deleted_count": len(deleted_keys),
        "not_found_keys": not_found_keys,
    }


@router.get(
    "/bots/{bot_id}/guidelines",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_guidelines(bot_id: str):
    """获取指定智能体的提示词自我强化准则"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"guidelines": [item.model_dump() for item in bot.learned_guidelines]}


@router.post(
    "/bots/{bot_id}/guidelines",
    dependencies=[Depends(require_bot_definition_editor)],
)
def add_guideline(
    bot_id: str,
    payload: GuidelineCreatePayload,
):
    """手动或代添加行为准则"""
    try:
        guideline = agent_dependencies.bot_manager.add_learned_guideline(
            bot_id,
            payload.instruction,
            payload.reason or "",
        )
    except ResourceQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not guideline:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"success": True, "guideline": guideline.model_dump()}


@router.put(
    "/bots/{bot_id}/guidelines/{guideline_id}",
    dependencies=[Depends(require_bot_definition_editor)],
)
def replace_guideline(
    bot_id: str,
    guideline_id: str,
    payload: GuidelineReplacePayload,
):
    """替换某条增强准则并校验读取时的旧内容"""
    try:
        guideline = agent_dependencies.bot_manager.replace_learned_guideline(
            bot_id,
            guideline_id,
            payload.instruction,
            payload.reason or "",
            expected_instruction=payload.expected_instruction,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if guideline is None:
        raise HTTPException(status_code=404, detail="行为准则不存在")
    return {"success": True, "guideline": guideline.model_dump()}


@router.delete(
    "/bots/{bot_id}/guidelines/{guideline_id}",
    dependencies=[Depends(require_bot_definition_editor)],
)
def delete_guideline(bot_id: str, guideline_id: str):
    """删除某条增强准则"""
    removed = agent_dependencies.bot_manager.remove_learned_guideline(
        bot_id,
        guideline_id,
    )
    return {"success": removed}



@router.post(
    "/bots/{bot_id}/guidelines/batch-delete",
    dependencies=[Depends(require_bot_definition_editor)],
)
def batch_delete_guidelines(
    bot_id: str,
    payload: BatchDeleteGuidelinesPayload,
    user: CurrentUser = Depends(current_user),
):
    """批量删除行为准则"""
    requested = list(dict.fromkeys(str(g).strip() for g in payload.guideline_ids if str(g).strip()))
    deleted_ids: list[str] = []
    not_found_ids: list[str] = []
    for gid in requested:
        if agent_dependencies.bot_manager.remove_learned_guideline(bot_id, gid):
            deleted_ids.append(gid)
        else:
            not_found_ids.append(gid)
    agent_dependencies._write_agent_audit(
        user,
        action="agent.guideline.batch_delete",
        bot_id=bot_id,
        metadata={"requested_count": len(requested), "deleted_count": len(deleted_ids)},
    )
    return {
        "success": True,
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
        "not_found_ids": not_found_ids,
    }


@router.get(
    "/bots/{bot_id}/script-skills",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_skills(bot_id: str):
    """获取指定智能体沉淀的技能列表"""
    skills = agent_dependencies.bot_manager.list_script_skills(bot_id)
    return {"script_skills": [skill.model_dump() for skill in skills]}


@router.post(
    "/bots/{bot_id}/script-skills",
    dependencies=[Depends(require_bot_access)],
)
def create_or_save_script_skill(
    bot_id: str,
    payload: SaveScriptSkillPayload,
):
    """保存通过静态检查的脚本，保存不代表业务验证通过。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    try:
        _validate_skill_ast(payload.python_code)
    except (SyntaxError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"技能代码预检失败: {exc}",
        ) from exc

    from core.agent.skill_security_scan import format_scan_report, scan_script_skill

    scan_report = scan_script_skill(
        payload.python_code,
        high_risk_keywords=agent_dependencies.bot_manager.get_high_risk_keywords(),
    )
    if scan_report.verdict == "dangerous":
        raise HTTPException(
            status_code=422,
            detail=f"技能代码未通过静态安全扫描：{format_scan_report(scan_report)}",
        )

    try:
        skill = agent_dependencies.bot_manager.save_script_skill(
            bot_id=bot_id,
            name=payload.name,
            description=payload.description,
            code=payload.python_code,
            input_schema=payload.input_schema,
            schema_format=payload.schema_format,
            expected_revision=payload.expected_revision,
        )
    except ValueError as exc:
        from core.extensions.store import ExtensionConflict

        raise HTTPException(
            status_code=409 if isinstance(exc, ExtensionConflict) else 422,
            detail=str(exc),
        ) from exc
    return {"success": True, "skill": skill.model_dump(), "security_scan": scan_report.to_dict()}


@router.post(
    "/bots/{bot_id}/script-skills/security-scan-draft",
    dependencies=[Depends(require_bot_access)],
)
def scan_script_skill_draft(
    bot_id: str,
    payload: ScanScriptSkillDraftPayload,
):
    """在保存前对草稿代码执行 AST 预检与静态安全扫描。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    ast_error: str | None = None
    try:
        _validate_skill_ast(payload.python_code)
    except (SyntaxError, ValueError) as exc:
        ast_error = str(exc)

    from core.agent.skill_security_scan import scan_script_skill

    report = scan_script_skill(
        payload.python_code,
        high_risk_keywords=agent_dependencies.bot_manager.get_high_risk_keywords(),
    )
    return {
        "success": True,
        "ast_error": ast_error,
        "security_scan": report.to_dict(),
    }


@router.post(
    "/bots/{bot_id}/script-skills/distill",
    dependencies=[Depends(require_bot_access)],
)
def distill_bot_script_skill(
    bot_id: str,
    payload: DistillScriptSkillPayload,
):
    """从排障会话内容与代码步骤提炼可审核的脚本技能草案。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    from core.agent.skill_distill import distill_script_skill_draft

    existing_names = {
        skill.name
        for skill in agent_dependencies.bot_manager.list_script_skills(bot_id)
    }
    result = distill_script_skill_draft(
        user_prompt=payload.user_prompt,
        assistant_content=payload.assistant_content,
        code_blocks=[block.model_dump() for block in payload.code_blocks],
        existing_names=existing_names,
        high_risk_keywords=agent_dependencies.bot_manager.get_high_risk_keywords(),
    )
    return {"success": True, **result}


@router.post(
    "/bots/{bot_id}/experience/distill",
    dependencies=[Depends(require_bot_access)],
)
def distill_bot_experience(
    bot_id: str,
    payload: ExperienceDistillPayload,
):
    """从单轮排障对话提炼三库联动候选经验（技能草稿 / 行为准则 / 长期记忆 / 知识库复盘文档）。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    from core.agent.experience_hub import distill_turn_experience

    result = distill_turn_experience(
        user_prompt=payload.user_prompt,
        assistant_content=payload.assistant_content,
        code_blocks=[block if isinstance(block, dict) else block.model_dump() for block in payload.code_blocks],
        existing_memories=agent_dependencies.bot_manager.list_memories(bot_id),
        existing_guidelines=bot.learned_guidelines,
        existing_skills=agent_dependencies.bot_manager.list_script_skills(bot_id),
        high_risk_keywords=agent_dependencies.bot_manager.get_high_risk_keywords(),
    )
    return {"success": True, **result}


@router.post(
    "/bots/{bot_id}/experience/commit",
    dependencies=[Depends(require_bot_access)],
)
def commit_bot_experience(
    bot_id: str,
    payload: ExperienceCommitPayload,
    user: CurrentUser = Depends(current_user),
):
    """批量将审核确认的经验沉淀到长期记忆、行为准则与私有知识库。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    saved_memories: list[dict] = []
    saved_guidelines: list[dict] = []
    saved_doc: dict | None = None
    warnings: list[str] = []

    for mem in payload.memories:
        try:
            item = agent_dependencies.bot_manager.save_memory(
                bot_id, mem.key.strip(), mem.content.strip()
            )
            saved_memories.append(item.model_dump())
        except Exception as exc:
            warnings.append(f"记忆「{mem.key}」写入失败: {exc}")

    if payload.guidelines:
        can_edit_def = agent_dependencies.bot_manager.can_edit_bot_definition(
            bot,
            user_id=user.subject,
            is_admin=user.is_admin,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
        )

        if not can_edit_def:
            warnings.append("当前权限不可修改该智能体的行为准则，已跳过准则写入")
        else:
            for g in payload.guidelines:
                try:
                    gl = agent_dependencies.bot_manager.add_learned_guideline(
                        bot_id, g.instruction.strip(), (g.reason or "").strip()
                    )
                    if gl is not None:
                        saved_guidelines.append(gl.model_dump())
                except Exception as exc:
                    warnings.append(f"准则写入失败: {exc}")

    if payload.knowledge_doc is not None:
        if getattr(bot, "visibility", "private") == "public":
            warnings.append("公共智能体不支持写入私有知识库，已跳过文档沉淀")
        else:
            from core.agent.rag_manager import rag_manager as _rag_mgr

            doc_info = payload.knowledge_doc
            fname = doc_info.filename.strip() or "experience_postmortem.md"
            if not fname.lower().endswith((".md", ".txt")):
                fname = f"{fname}.md"
            try:
                saved_doc = _rag_mgr.add_document(
                    bot_id,
                    fname,
                    doc_info.content.encode("utf-8"),
                    tags=list(doc_info.tags or ["经验复盘"]),
                )
            except Exception as exc:
                warnings.append(f"知识库文档写入失败: {exc}")

    return {
        "success": True,
        "saved_memories": saved_memories,
        "saved_guidelines": saved_guidelines,
        "saved_knowledge_doc": saved_doc,
        "warnings": warnings,
    }


@router.get(
    "/bots/{bot_id}/experience/search",
    dependencies=[Depends(require_bot_access)],
)
def search_bot_experience(
    bot_id: str,
    q: str = Query(default="", max_length=500),
    sources: str = Query(default="", max_length=120),
):
    """联动检索当前智能体的脚本技能、行为准则、长期记忆与私有知识库。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    from core.agent.experience_hub import recall_unified_experience
    from core.agent.rag_manager import rag_manager as _rag_mgr

    source_list = [s.strip() for s in sources.split(",") if s.strip()] or None
    res = recall_unified_experience(
        query=q,
        bot_id=bot_id,
        memories=agent_dependencies.bot_manager.list_memories(bot_id),
        guidelines=bot.learned_guidelines,
        skills=agent_dependencies.bot_manager.list_script_skills(bot_id),
        rag_manager_obj=_rag_mgr,
        knowledge_enabled=True,
        sources_filter=source_list,
        skip_static_dedup=True,
    )
    return {"success": True, "query": q, "counts": res["counts"], "hits": res["hits"]}


@router.post(
    "/bots/{bot_id}/script-skills/{name}/security-scan",
    dependencies=[Depends(require_bot_access)],
)
def scan_bot_script_skill(bot_id: str, name: str):
    """对指定已保存脚本技能执行实时静态安全扫描。"""
    from core.agent.skill_security_scan import scan_script_skill

    skill = agent_dependencies.bot_manager.get_script_skill(bot_id, name)
    if not skill:
        raise HTTPException(status_code=404, detail="技能不存在")
    report = scan_script_skill(
        skill.code,
        high_risk_keywords=agent_dependencies.bot_manager.get_high_risk_keywords(),
    )
    return {"success": True, "name": skill.name, "security_scan": report.to_dict()}


@router.get(
    "/bots/{bot_id}/script-skills/{name}",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_skill(bot_id: str, name: str):
    """获取指定技能代码与入参"""
    skill = agent_dependencies.bot_manager.get_script_skill(bot_id, name)
    if not skill:
        raise HTTPException(status_code=404, detail="技能不存在")
    return {"skill": skill.model_dump()}


@router.get(
    "/bots/{bot_id}/script-skills/{name}/versions",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_skill_versions(bot_id: str, name: str):
    return {
        "versions": [
            {
                key: value
                for key, value in version.items()
                if key not in {"code_uri", "code_sha256"}
            }
            for version in agent_dependencies.bot_manager.list_script_skill_versions(
                bot_id,
                name,
            )
        ]
    }


@router.get(
    "/bots/{bot_id}/script-skills/{name}/versions/{revision}",
    dependencies=[Depends(require_bot_access)],
)
def read_script_skill_version(bot_id: str, name: str, revision: int):
    from core.extensions.skill_review import script_skill_version
    from core.extensions.store import ExtensionNotFound

    try:
        with agent_dependencies.bot_manager._history_storage_lock(bot_id):
            version, code = script_skill_version(
                agent_dependencies.bot_manager,
                bot_id,
                name,
                revision,
            )
        metadata = {
            key: value
            for key, value in version.items()
            if key not in {"code_uri", "code_sha256"}
        }
        return {"skill": {**metadata, "code": code}}
    except ExtensionNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@router.post(
    "/bots/{bot_id}/script-skills/{name}/rollback",
    dependencies=[Depends(require_bot_access)],
)
def rollback_bot_skill(
    bot_id: str,
    name: str,
    payload: RollbackSkillPayload,
):
    from core.extensions.store import ExtensionConflict

    try:
        skill = agent_dependencies.bot_manager.rollback_script_skill(
            bot_id,
            name,
            payload.revision,
            payload.expected_revision,
        )
        return {"success": True, "skill": skill.model_dump()}
    except ValueError as exc:
        raise HTTPException(
            status_code=409 if isinstance(exc, ExtensionConflict) else 422,
            detail=str(exc),
        ) from exc


@router.delete(
    "/bots/{bot_id}/script-skills/{name}/versions/{revision}",
    dependencies=[Depends(require_bot_access)],
)
def archive_bot_skill_version(bot_id: str, name: str, revision: int):
    """Explicitly release one historical script version and keep the current one."""
    if revision < 1:
        raise HTTPException(status_code=422, detail="版本必须为正整数")
    try:
        agent_dependencies.bot_manager.archive_script_skill_version(
            bot_id,
            name,
            revision,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True}


@router.get(
    "/bots/{bot_id}/script-skills/{name}/package-draft",
    dependencies=[Depends(require_bot_access)],
)
def script_skill_package_draft(
    bot_id: str,
    name: str,
    revision: int = Query(ge=1),
):
    from core.extensions.bundles import package_name_from
    from core.extensions.skill_review import script_skill_version
    from core.extensions.store import ExtensionNotFound

    try:
        with agent_dependencies.bot_manager._history_storage_lock(bot_id):
            metadata, code = script_skill_version(
                agent_dependencies.bot_manager,
                bot_id,
                name,
                revision,
            )
    except ExtensionNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except (OSError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from None

    package_name = package_name_from(name)
    markdown = (
        "---\nname: "
        + json.dumps(package_name, ensure_ascii=False)
        + "\ndescription: "
        + json.dumps(
            metadata.get("description") or name,
            ensure_ascii=False,
        )
        + "\n---\n\n# "
        + package_name
        + "\n\n调用 scripts/"
        + name
        + ".py；参数契约如下。\n\n```json\n"
        + json.dumps(
            {
                "schema_format": metadata.get("schema_format"),
                "input_schema": metadata.get("input_schema", {}),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n```\n\n"
        + "Python 使用平台受控运行时；包内文件通过 read_package_file(path, encoding='utf-8') 读取。\n"
        + "发布前请检查说明、参数和平台工具依赖。\n"
    )
    return {
        "markdown": markdown,
        "files": {"scripts/" + name + ".py": code},
        "source_revision": revision,
        "state": "draft",
    }


@router.post(
    "/bots/{bot_id}/script-skills/{name}/run",
    dependencies=[
        Depends(require_bot_access),
        Depends(require_operator),
    ],
)
def run_bot_skill(
    bot_id: str,
    name: str,
    payload: RunScriptSkillPayload,
    _user=Depends(require_operator),
):
    """手动测试运行某个技能"""
    tim_client = TimClient()
    approved_paths = {
        path.strip().lower()
        for path in payload.approved_high_risk_paths
        if path and path.strip()
    }

    def approve_specific_high_risk_call(approval: dict) -> str:
        if not payload.confirm_high_risk:
            return "reject"
        api_path = str(approval.get("api_path", "")).strip()
        api_meta = resolve_api(api_path)
        accepted = matching_confirmation_paths(api_path, api_meta)
        accepted.update(
            str(item).strip().lower()
            for item in (approval.get("api_paths") or [])
            if str(item).strip()
        )
        accepted.update(
            str(approval.get(key, "")).strip().lower()
            for key in ("api_id", "canonical_action")
            if str(approval.get(key, "")).strip()
        )
        return "approve" if accepted & approved_paths else "reject"

    runner = RunScriptSkillTool(
        bot_id,
        agent_dependencies.bot_manager,
        tim_client,
        approval_requester=approve_specific_high_risk_call,
    )
    return runner.run(
        name,
        payload.kwargs,
        expected_revision=payload.expected_revision,
    )


@router.delete(
    "/bots/{bot_id}/script-skills/{name}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_skill(
    bot_id: str,
    name: str,
    expected_revision: int | None = Query(default=None, ge=1),
):
    """删除技能"""
    try:
        removed = agent_dependencies.bot_manager.delete_script_skill(
            bot_id,
            name,
            expected_revision=expected_revision,
        )
    except ValueError as exc:
        from core.extensions.store import ExtensionConflict

        raise HTTPException(
            status_code=409 if isinstance(exc, ExtensionConflict) else 422,
            detail=str(exc),
        ) from exc
    return {"success": removed}


def _evolution_store():
    from core.agent.evolution import EvolutionStore

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    return EvolutionStore(db_path)


@router.get(
    "/bots/{bot_id}/evolution/proposals",
    dependencies=[Depends(require_bot_access)],
)
def list_evolution_proposals(
    bot_id: str,
    status: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    user: CurrentUser = Depends(current_user),
):
    """查询智能体回合后自进化生成的技能提案及评测门控验证结果。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    store = _evolution_store()
    proposals = store.list_proposals(
        bot_id=bot_id,
        status=status,
        limit=limit,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    scope_state = store.get_scope_state(
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {"success": True, "proposals": proposals, "scope_state": scope_state}


@router.post(
    "/bots/{bot_id}/evolution/proposals/{proposal_id}/accept",
    dependencies=[Depends(require_bot_access)],
)
def accept_evolution_proposal(
    bot_id: str,
    proposal_id: str,
    user: CurrentUser = Depends(current_user),
):
    """采纳自进化技能提案并写入脚本技能库，同时重置静默退避。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    store = _evolution_store()
    proposal = store.get_proposal(
        proposal_id,
        bot_id=bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if not proposal:
        raise HTTPException(status_code=404, detail="提案不存在")
    draft = proposal.get("draft") or {}
    skill_name = str(draft.get("name") or proposal.get("target_skill_name") or "").strip()
    description = str(draft.get("description") or "").strip()
    python_code = str(draft.get("python_code") or "").strip()
    input_schema = draft.get("input_schema") if isinstance(draft.get("input_schema"), dict) else {}
    if not skill_name or not python_code:
        raise HTTPException(status_code=422, detail="提案缺少有效技能名称或代码")
    try:
        saved_skill = agent_dependencies.bot_manager.save_script_skill(
            bot_id=bot_id,
            name=skill_name,
            description=description,
            code=python_code,
            input_schema=input_schema,
            schema_format=str(draft.get("schema_format") or "description-map"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    accepted = store.accept_proposal(
        proposal_id,
        bot_id=bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {
        "success": True,
        "proposal": accepted,
        "skill": saved_skill.model_dump(),
    }


@router.post(
    "/bots/{bot_id}/evolution/proposals/{proposal_id}/dismiss",
    dependencies=[Depends(require_bot_access)],
)
def dismiss_evolution_proposal(
    bot_id: str,
    proposal_id: str,
    user: CurrentUser = Depends(current_user),
):
    """关闭自进化技能提案，永久静默该会话并递增跨会话指数退避。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    store = _evolution_store()
    dismissed = store.dismiss_proposal(
        proposal_id,
        bot_id=bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if not dismissed:
        raise HTTPException(status_code=404, detail="提案不存在")
    return {"success": True, "proposal": dismissed}


@router.post(
    "/bots/{bot_id}/memory/consolidate",
    dependencies=[Depends(require_bot_access)],
)
def consolidate_bot_memory(
    bot_id: str,
    dry_run: bool = Query(default=False),
    ttl_days: int = Query(default=90, ge=1, le=3650),
    user: CurrentUser = Depends(current_user),
):
    """执行三层睡眠记忆整理（L1 去重过期 -> L2 聚类留存 -> L3 边界合并），并记录可撤销快照。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    from core.agent.evolution import apply_sleep_consolidation

    report = apply_sleep_consolidation(
        agent_dependencies.bot_manager,
        bot_id,
        dry_run=dry_run,
        ttl_days=ttl_days,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {"success": True, **report}


@router.get(
    "/bots/{bot_id}/memory/consolidate/history",
    dependencies=[Depends(require_bot_access)],
)
def list_memory_consolidation_history(
    bot_id: str,
    limit: int = Query(default=10, ge=1, le=50),
    user: CurrentUser = Depends(current_user),
):
    """查询智能体记忆整理历史快照（用于一键撤销）。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    if not db_path:
        return {"success": True, "history": []}
    from core.agent.evolution import MemoryConsolidationHistoryStore

    rows = MemoryConsolidationHistoryStore(db_path).list_history(
        bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
        limit=limit,
    )
    return {"success": True, "history": rows}


@router.post(
    "/bots/{bot_id}/memory/consolidate/{history_id}/undo",
    dependencies=[Depends(require_bot_access)],
)
def undo_bot_memory_consolidation(
    bot_id: str,
    history_id: str,
    user: CurrentUser = Depends(current_user),
):
    """撤销指定的一次睡眠记忆整理，恢复被移除或合并前的记忆条目。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    from core.agent.evolution import undo_sleep_consolidation

    try:
        result = undo_sleep_consolidation(
            agent_dependencies.bot_manager,
            bot_id,
            history_id,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, **result}


class PatrolConfigPayload(BaseModel):
    enabled: bool = False
    interval_minutes: int = Field(default=240, ge=15, le=1440)
    focus: str = Field(default="", max_length=1000)


def _patrol_store():
    from core.agent.proactive_patrol import ProactivePatrolStore

    db_path = getattr(getattr(agent_dependencies.bot_manager, "metadata_store", None), "path", None)
    return ProactivePatrolStore(db_path)


@router.get(
    "/bots/{bot_id}/patrol",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_patrol(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """查询智能体定时只读巡检配置与待处理建议列表。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    store = _patrol_store()
    config = store.get_config(
        bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    suggestions = store.list_suggestions(
        bot_id,
        status="open",
        limit=20,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {"success": True, "config": config, "suggestions": suggestions}


@router.put(
    "/bots/{bot_id}/patrol",
    dependencies=[Depends(require_bot_access)],
)
def update_bot_patrol(
    bot_id: str,
    payload: PatrolConfigPayload,
    user: CurrentUser = Depends(current_user),
):
    """更新智能体定时只读巡检配置。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    store = _patrol_store()
    config = store.upsert_config(
        bot_id,
        enabled=payload.enabled,
        interval_minutes=payload.interval_minutes,
        focus=payload.focus,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    return {"success": True, "config": config}


@router.post(
    "/bots/{bot_id}/patrol/run",
    dependencies=[Depends(require_bot_access)],
)
def run_bot_patrol_now(
    bot_id: str,
    user: CurrentUser = Depends(current_user),
):
    """立即执行一次严格只读、不污染会话历史的主动巡检。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    from core.agent.proactive_patrol import run_bot_read_only_patrol

    store = _patrol_store()
    try:
        outcome = run_bot_read_only_patrol(
            bot_id,
            store=store,
            bot_manager=agent_dependencies.bot_manager,
            engine=agent_dependencies.agent_engine,
            issuer=user.issuer,
            tenant_id=user.tenant_id,
            owner_subject=user.subject,
            is_admin=user.is_admin,
            is_operator=user.is_operator,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"巡检执行失败: {exc}") from None
    return {"success": True, **outcome}


@router.post(
    "/bots/{bot_id}/suggestions/{suggestion_id}/accept",
    dependencies=[Depends(require_bot_access)],
)
def accept_patrol_suggestion(
    bot_id: str,
    suggestion_id: str,
    user: CurrentUser = Depends(current_user),
):
    """采纳一条主动巡检建议（标记为已启动处理并返回建议指令）。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    item = _patrol_store().accept_suggestion(
        suggestion_id,
        bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if not item:
        raise HTTPException(status_code=404, detail="建议不存在")
    return {"success": True, "suggestion": item}


@router.post(
    "/bots/{bot_id}/suggestions/{suggestion_id}/dismiss",
    dependencies=[Depends(require_bot_access)],
)
def dismiss_patrol_suggestion(
    bot_id: str,
    suggestion_id: str,
    user: CurrentUser = Depends(current_user),
):
    """忽略一条主动巡检建议（后续巡检不再重复提醒）。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    item = _patrol_store().dismiss_suggestion(
        suggestion_id,
        bot_id,
        issuer=user.issuer,
        tenant_id=user.tenant_id,
        owner_subject=user.subject,
    )
    if not item:
        raise HTTPException(status_code=404, detail="建议不存在")
    return {"success": True, "suggestion": item}
