import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Cpu,
  Loader2,
  RefreshCw,
  Send,
  StopCircle,
  X,
} from 'lucide-react'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { Button } from '@/components/ui/button'
import { getAccessToken } from '@/lib/auth'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import {
  canCancelSubagent,
  canSteerSubagent,
  filterSubagentJobs,
  formatSubagentDuration,
  formatSubagentTokens,
  getSubagentDisplayTitle,
  getSubagentStatusMeta,
  isSubagentActive,
  summarizeSubagentCounts,
  validateSteerMessage,
  type BackgroundSubagentFilter,
  type BackgroundSubagentJob,
  type SubagentStatusTone,
} from '@/lib/subagents'

export interface AgentSubagentsDialogProps {
  isOpen: boolean
  activeBotId: string
  activeBotName: string
  onClose: () => void
  showToast: (toast: { type: 'success' | 'error' | 'warning' | 'info'; message: string }) => void
}

const POLL_INTERVAL_MS = 3000

const TONE_BADGE_CLASSES: Record<SubagentStatusTone, string> = {
  blue: 'bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/60 dark:text-blue-300 dark:border-blue-800',
  amber: 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/60 dark:text-amber-300 dark:border-amber-800',
  emerald: 'bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/60 dark:text-emerald-300 dark:border-emerald-800',
  red: 'bg-red-50 text-red-700 border-red-200 dark:bg-red-950/60 dark:text-red-300 dark:border-red-800',
  slate: 'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
}

function formatEpoch(ts: number | undefined | null): string {
  if (!ts || !Number.isFinite(ts) || ts <= 0) return '—'
  try {
    return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return '—'
  }
}

function formatArtifactSummary(artifact: unknown, index: number): string {
  if (typeof artifact === 'string') return artifact
  if (artifact && typeof artifact === 'object') {
    const rec = artifact as Record<string, unknown>
    const label = [rec.name, rec.title, rec.path, rec.uri, rec.url, rec.id]
      .find((value) => typeof value === 'string' && value.trim())
    if (typeof label === 'string') {
      const kind = typeof rec.kind === 'string' && rec.kind.trim()
        ? rec.kind.trim()
        : typeof rec.type === 'string' && rec.type.trim()
          ? rec.type.trim()
          : ''
      return kind ? `[${kind}] ${label.trim()}` : label.trim()
    }
    try {
      const raw = JSON.stringify(artifact)
      return raw.length > 160 ? `${raw.slice(0, 160)}…` : raw
    } catch {
      return `产物 #${index + 1}`
    }
  }
  return String(artifact ?? `产物 #${index + 1}`)
}

function formatParsedOutput(value: unknown): string {
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

export function AgentSubagentsDialog({
  isOpen,
  activeBotId,
  activeBotName,
  onClose,
  showToast,
}: AgentSubagentsDialogProps) {
  const [jobs, setJobs] = useState<BackgroundSubagentJob[]>([])
  const [detailMap, setDetailMap] = useState<Record<string, BackgroundSubagentJob>>({})
  const [statusFilter, setStatusFilter] = useState<BackgroundSubagentFilter>('all')
  const [expandedJobId, setExpandedJobId] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [hasLoaded, setHasLoaded] = useState(false)
  const [loadingDetailId, setLoadingDetailId] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [steerDrafts, setSteerDrafts] = useState<Record<string, string>>({})
  const [steeringJobId, setSteeringJobId] = useState<string | null>(null)
  const [pendingCancelJob, setPendingCancelJob] = useState<BackgroundSubagentJob | null>(null)
  const [cancellingJobId, setCancellingJobId] = useState<string | null>(null)
  const [copiedJobId, setCopiedJobId] = useState<string | null>(null)
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000)

  const epochRef = useRef(0)
  const identityRef = useRef(getAccessToken())
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const expandedJobIdRef = useRef<string | null>(null)
  expandedJobIdRef.current = expandedJobId

  const busyAction = Boolean(steeringJobId || cancellingJobId)
  const hasActiveJobs = useMemo(() => jobs.some(isSubagentActive), [jobs])
  const counts = useMemo(() => summarizeSubagentCounts(jobs), [jobs])
  const filteredJobs = useMemo(
    () => filterSubagentJobs(jobs, statusFilter),
    [jobs, statusFilter],
  )

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current)
    }
  }, [])

  useEffect(() => {
    if (!isOpen) {
      epochRef.current += 1
      return
    }
    identityRef.current = getAccessToken()
    setExpandedJobId(null)
    setPendingCancelJob(null)
    setDetailMap({})
    setJobs([])
    setHasLoaded(false)
    setError('')
    setCopiedJobId(null)
    setStatusFilter('all')
    setNowSec(Date.now() / 1000)
  }, [isOpen, activeBotId])

  useEffect(() => {
    if (!isOpen) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (busyAction || pendingCancelJob) return
      event.preventDefault()
      onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [isOpen, busyAction, pendingCancelJob, onClose])

  const fetchJobDetail = useCallback(
    async (jobId: string, options?: { silent?: boolean; reqEpoch?: number }) => {
      if (!activeBotId || !jobId) return
      const silent = Boolean(options?.silent)
      const expectedEpoch = options?.reqEpoch ?? epochRef.current
      const expectedIdentity = identityRef.current
      if (!silent) setLoadingDetailId(jobId)
      try {
        const resp = await fetch(
          `/api/agent/bots/${encodeURIComponent(activeBotId)}/subagents/${encodeURIComponent(jobId)}`,
          { credentials: 'same-origin' },
        )
        if (!resp.ok) {
          if (!silent) {
            const msg = await extractApiError(resp, '加载子任务详情失败')
            if (expectedEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
              showToast({ type: 'error', message: msg })
            }
          }
          return
        }
        const data = (await resp.json().catch(() => ({}))) as { job?: BackgroundSubagentJob }
        if (expectedEpoch !== epochRef.current || expectedIdentity !== getAccessToken()) return
        if (data?.job && typeof data.job === 'object' && data.job.job_id) {
          const updatedJob = data.job
          setDetailMap((prev) => ({ ...prev, [jobId]: updatedJob }))
          setJobs((prev) => prev.map((item) => (item.job_id === jobId ? updatedJob : item)))
        }
      } catch (err) {
        if (!silent && expectedEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
          showToast({
            type: 'error',
            message: err instanceof Error ? err.message : '加载子任务详情失败',
          })
        }
      } finally {
        if (!silent && expectedEpoch === epochRef.current) {
          setLoadingDetailId((current) => (current === jobId ? null : current))
        }
      }
    },
    [activeBotId, showToast],
  )

  const loadJobs = useCallback(
    async (options?: { silent?: boolean; refreshExpanded?: boolean }) => {
      if (!activeBotId) return
      const silent = Boolean(options?.silent)
      const reqEpoch = silent ? epochRef.current : ++epochRef.current
      const expectedIdentity = identityRef.current
      if (!silent) {
        setLoading(true)
        setError('')
      }
      try {
        const resp = await fetch(
          `/api/agent/bots/${encodeURIComponent(activeBotId)}/subagents?limit=50`,
          { credentials: 'same-origin' },
        )
        if (!resp.ok) {
          const msg = await extractApiError(resp, '加载后台子任务失败')
          if (reqEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
            setError(msg)
          }
          return
        }
        const data = (await resp.json().catch(() => ({}))) as { jobs?: unknown }
        if (reqEpoch !== epochRef.current || expectedIdentity !== getAccessToken()) return
        const nextJobs = Array.isArray(data.jobs) ? (data.jobs as BackgroundSubagentJob[]) : []
        setJobs(nextJobs)
        setDetailMap((prev) => {
          let changed = false
          const next = { ...prev }
          for (const item of nextJobs) {
            if (item.job_id in next) {
              const existing = next[item.job_id]
              if ((item.updated_at || 0) >= (existing.updated_at || 0)) {
                next[item.job_id] = item
                changed = true
              }
            }
          }
          return changed ? next : prev
        })
        setHasLoaded(true)
        setError('')
        setNowSec(Date.now() / 1000)

        const currentExpanded = expandedJobIdRef.current
        if (currentExpanded) {
          const matched = nextJobs.find((item) => item.job_id === currentExpanded)
          const shouldRefreshDetail = Boolean(options?.refreshExpanded) || Boolean(matched && isSubagentActive(matched))
          if (matched && shouldRefreshDetail) {
            void fetchJobDetail(currentExpanded, { silent: true, reqEpoch })
          }
        }
      } catch (err) {
        if (reqEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
          setError(err instanceof Error ? err.message : '加载后台子任务失败')
        }
      } finally {
        if (!silent && reqEpoch === epochRef.current) {
          setLoading(false)
        }
      }
    },
    [activeBotId, fetchJobDetail],
  )

  useEffect(() => {
    if (!isOpen || !activeBotId) return
    void loadJobs({ silent: false })
  }, [isOpen, activeBotId, loadJobs])

  useEffect(() => {
    if (!isOpen || !activeBotId || !hasActiveJobs) return
    const timer = window.setInterval(() => {
      setNowSec(Date.now() / 1000)
      void loadJobs({ silent: true })
    }, POLL_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [isOpen, activeBotId, hasActiveJobs, loadJobs])

  const handleToggleExpand = (jobId: string) => {
    if (expandedJobId === jobId) {
      setExpandedJobId(null)
      return
    }
    setExpandedJobId(jobId)
    void fetchJobDetail(jobId, { silent: false })
  }

  const handleSteerSubmit = async (jobId: string) => {
    if (busyAction) return
    const validation = validateSteerMessage(steerDrafts[jobId] || '')
    if (!validation.ok) {
      showToast({
        type: 'warning',
        message: 'error' in validation ? validation.error : '请输入补充或纠偏指令',
      })
      return
    }
    const reqEpoch = epochRef.current
    const expectedIdentity = identityRef.current
    setSteeringJobId(jobId)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/subagents/${encodeURIComponent(jobId)}/steer`,
        {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message: validation.value }),
        },
      )
      if (!resp.ok) {
        const msg = await extractApiError(resp, '注入纠偏指令失败')
        if (reqEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
          showToast({ type: 'error', message: msg })
          await loadJobs({ silent: true, refreshExpanded: true })
        }
        return
      }
      if (reqEpoch !== epochRef.current || expectedIdentity !== getAccessToken()) return
      setSteerDrafts((prev) => ({ ...prev, [jobId]: '' }))
      showToast({ type: 'success', message: '已向后台子任务注入实时纠偏指令' })
      await loadJobs({ silent: true, refreshExpanded: true })
    } catch (err) {
      if (reqEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
        showToast({
          type: 'error',
          message: err instanceof Error ? err.message : '注入纠偏指令失败',
        })
      }
    } finally {
      setSteeringJobId((current) => (current === jobId ? null : current))
    }
  }

  const handleConfirmCancel = async () => {
    const target = pendingCancelJob
    if (!target || busyAction) return
    const reqEpoch = epochRef.current
    const expectedIdentity = identityRef.current
    setCancellingJobId(target.job_id)
    try {
      const resp = await fetch(
        `/api/agent/bots/${encodeURIComponent(activeBotId)}/subagents/${encodeURIComponent(target.job_id)}/cancel`,
        {
          method: 'POST',
          credentials: 'same-origin',
        },
      )
      if (!resp.ok) {
        const msg = await extractApiError(resp, '取消后台子任务失败')
        if (reqEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
          setPendingCancelJob(null)
          showToast({ type: 'error', message: msg })
          await loadJobs({ silent: true, refreshExpanded: true })
        }
        return
      }
      if (reqEpoch !== epochRef.current || expectedIdentity !== getAccessToken()) return
      setPendingCancelJob(null)
      showToast({ type: 'success', message: '已取消后台子任务' })
      await loadJobs({ silent: true, refreshExpanded: true })
    } catch (err) {
      if (reqEpoch === epochRef.current && expectedIdentity === getAccessToken()) {
        setPendingCancelJob(null)
        showToast({
          type: 'error',
          message: err instanceof Error ? err.message : '取消后台子任务失败',
        })
      }
    } finally {
      setCancellingJobId((current) => (current === target.job_id ? null : current))
    }
  }

  const handleCopyResult = async (jobId: string, text: string) => {
    const ok = await copyText(text)
    if (!ok) {
      showToast({ type: 'error', message: '复制结果失败' })
      return
    }
    setCopiedJobId(jobId)
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current)
    copyTimerRef.current = setTimeout(() => {
      setCopiedJobId((current) => (current === jobId ? null : current))
    }, 1800)
  }

  if (!isOpen) return null

  return createPortal(
    <>
      <div
        className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4 backdrop-blur-xs"
        onClick={(event) => {
          if (event.target === event.currentTarget && !busyAction && !pendingCancelJob) {
            onClose()
          }
        }}
      >
        <div
          role="dialog"
          aria-modal="true"
          aria-label="后台子任务"
          className="flex max-h-[84vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
        >
          <div className="flex items-center justify-between gap-3 border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
            <div className="min-w-0">
              <h3 className="flex items-center gap-2 text-sm font-semibold text-slate-900 dark:text-slate-100">
                <Cpu className="h-4 w-4 shrink-0 text-violet-600 dark:text-violet-400" />
                <span>后台子任务</span>
              </h3>
              <p className="mt-0.5 truncate text-[11px] text-slate-500 dark:text-slate-400">
                {activeBotName} · 追踪异步子智能体进度、实时注入纠偏指令或取消执行
              </p>
            </div>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busyAction}
              onClick={onClose}
              className="h-8 w-8 shrink-0 p-0 cursor-pointer"
              title="关闭 (Esc)"
              aria-label="关闭后台子任务弹窗"
            >
              <X className="h-4 w-4" />
            </Button>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-5 py-2.5 dark:border-slate-800">
            <div className="flex flex-wrap items-center gap-2.5">
              <select
                aria-label="筛选后台子任务状态"
                value={statusFilter}
                onChange={(event) => setStatusFilter(event.target.value as BackgroundSubagentFilter)}
                className="h-8 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-700 focus-visible:border-blue-500 focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
              >
                <option value="all">全部状态</option>
                <option value="active">进行中</option>
                <option value="queued">排队中</option>
                <option value="running">运行中</option>
                <option value="completed">已完成</option>
                <option value="failed">失败</option>
                <option value="cancelled">已取消</option>
                <option value="interrupted">已中断</option>
              </select>
              <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400 tabular-nums">
                <span>总计 {counts.total}</span>
                <span className="text-slate-300 dark:text-slate-700">·</span>
                <span className={counts.active > 0 ? 'font-medium text-blue-600 dark:text-blue-400' : ''}>
                  进行中 {counts.active}
                </span>
                {hasActiveJobs && (
                  <span className="inline-flex items-center gap-1 text-[10px] text-blue-600 dark:text-blue-400">
                    <span className="h-1.5 w-1.5 rounded-full bg-blue-500 animate-pulse" />
                    自动刷新中
                  </span>
                )}
              </div>
            </div>

            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={loading}
              onClick={() => void loadJobs({ silent: false, refreshExpanded: true })}
              className="h-8 px-2.5 text-xs cursor-pointer"
            >
              <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
              <span>刷新</span>
            </Button>
          </div>

          <div className="flex-1 overflow-y-auto px-5 py-4">
            {error && hasLoaded && (
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-200 bg-red-50/80 px-3 py-2 text-xs text-red-700 dark:border-red-900/70 dark:bg-red-950/30 dark:text-red-300">
                <span className="min-w-0 flex-1 break-words">{error}</span>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={loading}
                  onClick={() => void loadJobs({ silent: false, refreshExpanded: true })}
                  className="h-7 px-2.5 text-[11px] cursor-pointer"
                >
                  重试
                </Button>
              </div>
            )}

            {loading && !hasLoaded ? (
              <div className="flex items-center justify-center gap-2 py-14 text-xs text-slate-500 dark:text-slate-400">
                <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
                <span>正在加载后台子任务...</span>
              </div>
            ) : error && !hasLoaded ? (
              <div className="flex flex-col items-center justify-center gap-3 py-14 text-center">
                <AlertTriangle className="h-6 w-6 text-red-500" />
                <p className="max-w-md text-xs text-red-600 dark:text-red-400 break-words">{error}</p>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => void loadJobs({ silent: false })}
                  className="h-8 px-3 text-xs cursor-pointer"
                >
                  <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                  重试
                </Button>
              </div>
            ) : jobs.length === 0 ? (
              <div className="flex flex-col items-center justify-center gap-2 py-14 text-center">
                <Cpu className="h-7 w-7 text-slate-300 dark:text-slate-600" />
                <p className="text-xs font-medium text-slate-700 dark:text-slate-300">暂无后台子任务</p>
                <p className="max-w-sm text-[11px] leading-relaxed text-slate-500 dark:text-slate-400">
                  当当前智能体派发异步子智能体执行长耗时协同任务时，可在这里实时查看进度、注入纠偏指令或取消任务。
                </p>
              </div>
            ) : filteredJobs.length === 0 ? (
              <div className="flex flex-col items-center justify-center gap-2.5 py-12 text-center">
                <p className="text-xs text-slate-500 dark:text-slate-400">当前筛选条件下没有匹配的后台子任务。</p>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setStatusFilter('all')}
                  className="h-7 px-3 text-[11px] cursor-pointer"
                >
                  查看全部状态
                </Button>
              </div>
            ) : (
              <div className="divide-y divide-slate-200 overflow-hidden rounded-xl border border-slate-200 bg-white dark:divide-slate-800 dark:border-slate-800 dark:bg-slate-900/60">
                {filteredJobs.map((summaryJob) => {
                  const job = detailMap[summaryJob.job_id] ?? summaryJob
                  const meta = getSubagentStatusMeta(job.status, job.child_status)
                  const isExpanded = expandedJobId === job.job_id
                  const title = getSubagentDisplayTitle(job)
                  const durationLabel = formatSubagentDuration(job, nowSec)
                  const tokenLabel = formatSubagentTokens(job.token_usage)
                  const draft = steerDrafts[job.job_id] ?? ''
                  const isSteeringThis = steeringJobId === job.job_id
                  const isCancellingThis = cancellingJobId === job.job_id
                  const artifacts = Array.isArray(job.artifacts) ? job.artifacts : []

                  return (
                    <div key={job.job_id} className="bg-white dark:bg-slate-900/40">
                      <button
                        type="button"
                        aria-expanded={isExpanded}
                        onClick={() => handleToggleExpand(job.job_id)}
                        className="flex w-full items-start gap-2.5 px-4 py-3 text-left transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/40 cursor-pointer"
                      >
                        <span className="mt-0.5 text-slate-400 shrink-0">
                          {isExpanded ? (
                            <ChevronDown className="h-4 w-4" />
                          ) : (
                            <ChevronRight className="h-4 w-4" />
                          )}
                        </span>

                        <div className="min-w-0 flex-1 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="truncate text-xs font-semibold text-slate-900 dark:text-slate-100">
                              {title}
                            </span>
                            <span
                              className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium ${TONE_BADGE_CLASSES[meta.tone]}`}
                            >
                              {meta.isActive && !meta.isWaitingApproval && job.status.trim().toLowerCase() === 'running' && (
                                <Loader2 className="h-2.5 w-2.5 animate-spin" />
                              )}
                              <span>{meta.label}</span>
                            </span>
                            {job.is_ephemeral && (
                              <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                                临时子代理
                              </span>
                            )}
                          </div>

                          <p className="line-clamp-2 text-[11px] leading-relaxed text-slate-600 dark:text-slate-300">
                            {job.task || '（无任务描述）'}
                          </p>

                          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-slate-400 tabular-nums">
                            <span className="font-mono">{job.job_id}</span>
                            <span>耗时 {durationLabel}</span>
                            <span>创建于 {formatEpoch(job.created_at)}</span>
                            {job.worker_id && (
                              <span className="truncate font-mono">节点 {job.worker_id}</span>
                            )}
                          </div>
                        </div>
                      </button>

                      {isExpanded && (
                        <div className="space-y-3 border-t border-slate-100 bg-slate-50/70 px-4 py-3.5 text-xs dark:border-slate-800 dark:bg-slate-950/50">
                          {loadingDetailId === job.job_id && (
                            <div className="flex items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400">
                              <Loader2 className="h-3 w-3 animate-spin" />
                              <span>正在同步最新任务详情...</span>
                            </div>
                          )}

                          <div className="space-y-1">
                            <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                              完整任务指令
                            </div>
                            <pre className="max-h-36 overflow-y-auto whitespace-pre-wrap break-words rounded-lg bg-white p-2.5 font-sans text-[11px] leading-relaxed text-slate-700 dark:bg-slate-900 dark:text-slate-200">
                              {job.task || '（无任务描述）'}
                            </pre>
                          </div>

                          <dl className="grid grid-cols-1 gap-x-4 gap-y-1.5 text-[11px] sm:grid-cols-2">
                            <div className="flex items-baseline gap-2 min-w-0">
                              <dt className="shrink-0 text-slate-400">任务 ID</dt>
                              <dd className="truncate font-mono text-slate-700 dark:text-slate-200 tabular-nums">
                                {job.job_id}
                              </dd>
                            </div>
                            <div className="flex items-baseline gap-2 min-w-0">
                              <dt className="shrink-0 text-slate-400">目标智能体</dt>
                              <dd className="truncate font-mono text-slate-700 dark:text-slate-200">
                                {job.target_bot_id || '—'}
                              </dd>
                            </div>
                            <div className="flex items-baseline gap-2 min-w-0">
                              <dt className="shrink-0 text-slate-400">角色 / 类型</dt>
                              <dd className="truncate text-slate-700 dark:text-slate-200">
                                {job.role_name || '默认角色'}
                                {job.is_ephemeral ? ' · 临时子代理' : ''}
                              </dd>
                            </div>
                            {job.worker_id && (
                              <div className="flex items-baseline gap-2 min-w-0">
                                <dt className="shrink-0 text-slate-400">执行节点</dt>
                                <dd className="truncate font-mono text-slate-700 dark:text-slate-200">
                                  {job.worker_id}
                                </dd>
                              </div>
                            )}
                            <div className="flex items-baseline gap-2">
                              <dt className="shrink-0 text-slate-400">创建时间</dt>
                              <dd className="text-slate-700 dark:text-slate-200 tabular-nums">
                                {formatEpoch(job.created_at)}
                              </dd>
                            </div>
                            <div className="flex items-baseline gap-2">
                              <dt className="shrink-0 text-slate-400">开始时间</dt>
                              <dd className="text-slate-700 dark:text-slate-200 tabular-nums">
                                {formatEpoch(job.started_at)}
                              </dd>
                            </div>
                            <div className="flex items-baseline gap-2">
                              <dt className="shrink-0 text-slate-400">完成时间</dt>
                              <dd className="text-slate-700 dark:text-slate-200 tabular-nums">
                                {formatEpoch(job.finished_at)}
                              </dd>
                            </div>
                            <div className="flex items-baseline gap-2">
                              <dt className="shrink-0 text-slate-400">耗时</dt>
                              <dd className="text-slate-700 dark:text-slate-200 tabular-nums">
                                {durationLabel}
                              </dd>
                            </div>
                            {job.heartbeat_at > 0 && (
                              <div className="flex items-baseline gap-2">
                                <dt className="shrink-0 text-slate-400">最近心跳</dt>
                                <dd className="text-slate-700 dark:text-slate-200 tabular-nums">
                                  {formatEpoch(job.heartbeat_at)}
                                </dd>
                              </div>
                            )}
                            {tokenLabel && (
                              <div className="flex items-baseline gap-2">
                                <dt className="shrink-0 text-slate-400">Token 消耗</dt>
                                <dd className="text-slate-700 dark:text-slate-200 tabular-nums">
                                  {tokenLabel}
                                </dd>
                              </div>
                            )}
                          </dl>

                          {meta.isWaitingApproval && (
                            <div className="flex items-start gap-2 rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
                              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                              <span>该子任务正在等待高危操作审批，请返回主对话或审批门禁处理后继续执行。</span>
                            </div>
                          )}

                          {canSteerSubagent(job) && (
                            <div className="space-y-2 border-t border-slate-200/80 pt-3 dark:border-slate-800">
                              <label
                                htmlFor={`subagent-steer-${job.job_id}`}
                                className="block text-[10px] font-semibold uppercase tracking-wider text-slate-400"
                              >
                                实时纠偏 / 补充指令
                              </label>
                              <textarea
                                id={`subagent-steer-${job.job_id}`}
                                rows={2}
                                value={draft}
                                disabled={isSteeringThis || isCancellingThis}
                                maxLength={4000}
                                onChange={(event) => {
                                  const nextValue = event.target.value
                                  setSteerDrafts((prev) => ({ ...prev, [job.job_id]: nextValue }))
                                }}
                                onKeyDown={(event) => {
                                  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
                                    event.preventDefault()
                                    void handleSteerSubmit(job.job_id)
                                  }
                                }}
                                placeholder="输入补充说明或调整方向（Ctrl/Cmd + Enter 发送）"
                                className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none disabled:opacity-60 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
                              />
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <span className="text-[10px] text-slate-400 tabular-nums">
                                  {draft.length} / 4000
                                </span>
                                <div className="flex flex-wrap items-center gap-2">
                                  {canCancelSubagent(job) && (
                                    <Button
                                      type="button"
                                      size="sm"
                                      variant="outline"
                                      disabled={busyAction}
                                      onClick={() => setPendingCancelJob(job)}
                                      className="h-8 px-2.5 text-xs text-red-600 border-red-200 hover:bg-red-50 hover:text-red-700 dark:border-red-900/70 dark:text-red-400 dark:hover:bg-red-950/40 cursor-pointer"
                                    >
                                      <StopCircle className="mr-1.5 h-3.5 w-3.5" />
                                      <span>取消任务</span>
                                    </Button>
                                  )}
                                  <Button
                                    type="button"
                                    size="sm"
                                    disabled={busyAction}
                                    onClick={() => void handleSteerSubmit(job.job_id)}
                                    className="h-8 bg-blue-600 px-3 text-xs text-white hover:bg-blue-500 cursor-pointer"
                                  >
                                    {isSteeringThis ? (
                                      <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                                    ) : (
                                      <Send className="mr-1.5 h-3.5 w-3.5" />
                                    )}
                                    <span>发送纠偏</span>
                                  </Button>
                                </div>
                              </div>
                            </div>
                          )}

                          {job.error_message && (
                            <div className="space-y-1">
                              <div className="text-[10px] font-semibold uppercase tracking-wider text-red-500 dark:text-red-400">
                                异常 / 中断信息
                              </div>
                              <pre className="max-h-36 overflow-y-auto whitespace-pre-wrap break-words rounded-lg bg-red-50 p-2.5 font-mono text-[11px] leading-relaxed text-red-700 dark:bg-red-950/40 dark:text-red-300">
                                {job.error_message}
                              </pre>
                            </div>
                          )}

                          {job.result_text && (
                            <div className="space-y-1">
                              <div className="flex items-center justify-between gap-2">
                                <span className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                                  执行结果
                                </span>
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="ghost"
                                  onClick={() => void handleCopyResult(job.job_id, job.result_text)}
                                  className="h-6 px-2 text-[10px] text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-100 cursor-pointer"
                                >
                                  {copiedJobId === job.job_id ? (
                                    <>
                                      <Check className="mr-1 h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                                      <span>已复制</span>
                                    </>
                                  ) : (
                                    <>
                                      <Copy className="mr-1 h-3 w-3" />
                                      <span>复制结果</span>
                                    </>
                                  )}
                                </Button>
                              </div>
                              <pre className="max-h-60 overflow-y-auto whitespace-pre-wrap break-words rounded-lg bg-white p-2.5 font-sans text-[11px] leading-relaxed text-slate-700 dark:bg-slate-900 dark:text-slate-200">
                                {job.result_text}
                              </pre>
                            </div>
                          )}

                          {job.parsed_output !== null && job.parsed_output !== undefined && (
                            <details className="group">
                              <summary className="cursor-pointer select-none text-[11px] font-medium text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200">
                                结构化输出 JSON
                              </summary>
                              <pre className="mt-1.5 max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-white p-2.5 font-mono text-[10px] leading-relaxed text-slate-700 dark:bg-slate-900 dark:text-slate-300">
                                {formatParsedOutput(job.parsed_output)}
                              </pre>
                            </details>
                          )}

                          {artifacts.length > 0 && (
                            <div className="space-y-1">
                              <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-400 tabular-nums">
                                产出摘要 ({artifacts.length})
                              </div>
                              <ul className="space-y-1 rounded-lg bg-white p-2.5 text-[11px] text-slate-700 dark:bg-slate-900 dark:text-slate-200">
                                {artifacts.map((artifact, index) => (
                                  <li key={`${job.job_id}-artifact-${index}`} className="truncate font-mono text-[10px]">
                                    {formatArtifactSummary(artifact, index)}
                                  </li>
                                ))}
                              </ul>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        </div>
      </div>

      {pendingCancelJob && (
        <ConfirmationDialog
          title="取消后台子任务？"
          description={`确定终止子任务「${getSubagentDisplayTitle(pendingCancelJob)}」（${pendingCancelJob.job_id}）吗？取消后该任务将不再继续执行。`}
          confirmLabel="确认取消任务"
          destructive
          busy={cancellingJobId === pendingCancelJob.job_id}
          onCancel={() => {
            if (!cancellingJobId) setPendingCancelJob(null)
          }}
          onConfirm={() => void handleConfirmCancel()}
        />
      )}
    </>,
    document.body,
  )
}
