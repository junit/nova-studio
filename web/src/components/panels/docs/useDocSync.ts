import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiMeta, useApiStore } from '@/stores/apiStore'
import type { DocTreeSyncKind } from '@/lib/protocol-ui-adapters'
import type { DocSummary, DocSyncMode, DocSyncStatus, StructuredDoc } from './types'

export interface UseDocSyncOptions {
  serviceId: string
  serviceName: string
  enabled: boolean
  treeSyncKind: DocTreeSyncKind
  onSingleSynced?: (apiId: string, doc: StructuredDoc) => void
  onIdleAfterSync?: () => void
}

export interface UseDocSyncResult {
  summary: DocSummary | null
  syncStatus: DocSyncStatus | null
  syncMode: DocSyncMode
  setSyncMode: (mode: DocSyncMode) => void
  concurrency: number
  setConcurrency: (val: number) => void
  syncingApiId: string | null
  isSyncingTree: boolean
  fetchSummary: (overrideServiceId?: string) => Promise<void>
  pollStatus: (options?: { refreshSummaryOnIdle?: boolean }) => Promise<void>
  startBatchSync: (
    force?: boolean,
    targetIds?: string[],
    modeOverride?: DocSyncMode,
    concurrencyOverride?: number
  ) => Promise<void>
  retryFailedSync: (
    targetApiIds?: string[],
    opts?: { mode?: DocSyncMode; concurrency?: number }
  ) => Promise<void>
  cancelBatchSync: () => Promise<void>
  syncSingleApi: (
    targetApi: ApiMeta,
    modeOverride?: DocSyncMode,
    options?: { silent?: boolean }
  ) => Promise<StructuredDoc | null>
  syncCatalogTree: () => Promise<void>
}

export function useDocSync({
  serviceId,
  serviceName,
  enabled,
  treeSyncKind,
  onSingleSynced,
  onIdleAfterSync,
}: UseDocSyncOptions): UseDocSyncResult {
  const { showToast, fetchApis } = useApiStore()

  const [summary, setSummary] = useState<DocSummary | null>(null)
  const [syncStatus, setSyncStatus] = useState<DocSyncStatus | null>(null)
  const [syncMode, setSyncMode] = useState<DocSyncMode>('auto')
  const [concurrency, setConcurrency] = useState<number>(2)
  const [syncingApiId, setSyncingApiId] = useState<string | null>(null)
  const [isSyncingTree, setIsSyncingTree] = useState(false)

  const mountedRef = useRef(true)
  const summaryAbortRef = useRef<AbortController | null>(null)
  const summaryEpochRef = useRef(0)
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const treePollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const onIdleAfterSyncRef = useRef(onIdleAfterSync)
  const onSingleSyncedRef = useRef(onSingleSynced)

  onIdleAfterSyncRef.current = onIdleAfterSync
  onSingleSyncedRef.current = onSingleSynced

  const clearTimers = useCallback(() => {
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
    if (treePollTimerRef.current) {
      clearTimeout(treePollTimerRef.current)
      treePollTimerRef.current = null
    }
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      summaryAbortRef.current?.abort()
      summaryEpochRef.current += 1
      clearTimers()
    }
  }, [clearTimers])

  const fetchSummary = useCallback(
    async (overrideServiceId?: string) => {
      if (!enabled) {
        summaryAbortRef.current?.abort()
        setSummary(null)
        return
      }
      summaryAbortRef.current?.abort()
      const controller = new AbortController()
      summaryAbortRef.current = controller
      const epoch = ++summaryEpochRef.current
      try {
        const svc = overrideServiceId !== undefined ? overrideServiceId : serviceId
        const url =
          svc && svc !== 'all'
            ? `/api/docs/summary?service=${encodeURIComponent(svc)}`
            : '/api/docs/summary'
        const res = await fetch(url, { signal: controller.signal })
        const json = await res.json()
        if (!mountedRef.current || controller.signal.aborted || epoch !== summaryEpochRef.current) {
          return
        }
        if (json.status === 'success') {
          setSummary(json.data)
        }
      } catch (e: any) {
        if (e?.name !== 'AbortError') {
          console.error('Failed to fetch doc summary', e)
        }
      } finally {
        if (summaryAbortRef.current === controller) {
          summaryAbortRef.current = null
        }
      }
    },
    [enabled, serviceId]
  )

  const pollStatus = useCallback(
    async (options?: { refreshSummaryOnIdle?: boolean }) => {
      if (!enabled || !mountedRef.current) return
      try {
        const qs = serviceId && serviceId !== 'all' ? `?service=${encodeURIComponent(serviceId)}` : ''
        const res = await fetch(`/api/docs/sync/status${qs}`)
        const json = await res.json()
        if (!mountedRef.current || !enabled) return
        if (json.status === 'success') {
          const s: DocSyncStatus = json.data
          setSyncStatus(s)
          if (s.is_running) {
            if (pollTimerRef.current) clearTimeout(pollTimerRef.current)
            pollTimerRef.current = setTimeout(
              () => void pollStatus({ refreshSummaryOnIdle: true }),
              800
            )
          } else if (options?.refreshSummaryOnIdle) {
            await fetchSummary()
            onIdleAfterSyncRef.current?.()
          }
        }
      } catch (e) {
        console.error('Failed to poll sync status', e)
      }
    },
    [enabled, serviceId, fetchSummary]
  )

  useEffect(() => {
    clearTimers()
    summaryAbortRef.current?.abort()
    summaryEpochRef.current += 1
    setSyncingApiId(null)
    setIsSyncingTree(false)

    if (!enabled) {
      setSummary(null)
      setSyncStatus(null)
      return
    }

    void fetchSummary(serviceId)
    void pollStatus({ refreshSummaryOnIdle: false })
  }, [enabled, serviceId, fetchSummary, pollStatus, clearTimers])

  const startBatchSync = useCallback(
    async (
      force = false,
      targetIds?: string[],
      modeOverride?: DocSyncMode,
      concurrencyOverride?: number
    ) => {
      if (!enabled) return
      const modeToUse = modeOverride || syncMode
      const effConcurrency = Math.max(1, Math.min(3, Math.round(concurrencyOverride || concurrency || 2)))
      try {
        const body: Record<string, any> = {
          force,
          mode: modeToUse,
          service: serviceId,
          concurrency: effConcurrency,
        }
        if (targetIds && targetIds.length > 0) {
          body.api_ids = targetIds
        }
        const res = await fetch('/api/docs/sync/batch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        })
        const json = await res.json()
        if (json.status === 'success') {
          const modeLabel =
            modeToUse === 'html' ? '静态网页 HTML' : modeToUse === 'api' ? '动态接口 API' : '智能混合'
          showToast({
            type: 'info',
            message: targetIds
              ? `已启动对所选 ${targetIds.length} 项接口的同步任务 [${modeLabel} · ${effConcurrency}线程]`
              : force
              ? `已启动 ${serviceName} 全量覆盖同步任务 [${modeLabel} · ${effConcurrency}线程]`
              : `已启动 ${serviceName} 增量同步任务 [${modeLabel} · ${effConcurrency}线程]`,
          })
          void pollStatus({ refreshSummaryOnIdle: true })
        } else {
          showToast({ type: 'warning', message: json.detail || '启动同步失败' })
        }
      } catch (e: any) {
        showToast({ type: 'warning', message: `启动同步失败: ${e.message}` })
      }
    },
    [enabled, syncMode, concurrency, serviceId, serviceName, showToast, pollStatus]
  )

  const retryFailedSync = useCallback(
    async (
      targetApiIds?: string[],
      opts?: { mode?: DocSyncMode; concurrency?: number }
    ) => {
      if (!enabled) return
      const effConcurrency = Math.max(1, Math.min(3, Math.round(opts?.concurrency || 1)))
      const modeToUse = opts?.mode || syncMode
      try {
        const body: Record<string, any> = {
          service: serviceId,
          mode: modeToUse,
          concurrency: effConcurrency,
        }
        if (targetApiIds && targetApiIds.length > 0) {
          body.api_ids = targetApiIds
        }
        const res = await fetch('/api/docs/sync/retry-failed', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        })
        const json = await res.json().catch(() => ({}))
        if (!res.ok || json.status !== 'success') {
          showToast({ type: 'warning', message: json.detail || '启动失败项重试失败' })
          return
        }
        showToast({
          type: 'info',
          message: targetApiIds?.length
            ? `已启动 ${targetApiIds.length} 项失败文档重试 [${effConcurrency}线程]`
            : `已启动全部失败文档降速重试 [${effConcurrency}线程]`,
        })
        void pollStatus({ refreshSummaryOnIdle: true })
      } catch (e: any) {
        showToast({ type: 'warning', message: `重试失败: ${e?.message || '网络异常'}` })
      }
    },
    [enabled, serviceId, syncMode, showToast, pollStatus]
  )

  const cancelBatchSync = useCallback(async () => {
    if (!enabled) return
    try {
      const qs = serviceId && serviceId !== 'all' ? `?service=${encodeURIComponent(serviceId)}` : ''
      await fetch(`/api/docs/sync/cancel${qs}`, { method: 'POST' })
      showToast({ type: 'info', message: '已请求取消批量同步' })
      void pollStatus({ refreshSummaryOnIdle: true })
    } catch (e) {
      console.error('Failed to cancel sync', e)
    }
  }, [enabled, serviceId, showToast, pollStatus])

  const syncSingleApi = useCallback(
    async (
      targetApi: ApiMeta,
      modeOverride?: DocSyncMode,
      options?: { silent?: boolean }
    ): Promise<StructuredDoc | null> => {
      if (!enabled) return null
      const silent = Boolean(options?.silent)
      const modeToUse = modeOverride || syncMode
      setSyncingApiId(targetApi.api_id)
      try {
        const res = await fetch(
          `/api/docs/sync/${encodeURIComponent(targetApi.api_id)}?mode=${encodeURIComponent(modeToUse)}`,
          { method: 'POST' }
        )
        const json = await res.json()
        if (!mountedRef.current) return null
        if (json.status === 'success') {
          const docData = json.data as StructuredDoc
          const srcLabel = docData?.source_mode === 'html' ? '静态网页 HTML' : '动态接口 API'
          if (!silent) {
            showToast({
              type: 'success',
              message: `接口「${targetApi.name}」官方文档已通过【${srcLabel}】同步成功！`,
            })
          }
          void fetchSummary()
          onSingleSyncedRef.current?.(targetApi.api_id, docData)
          return docData
        }
        if (!silent) {
          showToast({ type: 'warning', message: json.detail || '同步官方文档遇到问题' })
        }
        return null
      } catch (e: any) {
        if (mountedRef.current && !silent) {
          showToast({ type: 'warning', message: `同步异常: ${e.message}` })
        }
        return null
      } finally {
        if (mountedRef.current) {
          setSyncingApiId((prev) => (prev === targetApi.api_id ? null : prev))
        }
      }
    },
    [enabled, syncMode, showToast, fetchSummary]
  )

  const syncCatalogTree = useCallback(async () => {
    if (!enabled || !treeSyncKind) return
    const endpoints =
      treeSyncKind === 'live_catalog'
        ? {
            start: '/api/live/catalog/sync',
            status: '/api/live/catalog/sync/status',
            label: `${serviceName} 接口目录`,
          }
        : {
            start: '/api/docs/tree/sync',
            status: '/api/docs/tree/sync/status',
            label: `${serviceName} 官方目录树`,
          }

    setIsSyncingTree(true)
    try {
      const res = await fetch(endpoints.start, { method: 'POST' })
      const json = await res.json()
      if (json.status !== 'success') {
        showToast({ type: 'warning', message: json.detail || `同步${endpoints.label}失败` })
        setIsSyncingTree(false)
        return
      }
      const taskId = json.task_id || json.data?.task_id
      if (!taskId) {
        throw new Error('目录同步未返回任务编号')
      }

      const pollTree = async () => {
        if (!mountedRef.current) return
        try {
          const statusRes = await fetch(`${endpoints.status}?task_id=${encodeURIComponent(taskId)}`)
          const statusJson = await statusRes.json()
          if (!mountedRef.current) return
          const status = statusJson.data
          if (status?.status === 'COMPLETED') {
            const info = status.result || {}
            const total = info.total_apis ?? info.count ?? 0
            showToast({
              type: 'success',
              message: `已同步最新${endpoints.label}！共 ${total} 项接口已热重载生效`,
            })
            await fetchApis()
            await fetchSummary()
            if (mountedRef.current) setIsSyncingTree(false)
            return
          }
          if (status?.status === 'FAILED') {
            throw new Error(status.error || `同步${endpoints.label}失败`)
          }
          if (treePollTimerRef.current) clearTimeout(treePollTimerRef.current)
          treePollTimerRef.current = setTimeout(() => void pollTree(), 800)
        } catch (pollErr: any) {
          if (!mountedRef.current) return
          showToast({ type: 'warning', message: `同步${endpoints.label}失败: ${pollErr.message}` })
          setIsSyncingTree(false)
        }
      }

      await pollTree()
    } catch (e: any) {
      if (mountedRef.current) {
        showToast({ type: 'warning', message: `同步${endpoints.label}异常: ${e.message}` })
        setIsSyncingTree(false)
      }
    }
  }, [enabled, treeSyncKind, serviceName, showToast, fetchApis, fetchSummary])

  return {
    summary,
    syncStatus,
    syncMode,
    setSyncMode,
    concurrency,
    setConcurrency,
    syncingApiId,
    isSyncingTree,
    fetchSummary,
    pollStatus,
    startBatchSync,
    retryFailedSync,
    cancelBatchSync,
    syncSingleApi,
    syncCatalogTree,
  }
}
