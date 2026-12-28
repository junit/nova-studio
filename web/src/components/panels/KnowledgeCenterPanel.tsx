import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  ArrowLeft,
  BookOpen,
  Cpu,
  Download,
  Folder,
  FolderInput,
  HelpCircle,
  Layers,
  Loader2,
  PanelLeftOpen,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  Trash2,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { downloadWithAuth } from '@/lib/auth'
import { useApiStore } from '@/stores/apiStore'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { FilterSegmentedBar, SettingsPageShell } from './settings/SettingsPageShell'
import { KbFormModal } from './knowledge/KbFormModal'
import { KbAddSourceModal } from './knowledge/KbAddSourceModal'
import { KbDocDetailDrawer } from './knowledge/KbDocDetailDrawer'
import { KbFolderTree } from './knowledge/KbFolderTree'
import {
  sourceTypeBadgeClass,
  sourceTypeLabel,
  type KbFolderNode,
  type KbFolderTree as KbFolderTreeData,
  type SharedKbDoc,
  type SharedKbItem,
} from './knowledge/types'

export interface KnowledgeCenterPanelProps {
  onOpenModelSettings?: () => void
}

export const KnowledgeCenterPanel: React.FC<KnowledgeCenterPanelProps> = ({
  onOpenModelSettings,
}) => {
  const showToast = useApiStore((state) => state.showToast)
  const [kbs, setKbs] = useState<SharedKbItem[]>([])
  const [loading, setLoading] = useState(true)
  const [query, setQuery] = useState('')
  const [kbTypeFilter, setKbTypeFilter] = useState<'all' | 'document' | 'faq'>('all')
  const [selectedKb, setSelectedKb] = useState<SharedKbItem | null>(null)
  const [docs, setDocs] = useState<SharedKbDoc[]>([])
  const [docsLoading, setDocsLoading] = useState(false)
  const [docQuery, setDocQuery] = useState('')
  const [docFilter, setDocFilter] = useState<'all' | 'enabled' | 'disabled'>('all')
  const [selectedDocIds, setSelectedDocIds] = useState<string[]>([])
  const [batchBusy, setBatchBusy] = useState(false)

  const [reindexing, setReindexing] = useState(false)
  const [reparsingAll, setReparsingAll] = useState(false)
  const [confirmReparse, setConfirmReparse] = useState<{ docIds?: string[]; count: number } | null>(null)
  const [activeReparseJob, setActiveReparseJob] = useState<{
    job_id: string
    kb_id: string
    status: string
    queued_docs: number
    completed_docs: number
    failed_count: number
    cancelled_docs: number
  } | null>(null)
  const [searchQ, setSearchQ] = useState('')
  const [searchResults, setSearchResults] = useState<any[]>([])
  const [searchWarnings, setSearchWarnings] = useState<string[]>([])
  const [searching, setSearching] = useState(false)
  const [hasSearched, setHasSearched] = useState(false)
  const [folderTree, setFolderTree] = useState<KbFolderTreeData>({ total_count: 0, root_count: 0, folders: [] })
  const [selectedFolderPath, setSelectedFolderPath] = useState<string | null>(null)
  const [folderTreeCollapsed, setFolderTreeCollapsed] = useState(false)
  const [renameTarget, setRenameTarget] = useState<KbFolderNode | null>(null)
  const [renameValue, setRenameValue] = useState('')
  const [moveFolderOpen, setMoveFolderOpen] = useState(false)
  const [moveFolderValue, setMoveFolderValue] = useState('')
  const [retrievalStatus, setRetrievalStatus] = useState<{
    embedding_configured: boolean
    embedding_model?: string
    rerank_configured?: boolean
  } | null>(null)
  const [dismissedEmbedHint, setDismissedEmbedHint] = useState(false)

  const [formModal, setFormModal] = useState<{ open: boolean; kb: SharedKbItem | null }>({
    open: false,
    kb: null,
  })
  const [addSourceOpen, setAddSourceOpen] = useState(false)
  const [detailDocId, setDetailDocId] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<SharedKbItem | null>(null)
  const [deleteDocTarget, setDeleteDocTarget] = useState<SharedKbDoc | null>(null)
  const [confirmBatchDelete, setConfirmBatchDelete] = useState(false)

  const loadKbs = useCallback(async () => {
    setLoading(true)
    try {
      const res = await fetch('/api/agent/knowledge-bases', { cache: 'no-store' })
      if (!res.ok) throw new Error('无法读取共享知识库列表')
      const data = await res.json()
      const list: SharedKbItem[] = Array.isArray(data?.knowledge_bases) ? data.knowledge_bases : []
      setKbs(list)
      if (data?.retrieval_status && typeof data.retrieval_status === 'object') {
        setRetrievalStatus({
          embedding_configured: Boolean(data.retrieval_status.embedding_configured),
          embedding_model: String(data.retrieval_status.embedding_model || ''),
          rerank_configured: Boolean(data.retrieval_status.rerank_configured),
        })
      }
      setSelectedKb((prev) => (prev ? list.find((k) => k.kb_id === prev.kb_id) || null : null))
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setLoading(false)
    }
  }, [showToast])

  useEffect(() => {
    void loadKbs()
  }, [loadKbs])

  const loadDocs = useCallback(async (kbId: string) => {
    setDocsLoading(true)
    try {
      const [docsRes, foldersRes] = await Promise.all([
        fetch(`/api/agent/knowledge-bases/${encodeURIComponent(kbId)}/docs`, { cache: 'no-store' }),
        fetch(`/api/agent/knowledge-bases/${encodeURIComponent(kbId)}/folders`, { cache: 'no-store' }),
      ])
      if (!docsRes.ok) throw new Error('无法读取文档列表')
      const data = await docsRes.json()
      const list: SharedKbDoc[] = Array.isArray(data?.docs) ? data.docs : []
      setDocs(list)
      const validIds = new Set(list.map((d) => d.id))
      setSelectedDocIds((prev) => prev.filter((id) => validIds.has(id)))
      if (foldersRes.ok) {
        const fData = await foldersRes.json()
        setFolderTree({
          total_count: Number(fData?.total_count ?? list.length),
          root_count: Number(fData?.root_count ?? 0),
          folders: Array.isArray(fData?.folders) ? fData.folders : [],
        })
      }
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setDocsLoading(false)
    }
  }, [showToast])

  useEffect(() => {
    if (selectedKb) {
      setSearchResults([])
      setSearchWarnings([])
      setHasSearched(false)
      setSearchQ('')
      setDocQuery('')
      setDocFilter('all')
      setSelectedFolderPath(null)
      setSelectedDocIds([])
      setDetailDocId(null)
      void loadDocs(selectedKb.kb_id)
    }
  }, [selectedKb?.kb_id, loadDocs])

  const hasIndexingDocs = useMemo(
    () => docs.some((d) => d.index_status === 'indexing'),
    [docs],
  )
  useEffect(() => {
    if (!selectedKb || !hasIndexingDocs) return
    const kbId = selectedKb.kb_id
    const timer = window.setInterval(() => {
      void fetch(`/api/agent/knowledge-bases/${encodeURIComponent(kbId)}/docs`, { cache: 'no-store' })
        .then((res) => (res.ok ? res.json() : null))
        .then((data) => {
          if (Array.isArray(data?.docs)) {
            setDocs(data.docs)
            if (data.docs.every((d: SharedKbDoc) => d.index_status !== 'indexing')) {
              void loadKbs()
            }
          }
        })
        .catch(() => undefined)
    }, 1500)
    return () => window.clearInterval(timer)
  }, [selectedKb?.kb_id, hasIndexingDocs, loadKbs])

  const docKbCount = useMemo(() => kbs.filter((k) => k.kb_type !== 'faq').length, [kbs])
  const faqKbCount = useMemo(() => kbs.filter((k) => k.kb_type === 'faq').length, [kbs])

  const filteredKbs = useMemo(() => {
    const q = query.trim().toLowerCase()
    return kbs.filter((k) => {
      if (kbTypeFilter === 'faq' && k.kb_type !== 'faq') return false
      if (kbTypeFilter === 'document' && k.kb_type === 'faq') return false
      if (!q) return true
      return `${k.name} ${k.description} ${(k.tags || []).join(' ')}`.toLowerCase().includes(q)
    })
  }, [kbs, query, kbTypeFilter])

  const filteredDocs = useMemo(() => {
    const q = docQuery.trim().toLowerCase()
    return docs.filter((d) => {
      if (selectedFolderPath === '') {
        if ((d.folder_path || '').trim() !== '') return false
      } else if (selectedFolderPath !== null) {
        const fp = (d.folder_path || '').trim()
        if (fp !== selectedFolderPath && !fp.startsWith(`${selectedFolderPath}/`)) return false
      }
      if (docFilter === 'enabled' && !d.enabled) return false
      if (docFilter === 'disabled' && d.enabled) return false
      if (!q) return true
      return `${d.name} ${d.folder_path || ''} ${d.preview || ''} ${(d.tags || []).join(' ')} ${d.source_url || ''}`
        .toLowerCase()
        .includes(q)
    })
  }, [docs, docQuery, docFilter, selectedFolderPath])

  const showFolderTree = folderTree.folders.length > 0

  const handleConfirmRenameFolder = async () => {
    if (!selectedKb || !renameTarget) return
    const nextPath = renameValue.trim()
    if (!nextPath) return
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/folders/rename`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ old_path: renameTarget.path, new_path: nextPath }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '重命名目录失败')
      if (selectedFolderPath === renameTarget.path) setSelectedFolderPath(nextPath)
      else if (selectedFolderPath && selectedFolderPath.startsWith(`${renameTarget.path}/`)) {
        setSelectedFolderPath(`${nextPath}/${selectedFolderPath.slice(renameTarget.path.length + 1)}`)
      }
      setRenameTarget(null)
      showToast({ type: 'success', message: `目录已更新（影响 ${data?.updated_count ?? 0} 份文档）` })
      await loadDocs(selectedKb.kb_id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    }
  }

  const handleConfirmMoveDocs = async () => {
    if (!selectedKb || selectedDocIds.length === 0) return
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/move-folder`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ doc_ids: selectedDocIds, folder_path: moveFolderValue.trim() }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '移动文档失败')
      setMoveFolderOpen(false)
      setMoveFolderValue('')
      setSelectedDocIds([])
      showToast({ type: 'success', message: `已移动 ${data?.updated_count ?? 0} 份文档` })
      await loadDocs(selectedKb.kb_id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    }
  }

  const allFilteredSelected =
    filteredDocs.length > 0 && filteredDocs.every((d) => selectedDocIds.includes(d.id))

  const toggleSelectAllFiltered = () => {
    if (allFilteredSelected) {
      const drop = new Set(filteredDocs.map((d) => d.id))
      setSelectedDocIds((prev) => prev.filter((id) => !drop.has(id)))
    } else {
      setSelectedDocIds((prev) => Array.from(new Set([...prev, ...filteredDocs.map((d) => d.id)])))
    }
  }

  const toggleSelectDoc = (docId: string) => {
    setSelectedDocIds((prev) =>
      prev.includes(docId) ? prev.filter((id) => id !== docId) : [...prev, docId],
    )
  }

  const handleRetryDoc = async (doc: SharedKbDoc) => {
    if (!selectedKb) return
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/${encodeURIComponent(doc.id)}/retry`,
        { method: 'POST' },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '重试索引失败')
      showToast({ type: 'info', message: '已重新提交后台索引任务' })
      await loadDocs(selectedKb.kb_id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    }
  }

  const handleToggleDoc = async (doc: SharedKbDoc) => {
    if (!selectedKb) return
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/${encodeURIComponent(doc.id)}`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: !doc.enabled }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '更新状态失败')
      await loadDocs(selectedKb.kb_id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    }
  }

  const handleDeleteDoc = async (docId: string) => {
    if (!selectedKb) return
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/${encodeURIComponent(docId)}`,
        { method: 'DELETE' },
      )
      if (!res.ok) throw new Error('删除文档失败')
      await Promise.all([loadDocs(selectedKb.kb_id), loadKbs()])
      showToast({ type: 'success', message: '已删除文档' })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    }
  }

  const handleBatchToggle = async (enabled: boolean) => {
    if (!selectedKb || !selectedDocIds.length || batchBusy) return
    setBatchBusy(true)
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/batch-toggle`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ doc_ids: selectedDocIds, enabled }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '批量更新失败')
      showToast({
        type: 'success',
        message: `已批量${enabled ? '启用' : '停用'} ${data?.updated_count ?? selectedDocIds.length} 份文档`,
      })
      setSelectedDocIds([])
      await loadDocs(selectedKb.kb_id)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setBatchBusy(false)
    }
  }

  const handleBatchDelete = async () => {
    if (!selectedKb || !selectedDocIds.length || batchBusy) return
    setConfirmBatchDelete(false)
    setBatchBusy(true)
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/batch-delete`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ doc_ids: selectedDocIds }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '批量删除失败')
      showToast({ type: 'success', message: `已删除 ${data?.deleted_count ?? selectedDocIds.length} 份文档` })
      setSelectedDocIds([])
      await Promise.all([loadDocs(selectedKb.kb_id), loadKbs()])
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setBatchBusy(false)
    }
  }

  const handleReindex = async () => {
    if (!selectedKb || reindexing) return
    setReindexing(true)
    try {
      const res = await fetch(`/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/reindex`, { method: 'POST' })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '重建向量失败')
      showToast({ type: 'success', message: `已更新 ${data.updated_docs || 0} 篇文档向量索引` })
      await Promise.all([loadDocs(selectedKb.kb_id), loadKbs()])
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setReindexing(false)
    }
  }

  const handleConfirmReparse = async () => {
    if (!selectedKb || !confirmReparse || reparsingAll) return
    const targetDocIds = confirmReparse.docIds
    setConfirmReparse(null)
    setReparsingAll(true)
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/reparse-all?async_reparse=true`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(targetDocIds ? { doc_ids: targetDocIds } : {}),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '批量重解析失败')
      const skipped = Number(data?.skipped_docs || 0)
      const failedCount = Array.isArray(data?.failed_docs) ? data.failed_docs.length : 0
      if (data?.async_reparsing) {
        const queued = Number(data?.queued_docs || 0)
        if (data?.job_id && queued > 0) {
          setActiveReparseJob({
            job_id: String(data.job_id),
            kb_id: selectedKb.kb_id,
            status: String(data?.job?.status || 'running'),
            queued_docs: queued,
            completed_docs: Number(data?.job?.completed_docs || 0),
            failed_count: Number(data?.job?.failed_count || failedCount),
            cancelled_docs: Number(data?.job?.cancelled_docs || 0),
          })
        }
        const parts = [`已提交 ${queued} 篇文档后台重解析，状态将自动刷新`]
        if (failedCount > 0) parts.push(`失败 ${failedCount} 篇`)
        if (skipped > 0) parts.push(`跳过 ${skipped} 篇`)
        showToast({
          type: failedCount > 0 ? 'error' : 'info',
          message: parts.join('，'),
        })
      } else {
        const reparsed = Number(data?.reparsed_docs || 0)
        const parts = [`已重解析 ${reparsed} 篇`]
        if (failedCount > 0) parts.push(`失败 ${failedCount} 篇`)
        if (skipped > 0) parts.push(`跳过 ${skipped} 篇`)
        showToast({
          type: failedCount > 0 ? 'error' : reparsed > 0 ? 'success' : 'info',
          message: parts.join('，'),
        })
      }
      if (targetDocIds) setSelectedDocIds([])
      await Promise.all([loadDocs(selectedKb.kb_id), loadKbs()])
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setReparsingAll(false)
    }
  }

  useEffect(() => {
    if (!activeReparseJob || activeReparseJob.status !== 'running') return
    const { job_id, kb_id } = activeReparseJob
    const timer = window.setInterval(async () => {
      try {
        const res = await fetch(
          `/api/agent/knowledge-bases/${encodeURIComponent(kb_id)}/reparse-jobs/${encodeURIComponent(job_id)}`,
          { cache: 'no-store' },
        )
        if (!res.ok) {
          setActiveReparseJob(null)
          return
        }
        const data = await res.json().catch(() => ({}))
        const job = data?.job
        if (!job) {
          setActiveReparseJob(null)
          return
        }
        const nextStatus = String(job.status || 'running')
        if (nextStatus !== 'running') {
          setActiveReparseJob(null)
          showToast({
            type: nextStatus === 'cancelled' ? 'info' : Number(job.failed_count || 0) > 0 ? 'error' : 'success',
            message:
              nextStatus === 'cancelled'
                ? `已取消重解析任务（已完成 ${Number(job.completed_docs || 0)} 篇，取消 ${Number(job.cancelled_docs || 0)} 篇）`
                : `重解析完成：成功 ${Number(job.completed_docs || 0)} 篇${Number(job.failed_count || 0) > 0 ? `，失败 ${Number(job.failed_count)} 篇` : ''}`,
          })
          await Promise.all([loadDocs(kb_id), loadKbs()])
        } else {
          setActiveReparseJob({
            job_id,
            kb_id,
            status: nextStatus,
            queued_docs: Number(job.queued_docs || 0),
            completed_docs: Number(job.completed_docs || 0),
            failed_count: Number(job.failed_count || 0),
            cancelled_docs: Number(job.cancelled_docs || 0),
          })
        }
      } catch {
        // ignore transient poll error
      }
    }, 1200)
    return () => window.clearInterval(timer)
  }, [activeReparseJob, loadDocs, loadKbs, showToast])

  const handleCancelReparseJob = async () => {
    if (!activeReparseJob) return
    try {
      const res = await fetch(
        `/api/agent/knowledge-bases/${encodeURIComponent(activeReparseJob.kb_id)}/reparse-jobs/${encodeURIComponent(activeReparseJob.job_id)}/cancel`,
        { method: 'POST' },
      )
      if (res.ok) {
        showToast({ type: 'info', message: '已请求取消剩余重解析任务' })
      }
    } catch {
      showToast({ type: 'error', message: '取消重解析任务失败' })
    }
  }

  const handleSearch = async () => {
    if (!selectedKb || !searchQ.trim() || searching) return
    setSearching(true)
    try {
      const res = await fetch(`/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query: searchQ.trim(), top_k: 5 }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : '检索失败')
      setSearchResults(Array.isArray(data?.results) ? data.results : [])
      setSearchWarnings(Array.isArray(data?.warnings) ? data.warnings : [])
      setHasSearched(true)
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSearching(false)
    }
  }

  return (
    <SettingsPageShell
      maxWidthClass={selectedKb ? 'max-w-7xl' : 'max-w-6xl'}
      leading={
        selectedKb ? (
          <Button type="button" variant="outline" size="sm" onClick={() => setSelectedKb(null)} className="h-8 text-xs cursor-pointer">
            <ArrowLeft className="mr-1 h-3.5 w-3.5" />
            返回列表
          </Button>
        ) : undefined
      }
      title={selectedKb ? selectedKb.name : '共享知识库中心'}
      badge={
        selectedKb ? (
          <Badge
            variant="outline"
            className={
              selectedKb.kb_type === 'faq'
                ? 'border-amber-300 bg-amber-50 text-[10px] text-amber-700 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-300'
                : 'border-blue-300 bg-blue-50 text-[10px] text-blue-700 dark:border-blue-800 dark:bg-blue-950/60 dark:text-blue-300'
            }
          >
            {selectedKb.kb_type === 'faq' ? 'FAQ 问答库' : '文档库'}
          </Badge>
        ) : undefined
      }
      description={
        selectedKb
          ? `${selectedKb.description || '支持多文件上传、网页导入、在线 Markdown、FAQ 与切片精编。'} · 切片 ${selectedKb.chunk_size} 字 / 重叠 ${selectedKb.chunk_overlap_lines} 行`
          : '集中管理跨智能体复用的公司规范、FAQ 与排障手册；各智能体同时保留独立的轻量私有知识库。'
      }
      actions={
        <>
          {onOpenModelSettings && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={onOpenModelSettings}
              title="前往系统配置设置 Embedding 向量模型与 Rerank 重排模型"
              className="h-8 text-xs cursor-pointer"
            >
              <Cpu className="mr-1 h-3.5 w-3.5" />
              检索模型
            </Button>
          )}
          {!selectedKb ? (
            <Button
              type="button"
              size="sm"
              onClick={() => setFormModal({ open: true, kb: null })}
              className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
            >
              <Plus className="mr-1 h-3.5 w-3.5" />
              新建共享知识库
            </Button>
          ) : (
            <>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setFormModal({ open: true, kb: selectedKb })}
                className="h-8 text-xs cursor-pointer"
              >
                <Settings2 className="mr-1 h-3.5 w-3.5" />
                库设置
              </Button>
              {docs.length > 0 && (
                <>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={reparsingAll}
                    onClick={() => setConfirmReparse({ count: docs.length })}
                    className="h-8 text-xs cursor-pointer"
                  >
                    <RefreshCw className={`mr-1 h-3.5 w-3.5 ${reparsingAll ? 'animate-spin' : ''}`} />
                    {reparsingAll ? '重解析中…' : '全部重解析'}
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={reindexing}
                    onClick={() => void handleReindex()}
                    className="h-8 text-xs cursor-pointer"
                  >
                    <RefreshCw className={`mr-1 h-3.5 w-3.5 ${reindexing ? 'animate-spin' : ''}`} />
                    重建向量
                  </Button>
                </>
              )}
              <Button
                type="button"
                size="sm"
                onClick={() => setAddSourceOpen(true)}
                className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
              >
                <Plus className="mr-1 h-3.5 w-3.5" />
                添加资料
              </Button>
            </>
          )}
        </>
      }
    >
        {retrievalStatus && !retrievalStatus.embedding_configured && !dismissedEmbedHint && (
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-3.5 py-2.5 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
            <div className="flex items-center gap-2 min-w-0">
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
              <span>
                当前未配置向量模型（Embedding），知识库暂仅使用关键词检索，语义召回效果有限。
              </span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              {onOpenModelSettings && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={onOpenModelSettings}
                  className="h-7 text-[11px] border-amber-300 bg-white/80 text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-slate-900/60 dark:text-amber-200 cursor-pointer"
                >
                  去配置检索模型
                </Button>
              )}
              <button
                type="button"
                onClick={() => setDismissedEmbedHint(true)}
                aria-label="关闭提示"
                className="rounded p-1 text-amber-600/80 hover:bg-amber-200/50 dark:text-amber-300 cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )}
        {selectedKb && activeReparseJob && activeReparseJob.kb_id === selectedKb.kb_id && (
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-200 bg-sky-50/80 px-3.5 py-2.5 text-xs text-sky-900 dark:border-sky-900/60 dark:bg-sky-950/40 dark:text-sky-200">
            <div className="flex items-center gap-2 min-w-0">
              <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-sky-600 dark:text-sky-400" />
              <span className="tabular-nums">
                正在后台重解析 {activeReparseJob.completed_docs + activeReparseJob.cancelled_docs} / {activeReparseJob.queued_docs} 篇
                {activeReparseJob.failed_count > 0 ? `（失败 ${activeReparseJob.failed_count} 篇）` : ''}
              </span>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void handleCancelReparseJob()}
              className="h-7 text-[11px] border-sky-300 bg-white/80 text-sky-800 hover:bg-sky-100 dark:border-sky-800 dark:bg-slate-900/60 dark:text-sky-200 cursor-pointer shrink-0"
            >
              取消
            </Button>
          </div>
        )}
        {selectedKb && retrievalStatus?.embedding_configured && (selectedKb.stale_vector_docs_count || 0) > 0 && (
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-3.5 py-2.5 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
            <div className="flex items-center gap-2 min-w-0">
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
              <span>
                有 <span className="font-mono font-semibold tabular-nums">{selectedKb.stale_vector_docs_count}</span> 篇文档向量缺失或与当前模型（<code className="font-mono text-[11px]">{retrievalStatus.embedding_model}</code>）不一致，建议重建向量以恢复完整语义召回。
              </span>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={reindexing}
              onClick={() => void handleReindex()}
              className="h-7 text-[11px] border-amber-300 bg-white/80 text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-slate-900/60 dark:text-amber-200 cursor-pointer shrink-0"
            >
              <RefreshCw className={`mr-1 h-3 w-3 ${reindexing ? 'animate-spin' : ''}`} />
              立即重建向量
            </Button>
          </div>
        )}
        {!selectedKb ? (
          <div className="space-y-4">
            {/* Filter + Search toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-3">
              <FilterSegmentedBar
                ariaLabel="筛选知识库类型"
                value={kbTypeFilter}
                onChange={setKbTypeFilter}
                options={[
                  { value: 'all', label: '全部', count: kbs.length },
                  { value: 'document', label: '文档库', count: docKbCount },
                  { value: 'faq', label: 'FAQ 问答库', count: faqKbCount },
                ]}
              />

              <div className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                <input
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="搜索共享知识库…"
                  className="h-8 w-56 rounded-lg border border-slate-200 bg-white pl-8 pr-3 text-xs text-slate-800 focus:border-blue-500 focus:outline-none dark:border-slate-800 dark:bg-slate-900 dark:text-slate-100"
                />
              </div>
            </div>

            {loading ? (
              <div className="flex items-center justify-center gap-2 py-20 text-xs text-slate-500">
                <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                正在加载共享知识库…
              </div>
            ) : filteredKbs.length === 0 ? (
              <div className="flex flex-col items-center justify-center rounded-xl border border-slate-200/90 bg-white px-4 py-14 text-center shadow-2xs dark:border-slate-800 dark:bg-slate-900">
                <p className="text-xs font-medium text-slate-600 dark:text-slate-300">
                  {query.trim() ? '没有找到匹配的共享知识库' : '当前分类还没有共享知识库'}
                </p>
                <p className="mt-1 text-[11px] text-slate-400">
                  {query.trim() ? '试试更换搜索词或切换筛选条件。' : '创建共享知识库后，可跨多个智能体复用文档与 FAQ。'}
                </p>
                <Button
                  type="button"
                  size="sm"
                  onClick={() => setFormModal({ open: true, kb: null })}
                  className="mt-4 h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>新建共享知识库</span>
                </Button>
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
                {filteredKbs.map((kb) => {
                  const isFaq = kb.kb_type === 'faq'
                  return (
                    <article
                      key={kb.kb_id}
                      className="group flex flex-col justify-between rounded-xl border border-slate-200/90 bg-white p-4 shadow-2xs transition-all hover:border-blue-300 hover:shadow-sm dark:border-slate-800 dark:bg-slate-900 dark:hover:border-blue-700"
                    >
                      <div className="space-y-2.5">
                        <div className="flex items-start justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => setSelectedKb(kb)}
                            className="flex min-w-0 flex-1 items-center gap-2.5 text-left cursor-pointer"
                          >
                            <div
                              className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-xl ${
                                isFaq
                                  ? 'bg-amber-50 text-amber-600 dark:bg-amber-950/60 dark:text-amber-400'
                                  : 'bg-blue-50 text-blue-600 dark:bg-blue-950/60 dark:text-blue-400'
                              }`}
                            >
                              {isFaq ? <HelpCircle className="h-4 w-4" /> : <BookOpen className="h-4 w-4" />}
                            </div>
                            <div className="min-w-0">
                              <div className="flex items-center gap-1.5">
                                <h3 className="truncate text-sm font-bold text-slate-900 dark:text-slate-100">{kb.name}</h3>
                              </div>
                              <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-slate-400">
                                <span>{isFaq ? 'FAQ 问答库' : '文档库'}</span>
                                <span>· {kb.docs_count} 篇</span>
                                <span>· {kb.chunks_count} 切片</span>
                              </div>
                            </div>
                          </button>
                          <div className="flex shrink-0 items-center gap-0.5">
                            <button
                              type="button"
                              onClick={() => setFormModal({ open: true, kb })}
                              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
                              title="编辑知识库设置"
                            >
                              <Settings2 className="h-3.5 w-3.5" />
                            </button>
                            <button
                              type="button"
                              onClick={() => setDeleteTarget(kb)}
                              className="rounded-lg p-1.5 text-slate-400 opacity-70 hover:bg-rose-50 hover:text-rose-600 group-hover:opacity-100 dark:hover:bg-rose-950/40 cursor-pointer"
                              title="删除共享知识库"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </div>
                        <p className="line-clamp-2 text-xs text-slate-600 dark:text-slate-400">
                          {kb.description || '点击打开管理资料、切片编辑与测试召回效果。'}
                        </p>
                        {kb.tags && kb.tags.length > 0 && (
                          <div className="flex flex-wrap gap-1">
                            {kb.tags.slice(0, 4).map((tag) => (
                              <span
                                key={tag}
                                className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400"
                              >
                                {tag}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                      <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3 text-[11px] dark:border-slate-800">
                        <div className="flex items-center gap-2">
                          <Badge variant="outline" className="text-[10px]">已挂载 {kb.linked_bots_count} 个助手</Badge>
                          <span className="text-[10px] text-slate-400">{kb.chunk_size}字/块</span>
                        </div>
                        <button type="button" onClick={() => setSelectedKb(kb)} className="font-semibold text-blue-600 hover:underline dark:text-blue-400 cursor-pointer">
                          管理资料 →
                        </button>
                      </div>
                    </article>
                  )
                })}
              </div>
            )}
          </div>
        ) : (
          <div
            className={`grid grid-cols-1 gap-5 ${
              docs.length === 0
                ? showFolderTree && !folderTreeCollapsed
                  ? 'lg:grid-cols-[220px_1fr]'
                  : ''
                : showFolderTree && !folderTreeCollapsed
                ? 'lg:grid-cols-[220px_1fr_340px]'
                : 'lg:grid-cols-[1fr_360px]'
            }`}
          >
            {showFolderTree && !folderTreeCollapsed && (
              <KbFolderTree
                tree={folderTree}
                selectedPath={selectedFolderPath}
                onSelect={setSelectedFolderPath}
                onRenameFolder={(node) => {
                  setRenameTarget(node)
                  setRenameValue(node.path)
                }}
                onCollapse={() => setFolderTreeCollapsed(true)}
              />
            )}
            <section className="space-y-3 rounded-xl border border-slate-200/90 bg-white p-4 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
              {selectedFolderPath !== null && (
                <div className="flex flex-wrap items-center gap-1.5 rounded-xl bg-slate-50 px-3 py-1.5 text-[11px] text-slate-600 dark:bg-slate-950/60 dark:text-slate-300">
                  <Folder className="h-3.5 w-3.5 text-amber-500" />
                  <span className="font-mono font-medium">
                    {selectedFolderPath === '' ? '根目录（未归类）' : selectedFolderPath}
                  </span>
                  <button
                    type="button"
                    onClick={() => setSelectedFolderPath(null)}
                    className="ml-auto text-blue-600 hover:underline dark:text-blue-400 cursor-pointer"
                  >
                    显示全部文档
                  </button>
                </div>
              )}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  {showFolderTree && folderTreeCollapsed && (
                    <button
                      type="button"
                      onClick={() => setFolderTreeCollapsed(false)}
                      title="展开目录树"
                      aria-label="展开目录树"
                      className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
                    >
                      <PanelLeftOpen className="h-3.5 w-3.5" />
                    </button>
                  )}
                  <input
                    type="checkbox"
                    aria-label="全选当前列表文档"
                    checked={allFilteredSelected}
                    onChange={toggleSelectAllFiltered}
                    disabled={filteredDocs.length === 0}
                    className="h-3.5 w-3.5 rounded accent-blue-600 cursor-pointer"
                  />
                  <h2 className="text-xs font-bold text-slate-800 dark:text-slate-100">
                    资料列表 ({filteredDocs.length}{filteredDocs.length !== docs.length ? ` / ${docs.length}` : ''})
                  </h2>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <div className="relative">
                    <Search className="pointer-events-none absolute left-2 top-1.5 h-3.5 w-3.5 text-slate-400" />
                    <input
                      value={docQuery}
                      onChange={(e) => setDocQuery(e.target.value)}
                      placeholder="搜索文档名称/标签…"
                      className="h-7 w-44 rounded-lg border border-slate-200 bg-slate-50 pl-7 pr-2 text-xs focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
                    />
                  </div>
                  <FilterSegmentedBar
                    ariaLabel="筛选文档状态"
                    size="sm"
                    value={docFilter}
                    onChange={setDocFilter}
                    options={[
                      { value: 'all', label: '全部' },
                      { value: 'enabled', label: '已启用' },
                      { value: 'disabled', label: '已停用' },
                    ]}
                  />
                </div>
              </div>

              {selectedDocIds.length > 0 && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-blue-200 bg-blue-50/70 px-3 py-2 text-xs dark:border-blue-900 dark:bg-blue-950/40">
                  <span className="font-medium text-blue-800 dark:text-blue-200">
                    已选 {selectedDocIds.length} 项
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Button type="button" size="sm" variant="outline" disabled={batchBusy} onClick={() => setMoveFolderOpen(true)} className="h-7 gap-1 text-[11px] cursor-pointer">
                      <FolderInput className="h-3 w-3" />
                      移动到目录
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={batchBusy || reparsingAll}
                      onClick={() => setConfirmReparse({ docIds: [...selectedDocIds], count: selectedDocIds.length })}
                      className="h-7 gap-1 text-[11px] cursor-pointer"
                    >
                      <RefreshCw className={`h-3 w-3 ${reparsingAll ? 'animate-spin' : ''}`} />
                      批量重解析
                    </Button>
                    <Button type="button" size="sm" variant="outline" disabled={batchBusy} onClick={() => void handleBatchToggle(true)} className="h-7 text-[11px] cursor-pointer">
                      批量启用
                    </Button>
                    <Button type="button" size="sm" variant="outline" disabled={batchBusy} onClick={() => void handleBatchToggle(false)} className="h-7 text-[11px] cursor-pointer">
                      批量停用
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={batchBusy}
                      onClick={() => setConfirmBatchDelete(true)}
                      className="h-7 border-rose-200 text-[11px] text-rose-600 hover:bg-rose-50 dark:border-rose-900 dark:text-rose-400 cursor-pointer"
                    >
                      批量删除
                    </Button>
                  </div>
                </div>
              )}

              {docsLoading ? (
                <div className="flex items-center justify-center gap-2 py-12 text-xs text-slate-400">
                  <Loader2 className="h-4 w-4 animate-spin" /> 加载中…
                </div>
              ) : filteredDocs.length === 0 ? (
                <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-slate-200 px-4 py-12 text-center text-xs text-slate-400 dark:border-slate-800">
                  <p>
                    {docs.length === 0
                      ? '尚未添加资料，支持多文件上传、网页 URL 导入、在线 Markdown 或 FAQ 问答。'
                      : '没有匹配的文档，请调整搜索词或筛选条件。'}
                  </p>
                  {docs.length === 0 && (
                    <Button
                      type="button"
                      size="sm"
                      onClick={() => setAddSourceOpen(true)}
                      className="mt-4 h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
                    >
                      <Plus className="h-3.5 w-3.5" />
                      <span>添加第一份资料</span>
                    </Button>
                  )}
                </div>
              ) : (
                <div className="divide-y divide-slate-100 dark:divide-slate-800">
                  {filteredDocs.map((doc) => {
                    const checked = selectedDocIds.includes(doc.id)
                    const indexStatus = doc.index_status || 'ready'
                    const isIndexing = indexStatus === 'indexing'
                    const isFailed = indexStatus === 'failed'
                    return (
                      <div key={doc.id} className="flex items-start justify-between gap-3 py-3 text-xs">
                        <div className="flex min-w-0 flex-1 items-start gap-2.5">
                          <input
                            type="checkbox"
                            aria-label={`选择文档 ${doc.name}`}
                            checked={checked}
                            onChange={() => toggleSelectDoc(doc.id)}
                            className="mt-1 h-3.5 w-3.5 shrink-0 rounded accent-blue-600 cursor-pointer"
                          />
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <button
                                type="button"
                                disabled={isIndexing}
                                onClick={() => setDetailDocId(doc.id)}
                                className="truncate text-left font-semibold text-slate-800 hover:text-blue-600 dark:text-slate-100 dark:hover:text-blue-400 cursor-pointer disabled:cursor-default disabled:hover:text-slate-800"
                              >
                                {doc.name}
                              </button>
                              <Badge variant="outline" className={`text-[10px] ${sourceTypeBadgeClass(doc.source_type)}`}>
                                {sourceTypeLabel(doc.source_type)}
                              </Badge>
                              <Badge variant="outline" className="text-[10px] uppercase">{doc.file_type}</Badge>
                              {doc.folder_path && (
                                <button
                                  type="button"
                                  onClick={() => setSelectedFolderPath(doc.folder_path || null)}
                                  className="inline-flex items-center gap-1 rounded border border-amber-200 bg-amber-50/70 px-1.5 py-0.2 font-mono text-[10px] text-amber-700 hover:bg-amber-100 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-300 cursor-pointer"
                                  title={`筛选目录: ${doc.folder_path}`}
                                >
                                  <Folder className="h-2.5 w-2.5" />
                                  <span className="max-w-[160px] truncate">{doc.folder_path}</span>
                                </button>
                              )}
                              {isIndexing && (
                                <Badge variant="outline" className="border-blue-300 bg-blue-50 text-[10px] text-blue-700 dark:border-blue-800 dark:bg-blue-950/60 dark:text-blue-300">
                                  <Loader2 className="mr-1 h-2.5 w-2.5 animate-spin" />
                                  索引中
                                </Badge>
                              )}
                              {isFailed && (
                                <Badge variant="outline" className="border-red-300 bg-red-50 text-[10px] text-red-700 dark:border-red-800 dark:bg-red-950/60 dark:text-red-300">
                                  索引失败
                                </Badge>
                              )}
                              {!isIndexing && !isFailed && doc.vector_indexed && (
                                <Badge
                                  variant="outline"
                                  title={doc.embedding_model ? `向量模型: ${doc.embedding_model}` : undefined}
                                  className="border-emerald-300 text-[10px] text-emerald-600"
                                >
                                  已向量化
                                </Badge>
                              )}
                            </div>
                            <div className="mt-0.5 text-[11px] text-slate-400 tabular-nums">
                              {doc.size_formatted} · {isIndexing ? '正在后台切片…' : `${doc.chunks_count} 切片`} · {doc.created_at}
                            </div>
                            {isFailed && doc.error_message && (
                              <p className="mt-1 rounded bg-red-50 px-2 py-1 text-[11px] text-red-700 dark:bg-red-950/40 dark:text-red-300">
                                {doc.error_message}
                              </p>
                            )}
                            {!isFailed && doc.preview && (
                              <p className="mt-1 line-clamp-1 text-[11px] text-slate-500 dark:text-slate-400">
                                {doc.preview}
                              </p>
                            )}
                          </div>
                        </div>

                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            disabled={isIndexing}
                            onClick={() => setDetailDocId(doc.id)}
                            className="rounded p-1.5 text-slate-400 hover:bg-slate-100 hover:text-blue-600 dark:hover:bg-slate-800 cursor-pointer disabled:opacity-40"
                            title="查看与编辑切片"
                          >
                            <Layers className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() =>
                              void downloadWithAuth(
                                `/api/agent/knowledge-bases/${encodeURIComponent(selectedKb.kb_id)}/docs/${encodeURIComponent(doc.id)}/download`,
                                doc.name,
                              ).catch((err) => showToast({ type: 'error', message: String(err?.message || err) }))
                            }
                            className="rounded p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
                            title="下载原文件"
                          >
                            <Download className="h-3.5 w-3.5" />
                          </button>
                          {isFailed ? (
                            <button
                              type="button"
                              onClick={() => void handleRetryDoc(doc)}
                              className="inline-flex items-center gap-1 rounded-full bg-red-600 px-2.5 py-0.5 text-[11px] font-medium text-white hover:bg-red-700 cursor-pointer"
                              title="重新切片建索引"
                            >
                              <RefreshCw className="h-2.5 w-2.5" />
                              重试
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled={isIndexing}
                              onClick={() => void handleToggleDoc(doc)}
                              className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                                isIndexing
                                  ? 'bg-blue-50 text-blue-500 cursor-not-allowed dark:bg-blue-950/60'
                                  : doc.enabled
                                  ? 'bg-emerald-50 text-emerald-700 cursor-pointer dark:bg-emerald-950/60 dark:text-emerald-300'
                                  : 'bg-slate-100 text-slate-500 cursor-pointer dark:bg-slate-800'
                              }`}
                            >
                              {isIndexing ? '索引中' : doc.enabled ? '已启用' : '已停用'}
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => setDeleteDocTarget(doc)}
                            className="rounded p-1 text-slate-400 hover:text-rose-500 cursor-pointer"
                            title="删除文档"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </section>

            {docs.length > 0 && (
              <section className="space-y-3 rounded-xl border border-slate-200/90 bg-white p-4 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
                <h2 className="flex items-center gap-1.5 text-xs font-bold text-slate-800 dark:text-slate-100">
                  <Search className="h-3.5 w-3.5 text-blue-500" />
                  召回测试
                </h2>
                <div className="flex gap-2">
                  <input
                    value={searchQ}
                    onChange={(e) => {
                      setSearchQ(e.target.value)
                      if (!e.target.value.trim()) setHasSearched(false)
                    }}
                    onKeyDown={(e) => e.key === 'Enter' && void handleSearch()}
                    placeholder="输入测试问题…"
                    className="h-8 flex-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 text-xs focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
                  />
                  <Button type="button" size="sm" disabled={searching || !searchQ.trim()} onClick={() => void handleSearch()} className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer">
                    {searching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : '检索'}
                  </Button>
                </div>
                <div className="max-h-[480px] space-y-2 overflow-y-auto">
                  {hasSearched && searchWarnings.length > 0 && (
                    <div className="space-y-1 rounded-lg border border-amber-200 bg-amber-50/80 px-2.5 py-2 text-[11px] text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
                      {searchWarnings.map((w, i) => (
                        <div key={i} className="flex items-start gap-1.5">
                          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
                          <span>{w}</span>
                        </div>
                      ))}
                    </div>
                  )}
                  {!searching && hasSearched && searchResults.length === 0 && (
                    <div className="rounded-xl border border-dashed border-slate-200 py-8 text-center text-xs text-slate-400 dark:border-slate-800">
                      未检索到匹配切片，可尝试更换关键词或确认文档已启用。
                    </div>
                  )}
                  {searchResults.map((res, idx) => (
                    <div key={idx} className="rounded-xl border border-slate-200 bg-slate-50 p-2.5 text-xs dark:border-slate-800 dark:bg-slate-950">
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-semibold text-slate-700 dark:text-slate-200">{res.doc_name}</span>
                        <div className="flex shrink-0 items-center gap-1">
                          {res.retrieval_mode && (
                            <Badge variant="outline" className="text-[9px] uppercase">{res.retrieval_mode}</Badge>
                          )}
                          <Badge variant="outline" className="font-mono text-[10px]">{res.score}</Badge>
                        </div>
                      </div>
                      {res.title && <div className="mt-0.5 text-[10px] font-medium text-blue-600 dark:text-blue-400">{res.title}</div>}
                      <p className="mt-1 line-clamp-4 whitespace-pre-wrap text-[11px] text-slate-600 dark:text-slate-400">{res.content}</p>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        )}

      <KbFormModal
        open={formModal.open}
        initialKb={formModal.kb}
        onClose={() => setFormModal({ open: false, kb: null })}
        onSaved={(saved) => {
          void loadKbs()
          if (!formModal.kb) {
            setSelectedKb(saved)
          } else if (selectedKb?.kb_id === saved.kb_id) {
            setSelectedKb(saved)
          }
        }}
        showToast={showToast}
      />

      {selectedKb && (
        <>
          <KbAddSourceModal
            open={addSourceOpen}
            kb={selectedKb}
            onClose={() => setAddSourceOpen(false)}
            onAdded={async () => {
              await Promise.all([loadDocs(selectedKb.kb_id), loadKbs()])
            }}
            showToast={showToast}
          />
          <KbDocDetailDrawer
            open={Boolean(detailDocId)}
            kbId={selectedKb.kb_id}
            docId={detailDocId}
            onClose={() => setDetailDocId(null)}
            onChanged={async () => {
              await Promise.all([loadDocs(selectedKb.kb_id), loadKbs()])
            }}
            showToast={showToast}
          />
        </>
      )}

      {deleteTarget && (
        <ConfirmationDialog
          title={`删除共享知识库「${deleteTarget.name}」？`}
          description="删除后其所有文档、切片及智能体挂载关系都将一并移除，且无法恢复。"
          confirmLabel="确认删除"
          destructive
          onCancel={() => setDeleteTarget(null)}
          onConfirm={() => {
            const id = deleteTarget.kb_id
            setDeleteTarget(null)
            void fetch(`/api/agent/knowledge-bases/${encodeURIComponent(id)}`, { method: 'DELETE' }).then(async (res) => {
              if (!res.ok) throw new Error('删除失败')
              showToast({ type: 'success', message: '已删除共享知识库' })
              await loadKbs()
            }).catch((err) => showToast({ type: 'error', message: String(err?.message || err) }))
          }}
        />
      )}

      {deleteDocTarget && (
        <ConfirmationDialog
          title={`删除文档「${deleteDocTarget.name}」？`}
          description="将同时清理该文档的切片与向量索引，无法恢复。"
          confirmLabel="确认删除"
          destructive
          onCancel={() => setDeleteDocTarget(null)}
          onConfirm={() => {
            const id = deleteDocTarget.id
            setDeleteDocTarget(null)
            void handleDeleteDoc(id)
          }}
        />
      )}

      {confirmBatchDelete && (
        <ConfirmationDialog
          title={`批量删除选中的 ${selectedDocIds.length} 份文档？`}
          description="删除后对应的切片和原文件都会被移除，无法撤销。"
          confirmLabel="确认批量删除"
          destructive
          onCancel={() => setConfirmBatchDelete(false)}
          onConfirm={() => void handleBatchDelete()}
        />
      )}

      {confirmReparse && (
        <ConfirmationDialog
          title={confirmReparse.docIds ? `重解析选中的 ${confirmReparse.count} 篇文档？` : `重解析全部 ${confirmReparse.count} 篇文档？`}
          description="将按最新解析与切片策略从原文件重新构建切片并刷新索引；正在建索引的文档会自动跳过，单篇失败不会中断其他文档。"
          confirmLabel="开始重解析"
          onCancel={() => setConfirmReparse(null)}
          onConfirm={() => void handleConfirmReparse()}
        />
      )}

      {renameTarget && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="重命名目录"
          onClick={() => setRenameTarget(null)}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-xs"
        >
          <div onClick={(e) => e.stopPropagation()} className="w-full max-w-md space-y-3 rounded-2xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900">
            <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">重命名 / 移动目录</h3>
            <p className="text-[11px] text-slate-500">
              修改后该目录及其所有子目录下的文档路径将一并更新。
            </p>
            <input
              type="text"
              value={renameValue}
              onChange={(e) => setRenameValue(e.target.value)}
              placeholder="如 运维手册/直播"
              className="h-9 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 font-mono text-xs focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
            />
            <div className="flex justify-end gap-2 pt-1">
              <Button type="button" size="sm" variant="outline" onClick={() => setRenameTarget(null)} className="h-8 text-xs cursor-pointer">
                取消
              </Button>
              <Button type="button" size="sm" onClick={() => void handleConfirmRenameFolder()} className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer">
                确认更新
              </Button>
            </div>
          </div>
        </div>
      )}

      {moveFolderOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="移动到目录"
          onClick={() => setMoveFolderOpen(false)}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-xs"
        >
          <div onClick={(e) => e.stopPropagation()} className="w-full max-w-md space-y-3 rounded-2xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900">
            <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
              移动 {selectedDocIds.length} 份文档到目录
            </h3>
            <p className="text-[11px] text-slate-500">
              点击下方已有目录快速选择，或手动输入新目录路径（如 <span className="font-mono">运维手册/推流</span>）。
            </p>
            {(() => {
              const collectPaths = (nodes: KbFolderNode[]): string[] => {
                const out: string[] = []
                for (const n of nodes) {
                  out.push(n.path)
                  if (n.children && n.children.length > 0) {
                    out.push(...collectPaths(n.children))
                  }
                }
                return out
              }
              const folderPaths = collectPaths(folderTree.folders)
              return (
                <div className="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto">
                  <button
                    type="button"
                    onClick={() => setMoveFolderValue('')}
                    className={`rounded-lg border px-2 py-1 text-[11px] cursor-pointer transition-colors ${
                      moveFolderValue.trim() === ''
                        ? 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/50 dark:text-blue-300 font-medium'
                        : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
                    }`}
                  >
                    根目录
                  </button>
                  {folderPaths.map((p) => (
                    <button
                      key={p}
                      type="button"
                      onClick={() => setMoveFolderValue(p)}
                      className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 font-mono text-[11px] cursor-pointer transition-colors ${
                        moveFolderValue.trim() === p
                          ? 'border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/50 dark:text-blue-300 font-medium'
                          : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
                      }`}
                    >
                      <Folder className="h-2.5 w-2.5 text-amber-500 shrink-0" />
                      <span>{p}</span>
                    </button>
                  ))}
                </div>
              )
            })()}
            <input
              type="text"
              value={moveFolderValue}
              onChange={(e) => setMoveFolderValue(e.target.value)}
              placeholder="留空移回根目录"
              className="h-9 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 font-mono text-xs focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
            />
            <div className="flex justify-end gap-2 pt-1">
              <Button type="button" size="sm" variant="outline" onClick={() => setMoveFolderOpen(false)} className="h-8 text-xs cursor-pointer">
                取消
              </Button>
              <Button type="button" size="sm" onClick={() => void handleConfirmMoveDocs()} className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer">
                确认移动
              </Button>
            </div>
          </div>
        </div>
      )}
    </SettingsPageShell>
  )
}
