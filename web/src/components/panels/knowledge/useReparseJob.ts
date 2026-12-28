import { useCallback, useEffect, useRef, useState } from 'react'

export interface ReparseJobState {
  job_id: string
  scope_key: string
  status: string
  queued_docs: number
  completed_docs: number
  failed_count: number
  cancelled_docs: number
}

type ToastFn = (
  toast: { type: 'success' | 'info' | 'warning' | 'error'; message: string },
  duration?: number,
) => void

interface UseReparseJobOptions {
  scopeKey: string | null
  jobApiBase: string | null
  unitLabel?: string
  onFinished?: (scopeKey: string) => Promise<void> | void
  showToast?: ToastFn
}

export function useReparseJob({
  scopeKey,
  jobApiBase,
  unitLabel = '篇',
  onFinished,
  showToast,
}: UseReparseJobOptions) {
  const [activeJob, setActiveJob] = useState<ReparseJobState | null>(null)
  const onFinishedRef = useRef(onFinished)
  const showToastRef = useRef(showToast)
  const unitLabelRef = useRef(unitLabel)
  const scopeKeyRef = useRef(scopeKey)

  onFinishedRef.current = onFinished
  showToastRef.current = showToast
  unitLabelRef.current = unitLabel
  scopeKeyRef.current = scopeKey

  useEffect(() => {
    setActiveJob((prev) => {
      if (!prev) return null
      if (!scopeKey || prev.scope_key !== scopeKey) return null
      return prev
    })
  }, [scopeKey])

  const startJobFromResponse = useCallback((data: any, targetScopeKey: string) => {
    const queued = Number(data?.queued_docs || 0)
    const jobId = data?.job_id ? String(data.job_id) : ''
    if (!jobId || queued <= 0) return false
    const failedCount = Array.isArray(data?.failed_docs) ? data.failed_docs.length : 0
    setActiveJob({
      job_id: jobId,
      scope_key: targetScopeKey,
      status: String(data?.job?.status || 'running'),
      queued_docs: queued,
      completed_docs: Number(data?.job?.completed_docs || 0),
      failed_count: Number(data?.job?.failed_count ?? failedCount),
      cancelled_docs: Number(data?.job?.cancelled_docs || 0),
    })
    return true
  }, [])

  const clearJob = useCallback(() => {
    setActiveJob(null)
  }, [])

  const activeJobId = activeJob?.job_id ?? null
  const activeJobScope = activeJob?.scope_key ?? null
  const isRunning = activeJob?.status === 'running'

  useEffect(() => {
    if (!activeJobId || !activeJobScope || !isRunning || !jobApiBase) return
    const controller = new AbortController()
    let cancelled = false

    const timer = window.setInterval(async () => {
      try {
        const res = await fetch(`${jobApiBase}/${encodeURIComponent(activeJobId)}`, {
          cache: 'no-store',
          signal: controller.signal,
        })
        if (cancelled || scopeKeyRef.current !== activeJobScope) return
        if (!res.ok) {
          setActiveJob((prev) => (prev?.job_id === activeJobId ? null : prev))
          return
        }
        const data = await res.json().catch(() => ({}))
        if (cancelled || scopeKeyRef.current !== activeJobScope) return
        const job = data?.job
        if (!job) {
          setActiveJob((prev) => (prev?.job_id === activeJobId ? null : prev))
          return
        }
        const nextStatus = String(job.status || 'running')
        const unit = unitLabelRef.current
        if (nextStatus !== 'running') {
          setActiveJob((prev) => (prev?.job_id === activeJobId ? null : prev))
          const completed = Number(job.completed_docs || 0)
          const failed = Number(job.failed_count || 0)
          const cancelledDocs = Number(job.cancelled_docs || 0)
          showToastRef.current?.({
            type: nextStatus === 'cancelled' ? 'info' : failed > 0 ? 'error' : 'success',
            message:
              nextStatus === 'cancelled'
                ? `已取消重解析任务（已完成 ${completed} ${unit}，取消 ${cancelledDocs} ${unit}）`
                : `重解析完成：成功 ${completed} ${unit}${failed > 0 ? `，失败 ${failed} ${unit}` : ''}`,
          })
          await onFinishedRef.current?.(activeJobScope)
        } else {
          setActiveJob({
            job_id: activeJobId,
            scope_key: activeJobScope,
            status: nextStatus,
            queued_docs: Number(job.queued_docs || 0),
            completed_docs: Number(job.completed_docs || 0),
            failed_count: Number(job.failed_count || 0),
            cancelled_docs: Number(job.cancelled_docs || 0),
          })
        }
      } catch (err: any) {
        if (err?.name === 'AbortError') return
        // ignore transient poll error
      }
    }, 1200)

    return () => {
      cancelled = true
      controller.abort()
      window.clearInterval(timer)
    }
  }, [activeJobId, activeJobScope, isRunning, jobApiBase])

  const cancelJob = useCallback(async () => {
    if (!activeJobId || !jobApiBase) return
    try {
      const res = await fetch(`${jobApiBase}/${encodeURIComponent(activeJobId)}/cancel`, {
        method: 'POST',
      })
      if (res.ok) {
        showToastRef.current?.({ type: 'info', message: '已请求取消剩余重解析任务' })
      } else {
        showToastRef.current?.({ type: 'error', message: '取消重解析任务失败' })
      }
    } catch {
      showToastRef.current?.({ type: 'error', message: '取消重解析任务失败' })
    }
  }, [activeJobId, jobApiBase])

  const visibleJob =
    activeJob && scopeKey && activeJob.scope_key === scopeKey ? activeJob : null

  return {
    activeJob: visibleJob,
    startJobFromResponse,
    cancelJob,
    clearJob,
  }
}
