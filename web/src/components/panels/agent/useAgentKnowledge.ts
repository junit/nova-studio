import { useCallback, useEffect, useRef, useState, type ChangeEvent } from 'react'
import { extractApiError } from '@/lib/http'
import type { KnowledgeDoc } from './drawer/types'

export interface KnowledgeRetrievalSettings {
  auto_recall_enabled: boolean
  top_k: number
  min_score: number
  auto_recall_top_k: number
  auto_recall_min_score: number
}

const DEFAULT_RETRIEVAL_SETTINGS: KnowledgeRetrievalSettings = {
  auto_recall_enabled: true,
  top_k: 4,
  min_score: 0.05,
  auto_recall_top_k: 3,
  auto_recall_min_score: 0.15,
}

export interface ReparseJobState {
  job_id: string
  status: string
  queued_docs: number
  completed_docs: number
  failed_count: number
  cancelled_docs: number
}

interface UseAgentKnowledgeOptions {
  activeBotId: string
  requestEpochRef: { current: number }
  botSwitchAbortRef?: { current: AbortController | null }
  isCurrentBotRequest: (botId: string, epoch: number) => boolean
  confirmAction?: (options: { title: string; description: string; confirmLabel?: string }) => Promise<boolean>
  showToast?: (
    toast: { type: 'success' | 'info' | 'warning' | 'error'; message: string },
    duration?: number,
  ) => void
}

export function useAgentKnowledge({
  activeBotId,
  requestEpochRef,
  botSwitchAbortRef,
  isCurrentBotRequest,
  confirmAction,
  showToast,
}: UseAgentKnowledgeOptions) {
  const [knowledgeDocs, setKnowledgeDocs] = useState<KnowledgeDoc[]>([])
  const [isLoadingKnowledge, setIsLoadingKnowledge] = useState(false)
  const [isUploadingKnowledge, setIsUploadingKnowledge] = useState(false)
  const [isReindexingKnowledge, setIsReindexingKnowledge] = useState(false)
  const [isReparsingKnowledge, setIsReparsingKnowledge] = useState(false)
  const [activeReparseJob, setActiveReparseJob] = useState<ReparseJobState | null>(null)
  const [knowledgeSearchQuery, setKnowledgeSearchQuery] = useState('')
  const [knowledgeSearchResults, setKnowledgeSearchResults] = useState<any[]>([])
  const [knowledgeSearchWarnings, setKnowledgeSearchWarnings] = useState<string[]>([])
  const [knowledgeRetrievalStatus, setKnowledgeRetrievalStatus] = useState<{
    embedding_configured: boolean
    embedding_model?: string
    rerank_configured?: boolean
    stale_vector_docs_count?: number
  } | null>(null)
  const [knowledgeRetrievalSettings, setKnowledgeRetrievalSettings] = useState<KnowledgeRetrievalSettings>(
    DEFAULT_RETRIEVAL_SETTINGS,
  )
  const [isSavingRetrievalSettings, setIsSavingRetrievalSettings] = useState(false)
  const [isSearchingKnowledge, setIsSearchingKnowledge] = useState(false)
  const [hasSearchedKnowledge, setHasSearchedKnowledge] = useState(false)
  const knowledgeFileInputRef = useRef<HTMLInputElement>(null)
  const searchAbortRef = useRef<AbortController | null>(null)
  const searchEpochRef = useRef(0)

  useEffect(() => {
    searchAbortRef.current?.abort()
    searchAbortRef.current = null
    searchEpochRef.current += 1
    setIsSearchingKnowledge(false)
    setIsReindexingKnowledge(false)
    setIsReparsingKnowledge(false)
    setActiveReparseJob(null)
    setIsUploadingKnowledge(false)
    setIsSavingRetrievalSettings(false)
    setKnowledgeRetrievalSettings(DEFAULT_RETRIEVAL_SETTINGS)
    return () => {
      searchAbortRef.current?.abort()
      searchAbortRef.current = null
    }
  }, [activeBotId])

  const fetchKnowledgeDocs = useCallback(
    async (
      botId?: string,
      requestEpoch = requestEpochRef.current,
      options?: { silent?: boolean },
    ) => {
      const targetId = botId || activeBotId
      if (!targetId) return
      const silent = Boolean(options?.silent)
      const signal = botSwitchAbortRef?.current?.signal
      try {
        if (!silent) setIsLoadingKnowledge(true)
        const response = await fetch(
          `/api/agent/bots/${targetId}/knowledge/docs`,
          { signal },
        )
        if (response.ok) {
          const data = await response.json()
          if (isCurrentBotRequest(targetId, requestEpoch)) {
            setKnowledgeDocs(data.docs || [])
            if (data.retrieval_status && typeof data.retrieval_status === 'object') {
              setKnowledgeRetrievalStatus({
                embedding_configured: Boolean(data.retrieval_status.embedding_configured),
                embedding_model: String(data.retrieval_status.embedding_model || ''),
                rerank_configured: Boolean(data.retrieval_status.rerank_configured),
                stale_vector_docs_count: Number(data.retrieval_status.stale_vector_docs_count || 0),
              })
            }
            if (data.retrieval_settings && typeof data.retrieval_settings === 'object') {
              setKnowledgeRetrievalSettings({
                auto_recall_enabled: data.retrieval_settings.auto_recall_enabled !== false,
                top_k: Number(data.retrieval_settings.top_k ?? 4),
                min_score: Number(data.retrieval_settings.min_score ?? 0.05),
                auto_recall_top_k: Number(data.retrieval_settings.auto_recall_top_k ?? 3),
                auto_recall_min_score: Number(data.retrieval_settings.auto_recall_min_score ?? 0.15),
              })
            }
          }
        }
      } catch (error: any) {
        if (error?.name !== 'AbortError') {
          console.error('Failed to fetch knowledge docs:', error)
        }
      } finally {
        if (!silent && isCurrentBotRequest(targetId, requestEpoch)) {
          setIsLoadingKnowledge(false)
        }
      }
    },
    [activeBotId, botSwitchAbortRef, isCurrentBotRequest, requestEpochRef],
  )

  const hasIndexingDocs = knowledgeDocs.some((doc) => doc.index_status === 'indexing')
  useEffect(() => {
    if (!activeBotId || !hasIndexingDocs) return
    const timer = window.setInterval(() => {
      void fetchKnowledgeDocs(activeBotId, requestEpochRef.current, { silent: true })
    }, 1500)
    return () => window.clearInterval(timer)
  }, [activeBotId, hasIndexingDocs, fetchKnowledgeDocs, requestEpochRef])

  const handleUploadKnowledge = async (
    event: ChangeEvent<HTMLInputElement>,
  ) => {
    const files = Array.from(event.target.files || [])
    if (files.length === 0 || !activeBotId) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    try {
      setIsUploadingKnowledge(true)
      let asyncCount = 0
      let syncCount = 0
      for (const file of files) {
        const formData = new FormData()
        formData.append('file', file)
        const response = await fetch(
          `/api/agent/bots/${botId}/knowledge/upload?async_index=true`,
          {
            method: 'POST',
            body: formData,
          },
        )
        if (response.ok) {
          const data = await response.json()
          if (data.async_indexing) {
            asyncCount += 1
          } else {
            syncCount += 1
          }
        } else {
          const msg = await extractApiError(response, `上传「${file.name}」失败`)
          showToast?.({ type: 'error', message: msg })
        }
      }
      if (isCurrentBotRequest(botId, requestEpoch)) {
        if (asyncCount > 0) {
          showToast?.({
            type: 'info',
            message: `${asyncCount} 份文档已提交后台异步切片建索引，将自动刷新状态`,
          })
        } else if (syncCount > 0) {
          showToast?.({ type: 'success', message: `${syncCount} 份文档已上传并完成索引` })
        }
        await fetchKnowledgeDocs(botId, requestEpoch)
      }
    } catch (error: any) {
      console.error('Upload knowledge error:', error)
      showToast?.({ type: 'error', message: error?.message ? `上传知识库文档异常: ${error.message}` : '上传知识库文档异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsUploadingKnowledge(false)
      }
      event.target.value = ''
    }
  }

  const handleToggleKnowledgeDoc = async (
    docId: string,
    currentEnabled: boolean,
  ) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/docs/${docId}`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: !currentEnabled }),
        },
      )
      if (response.ok) {
        if (isCurrentBotRequest(botId, requestEpoch)) {
          setKnowledgeDocs((previous) =>
            previous.map((doc) =>
              doc.id === docId
                ? { ...doc, enabled: !currentEnabled }
                : doc,
            ),
          )
        }
      } else {
        showToast?.({ type: 'error', message: await extractApiError(response, '切换知识文档状态失败') })
      }
    } catch (error) {
      console.error('Toggle knowledge error:', error)
      showToast?.({ type: 'error', message: '切换知识文档状态异常' })
    }
  }

  const handleDeleteKnowledgeDoc = async (docId: string) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId) return
    if (confirmAction) {
      const ok = await confirmAction({
        title: '删除知识库文档？',
        description: '将同时删除该文档及其所有检索索引切片，操作不可恢复。',
        confirmLabel: '删除文档',
      })
      if (!ok || !isCurrentBotRequest(botId, requestEpoch)) return
    }
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/docs/${docId}`,
        { method: 'DELETE' },
      )
      if (response.ok) {
        if (isCurrentBotRequest(botId, requestEpoch)) {
          setKnowledgeDocs((previous) =>
            previous.filter((doc) => doc.id !== docId),
          )
          showToast?.({ type: 'success', message: '知识库文档已删除' })
        }
      } else {
        showToast?.({ type: 'error', message: await extractApiError(response, '删除知识库文档失败') })
      }
    } catch (error) {
      console.error('Delete knowledge doc error:', error)
      showToast?.({ type: 'error', message: '删除知识库文档异常' })
    }
  }

  const handleRetryKnowledgeDoc = async (docId: string) => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId) return
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/docs/${docId}/retry`,
        { method: 'POST' },
      )
      if (response.ok) {
        const data = await response.json()
        if (isCurrentBotRequest(botId, requestEpoch)) {
          setKnowledgeDocs((previous) =>
            previous.map((doc) => (doc.id === docId && data.doc ? data.doc : doc)),
          )
          showToast?.({ type: 'info', message: '已重新提交后台索引任务' })
        }
      } else {
        showToast?.({ type: 'error', message: await extractApiError(response, '重试索引失败') })
      }
    } catch (error) {
      console.error('Retry knowledge doc error:', error)
      showToast?.({ type: 'error', message: '重试索引异常' })
    }
  }

  const handleBatchDeleteKnowledgeDocs = async (docIds: string[]): Promise<boolean> => {
    const uniqueIds = Array.from(new Set(docIds.filter(Boolean)))
    if (uniqueIds.length === 0 || !activeBotId) return false
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (confirmAction) {
      const ok = await confirmAction({
        title: `批量删除 ${uniqueIds.length} 份知识库文档？`,
        description: '将同时清理选中文档及其所有检索索引切片，操作不可恢复。',
        confirmLabel: '确认批量删除',
      })
      if (!ok || !isCurrentBotRequest(botId, requestEpoch)) return false
    }
    try {
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/docs/batch-delete`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ doc_ids: uniqueIds }),
        },
      )
      if (response.ok) {
        const data = await response.json()
        if (isCurrentBotRequest(botId, requestEpoch)) {
          const deletedSet = new Set<string>(data.deleted_ids || uniqueIds)
          setKnowledgeDocs((previous) => previous.filter((doc) => !deletedSet.has(doc.id)))
          showToast?.({
            type: 'success',
            message: `已批量删除 ${data.deleted_count ?? deletedSet.size} 份知识库文档`,
          })
        }
        return true
      }
      showToast?.({ type: 'error', message: await extractApiError(response, '批量删除文档失败') })
    } catch (error) {
      console.error('Batch delete knowledge docs error:', error)
      showToast?.({ type: 'error', message: '批量删除知识库文档异常' })
    }
    return false
  }

  const handleReindexKnowledge = async () => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId || isReindexingKnowledge) return
    try {
      setIsReindexingKnowledge(true)
      const response = await fetch(`/api/agent/bots/${botId}/knowledge/reindex`, {
        method: 'POST',
      })
      if (response.ok) {
        const data = await response.json()
        if (isCurrentBotRequest(botId, requestEpoch)) {
          const updatedDocs = Number(data.updated_docs || 0)
          const embeddedChunks = Number(data.embedded_chunks || 0)
          const skippedDocs = Number(data.skipped_docs || 0)
          showToast?.({
            type: updatedDocs > 0 ? 'success' : 'info',
            message: updatedDocs > 0
              ? `已补建 ${updatedDocs} 份文档向量（${embeddedChunks} 个切片，跳过 ${skippedDocs} 份）`
              : `所有就绪文档均已完成向量化（跳过 ${skippedDocs} 份）`,
          })
          await fetchKnowledgeDocs(botId, requestEpoch)
        }
      } else {
        showToast?.({ type: 'error', message: await extractApiError(response, '补建向量索引失败') })
      }
    } catch (error) {
      console.error('Reindex knowledge error:', error)
      showToast?.({ type: 'error', message: '补建向量索引异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsReindexingKnowledge(false)
      }
    }
  }

  const handleBatchReparseKnowledge = async (docIds?: string[]): Promise<boolean> => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId || isReparsingKnowledge) return false
    const uniqueIds = docIds ? Array.from(new Set(docIds.filter(Boolean))) : undefined
    if (uniqueIds && uniqueIds.length === 0) return false
    const count = uniqueIds ? uniqueIds.length : knowledgeDocs.length
    if (confirmAction) {
      const ok = await confirmAction({
        title: uniqueIds ? `重解析选中的 ${count} 份文档？` : `重解析全部 ${count} 份文档？`,
        description: '将按最新解析与切片策略从原文件重新构建切片并刷新索引；正在建索引的文档会自动跳过，单篇失败不会中断其他文档。',
        confirmLabel: '开始重解析',
      })
      if (!ok || !isCurrentBotRequest(botId, requestEpoch)) return false
    }
    try {
      setIsReparsingKnowledge(true)
      const response = await fetch(`/api/agent/bots/${botId}/knowledge/reparse-all?async_reparse=true`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(uniqueIds ? { doc_ids: uniqueIds } : {}),
      })
      if (response.ok) {
        const data = await response.json()
        if (isCurrentBotRequest(botId, requestEpoch)) {
          const skippedDocs = Number(data.skipped_docs || 0)
          const failedCount = Array.isArray(data.failed_docs) ? data.failed_docs.length : 0
          if (data?.async_reparsing) {
            const queuedDocs = Number(data.queued_docs || 0)
            if (data?.job_id && queuedDocs > 0) {
              setActiveReparseJob({
                job_id: String(data.job_id),
                status: String(data?.job?.status || 'running'),
                queued_docs: queuedDocs,
                completed_docs: Number(data?.job?.completed_docs || 0),
                failed_count: Number(data?.job?.failed_count || failedCount),
                cancelled_docs: Number(data?.job?.cancelled_docs || 0),
              })
            }
            const parts = [`已提交 ${queuedDocs} 份文档后台重解析，状态将自动刷新`]
            if (failedCount > 0) parts.push(`失败 ${failedCount} 份`)
            if (skippedDocs > 0) parts.push(`跳过 ${skippedDocs} 份`)
            showToast?.({
              type: failedCount > 0 ? 'error' : 'info',
              message: parts.join('，'),
            })
          } else {
            const reparsedDocs = Number(data.reparsed_docs || 0)
            const parts = [`已重解析 ${reparsedDocs} 份`]
            if (failedCount > 0) parts.push(`失败 ${failedCount} 份`)
            if (skippedDocs > 0) parts.push(`跳过 ${skippedDocs} 份`)
            showToast?.({
              type: failedCount > 0 ? 'error' : reparsedDocs > 0 ? 'success' : 'info',
              message: parts.join('，'),
            })
          }
          await fetchKnowledgeDocs(botId, requestEpoch)
        }
        return true
      }
      showToast?.({ type: 'error', message: await extractApiError(response, '批量重解析文档失败') })
    } catch (error) {
      console.error('Batch reparse knowledge error:', error)
      showToast?.({ type: 'error', message: '批量重解析文档异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsReparsingKnowledge(false)
      }
    }
    return false
  }

  useEffect(() => {
    if (!activeBotId || !activeReparseJob || activeReparseJob.status !== 'running') return
    const botId = activeBotId
    const jobId = activeReparseJob.job_id
    const timer = window.setInterval(async () => {
      try {
        const res = await fetch(
          `/api/agent/bots/${botId}/knowledge/reparse-jobs/${encodeURIComponent(jobId)}`,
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
          showToast?.({
            type: nextStatus === 'cancelled' ? 'info' : Number(job.failed_count || 0) > 0 ? 'error' : 'success',
            message:
              nextStatus === 'cancelled'
                ? `已取消重解析任务（已完成 ${Number(job.completed_docs || 0)} 份，取消 ${Number(job.cancelled_docs || 0)} 份）`
                : `重解析完成：成功 ${Number(job.completed_docs || 0)} 份${Number(job.failed_count || 0) > 0 ? `，失败 ${Number(job.failed_count)} 份` : ''}`,
          })
          await fetchKnowledgeDocs(botId, requestEpochRef.current)
        } else {
          setActiveReparseJob({
            job_id: jobId,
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
  }, [activeBotId, activeReparseJob, fetchKnowledgeDocs, requestEpochRef, showToast])

  const handleCancelReparseJob = async () => {
    if (!activeBotId || !activeReparseJob) return
    try {
      const res = await fetch(
        `/api/agent/bots/${activeBotId}/knowledge/reparse-jobs/${encodeURIComponent(activeReparseJob.job_id)}/cancel`,
        { method: 'POST' },
      )
      if (res.ok) {
        showToast?.({ type: 'info', message: '已请求取消剩余重解析任务' })
      }
    } catch {
      showToast?.({ type: 'error', message: '取消重解析任务失败' })
    }
  }

  const handleSaveRetrievalSettings = async (patch: Partial<KnowledgeRetrievalSettings>): Promise<boolean> => {
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    if (!botId || isSavingRetrievalSettings) return false
    try {
      setIsSavingRetrievalSettings(true)
      const response = await fetch(`/api/agent/bots/${botId}/knowledge/settings`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      if (response.ok) {
        const data = await response.json()
        if (isCurrentBotRequest(botId, requestEpoch) && data?.retrieval_settings) {
          setKnowledgeRetrievalSettings({
            auto_recall_enabled: data.retrieval_settings.auto_recall_enabled !== false,
            top_k: Number(data.retrieval_settings.top_k ?? 4),
            min_score: Number(data.retrieval_settings.min_score ?? 0.05),
            auto_recall_top_k: Number(data.retrieval_settings.auto_recall_top_k ?? 3),
            auto_recall_min_score: Number(data.retrieval_settings.auto_recall_min_score ?? 0.15),
          })
          showToast?.({ type: 'success', message: '检索参数已保存' })
        }
        return true
      }
      showToast?.({ type: 'error', message: await extractApiError(response, '保存检索参数失败') })
    } catch (error) {
      console.error('Save retrieval settings error:', error)
      showToast?.({ type: 'error', message: '保存检索参数异常' })
    } finally {
      if (isCurrentBotRequest(botId, requestEpoch)) {
        setIsSavingRetrievalSettings(false)
      }
    }
    return false
  }

  const handleTestSearchKnowledge = async () => {
    const query = knowledgeSearchQuery.trim()
    if (!query || !activeBotId) return
    const botId = activeBotId
    const requestEpoch = requestEpochRef.current
    searchAbortRef.current?.abort()
    const controller = new AbortController()
    searchAbortRef.current = controller
    const searchEpoch = ++searchEpochRef.current
    try {
      setIsSearchingKnowledge(true)
      setHasSearchedKnowledge(true)
      const response = await fetch(
        `/api/agent/bots/${botId}/knowledge/search`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ query, top_k: 4 }),
          signal: controller.signal,
        },
      )
      if (response.ok) {
        const data = await response.json()
        if (
          controller.signal.aborted
          || searchEpoch !== searchEpochRef.current
          || !isCurrentBotRequest(botId, requestEpoch)
        ) return
        setKnowledgeSearchResults(data.results || [])
        setKnowledgeSearchWarnings(Array.isArray(data.warnings) ? data.warnings : [])
      } else {
        if (!controller.signal.aborted && searchEpoch === searchEpochRef.current) {
          showToast?.({ type: 'error', message: await extractApiError(response, '检索测试失败') })
        }
      }
    } catch (error: any) {
      if (error?.name !== 'AbortError') {
        console.error('Search knowledge error:', error)
        showToast?.({ type: 'error', message: '检索测试异常' })
      }
    } finally {
      if (searchAbortRef.current === controller) searchAbortRef.current = null
      if (searchEpoch === searchEpochRef.current && isCurrentBotRequest(botId, requestEpoch)) {
        setIsSearchingKnowledge(false)
      }
    }
  }

  return {
    knowledgeDocs,
    setKnowledgeDocs,
    isLoadingKnowledge,
    setIsLoadingKnowledge,
    isUploadingKnowledge,
    setIsUploadingKnowledge,
    isReindexingKnowledge,
    isReparsingKnowledge,
    activeReparseJob,
    knowledgeSearchQuery,
    setKnowledgeSearchQuery,
    knowledgeSearchResults,
    setKnowledgeSearchResults,
    knowledgeSearchWarnings,
    knowledgeRetrievalStatus,
    knowledgeRetrievalSettings,
    isSavingRetrievalSettings,
    isSearchingKnowledge,
    setIsSearchingKnowledge,
    hasSearchedKnowledge,
    setHasSearchedKnowledge,
    knowledgeFileInputRef,
    fetchKnowledgeDocs,
    handleUploadKnowledge,
    handleToggleKnowledgeDoc,
    handleDeleteKnowledgeDoc,
    handleRetryKnowledgeDoc,
    handleBatchDeleteKnowledgeDocs,
    handleReindexKnowledge,
    handleBatchReparseKnowledge,
    handleCancelReparseJob,
    handleSaveRetrievalSettings,
    handleTestSearchKnowledge,
  }
}
