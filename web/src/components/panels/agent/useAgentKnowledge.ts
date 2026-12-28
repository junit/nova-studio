import { useCallback, useEffect, useRef, useState, type ChangeEvent } from 'react'
import { extractApiError } from '@/lib/http'
import type { KnowledgeDoc } from './drawer/types'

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
  const [knowledgeSearchQuery, setKnowledgeSearchQuery] = useState('')
  const [knowledgeSearchResults, setKnowledgeSearchResults] = useState<any[]>([])
  const [knowledgeSearchWarnings, setKnowledgeSearchWarnings] = useState<string[]>([])
  const [knowledgeRetrievalStatus, setKnowledgeRetrievalStatus] = useState<{
    embedding_configured: boolean
    embedding_model?: string
    rerank_configured?: boolean
    stale_vector_docs_count?: number
  } | null>(null)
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
    setIsUploadingKnowledge(false)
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
    knowledgeSearchQuery,
    setKnowledgeSearchQuery,
    knowledgeSearchResults,
    setKnowledgeSearchResults,
    knowledgeSearchWarnings,
    knowledgeRetrievalStatus,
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
    handleTestSearchKnowledge,
  }
}
