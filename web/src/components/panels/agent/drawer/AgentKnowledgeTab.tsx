import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  AlertCircle,
  AlertTriangle,
  BookOpen,
  ChevronDown,
  ChevronUp,
  Database,
  Download,
  ExternalLink,
  Eye,
  FolderInput,
  Loader2,
  Plus,
  RotateCw,
  Search,
  SlidersHorizontal,
  Trash2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { InfoTooltip } from '@/components/ui/info-tooltip'
import { downloadWithAuth } from '@/lib/auth'
import { useApiStore } from '@/stores/apiStore'
import { KbAddSourceModal } from '../../knowledge/KbAddSourceModal'
import { KbDocDetailDrawer } from '../../knowledge/KbDocDetailDrawer'
import { KbFolderTree } from '../../knowledge/KbFolderTree'
import type { KbFolderNode, KbFolderTree as KbFolderTreeData, SharedKbItem } from '../../knowledge/types'
import type { KnowledgeRetrievalSettings, ReparseJobState } from '../useAgentKnowledge'
import { KnowledgeDoc } from './types'

interface AgentKnowledgeTabProps {
  activeBotId: string
  isPublicBot?: boolean
  knowledgeDocs: KnowledgeDoc[]
  isLoadingKnowledge: boolean
  isUploadingKnowledge: boolean
  isSearchingKnowledge: boolean
  knowledgeSearchQuery: string
  setKnowledgeSearchQuery: (q: string) => void
  knowledgeSearchResults: any[]
  knowledgeSearchWarnings?: string[]
  knowledgeRetrievalStatus?: {
    embedding_configured: boolean
    embedding_model?: string
    rerank_configured?: boolean
    stale_vector_docs_count?: number
  } | null
  knowledgeRetrievalSettings?: KnowledgeRetrievalSettings
  isSavingRetrievalSettings?: boolean
  onSaveRetrievalSettings?: (patch: Partial<KnowledgeRetrievalSettings>) => Promise<boolean> | void
  hasSearchedKnowledge: boolean
  knowledgeFileInputRef: React.RefObject<HTMLInputElement | null>
  onUploadKnowledge: (e: React.ChangeEvent<HTMLInputElement>) => void
  onToggleKnowledgeDoc: (docId: string, currentStatus: boolean) => void
  onDeleteKnowledgeDoc: (docId: string) => void
  onRetryKnowledgeDoc?: (docId: string) => void
  onBatchDeleteKnowledgeDocs?: (docIds: string[]) => Promise<boolean> | void
  onTestSearchKnowledge: () => void
  isReindexingKnowledge?: boolean
  onReindexKnowledge?: () => void
  isReparsingKnowledge?: boolean
  activeReparseJob?: ReparseJobState | null
  onBatchReparseKnowledge?: (docIds?: string[]) => Promise<boolean> | void
  onCancelReparseJob?: () => void
  onRefreshKnowledge?: () => Promise<void> | void
  onSharedKbsChanged?: () => void
}

function formatRetrievalModeLabel(mode?: string): string {
  switch (mode) {
    case 'hybrid+rerank':
      return '混合检索 + 重排'
    case 'hybrid':
      return 'BM25 + 向量混合'
    case 'bm25':
      return 'BM25 词法'
    default:
      return '自动（BM25 / 混合 RAG）'
  }
}

export const AgentKnowledgeTab: React.FC<AgentKnowledgeTabProps> = ({
  activeBotId,
  isPublicBot = false,
  knowledgeDocs,
  isLoadingKnowledge,
  isUploadingKnowledge,
  isSearchingKnowledge,
  knowledgeSearchQuery,
  setKnowledgeSearchQuery,
  knowledgeSearchResults,
  knowledgeSearchWarnings = [],
  knowledgeRetrievalStatus = null,
  knowledgeRetrievalSettings,
  isSavingRetrievalSettings = false,
  onSaveRetrievalSettings,
  hasSearchedKnowledge,
  knowledgeFileInputRef,
  onUploadKnowledge,
  onToggleKnowledgeDoc,
  onDeleteKnowledgeDoc,
  onRetryKnowledgeDoc,
  onBatchDeleteKnowledgeDocs,
  onTestSearchKnowledge,
  isReindexingKnowledge = false,
  onReindexKnowledge,
  isReparsingKnowledge = false,
  activeReparseJob = null,
  onBatchReparseKnowledge,
  onCancelReparseJob,
  onRefreshKnowledge,
  onSharedKbsChanged,
}) => {
  const showToast = useApiStore((state) => state.showToast)
  const [selectedDocIds, setSelectedDocIds] = useState<string[]>([])
  const [isBatchDeleting, setIsBatchDeleting] = useState(false)
  const [isBatchUpdating, setIsBatchUpdating] = useState(false)
  const [sharedKbs, setSharedKbs] = useState<Array<{ kb_id: string; name: string; description: string; docs_count: number; linked: boolean }>>([])
  const [togglingKbId, setTogglingKbId] = useState('')
  const [folderTree, setFolderTree] = useState<KbFolderTreeData>({ total_count: 0, root_count: 0, folders: [] })
  const [selectedFolder, setSelectedFolder] = useState<string | null>(null)
  const [addModalOpen, setAddModalOpen] = useState(false)
  const [detailDocId, setDetailDocId] = useState<string | null>(null)
  const [folderDialog, setFolderDialog] = useState<{ mode: 'rename' | 'move'; oldPath?: string; value: string } | null>(null)
  const [showRetrievalSettings, setShowRetrievalSettings] = useState(false)
  const [draftSettings, setDraftSettings] = useState<KnowledgeRetrievalSettings>({
    auto_recall_enabled: true,
    top_k: 4,
    min_score: 0.05,
    auto_recall_top_k: 3,
    auto_recall_min_score: 0.15,
  })

  useEffect(() => {
    if (knowledgeRetrievalSettings) {
      setDraftSettings(knowledgeRetrievalSettings)
    }
  }, [knowledgeRetrievalSettings])

  const privateApiBase = `/api/agent/bots/${encodeURIComponent(activeBotId)}/knowledge`
  const syntheticKb = useMemo<SharedKbItem>(
    () => ({
      kb_id: activeBotId,
      name: isPublicBot ? '我的私有知识库' : '当前助手私有知识库',
      description: '支持批量文件与文件夹层级上传、在线编辑 Markdown、网页抓取及 FAQ 录入',
      tags: [],
      kb_type: 'document',
      chunk_size: 650,
      chunk_overlap_lines: 2,
      docs_count: knowledgeDocs.length,
      chunks_count: knowledgeDocs.reduce((sum, d) => sum + (d.chunks_count || 0), 0),
      linked_bots_count: 1,
      updated_at: '',
    }),
    [activeBotId, isPublicBot, knowledgeDocs],
  )

  const fetchFolderTree = useCallback(async () => {
    if (!activeBotId) {
      setFolderTree({ total_count: 0, root_count: 0, folders: [] })
      return
    }
    try {
      const res = await fetch(`${privateApiBase}/folders`, { cache: 'no-store' })
      if (res.ok) {
        const data = await res.json()
        if (data && Array.isArray(data.folders)) {
          setFolderTree(data as KbFolderTreeData)
        }
      }
    } catch {
      // ignore folder tree fetch failure
    }
  }, [activeBotId, privateApiBase])

  useEffect(() => {
    void fetchFolderTree()
  }, [fetchFolderTree, knowledgeDocs.length])

  const handleRefreshAll = useCallback(async () => {
    await onRefreshKnowledge?.()
    await fetchFolderTree()
  }, [onRefreshKnowledge, fetchFolderTree])

  const visibleDocs = useMemo(() => {
    if (selectedFolder === null) return knowledgeDocs
    if (selectedFolder === '') return knowledgeDocs.filter((d) => !(d.folder_path || '').trim())
    return knowledgeDocs.filter((d) => {
      const fp = (d.folder_path || '').trim()
      return fp === selectedFolder || fp.startsWith(`${selectedFolder}/`)
    })
  }, [knowledgeDocs, selectedFolder])

  const handleRenameFolder = (node: KbFolderNode) => {
    setFolderDialog({ mode: 'rename', oldPath: node.path, value: node.path })
  }

  const handleMoveSelectedToFolder = () => {
    if (selectedDocIds.length === 0 || isBatchUpdating) return
    setFolderDialog({ mode: 'move', value: selectedFolder || '' })
  }

  const handleSubmitFolderDialog = async () => {
    if (!folderDialog || isBatchUpdating) return
    const trimmed = folderDialog.value.trim()
    if (folderDialog.mode === 'rename') {
      const oldPath = folderDialog.oldPath || ''
      if (!trimmed || trimmed === oldPath) {
        setFolderDialog(null)
        return
      }
      setIsBatchUpdating(true)
      try {
        const res = await fetch(`${privateApiBase}/folders/rename`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ old_path: oldPath, new_path: trimmed }),
        })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '重命名失败')
        showToast({ type: 'success', message: `已更新 ${data?.updated_count ?? 0} 份文档路径` })
        setSelectedFolder(trimmed)
        setFolderDialog(null)
        await handleRefreshAll()
      } catch (err: any) {
        showToast({ type: 'error', message: String(err?.message || err) })
      } finally {
        setIsBatchUpdating(false)
      }
    } else {
      if (selectedDocIds.length === 0) {
        setFolderDialog(null)
        return
      }
      setIsBatchUpdating(true)
      try {
        const res = await fetch(`${privateApiBase}/docs/move-folder`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ doc_ids: selectedDocIds, folder_path: trimmed }),
        })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '移动失败')
        showToast({ type: 'success', message: `已移动 ${data?.updated_count ?? 0} 份文档` })
        setSelectedDocIds([])
        setFolderDialog(null)
        await handleRefreshAll()
      } catch (err: any) {
        showToast({ type: 'error', message: String(err?.message || err) })
      } finally {
        setIsBatchUpdating(false)
      }
    }
  }

  const handleBatchToggle = async (enabled: boolean) => {
    if (selectedDocIds.length === 0 || isBatchUpdating) return
    setIsBatchUpdating(true)
    try {
      const res = await fetch(`${privateApiBase}/docs/batch-toggle`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ doc_ids: selectedDocIds, enabled }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '批量更新失败')
      showToast({ type: 'success', message: `已${enabled ? '启用' : '停用'} ${data?.updated_count ?? 0} 份文档` })
      setSelectedDocIds([])
      await handleRefreshAll()
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setIsBatchUpdating(false)
    }
  }

  useEffect(() => {
    if (!activeBotId) {
      setSharedKbs([])
      return
    }
    const controller = new AbortController()
    void fetch(`/api/agent/bots/${encodeURIComponent(activeBotId)}/knowledge/shared`, { cache: 'no-store', signal: controller.signal })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (Array.isArray(data?.knowledge_bases)) setSharedKbs(data.knowledge_bases)
      })
      .catch(() => undefined)
    return () => controller.abort()
  }, [activeBotId])

  const handleToggleSharedKb = async (kbId: string, linked: boolean) => {
    if (togglingKbId) return
    setTogglingKbId(kbId)
    try {
      const res = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/knowledge/shared/${encodeURIComponent(kbId)}`,
        { method: linked ? 'DELETE' : 'PUT' },
      )
      if (!res.ok) throw new Error('更新挂载失败')
      setSharedKbs((prev) => prev.map((k) => (k.kb_id === kbId ? { ...k, linked: !linked } : k)))
      onSharedKbsChanged?.()
      showToast({ type: 'success', message: linked ? '已解除共享知识库挂载' : '已挂载共享知识库' })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setTogglingKbId('')
    }
  }

  useEffect(() => {
    const existingIds = new Set(knowledgeDocs.map((d) => d.id))
    setSelectedDocIds((prev) => prev.filter((id) => existingIds.has(id)))
  }, [knowledgeDocs])

  const allSelected = visibleDocs.length > 0 && visibleDocs.every((d) => selectedDocIds.includes(d.id))

  const toggleSelectDoc = (docId: string) => {
    setSelectedDocIds((prev) =>
      prev.includes(docId) ? prev.filter((id) => id !== docId) : [...prev, docId],
    )
  }

  const handleToggleSelectAll = () => {
    setSelectedDocIds(allSelected ? [] : visibleDocs.map((d) => d.id))
  }

  const handleRunBatchDelete = async () => {
    if (!onBatchDeleteKnowledgeDocs || selectedDocIds.length === 0) return
    setIsBatchDeleting(true)
    try {
      const ok = await onBatchDeleteKnowledgeDocs(selectedDocIds)
      if (ok !== false) {
        setSelectedDocIds([])
      }
    } finally {
      setIsBatchDeleting(false)
    }
  }
  return (
    <div className="space-y-4">
      {/* 共享知识库池挂载区 */}
      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3 space-y-2">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
            <Database className="h-3.5 w-3.5 text-sky-500" />
            <span>挂载共享知识库</span>
          </div>
          <a
            href="#knowledge"
            className="inline-flex items-center gap-1 text-[10px] text-sky-600 hover:underline dark:text-sky-400"
          >
            管理共享库 <ExternalLink className="h-2.5 w-2.5" />
          </a>
        </div>
        {sharedKbs.length === 0 ? (
          <p className="text-[11px] text-slate-400">暂无共享知识库，可前往顶部「知识库」新建。</p>
        ) : (
          <div className="space-y-1.5">
            {sharedKbs.map((kb) => (
              <div key={kb.kb_id} className="flex items-center justify-between gap-2 rounded-lg border border-slate-100 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 px-2.5 py-1.5 text-[11px]">
                <div className="min-w-0">
                  <div className="truncate font-medium text-slate-700 dark:text-slate-200">{kb.name}</div>
                  <div className="truncate text-[10px] text-slate-400">{kb.docs_count} 篇文档{kb.description ? ` · ${kb.description}` : ''}</div>
                </div>
                <button
                  type="button"
                  disabled={togglingKbId === kb.kb_id}
                  onClick={() => void handleToggleSharedKb(kb.kb_id, kb.linked)}
                  className={`shrink-0 rounded-full px-2.5 py-0.5 text-[10px] font-medium cursor-pointer ${
                    kb.linked
                      ? 'bg-sky-600 text-white hover:bg-sky-500'
                      : 'bg-slate-200 text-slate-600 hover:bg-slate-300 dark:bg-slate-800 dark:text-slate-300'
                  }`}
                >
                  {kb.linked ? '已挂载' : '挂载'}
                </button>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 说明 Banner */}
      <div className="p-3 rounded-xl bg-gradient-to-r from-sky-50 to-indigo-50/70 dark:from-sky-950/40 dark:to-indigo-950/30 border border-sky-200/80 dark:border-sky-800/80 text-[11px] text-sky-900 dark:text-sky-200 leading-relaxed shadow-2xs">
        <div className="flex items-center gap-1.5 font-semibold text-xs text-sky-800 dark:text-sky-200 mb-1">
          <BookOpen className="h-3.5 w-3.5 text-sky-500" />
          <span>{isPublicBot ? '我的知识库' : '企业知识库与私有运维手册'} · 混合 RAG (BM25 + 向量 + 重排)</span>
        </div>
        为当前智能体挂载团队特有的故障排障手册、业务规范、敏感词规则或私有文档（支持 Markdown、Word、Excel、PPT、HTML、PDF、图片、TXT、JSON、CSV）。智能体在执行需求时会自动结合语义检索召回规范依据，并在需要时调用{' '}
        <code className="px-1 py-0.2 rounded bg-sky-100 dark:bg-sky-900 font-mono text-[10px]">
          search_knowledge
        </code>{' '}
        工具。
        {isPublicBot && ' 公共智能体共享助手能力；这里的文档只用于当前用户的会话，其他用户无法查看、下载或检索。'}
      </div>

      {/* 隐藏文件输入控件 */}
      <input
        type="file"
        multiple
        ref={knowledgeFileInputRef}
        onChange={onUploadKnowledge}
        accept=".md,.txt,.docx,.xlsx,.pptx,.html,.htm,.png,.jpg,.jpeg,.webp,.pdf,.json,.csv,.tsv,.log"
        className="hidden"
      />

      {/* 工具条：上传按钮与批量删除/统计 */}
      <div className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-xl bg-slate-50 dark:bg-slate-950/60 border border-slate-200 dark:border-slate-800">
        <div className="flex items-center gap-1.5 text-xs text-slate-600 dark:text-slate-400 font-medium flex-wrap">
          {knowledgeDocs.length > 0 && onBatchDeleteKnowledgeDocs && (
            <label className="inline-flex items-center gap-1 text-[11px] cursor-pointer select-none mr-1">
              <input
                type="checkbox"
                checked={allSelected}
                onChange={handleToggleSelectAll}
                className="rounded border-slate-300"
              />
              <span>全选</span>
            </label>
          )}
          <span>共 {knowledgeDocs.length} 份手册</span>
          <span className="text-slate-300 dark:text-slate-700">|</span>
          <span className="text-emerald-600 dark:text-emerald-400 font-mono text-[11px]">
            {knowledgeDocs.filter((d) => d.enabled).length} 篇已启用检索
          </span>
          {isLoadingKnowledge && <Loader2 className="h-3 w-3 animate-spin text-blue-500" />}
        </div>

        <div className="flex items-center gap-1.5 flex-wrap">
          {selectedDocIds.length > 0 && (
            <>
              <Button
                size="sm"
                variant="outline"
                disabled={isBatchUpdating}
                onClick={() => void handleMoveSelectedToFolder()}
                className="h-7 px-2 text-xs text-slate-600 dark:text-slate-300 gap-1 cursor-pointer"
                title="将选中文档移动到指定文件夹"
              >
                <FolderInput className="h-3 w-3" />
                <span>移至目录</span>
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={isBatchUpdating}
                onClick={() => void handleBatchToggle(true)}
                className="h-7 px-2 text-xs text-emerald-700 border-emerald-200 hover:bg-emerald-50 dark:text-emerald-300 dark:border-emerald-800 cursor-pointer"
              >
                批量启用
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={isBatchUpdating}
                onClick={() => void handleBatchToggle(false)}
                className="h-7 px-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer"
              >
                批量停用
              </Button>
              {onBatchReparseKnowledge && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={isBatchUpdating || isReparsingKnowledge}
                  onClick={() => {
                    void Promise.resolve(onBatchReparseKnowledge([...selectedDocIds])).then((ok) => {
                      if (ok) setSelectedDocIds([])
                    })
                  }}
                  className="h-7 px-2 text-xs text-slate-700 dark:text-slate-200 gap-1 cursor-pointer"
                >
                  {isReparsingKnowledge ? <Loader2 className="h-3 w-3 animate-spin" /> : <RotateCw className="h-3 w-3" />}
                  <span>批量重解析</span>
                </Button>
              )}
            </>
          )}
          {selectedDocIds.length > 0 && onBatchDeleteKnowledgeDocs && (
            <Button
              size="sm"
              variant="outline"
              disabled={isBatchDeleting}
              onClick={() => void handleRunBatchDelete()}
              className="h-7 px-2 text-xs text-rose-600 border-rose-200 hover:bg-rose-50 dark:border-rose-800 dark:hover:bg-rose-950/40 gap-1 cursor-pointer"
            >
              {isBatchDeleting ? <Loader2 className="h-3 w-3 animate-spin" /> : <Trash2 className="h-3 w-3" />}
              <span>批量删除 ({selectedDocIds.length})</span>
            </Button>
          )}

          {knowledgeDocs.length > 0 && onBatchReparseKnowledge && (
            <Button
              size="sm"
              variant="outline"
              disabled={isReparsingKnowledge}
              onClick={() => void onBatchReparseKnowledge()}
              className="h-7 px-2 text-xs text-slate-700 border-slate-200 hover:bg-slate-100 dark:text-slate-200 dark:border-slate-700 dark:hover:bg-slate-800 gap-1 cursor-pointer"
              title="按最新解析与切片策略从原文件重新解析全部文档"
            >
              {isReparsingKnowledge ? <Loader2 className="h-3 w-3 animate-spin" /> : <RotateCw className="h-3 w-3" />}
              <span>{isReparsingKnowledge ? '重解析中...' : '全部重解析'}</span>
            </Button>
          )}

          {knowledgeDocs.length > 0 && onReindexKnowledge && (
            <Button
              size="sm"
              variant="outline"
              disabled={isReindexingKnowledge}
              onClick={onReindexKnowledge}
              className="h-7 px-2 text-xs text-sky-700 border-sky-200 hover:bg-sky-50 dark:text-sky-300 dark:border-sky-800 dark:hover:bg-sky-950/40 gap-1 cursor-pointer"
              title="为当前知识库中尚未向量化的文档补建向量索引"
            >
              {isReindexingKnowledge ? <Loader2 className="h-3 w-3 animate-spin" /> : <RotateCw className="h-3 w-3" />}
              <span>{isReindexingKnowledge ? '补建中...' : '补建向量索引'}</span>
            </Button>
          )}

          <Button
            size="sm"
            onClick={() => setAddModalOpen(true)}
            disabled={isUploadingKnowledge}
            className="h-7 text-xs bg-sky-600 hover:bg-sky-500 text-white gap-1 cursor-pointer"
          >
            {isUploadingKnowledge ? (
              <>
                <Loader2 className="h-3 w-3 animate-spin" />
                <span>正在上传...</span>
              </>
            ) : (
              <>
                <Plus className="h-3 w-3" />
                <span>添加资料</span>
              </>
            )}
          </Button>
        </div>
      </div>

      {/* 后台重解析任务进度与取消条 */}
      {activeReparseJob && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-200 bg-sky-50/80 px-3 py-2 text-[11px] text-sky-900 dark:border-sky-900/60 dark:bg-sky-950/40 dark:text-sky-200">
          <div className="flex items-center gap-1.5 min-w-0">
            <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-sky-600 dark:text-sky-400" />
            <span className="tabular-nums">
              正在后台重解析 {activeReparseJob.completed_docs + activeReparseJob.cancelled_docs} / {activeReparseJob.queued_docs} 份
              {activeReparseJob.failed_count > 0 ? `（失败 ${activeReparseJob.failed_count} 份）` : ''}
            </span>
          </div>
          {onCancelReparseJob && (
            <Button
              size="sm"
              variant="outline"
              onClick={onCancelReparseJob}
              className="h-6 px-2 text-[10px] border-sky-300 bg-white/80 text-sky-800 hover:bg-sky-100 dark:border-sky-800 dark:bg-slate-900/60 dark:text-sky-200 cursor-pointer shrink-0"
            >
              取消
            </Button>
          )}
        </div>
      )}

      {/* 向量模型失配提示 */}
      {knowledgeRetrievalStatus?.embedding_configured && (knowledgeRetrievalStatus.stale_vector_docs_count || 0) > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-3 py-2 text-[11px] text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
          <div className="flex items-center gap-1.5 min-w-0">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
            <span>
              有 <span className="font-mono font-semibold tabular-nums">{knowledgeRetrievalStatus.stale_vector_docs_count}</span> 份文档向量缺失或与当前模型（<code className="font-mono">{knowledgeRetrievalStatus.embedding_model}</code>）不一致，建议补建向量索引。
            </span>
          </div>
          {onReindexKnowledge && (
            <Button
              size="sm"
              variant="outline"
              disabled={isReindexingKnowledge}
              onClick={onReindexKnowledge}
              className="h-6 px-2 text-[10px] border-amber-300 bg-white/80 text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-slate-900/60 dark:text-amber-200 cursor-pointer shrink-0"
            >
              {isReindexingKnowledge ? '补建中...' : '立即补建'}
            </Button>
          )}
        </div>
      )}

      {/* 可折叠检索参数设置 */}
      {onSaveRetrievalSettings && (
        <div className="rounded-xl border border-slate-200 bg-slate-50/70 dark:border-slate-800 dark:bg-slate-950/50">
          <button
            type="button"
            onClick={() => setShowRetrievalSettings((v) => !v)}
            aria-expanded={showRetrievalSettings}
            className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-[11px] cursor-pointer"
          >
            <span className="inline-flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
              <SlidersHorizontal className="h-3.5 w-3.5 text-slate-500" />
              <span>检索参数设置</span>
            </span>
            <span className="inline-flex items-center gap-1.5 text-slate-500">
              <span className="font-mono tabular-nums">
                {draftSettings.auto_recall_enabled ? '自动召回开' : '自动召回关'} · Top {draftSettings.top_k} · 阈值 {draftSettings.min_score}
              </span>
              {showRetrievalSettings ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
            </span>
          </button>
          {showRetrievalSettings && (
            <div className="space-y-2.5 border-t border-slate-200/80 px-3 pb-3 pt-2.5 text-[11px] dark:border-slate-800">
              <label className="flex items-center justify-between gap-2 cursor-pointer">
                <span className="text-slate-700 dark:text-slate-300">每轮对话前自动召回（寒暄与确认词自动跳过）</span>
                <input
                  type="checkbox"
                  checked={draftSettings.auto_recall_enabled}
                  onChange={(e) =>
                    setDraftSettings((prev) => ({ ...prev, auto_recall_enabled: e.target.checked }))
                  }
                  className="h-3.5 w-3.5 rounded accent-sky-600 cursor-pointer"
                />
              </label>
              <div className="grid grid-cols-2 gap-2.5">
                <label className="space-y-1">
                  <span className="text-slate-500">工具召回条数 (top_k, 1-20)</span>
                  <input
                    type="number"
                    min={1}
                    max={20}
                    step={1}
                    value={draftSettings.top_k}
                    onChange={(e) =>
                      setDraftSettings((prev) => ({
                        ...prev,
                        top_k: Math.max(1, Math.min(20, Math.round(Number(e.target.value) || 4))),
                      }))
                    }
                    className="h-7 w-full rounded-lg border border-slate-200 bg-white px-2 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-slate-500">工具最低分数 (min_score, 0-1)</span>
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.01}
                    value={draftSettings.min_score}
                    onChange={(e) => {
                      const v = Number(e.target.value)
                      setDraftSettings((prev) => ({
                        ...prev,
                        min_score: Math.max(0, Math.min(1, Number.isFinite(v) ? v : 0.05)),
                      }))
                    }}
                    className="h-7 w-full rounded-lg border border-slate-200 bg-white px-2 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-slate-500">自动召回条数 (1-10)</span>
                  <input
                    type="number"
                    min={1}
                    max={10}
                    step={1}
                    value={draftSettings.auto_recall_top_k}
                    onChange={(e) =>
                      setDraftSettings((prev) => ({
                        ...prev,
                        auto_recall_top_k: Math.max(1, Math.min(10, Math.round(Number(e.target.value) || 3))),
                      }))
                    }
                    className="h-7 w-full rounded-lg border border-slate-200 bg-white px-2 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-slate-500">自动召回阈值 (0-1)</span>
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.01}
                    value={draftSettings.auto_recall_min_score}
                    onChange={(e) => {
                      const v = Number(e.target.value)
                      setDraftSettings((prev) => ({
                        ...prev,
                        auto_recall_min_score: Math.max(0, Math.min(1, Number.isFinite(v) ? v : 0.15)),
                      }))
                    }}
                    className="h-7 w-full rounded-lg border border-slate-200 bg-white px-2 font-mono text-xs tabular-nums dark:border-slate-700 dark:bg-slate-900"
                  />
                </label>
              </div>
              <div className="flex justify-end">
                <Button
                  type="button"
                  size="sm"
                  disabled={isSavingRetrievalSettings}
                  onClick={() => void onSaveRetrievalSettings(draftSettings)}
                  className="h-7 bg-sky-600 px-3 text-[11px] text-white hover:bg-sky-500 cursor-pointer"
                >
                  {isSavingRetrievalSettings ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
                  保存参数
                </Button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* 虚拟文件夹树（存在目录层级时展示） */}
      {folderTree.folders.length > 0 && (
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-2">
          <KbFolderTree
            tree={folderTree}
            selectedPath={selectedFolder}
            onSelect={setSelectedFolder}
            onRenameFolder={(node) => void handleRenameFolder(node)}
          />
        </div>
      )}

      {/* 文档列表卡片 */}
      {visibleDocs.length === 0 ? (
        (() => {
          const linkedSharedCount = sharedKbs.filter((kb) => kb.linked).length
          return (
            <div className="text-center py-8 text-slate-400 text-xs space-y-2 border border-dashed border-slate-200 dark:border-slate-800 rounded-2xl p-6">
              <BookOpen className="h-9 w-9 mx-auto text-slate-300 dark:text-slate-600 stroke-[1.5]" />
              <div className="font-semibold text-slate-600 dark:text-slate-300 text-sm">
                {knowledgeDocs.length > 0 && selectedFolder !== null
                  ? '当前文件夹下暂无文档'
                  : linkedSharedCount > 0
                  ? '当前助手暂无私有文档'
                  : '暂未挂载任何知识库文档'}
              </div>
              <div className="text-[11px] text-slate-400 max-w-sm mx-auto leading-relaxed">
                {linkedSharedCount > 0
                  ? `上方已挂载 ${linkedSharedCount} 个共享知识库；如需补充仅当前助手可见的私有规范，可点击上方「添加资料」（支持批量上传、文件夹结构、在线文档、网页与 FAQ）。`
                  : '点击上方「添加资料」，支持多文件批量上传、保留文件夹层级、在线新建 Markdown、网页抓取与 FAQ 录入。系统将自动执行切片与混合 RAG 检索。'}
              </div>
            </div>
          )
        })()
      ) : (
        <div className="space-y-2.5">
          {visibleDocs.map((doc) => {
            const indexStatus = doc.index_status || 'ready'
            const isIndexing = indexStatus === 'indexing'
            const isFailed = indexStatus === 'failed'
            const isSelected = selectedDocIds.includes(doc.id)
            return (
            <div
              key={doc.id}
              className={`p-3 rounded-xl border transition-all duration-200 ${
                isFailed
                  ? 'border-rose-200 dark:border-rose-900 bg-rose-50/40 dark:bg-rose-950/20'
                  : isIndexing
                  ? 'border-sky-200 dark:border-sky-800 bg-sky-50/40 dark:bg-sky-950/20'
                  : doc.enabled
                  ? 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xs hover:border-sky-300 dark:hover:border-sky-700'
                  : 'border-slate-200/50 dark:border-slate-800/40 bg-slate-50/60 dark:bg-slate-950/40 opacity-70'
              }`}
            >
              <div className="flex items-start justify-between gap-2.5">
                <div className="flex items-start gap-2.5 min-w-0 flex-1">
                  {onBatchDeleteKnowledgeDocs && (
                    <input
                      type="checkbox"
                      checked={isSelected}
                      onChange={() => toggleSelectDoc(doc.id)}
                      className="mt-2.5 rounded border-slate-300 shrink-0 cursor-pointer"
                      aria-label={`选择 ${doc.name}`}
                    />
                  )}
                  <div className="w-8 h-8 rounded-lg bg-sky-50 dark:bg-sky-950/70 border border-sky-100 dark:border-sky-900 flex items-center justify-center shrink-0 mt-0.5 text-sky-600 dark:text-sky-400">
                    {isIndexing ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : isFailed ? (
                      <AlertCircle className="h-4 w-4 text-rose-500" />
                    ) : (
                      <BookOpen className="h-4 w-4" />
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <div
                      className="text-xs font-semibold text-slate-800 dark:text-slate-200 truncate flex items-center gap-1.5 cursor-pointer hover:text-sky-600 dark:hover:text-sky-400"
                      onClick={() => !isIndexing && setDetailDocId(doc.id)}
                      title={`点击预览或编辑：${doc.name}`}
                    >
                      <span className="truncate">{doc.name}</span>
                      {doc.folder_path && (
                        <Badge variant="outline" className="text-[9px] px-1 py-0 font-mono text-slate-500 border-slate-200 dark:border-slate-700 shrink-0">
                          {doc.folder_path}
                        </Badge>
                      )}
                      <Badge variant="outline" className="text-[9px] px-1 py-0 font-mono uppercase shrink-0">
                        {doc.file_type}
                      </Badge>
                      {isIndexing && (
                        <Badge className="bg-sky-100 text-sky-700 border-sky-300 dark:bg-sky-950 dark:text-sky-300 text-[9px] px-1.5 py-0">
                          索引中...
                        </Badge>
                      )}
                      {isFailed && (
                        <Badge className="bg-rose-100 text-rose-700 border-rose-300 dark:bg-rose-950 dark:text-rose-300 text-[9px] px-1.5 py-0">
                          索引失败
                        </Badge>
                      )}
                      {!isIndexing && !isFailed && doc.vector_indexed && (
                        <Badge
                          title={doc.embedding_model ? `向量模型: ${doc.embedding_model}` : '已构建向量语义索引'}
                          className="bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800 text-[9px] px-1.5 py-0 shrink-0"
                        >
                          已向量化
                        </Badge>
                      )}
                    </div>
                    <div className="text-[10px] text-slate-400 flex items-center gap-2 mt-1 font-mono">
                      <span>{doc.size_formatted}</span>
                      <span>·</span>
                      <span className="text-sky-600 dark:text-sky-400 font-semibold">
                        {isIndexing ? '正在后台切片...' : `${doc.chunks_count} 个切片`}
                      </span>
                      <span>·</span>
                      <span>{doc.created_at?.slice(0, 16)}</span>
                    </div>
                    {isFailed && doc.error_message && (
                      <div className="text-[11px] text-rose-600 dark:text-rose-300 mt-1.5 bg-rose-50 dark:bg-rose-950/40 px-2 py-1 rounded border border-rose-200 dark:border-rose-900/60">
                        {doc.error_message}
                      </div>
                    )}
                    {!isFailed && doc.preview && (
                      <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-1.5 line-clamp-2 leading-relaxed bg-slate-50 dark:bg-slate-950/60 p-1.5 rounded-md border border-slate-100 dark:border-slate-800/60 font-mono">
                        {doc.preview}
                      </div>
                    )}
                  </div>
                </div>

                {/* 操作按钮区 */}
                <div className="flex items-center gap-1 shrink-0 pt-0.5">
                  {isFailed && onRetryKnowledgeDoc ? (
                    <button
                      type="button"
                      onClick={() => onRetryKnowledgeDoc(doc.id)}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium bg-rose-600 hover:bg-rose-700 text-white cursor-pointer"
                      title="重新切片建索引"
                    >
                      <RotateCw className="h-2.5 w-2.5" />
                      <span>重试索引</span>
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={isIndexing}
                      onClick={() => onToggleKnowledgeDoc(doc.id, doc.enabled)}
                      className={`px-2 py-0.5 rounded-full text-[10px] font-medium transition-colors border ${
                        isIndexing
                          ? 'bg-sky-50 border-sky-200 text-sky-500 cursor-not-allowed'
                          : doc.enabled
                          ? 'bg-emerald-50 dark:bg-emerald-950/60 border-emerald-300 dark:border-emerald-700 text-emerald-700 dark:text-emerald-300 cursor-pointer'
                          : 'bg-slate-100 dark:bg-slate-800 border-slate-300 dark:border-slate-700 text-slate-500 cursor-pointer'
                      }`}
                      title={isIndexing ? '后台索引中' : doc.enabled ? '点击禁用该文档参与检索' : '点击启用该文档参与检索'}
                    >
                      {isIndexing ? '索引中' : doc.enabled ? '已启用' : '已停用'}
                    </button>
                  )}

                  <button
                    type="button"
                    disabled={isIndexing}
                    onClick={() => setDetailDocId(doc.id)}
                    className="p-1 rounded-lg hover:bg-sky-50 dark:hover:bg-sky-950/60 text-slate-400 hover:text-sky-600 transition-colors cursor-pointer disabled:opacity-40"
                    title="预览与编辑原文/切片"
                  >
                    <Eye className="h-3.5 w-3.5" />
                  </button>

                  <button
                    type="button"
                    onClick={() =>
                      downloadWithAuth(
                        `/api/agent/bots/${activeBotId}/knowledge/docs/${doc.id}/download`,
                        doc.name
                      ).catch((error) =>
                        showToast({ type: 'error', message: error?.message || '下载文档失败' })
                      )
                    }
                    className="p-1 rounded-lg hover:bg-sky-50 dark:hover:bg-sky-950/60 text-slate-400 hover:text-sky-600 transition-colors cursor-pointer"
                    title="下载原始文件"
                  >
                    <Download className="h-3.5 w-3.5" />
                  </button>

                  <button
                    type="button"
                    onClick={() => onDeleteKnowledgeDoc(doc.id)}
                    className="p-1 rounded-lg hover:bg-rose-50 dark:hover:bg-rose-950/60 text-slate-400 hover:text-rose-600 transition-colors cursor-pointer"
                    title="删除该文档与全部索引切片"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            </div>
            )
          })}
        </div>
      )}

      {/* 知识检索与召回实时调试沙盘 */}
      <div className="mt-4 p-3 rounded-2xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40 space-y-2.5">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-700 dark:text-slate-300">
            <Search className="h-3.5 w-3.5 text-sky-500" />
            <span>知识检索与召回实时调试 (Search Playground)</span>
          </div>
          <span className="text-[10px] text-slate-400 font-mono">
            {formatRetrievalModeLabel(hasSearchedKnowledge ? knowledgeSearchResults[0]?.retrieval_mode : undefined)}
          </span>
        </div>

        <div className="flex items-center gap-2">
          <input
            type="text"
            value={knowledgeSearchQuery}
            onChange={(e) => setKnowledgeSearchQuery(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && onTestSearchKnowledge()}
            placeholder="输入问题或关键词测试召回（如 '10007', '解散群规范', '禁言流程'）..."
            className="flex-1 h-8 px-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 text-xs text-slate-800 dark:text-slate-200 placeholder:text-slate-400 focus:outline-hidden focus:border-sky-500"
          />
          <Button
            size="sm"
            onClick={onTestSearchKnowledge}
            disabled={isSearchingKnowledge || !knowledgeSearchQuery.trim()}
            className="h-8 px-3 text-xs bg-sky-600 hover:bg-sky-500 text-white cursor-pointer shrink-0"
          >
            {isSearchingKnowledge ? <Loader2 className="h-3 w-3 animate-spin" /> : '测试召回'}
          </Button>
        </div>

        {/* 搜索测试结果 */}
        {hasSearchedKnowledge && (
          <div className="space-y-2 pt-1 border-t border-slate-200 dark:border-slate-800/80">
            {knowledgeSearchWarnings.length > 0 && (
              <div className="space-y-1 rounded-lg border border-amber-200 bg-amber-50/80 px-2.5 py-2 text-[11px] text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
                {knowledgeSearchWarnings.map((w, i) => (
                  <div key={i} className="flex items-start gap-1.5">
                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
                    <span>{w}</span>
                  </div>
                ))}
              </div>
            )}
            <div className="text-[11px] text-slate-500 flex items-center justify-between">
              <span>命中文档切片 ({knowledgeSearchResults.length} 条)</span>
              {knowledgeSearchResults.length > 0 && (
                <span className="text-emerald-600 dark:text-emerald-400 font-mono text-[10px]">
                  最高相关度: {knowledgeSearchResults[0]?.score}
                </span>
              )}
            </div>

            {knowledgeSearchResults.length === 0 ? (
              <div className="p-3 text-center text-slate-400 text-xs">
                未匹配到相关文档切片。请检查关键词或尝试上传包含该知识的手册文档。
              </div>
            ) : (
              knowledgeSearchResults.map((res: any, idx: number) => (
                <div
                  key={idx}
                  className="p-2.5 rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 text-xs space-y-1"
                >
                  <div className="flex items-center justify-between gap-2 font-semibold text-slate-700 dark:text-slate-300">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span
                        className={`shrink-0 rounded px-1 py-0 text-[9px] font-medium ${
                          res.kb_scope === 'shared'
                            ? 'bg-purple-50 text-purple-700 dark:bg-purple-950/60 dark:text-purple-300 border border-purple-200/80 dark:border-purple-800'
                            : 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
                        }`}
                      >
                        {res.kb_scope === 'shared' ? `共享库:${res.kb_name || ''}` : '私有库'}
                      </span>
                      <span className="truncate max-w-[180px]">
                        《{res.doc_name}》- {res.title}
                      </span>
                      {res.citation && (
                        <span
                          className="shrink-0 rounded bg-sky-50 dark:bg-sky-950/60 border border-sky-200/80 dark:border-sky-800/70 px-1 py-0 font-mono text-[9px] font-medium text-sky-700 dark:text-sky-300"
                          title={`引用标记: ${res.citation}`}
                        >
                          {res.citation}
                        </span>
                      )}
                    </div>
                    <InfoTooltip
                      title="召回相关度打分"
                      align="right"
                      rows={[
                        ...(typeof res?.score === 'number' ? [{ label: '综合得分', value: String(res.score) }] : []),
                        ...(typeof res?.bm25_score === 'number' ? [{ label: 'BM25 词法', value: String(res.bm25_score) }] : []),
                        ...(typeof res?.vector_score === 'number' ? [{ label: '向量语义', value: String(res.vector_score) }] : []),
                        ...(typeof res?.rerank_score === 'number' ? [{ label: '重排精筛', value: String(res.rerank_score) }] : []),
                        ...(res?.retrieval_mode ? [{ label: '检索模式', value: formatRetrievalModeLabel(res.retrieval_mode) }] : []),
                      ]}
                      note="分数越高表示该切片与查询越相关"
                    >
                      <Badge
                        className="bg-sky-100 dark:bg-sky-950 text-sky-700 dark:text-sky-300 border-sky-300 font-mono text-[10px] h-4 px-1.5 shrink-0 hover:bg-sky-200/80 dark:hover:bg-sky-900/80 transition-colors"
                      >
                        Score: {res.score}
                      </Badge>
                    </InfoTooltip>
                  </div>
                  <div className="p-2 rounded bg-slate-50 dark:bg-slate-950 text-[11px] font-mono text-slate-600 dark:text-slate-400 whitespace-pre-wrap leading-relaxed max-h-36 overflow-y-auto">
                    {res.content}
                  </div>
                </div>
              ))
            )}
          </div>
        )}
      </div>

      <KbAddSourceModal
        open={addModalOpen}
        kb={syntheticKb}
        apiBase={privateApiBase}
        onClose={() => setAddModalOpen(false)}
        onAdded={handleRefreshAll}
        showToast={showToast}
      />

      <KbDocDetailDrawer
        open={Boolean(detailDocId)}
        kbId={activeBotId}
        docId={detailDocId}
        apiBase={privateApiBase}
        onClose={() => setDetailDocId(null)}
        onChanged={handleRefreshAll}
        showToast={showToast}
      />

      {folderDialog && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={folderDialog.mode === 'rename' ? '重命名文件夹' : '移动文档到文件夹'}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-[1px]"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !isBatchUpdating) setFolderDialog(null)
          }}
        >
          <div className="w-full max-w-sm rounded-xl border border-slate-200 bg-white p-4 shadow-xl dark:border-slate-800 dark:bg-slate-900 space-y-3">
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              {folderDialog.mode === 'rename' ? '重命名文件夹' : `移动 ${selectedDocIds.length} 份文档到目录`}
            </h3>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              {folderDialog.mode === 'rename'
                ? '支持用 / 分隔多级目录，子目录路径会一并更新。'
                : '输入目标文件夹路径（用 / 分隔），留空则移回根目录。'}
            </p>
            <input
              type="text"
              autoFocus
              value={folderDialog.value}
              onChange={(e) => setFolderDialog((prev) => (prev ? { ...prev, value: e.target.value } : null))}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void handleSubmitFolderDialog()
                if (e.key === 'Escape' && !isBatchUpdating) setFolderDialog(null)
              }}
              placeholder="例如：ops/runbooks"
              className="w-full h-9 px-3 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 text-xs text-slate-900 dark:text-slate-100 focus:outline-hidden focus:border-sky-500"
            />
            <div className="flex justify-end gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={isBatchUpdating}
                onClick={() => setFolderDialog(null)}
                className="h-8 text-xs cursor-pointer"
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={isBatchUpdating || (folderDialog.mode === 'rename' && !folderDialog.value.trim())}
                onClick={() => void handleSubmitFolderDialog()}
                className="h-8 text-xs bg-sky-600 hover:bg-sky-500 text-white cursor-pointer"
              >
                {isBatchUpdating ? <Loader2 className="h-3 w-3 animate-spin" /> : '确定'}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
