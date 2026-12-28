export type BackgroundSubagentStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'interrupted'

export type BackgroundSubagentFilter = 'all' | 'active' | BackgroundSubagentStatus

export interface BackgroundSubagentJob {
  job_id: string
  parent_bot_id: string
  parent_run_id: string
  target_bot_id: string
  role_name: string
  is_ephemeral: boolean
  task: string
  status: string
  child_status: string
  delegation_id: string
  result_text: string
  parsed_output: unknown
  artifacts: unknown[]
  token_usage: Record<string, unknown>
  error_message: string
  worker_id: string
  heartbeat_at: number
  created_at: number
  started_at: number
  finished_at: number
  updated_at: number
}

export type SubagentStatusTone = 'blue' | 'amber' | 'emerald' | 'red' | 'slate'

export interface SubagentStatusMeta {
  label: string
  tone: SubagentStatusTone
  isActive: boolean
  isWaitingApproval: boolean
}

export interface SubagentStatusCounts {
  total: number
  active: number
  queued: number
  running: number
  waitingApproval: number
  completed: number
  failed: number
  cancelled: number
  interrupted: number
}

export type SteerValidationResult =
  | { ok: true; value: string }
  | { ok: false; error: string }

function normalizeStatus(raw: string | undefined | null): string {
  return String(raw ?? '').trim().toLowerCase()
}

export function isSubagentActive(job: Pick<BackgroundSubagentJob, 'status'>): boolean {
  const status = normalizeStatus(job.status)
  return status === 'queued' || status === 'running'
}

export function canSteerSubagent(job: Pick<BackgroundSubagentJob, 'status'>): boolean {
  return isSubagentActive(job)
}

export function canCancelSubagent(job: Pick<BackgroundSubagentJob, 'status'>): boolean {
  return isSubagentActive(job)
}

export function getSubagentStatusMeta(status: string, childStatus?: string): SubagentStatusMeta {
  const normalized = normalizeStatus(status)
  const normalizedChild = normalizeStatus(childStatus)
  if (normalized === 'running' && normalizedChild === 'waiting_approval') {
    return { label: '等待审批', tone: 'amber', isActive: true, isWaitingApproval: true }
  }
  if (normalized === 'running') {
    return { label: '运行中', tone: 'blue', isActive: true, isWaitingApproval: false }
  }
  if (normalized === 'queued') {
    return { label: '排队中', tone: 'amber', isActive: true, isWaitingApproval: false }
  }
  if (normalized === 'completed') {
    return { label: '已完成', tone: 'emerald', isActive: false, isWaitingApproval: false }
  }
  if (normalized === 'failed') {
    return { label: '失败', tone: 'red', isActive: false, isWaitingApproval: false }
  }
  if (normalized === 'interrupted') {
    return { label: '已中断', tone: 'red', isActive: false, isWaitingApproval: false }
  }
  if (normalized === 'cancelled') {
    return { label: '已取消', tone: 'slate', isActive: false, isWaitingApproval: false }
  }
  const rawLabel = String(status ?? '').trim()
  return { label: rawLabel || '未知', tone: 'slate', isActive: false, isWaitingApproval: false }
}

export function filterSubagentJobs(
  jobs: BackgroundSubagentJob[],
  filter: BackgroundSubagentFilter,
): BackgroundSubagentJob[] {
  if (filter === 'all') return jobs
  if (filter === 'active') return jobs.filter(isSubagentActive)
  return jobs.filter((job) => normalizeStatus(job.status) === filter)
}

export function summarizeSubagentCounts(jobs: BackgroundSubagentJob[]): SubagentStatusCounts {
  const counts: SubagentStatusCounts = {
    total: jobs.length,
    active: 0,
    queued: 0,
    running: 0,
    waitingApproval: 0,
    completed: 0,
    failed: 0,
    cancelled: 0,
    interrupted: 0,
  }
  for (const job of jobs) {
    const status = normalizeStatus(job.status)
    const childStatus = normalizeStatus(job.child_status)
    if (status === 'queued') {
      counts.queued += 1
      counts.active += 1
    } else if (status === 'running') {
      counts.running += 1
      counts.active += 1
      if (childStatus === 'waiting_approval') {
        counts.waitingApproval += 1
      }
    } else if (status === 'completed') {
      counts.completed += 1
    } else if (status === 'failed') {
      counts.failed += 1
    } else if (status === 'cancelled') {
      counts.cancelled += 1
    } else if (status === 'interrupted') {
      counts.interrupted += 1
    }
  }
  return counts
}

export function getSubagentDisplayTitle(
  job: Pick<BackgroundSubagentJob, 'role_name' | 'target_bot_id' | 'job_id'>,
): string {
  const role = String(job.role_name ?? '').trim()
  if (role) return role
  const target = String(job.target_bot_id ?? '').trim()
  if (target) return target
  return String(job.job_id ?? '').trim()
}

export function formatSubagentDuration(
  job: Pick<BackgroundSubagentJob, 'status' | 'created_at' | 'started_at' | 'finished_at'>,
  nowSec?: number,
): string {
  const start = job.started_at > 0 ? job.started_at : job.created_at
  if (!Number.isFinite(start) || start <= 0) return '—'
  const end = job.finished_at > 0
    ? job.finished_at
    : isSubagentActive(job)
      ? (nowSec ?? Date.now() / 1000)
      : 0
  if (!Number.isFinite(end) || end <= 0 || end < start) return '—'
  const elapsed = end - start
  if (elapsed < 1) return '<1s'
  if (elapsed < 60) return `${Math.round(elapsed)}s`
  if (elapsed < 3600) {
    const totalSeconds = Math.floor(elapsed)
    const minutes = Math.floor(totalSeconds / 60)
    const seconds = totalSeconds % 60
    return `${minutes}m ${String(seconds).padStart(2, '0')}s`
  }
  const totalMinutes = Math.floor(elapsed / 60)
  const hours = Math.floor(totalMinutes / 60)
  const minutes = totalMinutes % 60
  return `${hours}h ${String(minutes).padStart(2, '0')}m`
}

function readPositiveTokenCount(value: unknown): number {
  const num = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(num) || num <= 0) return 0
  return Math.round(num)
}

export function formatSubagentTokens(
  tokenUsage: Record<string, unknown> | null | undefined,
): string | null {
  if (!tokenUsage || typeof tokenUsage !== 'object') return null
  const prompt = readPositiveTokenCount(tokenUsage.prompt_tokens) || readPositiveTokenCount(tokenUsage.input_tokens)
  const completion = readPositiveTokenCount(tokenUsage.completion_tokens) || readPositiveTokenCount(tokenUsage.output_tokens)
  const rawTotal = readPositiveTokenCount(tokenUsage.total_tokens)
  const total = rawTotal > 0 ? rawTotal : prompt + completion
  if (total <= 0) return null
  const totalLabel = `${total.toLocaleString('en-US')} tokens`
  if (prompt > 0 && completion > 0) {
    return `${totalLabel} (输入 ${prompt.toLocaleString('en-US')} / 输出 ${completion.toLocaleString('en-US')})`
  }
  return totalLabel
}

export function validateSteerMessage(raw: string): SteerValidationResult {
  const trimmed = String(raw ?? '').trim()
  if (!trimmed) {
    return { ok: false, error: '请输入补充或纠偏指令' }
  }
  if (trimmed.length > 4000) {
    return { ok: false, error: '纠偏指令长度不能超过 4000 字符' }
  }
  return { ok: true, value: trimmed }
}
