export const DEFAULT_PROGRESS_NOTIFY_SECONDS = 25
export const MAX_PROGRESS_NOTIFY_SECONDS = 600

export type ImEventStatusTone = 'emerald' | 'amber' | 'blue' | 'rose' | 'slate'

export function normalizeProgressNotifySeconds(raw: string | number | null | undefined): number {
  if (raw === null || raw === undefined || raw === '') {
    return DEFAULT_PROGRESS_NOTIFY_SECONDS
  }
  const num = Number(raw)
  if (!Number.isFinite(num)) {
    return DEFAULT_PROGRESS_NOTIFY_SECONDS
  }
  return Math.max(0, Math.min(MAX_PROGRESS_NOTIFY_SECONDS, Math.round(num)))
}

export function formatProgressNotifyBadge(seconds: number | null | undefined): string {
  const val = normalizeProgressNotifySeconds(seconds)
  if (val === 0) return '关闭播报'
  return `进度播报 ${val}s`
}

export function formatImEventStatus(status: string | null | undefined): {
  label: string
  tone: ImEventStatusTone
} {
  const norm = String(status || '').trim().toLowerCase()
  switch (norm) {
    case 'completed':
      return { label: '已完成', tone: 'emerald' }
    case 'waiting_approval':
      return { label: '等待审批', tone: 'amber' }
    case 'waiting_input':
      return { label: '等待输入', tone: 'blue' }
    case 'failed':
      return { label: '失败', tone: 'rose' }
    case 'rejected':
      return { label: '已拒绝', tone: 'amber' }
    case 'skipped':
      return { label: '已跳过', tone: 'slate' }
    case 'accepted':
      return { label: '处理中', tone: 'blue' }
    default:
      return { label: norm || '未知', tone: 'slate' }
  }
}
