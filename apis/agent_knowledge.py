"""Knowledge-base lifecycle routes for agent bots."""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import agent_dependencies
from .agent_dependencies import require_bot_access, require_bot_definition_editor
from .agent_schemas import (
    BatchDeleteKnowledgePayload,
    BatchReparseDocsPayload,
    ChunkerPreviewPayload,
    KnowledgeRetrievalSettingsPayload,
    SearchKnowledgePayload,
    ToggleKnowledgePayload,
)

router = APIRouter()

MAX_KNOWLEDGE_UPLOAD_BYTES = 20 * 1024 * 1024


@router.get(
    "/bots/{bot_id}/knowledge/docs",
    dependencies=[Depends(require_bot_access)],
)
def list_bot_knowledge_docs(bot_id: str):
    """获取指定智能体挂载的所有企业知识库与手册文档"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    from core.agent.rag_embeddings import resolve_rag_runtime_configs

    docs = agent_dependencies.rag_manager.list_documents(bot_id)
    emb_cfg, rerank_cfg = resolve_rag_runtime_configs(agent_dependencies.bot_manager)
    emb_enabled = bool(emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url"))
    active_model = str(emb_cfg.get("model_name") or "").strip() if emb_enabled else ""
    stale_docs = 0
    if emb_enabled and active_model:
        for d in docs:
            if d.get("index_status") in {"indexing", "failed"}:
                continue
            if d.get("enabled") is False or str(d.get("status") or "").upper() == "DISABLED":
                continue
            if not d.get("vector_indexed") or str(d.get("embedding_model") or "").strip() != active_model:
                stale_docs += 1
    return {
        "docs": docs,
        "retrieval_status": {
            "embedding_configured": emb_enabled,
            "embedding_model": active_model,
            "rerank_configured": bool(
                rerank_cfg.get("enabled") and rerank_cfg.get("model_name") and rerank_cfg.get("base_url")
            ),
            "stale_vector_docs_count": stale_docs,
        },
        "retrieval_settings": bot.knowledge_retrieval.model_dump(),
    }


@router.get(
    "/bots/{bot_id}/knowledge/settings",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_knowledge_settings(bot_id: str):
    """获取当前智能体的知识库检索与自动召回参数"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return {"retrieval_settings": bot.knowledge_retrieval.model_dump()}


@router.put(
    "/bots/{bot_id}/knowledge/settings",
    dependencies=[Depends(require_bot_definition_editor)],
)
def update_bot_knowledge_settings(
    bot_id: str,
    payload: KnowledgeRetrievalSettingsPayload,
):
    """更新当前智能体的知识库检索与自动召回参数"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")
    updates = payload.model_dump(exclude_none=True)
    if updates:
        bot.knowledge_retrieval = bot.knowledge_retrieval.model_copy(update=updates)
        agent_dependencies.bot_manager.save_bot(bot)
    return {"success": True, "retrieval_settings": bot.knowledge_retrieval.model_dump()}


@router.post(
    "/bots/{bot_id}/knowledge/upload",
    dependencies=[Depends(require_bot_access)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {"file": {"type": "string", "format": "binary"}},
                    }
                }
            },
        }
    },
)
async def upload_bot_knowledge_doc(
    bot_id: str,
    request: Request,
    async_index: bool | None = Query(default=None, description="是否启用后台异步切片建索引"),
):
    """上传并挂载业务规范文档或排障手册。"""
    from starlette.formparsers import MultiPartException, MultiPartParser

    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="智能体不存在")

    maximum = MAX_KNOWLEDGE_UPLOAD_BYTES + 1024 * 1024
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise HTTPException(status_code=413, detail="知识库文档超过 20 MiB 限制")
        body.extend(chunk)

    async def _stream():
        yield bytes(body)

    try:
        form = await MultiPartParser(request.headers, _stream(), max_files=1, max_fields=3).parse()
    except (MultiPartException, ValueError):
        raise HTTPException(status_code=400, detail="上传表单无效，请使用 file 字段上传（可选 relative_path / folder_path）") from None
    finally:
        del body
    relative_path = ""
    folder_path = ""
    try:
        items = form.multi_items()
        file_obj = None
        for field_name, field_value in items:
            if field_name == "file" and hasattr(field_value, "read"):
                if file_obj is not None:
                    raise HTTPException(status_code=400, detail="单次上传仅支持一个 file 字段")
                file_obj = field_value
            elif field_name == "relative_path" and isinstance(field_value, str):
                relative_path = field_value
            elif field_name == "folder_path" and isinstance(field_value, str):
                folder_path = field_value
            else:
                raise HTTPException(status_code=400, detail="上传表单包含不支持的字段")
        if file_obj is None:
            raise HTTPException(status_code=400, detail="请使用 file 字段上传文档")
        raw_filename = getattr(file_obj, "filename", "") or "unknown_doc.txt"
        from core.agent.shared_kb import extract_folder_and_filename

        try:
            resolved_folder, filename = extract_folder_and_filename(
                raw_filename,
                relative_path=relative_path,
                folder_path=folder_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        extension = os.path.splitext(filename)[1].lower()
        if extension == ".xls":
            raise HTTPException(
                status_code=422,
                detail="不支持旧版 .xls 格式，请另存为 .xlsx 后重新上传",
            )
        if extension == ".doc":
            raise HTTPException(
                status_code=422,
                detail="不支持旧版 .doc 格式，请另存为 .docx 后重新上传",
            )
        if extension == ".ppt":
            raise HTTPException(
                status_code=422,
                detail="不支持旧版 .ppt 格式，请另存为 .pptx 后重新上传",
            )
        content = await file_obj.read(MAX_KNOWLEDGE_UPLOAD_BYTES + 1)
    finally:
        await form.close()
    if len(content) > MAX_KNOWLEDGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="知识库文档超过 20 MiB 限制")
    if not content:
        raise HTTPException(status_code=400, detail="上传文件内容为空")

    use_async = agent_dependencies.rag_manager.should_async_index(
        filename, len(content), async_index
    )
    if use_async:
        try:
            doc_meta = await run_in_threadpool(
                agent_dependencies.rag_manager.enqueue_document,
                bot_id,
                filename,
                content,
                folder_path=resolved_folder,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "success": True,
            "async_indexing": True,
            "message": f"文档《{filename}》已上传，正在后台切片建索引",
            "doc": doc_meta,
        }

    try:
        doc_meta = await run_in_threadpool(
            agent_dependencies.rag_manager.add_document,
            bot_id,
            filename,
            content,
            folder_path=resolved_folder,
        )
    except Exception as exc:
        agent_dependencies.logger.warning(
            "Knowledge document indexing failed for bot %s: %s",
            bot_id,
            exc,
        )
        raise HTTPException(
            status_code=422,
            detail=f"知识库文档无法建立索引: {exc}",
        ) from exc
    return {
        "success": True,
        "async_indexing": False,
        "message": (
            f"文档《{filename}》已成功挂载并构建 RAG 索引"
            f"（生成 {doc_meta.get('chunks_count')} 个检索切片）"
        ),
        "doc": doc_meta,
    }


@router.put(
    "/bots/{bot_id}/knowledge/docs/{doc_id}",
    dependencies=[Depends(require_bot_access)],
)
def update_bot_knowledge_doc(
    bot_id: str,
    doc_id: str,
    payload: ToggleKnowledgePayload,
):
    """启用或禁用某篇文档参与 RAG 语义检索"""
    try:
        updated = agent_dependencies.rag_manager.toggle_document(
            bot_id,
            doc_id,
            payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/knowledge/docs/{doc_id}/retry",
    dependencies=[Depends(require_bot_access)],
)
def retry_bot_knowledge_doc(bot_id: str, doc_id: str):
    """重试失败或中断的知识库文档后台索引任务"""
    try:
        doc_meta = agent_dependencies.rag_manager.retry_document(bot_id, doc_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc_meta is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc_meta}


@router.post(
    "/bots/{bot_id}/knowledge/reindex",
    dependencies=[Depends(require_bot_access)],
)
def reindex_bot_knowledge_embeddings(bot_id: str):
    """为当前智能体已启用文档补建/重建向量索引"""
    try:
        summary = agent_dependencies.rag_manager.reindex_embeddings(bot_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"success": True, **summary}


@router.post(
    "/bots/{bot_id}/knowledge/reparse-all",
    dependencies=[Depends(require_bot_access)],
)
async def reparse_bot_knowledge_docs_batch(
    bot_id: str,
    payload: BatchReparseDocsPayload | None = None,
    async_reparse: bool = Query(default=False, description="是否交由后台异步队列执行重解析"),
):
    """批量或全量从原文件重新解析当前智能体知识库文档"""
    doc_ids = payload.doc_ids if payload is not None else None
    try:
        target_fn = (
            agent_dependencies.rag_manager.reparse_documents_batch_async
            if async_reparse
            else agent_dependencies.rag_manager.reparse_documents_batch
        )
        summary = await run_in_threadpool(
            target_fn,
            bot_id,
            doc_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"success": True, **summary}


@router.get(
    "/bots/{bot_id}/knowledge/reparse-jobs/{job_id}",
    dependencies=[Depends(require_bot_access)],
)
def get_bot_reparse_job(bot_id: str, job_id: str):
    """查询当前智能体异步重解析任务进度"""
    from core.agent.rag_jobs import rag_reparse_jobs

    scope = agent_dependencies.rag_manager._metadata_scope(bot_id)
    job = rag_reparse_jobs.get_job(
        job_id,
        scope_type="private",
        scope_id=bot_id,
        issuer=str(scope.get("issuer") or ""),
        tenant_id=str(scope.get("tenant_id") or ""),
    )
    if job is None:
        raise HTTPException(status_code=404, detail="重解析任务不存在")
    return {"success": True, "job": job}


@router.post(
    "/bots/{bot_id}/knowledge/reparse-jobs/{job_id}/cancel",
    dependencies=[Depends(require_bot_access)],
)
def cancel_bot_reparse_job(bot_id: str, job_id: str):
    """取消当前智能体正在排队的异步重解析任务"""
    from core.agent.rag_jobs import rag_reparse_jobs

    scope = agent_dependencies.rag_manager._metadata_scope(bot_id)
    job = rag_reparse_jobs.cancel_job(
        job_id,
        scope_type="private",
        scope_id=bot_id,
        issuer=str(scope.get("issuer") or ""),
        tenant_id=str(scope.get("tenant_id") or ""),
    )
    if job is None:
        raise HTTPException(status_code=404, detail="重解析任务不存在")
    return {"success": True, "job": job}


@router.post(
    "/bots/{bot_id}/knowledge/docs/batch-delete",
    dependencies=[Depends(require_bot_access)],
)
def batch_delete_bot_knowledge_docs(
    bot_id: str,
    payload: BatchDeleteKnowledgePayload,
):
    """批量删除挂载的知识文档及其索引切片"""
    result = agent_dependencies.rag_manager.delete_documents_batch(bot_id, payload.doc_ids)
    return {"success": True, **result}


@router.delete(
    "/bots/{bot_id}/knowledge/docs/{doc_id}",
    dependencies=[Depends(require_bot_access)],
)
def delete_bot_knowledge_doc(bot_id: str, doc_id: str):
    """删除挂载的知识文档及其索引切片"""
    removed = agent_dependencies.rag_manager.delete_document(bot_id, doc_id)
    if not removed:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.post(
    "/bots/{bot_id}/knowledge/search",
    dependencies=[Depends(require_bot_access)],
)
def test_search_bot_knowledge(
    bot_id: str,
    payload: SearchKnowledgePayload,
):
    """在线检索与召回调试。"""
    bot = agent_dependencies.bot_manager.get_bot(bot_id)
    kr = getattr(bot, "knowledge_retrieval", None) if bot is not None else None
    eff_top_k = (
        payload.top_k
        if ("top_k" in payload.model_fields_set and payload.top_k is not None)
        else (int(kr.top_k) if kr is not None else 4)
    )
    eff_min_score = (
        payload.min_score
        if ("min_score" in payload.model_fields_set and payload.min_score is not None)
        else (float(kr.min_score) if kr is not None else 0.05)
    )
    results = agent_dependencies.rag_manager.search(
        bot_id=bot_id,
        query=payload.query,
        top_k=eff_top_k,
        min_score=eff_min_score,
    )
    warnings = agent_dependencies.rag_manager.collect_search_warnings(bot_id)
    return {
        "query": payload.query,
        "count": len(results),
        "results": results,
        "warnings": warnings,
    }


@router.get(
    "/bots/{bot_id}/knowledge/docs/{doc_id}/download",
    dependencies=[Depends(require_bot_access)],
)
def download_knowledge_doc(bot_id: str, doc_id: str):
    """下载知识库原始文件"""
    path = agent_dependencies.rag_manager.get_document_file_path(bot_id, doc_id)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="文件不存在")
    doc = agent_dependencies.rag_manager.get_document(bot_id, doc_id)
    filename = doc.get("name") if doc else os.path.basename(path)
    return FileResponse(
        path=path,
        filename=filename,
        media_type="application/octet-stream",
    )


# ---------------------------------------------------------------------------
# Top-level Shared Knowledge Base Pool routes
# ---------------------------------------------------------------------------

from typing import Literal  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from core.auth import CurrentUser, current_user  # noqa: E402


class SharedKbPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    tags: list[str] = Field(default_factory=list, max_length=16)
    kb_type: Literal["document", "faq"] = "document"
    chunk_size: int = Field(default=650, ge=200, le=2000)
    chunk_overlap_lines: int = Field(default=2, ge=0, le=6)
    retrieval_top_k: int = Field(default=4, ge=1, le=20)
    retrieval_min_score: float = Field(default=0.05, ge=0.0, le=1.0)


class UpdateSharedKbPayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    tags: list[str] | None = Field(default=None, max_length=16)
    kb_type: Literal["document", "faq"] | None = None
    chunk_size: int | None = Field(default=None, ge=200, le=2000)
    chunk_overlap_lines: int | None = Field(default=None, ge=0, le=6)
    retrieval_top_k: int | None = Field(default=None, ge=1, le=20)
    retrieval_min_score: float | None = Field(default=None, ge=0.0, le=1.0)


class ManualDocPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=500_000)
    tags: list[str] | None = Field(default=None, max_length=16)


class UpdateManualDocPayload(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    content: str | None = Field(default=None, max_length=500_000)
    tags: list[str] | None = Field(default=None, max_length=16)


class UrlImportPayload(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)
    title: str = Field(default="", max_length=120)
    tags: list[str] | None = Field(default=None, max_length=16)


class FaqEntryItem(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    answer: str = Field(..., min_length=1, max_length=20_000)
    similar_questions: list[str] = Field(default_factory=list, max_length=20)
    negative_questions: list[str] = Field(default_factory=list, max_length=20)
    tags: list[str] | None = Field(default=None, max_length=16)


class FaqImportPayload(BaseModel):
    question: str | None = Field(default=None, max_length=500)
    answer: str | None = Field(default=None, max_length=20_000)
    similar_questions: list[str] = Field(default_factory=list, max_length=20)
    negative_questions: list[str] = Field(default_factory=list, max_length=20)
    tags: list[str] | None = Field(default=None, max_length=16)
    entries: list[FaqEntryItem] | None = Field(default=None, max_length=100)


class UpdateChunkPayload(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    content: str | None = Field(default=None, max_length=10_000)
    enabled: bool | None = None


class BatchDocIdsPayload(BaseModel):
    doc_ids: list[str] = Field(..., min_length=1, max_length=100)


class BatchToggleDocsPayload(BaseModel):
    doc_ids: list[str] = Field(..., min_length=1, max_length=100)
    enabled: bool


class RenameFolderPayload(BaseModel):
    old_path: str = Field(..., min_length=1, max_length=512)
    new_path: str = Field(..., min_length=1, max_length=512)


class MoveDocsFolderPayload(BaseModel):
    doc_ids: list[str] = Field(..., min_length=1, max_length=200)
    folder_path: str = Field(default="", max_length=512)


def _shared_kb_svc():
    from core.agent.shared_kb import SharedKnowledgeService

    return SharedKnowledgeService(agent_dependencies.rag_manager)


@router.post("/knowledge/chunker/preview")
def preview_knowledge_chunks(
    payload: ChunkerPreviewPayload,
    _user: CurrentUser = Depends(current_user),
):
    """预览文本在指定切片参数下的分块结果（不落库、不触发向量化）。"""
    import re
    from core.agent.rag_manager import tokenize

    eff_size = 2000 if payload.kb_type == "faq" else int(payload.chunk_size)
    raw_chunks = agent_dependencies.rag_manager.chunk_text(
        payload.content,
        payload.filename,
        chunk_size=eff_size,
        overlap_lines=int(payload.chunk_overlap_lines),
    )
    table_sep_re = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$", re.MULTILINE)
    all_lens = [len(str(rc.get("content") or "")) for rc in raw_chunks]
    total_chunks = len(raw_chunks)
    avg_chars = round(sum(all_lens) / total_chunks, 1) if total_chunks else 0.0
    max_chars = max(all_lens) if total_chunks else 0
    truncated = total_chunks > 100
    previews = []
    for idx, rc in enumerate(raw_chunks[:100]):
        c_text = str(rc.get("content") or "")
        c_title = str(rc.get("title") or "")
        previews.append(
            {
                "index": idx,
                "title": c_title,
                "content": c_text,
                "char_count": len(c_text),
                "token_count": len(tokenize(f"{c_title} {c_text}")),
                "has_code_block": "```" in c_text,
                "has_table": bool(table_sep_re.search(c_text)),
            }
        )
    return {
        "success": True,
        "total_chunks": total_chunks,
        "avg_chars": avg_chars,
        "max_chars": max_chars,
        "truncated": truncated,
        "chunks": previews,
    }


@router.get("/knowledge-bases")
def list_shared_knowledge_bases(_user: CurrentUser = Depends(current_user)):
    from core.agent.rag_embeddings import resolve_rag_runtime_configs

    emb_cfg, rerank_cfg = resolve_rag_runtime_configs(agent_dependencies.bot_manager)
    return {
        "knowledge_bases": _shared_kb_svc().list_kbs(),
        "retrieval_status": {
            "embedding_configured": bool(
                emb_cfg.get("enabled") and emb_cfg.get("model_name") and emb_cfg.get("base_url")
            ),
            "embedding_model": emb_cfg.get("model_name", "") if emb_cfg.get("enabled") else "",
            "rerank_configured": bool(
                rerank_cfg.get("enabled") and rerank_cfg.get("model_name") and rerank_cfg.get("base_url")
            ),
        },
    }


@router.post("/knowledge-bases")
def create_shared_knowledge_base(payload: SharedKbPayload, user: CurrentUser = Depends(current_user)):
    try:
        kb = _shared_kb_svc().create_kb(
            payload.name,
            description=payload.description,
            tags=payload.tags,
            kb_type=payload.kb_type,
            chunk_size=payload.chunk_size,
            chunk_overlap_lines=payload.chunk_overlap_lines,
            retrieval_top_k=payload.retrieval_top_k,
            retrieval_min_score=payload.retrieval_min_score,
            owner_subject=user.subject,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "knowledge_base": kb}


@router.put("/knowledge-bases/{kb_id}")
def update_shared_knowledge_base(kb_id: str, payload: UpdateSharedKbPayload, _user: CurrentUser = Depends(current_user)):
    try:
        kb = _shared_kb_svc().update_kb(
            kb_id,
            name=payload.name,
            description=payload.description,
            tags=payload.tags,
            kb_type=payload.kb_type,
            chunk_size=payload.chunk_size,
            chunk_overlap_lines=payload.chunk_overlap_lines,
            retrieval_top_k=payload.retrieval_top_k,
            retrieval_min_score=payload.retrieval_min_score,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if kb is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    return {"success": True, "knowledge_base": kb}


@router.delete("/knowledge-bases/{kb_id}")
def delete_shared_knowledge_base(kb_id: str, _user: CurrentUser = Depends(current_user)):
    if not _shared_kb_svc().delete_kb(kb_id):
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    return {"success": True}


@router.get("/knowledge-bases/{kb_id}/docs")
def list_shared_kb_docs(kb_id: str, _user: CurrentUser = Depends(current_user)):
    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    return {"docs": svc.list_documents(kb_id)}


@router.post("/knowledge-bases/{kb_id}/docs/manual")
def create_shared_kb_manual_doc(kb_id: str, payload: ManualDocPayload, user: CurrentUser = Depends(current_user)):
    try:
        doc = _shared_kb_svc().create_manual_document(
            kb_id,
            payload.title,
            payload.content,
            tags=payload.tags,
            owner_subject=user.subject,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "doc": doc}


@router.post("/knowledge-bases/{kb_id}/docs/url")
async def import_shared_kb_url(kb_id: str, payload: UrlImportPayload, user: CurrentUser = Depends(current_user)):
    from core.agent.web_access import WebAccessError, fetch_url_for_knowledge
    from core.runtime_context import runtime_auth_scope

    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    scope = runtime_auth_scope.get()
    try:
        fetched = await run_in_threadpool(fetch_url_for_knowledge, payload.url, str(agent_dependencies.rag_manager.database_path), scope)
    except WebAccessError as exc:
        raise HTTPException(status_code=422, detail=f"网页抓取被策略拦截或失败: {exc}") from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"网页抓取失败: {exc}") from exc

    body_text = str(fetched.get("text") or "").strip()
    if not body_text:
        raise HTTPException(status_code=422, detail="目标网页未抽取到可用正文内容")
    title = payload.title.strip() or str(fetched.get("title") or "").strip() or payload.url
    safe_name = title[:80]
    markdown = f"# {title}\n\n> 来源: {payload.url}\n\n{body_text}\n"
    try:
        from core.agent.shared_kb import _safe_md_filename

        doc = await run_in_threadpool(
            svc.add_document,
            kb_id,
            _safe_md_filename(safe_name, fallback="webpage"),
            markdown.encode("utf-8"),
            tags=payload.tags or ["网页导入"],
            source_type="url",
            source_url=payload.url,
            owner_subject=user.subject,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "doc": doc}


@router.post("/knowledge-bases/{kb_id}/docs/faq")
def import_shared_kb_faq(kb_id: str, payload: FaqImportPayload, user: CurrentUser = Depends(current_user)):
    entries: list[dict] = []
    if payload.entries:
        entries = [item.model_dump() for item in payload.entries]
    elif payload.question and payload.answer:
        entries = [
            {
                "question": payload.question,
                "answer": payload.answer,
                "similar_questions": payload.similar_questions,
                "negative_questions": payload.negative_questions,
                "tags": payload.tags,
            }
        ]
    else:
        raise HTTPException(status_code=422, detail="请提供 question/answer 或 entries 列表")
    try:
        docs = _shared_kb_svc().add_faq_entries(kb_id, entries, owner_subject=user.subject)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "count": len(docs), "docs": docs}


@router.post("/knowledge-bases/{kb_id}/docs/batch-delete")
def batch_delete_shared_kb_docs(kb_id: str, payload: BatchDocIdsPayload, _user: CurrentUser = Depends(current_user)):
    deleted = _shared_kb_svc().batch_delete_documents(kb_id, payload.doc_ids)
    return {"success": True, "deleted_count": deleted}


@router.post("/knowledge-bases/{kb_id}/docs/batch-toggle")
def batch_toggle_shared_kb_docs(kb_id: str, payload: BatchToggleDocsPayload, _user: CurrentUser = Depends(current_user)):
    updated = _shared_kb_svc().batch_toggle_documents(kb_id, payload.doc_ids, payload.enabled)
    return {"success": True, "updated_count": updated}


@router.get("/knowledge-bases/{kb_id}/docs/{doc_id}")
def get_shared_kb_doc_detail(kb_id: str, doc_id: str, _user: CurrentUser = Depends(current_user)):
    detail = _shared_kb_svc().get_document_detail(kb_id, doc_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return detail


@router.put("/knowledge-bases/{kb_id}/docs/{doc_id}/content")
def update_shared_kb_doc_content(kb_id: str, doc_id: str, payload: UpdateManualDocPayload, _user: CurrentUser = Depends(current_user)):
    try:
        doc = _shared_kb_svc().update_manual_document(
            kb_id,
            doc_id,
            title=payload.title,
            content=payload.content,
            tags=payload.tags,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc}


@router.put("/knowledge-bases/{kb_id}/docs/{doc_id}/chunks/{chunk_index}")
def update_shared_kb_chunk(
    kb_id: str,
    doc_id: str,
    chunk_index: int,
    payload: UpdateChunkPayload,
    _user: CurrentUser = Depends(current_user),
):
    try:
        chunk = _shared_kb_svc().update_chunk(
            kb_id,
            doc_id,
            chunk_index,
            title=payload.title,
            content=payload.content,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if chunk is None:
        raise HTTPException(status_code=404, detail="切片不存在")
    return {"success": True, "chunk": chunk}


@router.post("/knowledge-bases/{kb_id}/docs/{doc_id}/reparse")
def reparse_shared_kb_doc(kb_id: str, doc_id: str, _user: CurrentUser = Depends(current_user)):
    try:
        doc = _shared_kb_svc().reparse_document(kb_id, doc_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc}


@router.get("/knowledge-bases/{kb_id}/docs/{doc_id}/download")
def download_shared_kb_doc(kb_id: str, doc_id: str, _user: CurrentUser = Depends(current_user)):
    from urllib.parse import quote

    fp = _shared_kb_svc().get_document_file_path(kb_id, doc_id)
    if fp is None:
        raise HTTPException(status_code=404, detail="文档原文件不存在")
    abs_path, orig_name = fp
    encoded = quote(orig_name, safe="")
    return FileResponse(
        path=abs_path,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="document"; filename*=UTF-8\'\'{encoded}',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.post("/knowledge-bases/{kb_id}/upload")
async def upload_shared_kb_doc(
    kb_id: str,
    request: Request,
    async_index: bool | None = Query(default=None, description="是否启用后台异步切片建索引"),
    user: CurrentUser = Depends(current_user),
):
    from starlette.formparsers import MultiPartException, MultiPartParser

    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")

    maximum = MAX_KNOWLEDGE_UPLOAD_BYTES + 1024 * 1024
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise HTTPException(status_code=413, detail="知识库文档超过 20 MiB 限制")
        body.extend(chunk)

    async def _stream():
        yield bytes(body)

    try:
        form = await MultiPartParser(request.headers, _stream(), max_files=1, max_fields=3).parse()
    except (MultiPartException, ValueError):
        raise HTTPException(status_code=400, detail="上传表单无效，请使用 file 字段上传（可选 relative_path / folder_path）") from None
    finally:
        del body
    relative_path = ""
    folder_path = ""
    try:
        items = form.multi_items()
        file_obj = None
        for field_name, field_value in items:
            if field_name == "file" and hasattr(field_value, "read"):
                if file_obj is not None:
                    raise HTTPException(status_code=400, detail="单次上传仅支持一个 file 字段")
                file_obj = field_value
            elif field_name == "relative_path" and isinstance(field_value, str):
                relative_path = field_value
            elif field_name == "folder_path" and isinstance(field_value, str):
                folder_path = field_value
            else:
                raise HTTPException(status_code=400, detail="上传表单包含不支持的字段")
        if file_obj is None:
            raise HTTPException(status_code=400, detail="请使用 file 字段上传文档")
        raw_filename = getattr(file_obj, "filename", "") or "unknown_doc.txt"
        from core.agent.shared_kb import extract_folder_and_filename

        try:
            resolved_folder, base_filename = extract_folder_and_filename(
                raw_filename,
                relative_path=relative_path,
                folder_path=folder_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        extension = os.path.splitext(base_filename)[1].lower()
        if extension == ".xls":
            raise HTTPException(
                status_code=422,
                detail="不支持旧版 .xls 格式，请另存为 .xlsx 后重新上传",
            )
        if extension == ".doc":
            raise HTTPException(
                status_code=422,
                detail="不支持旧版 .doc 格式，请另存为 .docx 后重新上传",
            )
        if extension == ".ppt":
            raise HTTPException(
                status_code=422,
                detail="不支持旧版 .ppt 格式，请另存为 .pptx 后重新上传",
            )
        content = await file_obj.read(MAX_KNOWLEDGE_UPLOAD_BYTES + 1)
    finally:
        await form.close()
    if len(content) > MAX_KNOWLEDGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="知识库文档超过 20 MiB 限制")
    if not content:
        raise HTTPException(status_code=400, detail="上传文件内容为空")

    use_async = agent_dependencies.rag_manager.should_async_index(
        base_filename, len(content), async_index
    )
    if use_async:
        try:
            doc = await run_in_threadpool(
                svc.enqueue_document,
                kb_id,
                base_filename,
                content,
                folder_path=resolved_folder,
                owner_subject=user.subject,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "success": True,
            "async_indexing": True,
            "message": f"文档《{base_filename}》已上传，正在后台切片建索引",
            "doc": doc,
        }

    try:
        doc = await run_in_threadpool(
            svc.add_document,
            kb_id,
            base_filename,
            content,
            folder_path=resolved_folder,
            owner_subject=user.subject,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"共享知识库文档建立索引失败: {exc}") from exc
    return {"success": True, "async_indexing": False, "doc": doc}


@router.get("/knowledge-bases/{kb_id}/folders")
def get_shared_kb_folders(kb_id: str, _user: CurrentUser = Depends(current_user)):
    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    return svc.get_folder_tree(kb_id)


@router.put("/knowledge-bases/{kb_id}/folders/rename")
def rename_shared_kb_folder(kb_id: str, payload: RenameFolderPayload, _user: CurrentUser = Depends(current_user)):
    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    try:
        updated = svc.rename_folder(kb_id, payload.old_path, payload.new_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "updated_count": updated, "tree": svc.get_folder_tree(kb_id)}


@router.post("/knowledge-bases/{kb_id}/docs/move-folder")
def move_shared_kb_docs_folder(kb_id: str, payload: MoveDocsFolderPayload, _user: CurrentUser = Depends(current_user)):
    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    try:
        updated = svc.move_documents_folder(kb_id, payload.doc_ids, payload.folder_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "updated_count": updated, "tree": svc.get_folder_tree(kb_id)}


@router.put("/knowledge-bases/{kb_id}/docs/{doc_id}")
def toggle_shared_kb_doc(kb_id: str, doc_id: str, payload: ToggleKnowledgePayload, _user: CurrentUser = Depends(current_user)):
    try:
        doc = _shared_kb_svc().toggle_document(kb_id, doc_id, payload.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc}


@router.post("/knowledge-bases/{kb_id}/docs/{doc_id}/retry")
def retry_shared_kb_doc(kb_id: str, doc_id: str, _user: CurrentUser = Depends(current_user)):
    try:
        doc = _shared_kb_svc().retry_document(kb_id, doc_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc}


@router.delete("/knowledge-bases/{kb_id}/docs/{doc_id}")
def delete_shared_kb_doc(kb_id: str, doc_id: str, _user: CurrentUser = Depends(current_user)):
    if not _shared_kb_svc().delete_document(kb_id, doc_id):
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True}


@router.post("/knowledge-bases/{kb_id}/search")
def search_shared_kb_docs(kb_id: str, payload: SearchKnowledgePayload, _user: CurrentUser = Depends(current_user)):
    svc = _shared_kb_svc()
    if svc.get_kb(kb_id) is None:
        raise HTTPException(status_code=404, detail="共享知识库不存在")
    results = svc.search_kb(
        kb_id,
        payload.query,
        top_k=payload.top_k if "top_k" in payload.model_fields_set else None,
        min_score=payload.min_score if "min_score" in payload.model_fields_set else None,
    )
    warnings = svc.collect_kb_warnings(kb_id)
    return {"query": payload.query, "count": len(results), "results": results, "warnings": warnings}


@router.post("/knowledge-bases/{kb_id}/reindex")
def reindex_shared_kb_docs(kb_id: str, _user: CurrentUser = Depends(current_user)):
    try:
        summary = _shared_kb_svc().reindex_kb_embeddings(kb_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, **summary}


@router.post("/knowledge-bases/{kb_id}/reparse-all")
async def reparse_shared_kb_docs_batch(
    kb_id: str,
    payload: BatchReparseDocsPayload | None = None,
    async_reparse: bool = Query(default=False, description="是否交由后台异步队列执行重解析"),
    _user: CurrentUser = Depends(current_user),
):
    """批量或全量从原文件重新解析共享知识库文档"""
    doc_ids = payload.doc_ids if payload is not None else None
    try:
        svc = _shared_kb_svc()
        target_fn = (
            svc.reparse_documents_batch_async
            if async_reparse
            else svc.reparse_documents_batch
        )
        summary = await run_in_threadpool(
            target_fn,
            kb_id,
            doc_ids,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, **summary}


@router.get("/knowledge-bases/{kb_id}/reparse-jobs/{job_id}")
def get_shared_kb_reparse_job(kb_id: str, job_id: str, user: CurrentUser = Depends(current_user)):
    """查询共享知识库异步重解析任务进度"""
    from core.agent.rag_jobs import rag_reparse_jobs

    job = rag_reparse_jobs.get_job(
        job_id,
        scope_type="shared",
        scope_id=kb_id,
        issuer=str(user.issuer or ""),
        tenant_id=str(user.tenant_id or ""),
    )
    if job is None:
        raise HTTPException(status_code=404, detail="重解析任务不存在")
    return {"success": True, "job": job}


@router.post("/knowledge-bases/{kb_id}/reparse-jobs/{job_id}/cancel")
def cancel_shared_kb_reparse_job(kb_id: str, job_id: str, user: CurrentUser = Depends(current_user)):
    """取消共享知识库正在排队的异步重解析任务"""
    from core.agent.rag_jobs import rag_reparse_jobs

    job = rag_reparse_jobs.cancel_job(
        job_id,
        scope_type="shared",
        scope_id=kb_id,
        issuer=str(user.issuer or ""),
        tenant_id=str(user.tenant_id or ""),
    )
    if job is None:
        raise HTTPException(status_code=404, detail="重解析任务不存在")
    return {"success": True, "job": job}


@router.get("/bots/{bot_id}/knowledge/shared", dependencies=[Depends(require_bot_access)])
def list_bot_shared_kbs(bot_id: str):
    scope = agent_dependencies.rag_manager._metadata_scope(bot_id)
    return {
        "knowledge_bases": _shared_kb_svc().list_bot_shared_kbs(
            bot_id,
            issuer=scope.get("issuer"),
            tenant_id=scope.get("tenant_id"),
            owner_subject=scope.get("owner_subject", ""),
        )
    }


@router.put("/bots/{bot_id}/knowledge/shared/{kb_id}", dependencies=[Depends(require_bot_access)])
def link_bot_shared_kb(bot_id: str, kb_id: str):
    scope = agent_dependencies.rag_manager._metadata_scope(bot_id)
    try:
        linked = _shared_kb_svc().link_kb_to_bot(
            bot_id,
            kb_id,
            issuer=scope.get("issuer"),
            tenant_id=scope.get("tenant_id"),
            owner_subject=scope.get("owner_subject", ""),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"success": True, "linked_kb_ids": linked}


@router.delete("/bots/{bot_id}/knowledge/shared/{kb_id}", dependencies=[Depends(require_bot_access)])
def unlink_bot_shared_kb(bot_id: str, kb_id: str):
    scope = agent_dependencies.rag_manager._metadata_scope(bot_id)
    linked = _shared_kb_svc().unlink_kb_from_bot(
        bot_id,
        kb_id,
        issuer=scope.get("issuer"),
        tenant_id=scope.get("tenant_id"),
        owner_subject=scope.get("owner_subject", ""),
    )
    return {"success": True, "linked_kb_ids": linked}


# ---------------------------------------------------------------------------
# Bot private knowledge base parity routes (folders, manual, URL, FAQ, detail)
# ---------------------------------------------------------------------------


@router.get("/bots/{bot_id}/knowledge/folders", dependencies=[Depends(require_bot_access)])
def get_bot_knowledge_folders(bot_id: str):
    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    return agent_dependencies.rag_manager.get_folder_tree(bot_id)


@router.put("/bots/{bot_id}/knowledge/folders/rename", dependencies=[Depends(require_bot_access)])
def rename_bot_knowledge_folder(bot_id: str, payload: RenameFolderPayload):
    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    try:
        updated = agent_dependencies.rag_manager.rename_folder(bot_id, payload.old_path, payload.new_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "success": True,
        "updated_count": updated,
        "tree": agent_dependencies.rag_manager.get_folder_tree(bot_id),
    }


@router.post("/bots/{bot_id}/knowledge/docs/move-folder", dependencies=[Depends(require_bot_access)])
def move_bot_knowledge_docs_folder(bot_id: str, payload: MoveDocsFolderPayload):
    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    try:
        updated = agent_dependencies.rag_manager.move_documents_folder(bot_id, payload.doc_ids, payload.folder_path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "success": True,
        "updated_count": updated,
        "tree": agent_dependencies.rag_manager.get_folder_tree(bot_id),
    }


@router.post("/bots/{bot_id}/knowledge/docs/batch-toggle", dependencies=[Depends(require_bot_access)])
def batch_toggle_bot_knowledge_docs(bot_id: str, payload: BatchToggleDocsPayload):
    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    updated = agent_dependencies.rag_manager.batch_toggle_documents(bot_id, payload.doc_ids, payload.enabled)
    return {"success": True, "updated_count": updated}


@router.post("/bots/{bot_id}/knowledge/docs/manual", dependencies=[Depends(require_bot_access)])
def create_bot_knowledge_manual_doc(bot_id: str, payload: ManualDocPayload):
    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    try:
        doc = agent_dependencies.rag_manager.create_manual_document(
            bot_id,
            payload.title,
            payload.content,
            tags=payload.tags,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "doc": doc}


@router.post("/bots/{bot_id}/knowledge/docs/url", dependencies=[Depends(require_bot_access)])
async def import_bot_knowledge_url(bot_id: str, payload: UrlImportPayload):
    from core.agent.shared_kb import _safe_md_filename
    from core.agent.web_access import WebAccessError, fetch_url_for_knowledge
    from core.runtime_context import runtime_auth_scope

    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    scope = runtime_auth_scope.get()
    try:
        fetched = await run_in_threadpool(
            fetch_url_for_knowledge,
            payload.url,
            str(agent_dependencies.rag_manager.database_path),
            scope,
        )
    except WebAccessError as exc:
        raise HTTPException(status_code=422, detail=f"网页抓取被策略拦截或失败: {exc}") from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"网页抓取失败: {exc}") from exc

    body_text = str(fetched.get("text") or "").strip()
    if not body_text:
        raise HTTPException(status_code=422, detail="目标网页未抽取到可用正文内容")
    title = payload.title.strip() or str(fetched.get("title") or "").strip() or payload.url
    markdown = f"# {title}\n\n> 来源: {payload.url}\n\n{body_text}\n"
    try:
        doc = await run_in_threadpool(
            agent_dependencies.rag_manager.add_document,
            bot_id,
            _safe_md_filename(title[:80], fallback="webpage"),
            markdown.encode("utf-8"),
            tags=payload.tags or ["网页导入"],
            source_type="url",
            source_url=payload.url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "doc": doc}


@router.post("/bots/{bot_id}/knowledge/docs/faq", dependencies=[Depends(require_bot_access)])
def import_bot_knowledge_faq(bot_id: str, payload: FaqImportPayload):
    if not agent_dependencies.bot_manager.get_bot(bot_id):
        raise HTTPException(status_code=404, detail="智能体不存在")
    entries: list[dict] = []
    if payload.entries:
        entries = [item.model_dump() for item in payload.entries]
    elif payload.question and payload.answer:
        entries = [
            {
                "question": payload.question,
                "answer": payload.answer,
                "similar_questions": payload.similar_questions,
                "negative_questions": payload.negative_questions,
                "tags": payload.tags,
            }
        ]
    else:
        raise HTTPException(status_code=422, detail="请提供 question/answer 或 entries 列表")
    try:
        docs = agent_dependencies.rag_manager.add_faq_entries(bot_id, entries)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"success": True, "count": len(docs), "docs": docs}


@router.get("/bots/{bot_id}/knowledge/docs/{doc_id}", dependencies=[Depends(require_bot_access)])
def get_bot_knowledge_doc_detail(bot_id: str, doc_id: str):
    detail = agent_dependencies.rag_manager.get_document_detail(bot_id, doc_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return detail


@router.put("/bots/{bot_id}/knowledge/docs/{doc_id}/content", dependencies=[Depends(require_bot_access)])
def update_bot_knowledge_doc_content(bot_id: str, doc_id: str, payload: UpdateManualDocPayload):
    try:
        doc = agent_dependencies.rag_manager.update_manual_document(
            bot_id,
            doc_id,
            title=payload.title,
            content=payload.content,
            tags=payload.tags,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc}


@router.put("/bots/{bot_id}/knowledge/docs/{doc_id}/chunks/{chunk_index}", dependencies=[Depends(require_bot_access)])
def update_bot_knowledge_chunk(
    bot_id: str,
    doc_id: str,
    chunk_index: int,
    payload: UpdateChunkPayload,
):
    try:
        chunk = agent_dependencies.rag_manager.update_chunk(
            bot_id,
            doc_id,
            chunk_index,
            title=payload.title,
            content=payload.content,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if chunk is None:
        raise HTTPException(status_code=404, detail="切片不存在")
    return {"success": True, "chunk": chunk}


@router.post("/bots/{bot_id}/knowledge/docs/{doc_id}/reparse", dependencies=[Depends(require_bot_access)])
def reparse_bot_knowledge_doc(bot_id: str, doc_id: str):
    try:
        doc = agent_dependencies.rag_manager.reparse_document(bot_id, doc_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"success": True, "doc": doc}
