import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Check,
  Download,
  Edit3,
  ExternalLink,
  FileText,
  Layers,
  Loader2,
  RefreshCw,
  Search,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { MarkdownEditor } from '@/components/common/MarkdownEditor'
import { downloadWithAuth } from '@/lib/auth'
import {
  sourceTypeBadgeClass,
  sourceTypeLabel,
  type SharedKbChunk,
  type SharedKbDocDetail,
} from './types'

interface KbDocDetailDrawerProps {
  open: boolean
  kbId: string
  docId: string | null
  apiBase?: string
  initialTab?: 'chunks' | 'content'
  highlightChunkIndex?: number | null
  onClose: () => void
  onChanged: () => Promise<void>
  showToast: (toast: { type: 'success' | 'error' | 'info'; message: string }, duration?: number) => void
}

export const KbDocDetailDrawer: React.FC<KbDocDetailDrawerProps> = ({
  open,
  kbId,
  docId,
  apiBase,
  initialTab,
  highlightChunkIndex = null,
  onClose,
  onChanged,
  showToast,
}) => {
  const resolvedApiBase = apiBase || `/api/agent/knowledge-bases/${encodeURIComponent(kbId)}`
  const [detail, setDetail] = useState<SharedKbDocDetail | null>(null)
  const [loading, setLoading] = useState(false)
  const [tab, setTab] = useState<'chunks' | 'content'>('chunks')
  const [chunkQuery, setChunkQuery] = useState('')
  const [chunkFilter, setChunkFilter] = useState<'all' | 'enabled' | 'disabled'>('all')
  const [reparsing, setReparsing] = useState(false)
  const initializedTabDocRef = useRef<string | null>(null)
  const chunkRefs = useRef<Map<number, HTMLElement>>(new Map())
  const scrolledHighlightRef = useRef<string | null>(null)
  const loadSeqRef = useRef(0)
  const loadAbortRef = useRef<AbortController | null>(null)

  // Inline chunk editing
  const [editingIndex, setEditingIndex] = useState<number | null>(null)
  const [editChunkTitle, setEditChunkTitle] = useState('')
  const [editChunkContent, setEditChunkContent] = useState('')
  const [savingChunkIndex, setSavingChunkIndex] = useState<number | null>(null)

  // Full document Markdown editing
  const [editDocTitle, setEditDocTitle] = useState('')
  const [editDocContent, setEditDocContent] = useState('')
  const [savingDoc, setSavingDoc] = useState(false)
  const [pendingDiscardAction, setPendingDiscardAction] = useState<
    | null
    | { type: 'close' }
    | { type: 'tab'; nextTab: 'chunks' | 'content' }
    | { type: 'reparse' }
  >(null)

  const loadDetail = useCallback(async () => {
    if (!kbId || !docId) return
    loadAbortRef.current?.abort()
    const controller = new AbortController()
    loadAbortRef.current = controller
    const seq = ++loadSeqRef.current
    const targetDocId = docId
    setLoading(true)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/${encodeURIComponent(targetDocId)}`,
        { cache: 'no-store', signal: controller.signal },
      )
      const data = await res.json().catch(() => ({}))
      if (controller.signal.aborted || seq !== loadSeqRef.current) return
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '无法读取文档详情')
      }
      setDetail(data as SharedKbDocDetail)
      setEditDocTitle(String(data?.doc?.name || '').replace(/\.(md|txt)$/i, ''))
      setEditDocContent(String(data?.content || ''))
      if (initializedTabDocRef.current !== targetDocId) {
        initializedTabDocRef.current = targetDocId
        const preferredTab = initialTab ?? (highlightChunkIndex !== null ? 'chunks' : undefined)
        setTab(preferredTab ?? (data?.editable ? 'content' : 'chunks'))
      }
    } catch (err: any) {
      if (err?.name === 'AbortError' || controller.signal.aborted || seq !== loadSeqRef.current) return
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      if (seq === loadSeqRef.current) {
        setLoading(false)
      }
    }
  }, [resolvedApiBase, kbId, docId, initialTab, highlightChunkIndex, showToast])

  useEffect(() => {
    if (!open || !docId) return
    initializedTabDocRef.current = null
    scrolledHighlightRef.current = null
    chunkRefs.current.clear()
    setDetail(null)
    setChunkQuery('')
    setChunkFilter('all')
    setEditingIndex(null)
    setPendingDiscardAction(null)
    void loadDetail()
    return () => {
      loadAbortRef.current?.abort()
    }
  }, [open, docId, resolvedApiBase, loadDetail])

  useEffect(() => {
    if (!open || loading || tab !== 'chunks' || highlightChunkIndex === null || !docId) return
    if (!detail?.chunks?.length) return
    const highlightKey = `${docId}:${highlightChunkIndex}`
    if (scrolledHighlightRef.current === highlightKey) return
    const target = chunkRefs.current.get(highlightChunkIndex)
    if (!target) return
    scrolledHighlightRef.current = highlightKey
    target.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [open, loading, tab, highlightChunkIndex, docId, detail?.chunks])

  const origDocTitle = useMemo(
    () => String(detail?.doc?.name || '').replace(/\.(md|txt)$/i, ''),
    [detail?.doc?.name],
  )
  const hasUnsavedChanges = useMemo(() => {
    if (!detail) return false
    if (tab === 'chunks' && editingIndex !== null) {
      const origChunk = detail.chunks.find((c) => c.chunk_index === editingIndex)
      if (!origChunk) return false
      return editChunkTitle !== origChunk.title || editChunkContent !== origChunk.content
    }
    if (tab === 'content' && detail.editable) {
      return (
        editDocTitle !== origDocTitle ||
        editDocContent !== String(detail.content || '')
      )
    }
    return false
  }, [detail, tab, editingIndex, editChunkTitle, editChunkContent, editDocTitle, origDocTitle, editDocContent])

  const requestClose = useCallback(() => {
    if (savingDoc || savingChunkIndex !== null) return
    if (hasUnsavedChanges) {
      setPendingDiscardAction({ type: 'close' })
      return
    }
    onClose()
  }, [savingDoc, savingChunkIndex, hasUnsavedChanges, onClose])

  const requestTabChange = useCallback(
    (nextTab: 'chunks' | 'content') => {
      if (nextTab === tab) return
      if (hasUnsavedChanges) {
        setPendingDiscardAction({ type: 'tab', nextTab })
        return
      }
      setEditingIndex(null)
      setTab(nextTab)
    },
    [tab, hasUnsavedChanges],
  )

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !savingDoc && savingChunkIndex === null && !pendingDiscardAction) {
        requestClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, savingDoc, savingChunkIndex, pendingDiscardAction, requestClose])

  const filteredChunks = useMemo(() => {
    const chunks = detail?.chunks || []
    const q = chunkQuery.trim().toLowerCase()
    return chunks.filter((c) => {
      if (chunkFilter === 'enabled' && !c.enabled) return false
      if (chunkFilter === 'disabled' && c.enabled) return false
      if (!q) return true
      return `${c.title} ${c.content}`.toLowerCase().includes(q)
    })
  }, [detail?.chunks, chunkQuery, chunkFilter])

  if (!open || !docId) return null

  const executeReparse = async () => {
    if (reparsing) return
    setReparsing(true)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/${encodeURIComponent(docId)}/reparse`,
        { method: 'POST' },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '重新切片失败')
      }
      showToast({ type: 'success', message: `已按最新配置重新切片（共 ${data?.doc?.chunks_count ?? 0} 块）` })
      await Promise.all([loadDetail(), onChanged()])
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setReparsing(false)
    }
  }

  const handleReparse = () => {
    if (reparsing) return
    if (hasUnsavedChanges) {
      setPendingDiscardAction({ type: 'reparse' })
      return
    }
    void executeReparse()
  }

  const handleConfirmDiscard = () => {
    const action = pendingDiscardAction
    setPendingDiscardAction(null)
    if (!action) return
    setEditingIndex(null)
    if (detail) {
      setEditDocTitle(origDocTitle)
      setEditDocContent(String(detail.content || ''))
    }
    if (action.type === 'close') {
      onClose()
    } else if (action.type === 'tab') {
      setTab(action.nextTab)
    } else if (action.type === 'reparse') {
      void executeReparse()
    }
  }

  const handleToggleChunk = async (chunk: SharedKbChunk) => {
    setSavingChunkIndex(chunk.chunk_index)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/${encodeURIComponent(docId)}/chunks/${chunk.chunk_index}`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: !chunk.enabled }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '更新切片状态失败')
      }
      setDetail((prev) =>
        prev
          ? {
              ...prev,
              chunks: prev.chunks.map((c) =>
                c.chunk_index === chunk.chunk_index ? (data.chunk as SharedKbChunk) : c,
              ),
            }
          : prev,
      )
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSavingChunkIndex(null)
    }
  }

  const startEditChunk = (chunk: SharedKbChunk) => {
    setEditingIndex(chunk.chunk_index)
    setEditChunkTitle(chunk.title)
    setEditChunkContent(chunk.content)
  }

  const saveEditChunk = async (chunkIndex: number) => {
    if (!editChunkContent.trim()) {
      showToast({ type: 'error', message: '切片内容不能为空' })
      return
    }
    setSavingChunkIndex(chunkIndex)
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/${encodeURIComponent(docId)}/chunks/${chunkIndex}`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: editChunkTitle.trim(),
            content: editChunkContent.trim(),
          }),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '保存切片失败')
      }
      setDetail((prev) =>
        prev
          ? {
              ...prev,
              chunks: prev.chunks.map((c) =>
                c.chunk_index === chunkIndex ? (data.chunk as SharedKbChunk) : c,
              ),
            }
          : prev,
      )
      setEditingIndex(null)
      showToast({ type: 'success', message: '切片已更新并重新计算检索词' })
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSavingChunkIndex(null)
    }
  }

  const handleSaveDocContent = async () => {
    if (savingDoc) return
    setSavingDoc(true)
    const origBase = String(detail?.doc?.name || '').replace(/\.(md|txt)$/i, '')
    const trimmedTitle = editDocTitle.trim()
    const payload: Record<string, any> = { content: editDocContent }
    if (trimmedTitle && trimmedTitle !== origBase) {
      payload.title = trimmedTitle
    }
    try {
      const res = await fetch(
        `${resolvedApiBase}/docs/${encodeURIComponent(docId)}/content`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '保存原文失败')
      }
      showToast({ type: 'success', message: '原文已保存并重新切片' })
      await Promise.all([loadDetail(), onChanged()])
      setTab('chunks')
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setSavingDoc(false)
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={detail?.doc?.name || '文档详情'}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) requestClose()
      }}
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/40 backdrop-blur-[1px]"
    >
      <div className="flex h-full w-full max-w-3xl flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <header className="flex shrink-0 flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-5 py-4 dark:border-slate-800">
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="truncate text-base font-bold text-slate-900 dark:text-slate-100">
                {detail?.doc?.name || '文档详情'}
              </h2>
              {detail?.doc && (
                <Badge variant="outline" className={`text-[10px] ${sourceTypeBadgeClass(detail.doc.source_type)}`}>
                  {sourceTypeLabel(detail.doc.source_type)}
                </Badge>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
              <span>{detail?.chunks?.length ?? 0} 个切片</span>
              {detail?.doc?.size_formatted && <span>· {detail.doc.size_formatted}</span>}
              {detail?.doc?.source_url && (
                <a
                  href={detail.doc.source_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-0.5 text-sky-600 hover:underline dark:text-sky-400"
                >
                  <span>来源链接</span>
                  <ExternalLink className="h-3 w-3" />
                </a>
              )}
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={reparsing || loading}
              onClick={handleReparse}
              className="h-8 text-xs cursor-pointer"
            >
              <RefreshCw className={`mr-1 h-3.5 w-3.5 ${reparsing ? 'animate-spin' : ''}`} />
              重新切片
            </Button>
            {detail?.doc && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-8 text-xs cursor-pointer"
                onClick={() =>
                  void downloadWithAuth(
                    `${resolvedApiBase}/docs/${encodeURIComponent(docId)}/download`,
                    detail.doc.name,
                  ).catch((err) => showToast({ type: 'error', message: String(err?.message || err) }))
                }
              >
                <Download className="mr-1 h-3.5 w-3.5" />
                下载原文件
              </Button>
            )}
            <button
              type="button"
              onClick={requestClose}
              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </header>

        {detail && (
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-200 bg-slate-50/70 px-5 py-2 text-xs dark:border-slate-800 dark:bg-slate-950/60">
          <div className="flex items-center gap-1">
            {detail?.editable && (
              <button
                type="button"
                onClick={() => requestTabChange('content')}
                className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium cursor-pointer ${
                  tab === 'content'
                    ? 'bg-white text-sky-600 shadow-2xs dark:bg-slate-800 dark:text-sky-400'
                    : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
                }`}
              >
                <FileText className="h-3.5 w-3.5" />
                <span>原文内容</span>
              </button>
            )}
            <button
              type="button"
              onClick={() => requestTabChange('chunks')}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium cursor-pointer ${
                tab === 'chunks'
                  ? 'bg-white text-sky-600 shadow-2xs dark:bg-slate-800 dark:text-sky-400'
                  : 'text-slate-500 hover:text-slate-800 dark:hover:text-slate-200'
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              <span>切片管理 ({detail?.chunks?.length ?? 0})</span>
            </button>
          </div>

          {tab === 'chunks' && (
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2 top-1.5 h-3.5 w-3.5 text-slate-400" />
                <input
                  value={chunkQuery}
                  onChange={(e) => setChunkQuery(e.target.value)}
                  placeholder="搜索切片…"
                  className="h-7 w-40 rounded-lg border border-slate-200 bg-white pl-7 pr-2 text-xs focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-900"
                />
              </div>
              <select
                value={chunkFilter}
                onChange={(e) => setChunkFilter(e.target.value as 'all' | 'enabled' | 'disabled')}
                className="h-7 rounded-lg border border-slate-200 bg-white px-2 text-[11px] dark:border-slate-700 dark:bg-slate-900"
              >
                <option value="all">全部</option>
                <option value="enabled">已启用</option>
                <option value="disabled">已停用</option>
              </select>
            </div>
          )}
        </div>
        )}

        <div className="flex-1 overflow-y-auto p-5 text-xs">
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-20 text-slate-400">
              <Loader2 className="h-4 w-4 animate-spin text-sky-500" />
              <span>正在加载文档与切片…</span>
            </div>
          ) : tab === 'chunks' ? (
            filteredChunks.length === 0 ? (
              <div className="rounded-xl border border-dashed border-slate-200 py-14 text-center text-slate-400 dark:border-slate-800">
                没有匹配的切片
              </div>
            ) : (
              <div className="space-y-3">
                {filteredChunks.map((chunk) => {
                  const isEditing = editingIndex === chunk.chunk_index
                  const isBusy = savingChunkIndex === chunk.chunk_index
                  const isHighlighted =
                    highlightChunkIndex !== null && chunk.chunk_index === highlightChunkIndex
                  return (
                    <article
                      key={chunk.chunk_id}
                      ref={(el) => {
                        if (el) {
                          chunkRefs.current.set(chunk.chunk_index, el)
                        } else {
                          chunkRefs.current.delete(chunk.chunk_index)
                        }
                      }}
                      className={`rounded-xl border p-3.5 transition-colors ${
                        isHighlighted
                          ? 'border-emerald-400 bg-emerald-50/35 ring-2 ring-emerald-200/70 dark:border-emerald-600 dark:bg-emerald-950/20 dark:ring-emerald-900/60'
                          : chunk.enabled
                          ? 'border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/80'
                          : 'border-dashed border-slate-200 bg-slate-50/70 opacity-75 dark:border-slate-800 dark:bg-slate-950/60'
                      }`}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2 pb-2">
                        <div className="flex min-w-0 items-center gap-2">
                          <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                            #{chunk.chunk_index}
                          </span>
                          {isHighlighted && (
                            <Badge variant="outline" className="shrink-0 border-emerald-400 bg-emerald-50 text-[9px] text-emerald-700 dark:border-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                              引用命中
                            </Badge>
                          )}
                          <span className="truncate font-semibold text-slate-800 dark:text-slate-100">
                            {chunk.title || '无标题'}
                          </span>
                          <span className="shrink-0 text-[10px] text-slate-400">{chunk.token_count} tokens</span>
                          {chunk.vector_indexed && (
                            <Badge variant="outline" className="border-emerald-300 text-[9px] text-emerald-600">
                              已向量化
                            </Badge>
                          )}
                        </div>
                        <div className="flex shrink-0 items-center gap-2">
                          {!isEditing && (
                            <button
                              type="button"
                              onClick={() => startEditChunk(chunk)}
                              className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 cursor-pointer"
                              title="编辑切片"
                            >
                              <Edit3 className="h-3.5 w-3.5" />
                            </button>
                          )}
                          <button
                            type="button"
                            role="switch"
                            aria-checked={chunk.enabled}
                            disabled={isBusy}
                            onClick={() => void handleToggleChunk(chunk)}
                            className={`relative inline-flex h-4 w-7 items-center rounded-full transition-colors disabled:opacity-40 cursor-pointer ${
                              chunk.enabled ? 'bg-emerald-500' : 'bg-slate-300 dark:bg-slate-700'
                            }`}
                            title={chunk.enabled ? '停用此切片（不参与召回）' : '启用此切片'}
                          >
                            <span
                              className={`inline-block h-3 w-3 transform rounded-full bg-white transition-transform ${
                                chunk.enabled ? 'translate-x-3.5' : 'translate-x-0.5'
                              }`}
                            />
                          </button>
                        </div>
                      </div>

                      {isEditing ? (
                        <div className="space-y-2 pt-1">
                          <input
                            value={editChunkTitle}
                            onChange={(e) => setEditChunkTitle(e.target.value)}
                            placeholder="切片标题"
                            className="h-8 w-full rounded-lg border border-slate-200 bg-white px-2.5 text-xs focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
                          />
                          <textarea
                            rows={5}
                            value={editChunkContent}
                            onChange={(e) => setEditChunkContent(e.target.value)}
                            className="w-full rounded-lg border border-slate-200 bg-white p-2.5 text-xs leading-relaxed focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950"
                          />
                          <div className="flex justify-end gap-2">
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              disabled={isBusy}
                              onClick={() => setEditingIndex(null)}
                              className="h-7 text-[11px] cursor-pointer"
                            >
                              取消
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              disabled={isBusy}
                              onClick={() => void saveEditChunk(chunk.chunk_index)}
                              className="h-7 bg-sky-600 text-[11px] text-white hover:bg-sky-500 cursor-pointer"
                            >
                              {isBusy ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : <Check className="mr-1 h-3 w-3" />}
                              保存切片
                            </Button>
                          </div>
                        </div>
                      ) : (
                        <p className="whitespace-pre-wrap break-words text-xs leading-relaxed text-slate-600 dark:text-slate-300">
                          {chunk.content}
                        </p>
                      )}
                    </article>
                  )
                })}
              </div>
            )
          ) : (
            <div className="space-y-3">
              <label className="block space-y-1">
                <span className="font-medium text-slate-700 dark:text-slate-300">文档标题</span>
                <input
                  value={editDocTitle}
                  onChange={(e) => setEditDocTitle(e.target.value)}
                  className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-slate-900 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </label>
              <MarkdownEditor
                value={editDocContent}
                onChange={setEditDocContent}
                disabled={savingDoc}
                label="原文内容"
              />
              <div className="flex justify-end">
                <Button
                  type="button"
                  size="sm"
                  disabled={savingDoc || !editDocContent.trim()}
                  onClick={() => void handleSaveDocContent()}
                  className="bg-sky-600 text-white hover:bg-sky-500 cursor-pointer"
                >
                  {savingDoc && <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />}
                  {savingDoc ? '保存并切片中…' : '保存并重新切片'}
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>

      {pendingDiscardAction && (
        <ConfirmationDialog
          title="放弃未保存的修改？"
          description="当前存在尚未保存的编辑内容，继续操作将会丢失这些修改。"
          confirmLabel="放弃修改"
          destructive
          onCancel={() => setPendingDiscardAction(null)}
          onConfirm={handleConfirmDiscard}
        />
      )}
    </div>
  )
}
