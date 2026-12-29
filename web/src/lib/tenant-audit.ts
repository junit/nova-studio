export interface TenantAuditEvent {
  event_id: string
  issuer: string
  tenant_id: string
  actor_subject: string
  action: string
  resource_type: string
  resource_id: string | null
  outcome: string
  metadata: Record<string, unknown>
  created_at: number
  created_at_iso: string
}

export interface TenantAuditFacets {
  actions: string[]
  resource_types: string[]
  outcomes: string[]
}

export interface TenantAuditQueryParams {
  days?: number | null
  search?: string
  outcome?: string
  resource_type?: string
  action?: string
  action_prefix?: string
  actor_subject?: string
  limit?: number
  offset?: number
}

export interface TenantAuditQueryResponse {
  success: boolean
  events: TenantAuditEvent[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  facets: TenantAuditFacets
}

export type AuditBadgeTone = 'blue' | 'emerald' | 'amber' | 'violet' | 'rose' | 'slate'

export function buildAuditQueryString(
  params: TenantAuditQueryParams,
  extra?: { format?: 'csv' | 'jsonl'; limit?: number },
): string {
  const qs = new URLSearchParams()
  const add = (key: string, value: string | number | null | undefined) => {
    if (value === undefined || value === null) return
    const text = String(value).trim()
    if (!text) return
    qs.set(key, text)
  }

  if (extra?.format) {
    qs.set('format', extra.format)
  }
  if (typeof params.days === 'number' && Number.isFinite(params.days) && params.days > 0) {
    qs.set('days', String(Math.floor(params.days)))
  }
  add('search', params.search)
  add('outcome', params.outcome)
  add('resource_type', params.resource_type)
  add('action', params.action)
  add('action_prefix', params.action_prefix)
  add('actor_subject', params.actor_subject)

  const limit = extra?.limit ?? params.limit
  if (typeof limit === 'number' && Number.isFinite(limit) && limit > 0) {
    qs.set('limit', String(Math.floor(limit)))
  }
  if (extra?.format === undefined && typeof params.offset === 'number' && Number.isFinite(params.offset) && params.offset >= 0) {
    qs.set('offset', String(Math.floor(params.offset)))
  }

  return qs.toString()
}

export function formatAuditActionCategory(action: string): { label: string; tone: AuditBadgeTone } {
  const clean = String(action || '').trim().toLowerCase()
  if (clean.startsWith('auth.')) return { label: '权限治理', tone: 'blue' }
  if (clean.startsWith('mcp.') || clean.startsWith('extension.') || clean.startsWith('mcp_server.')) {
    return { label: 'MCP / 扩展', tone: 'violet' }
  }
  if (clean.startsWith('sandbox.') || clean.startsWith('agent.sandbox')) {
    return { label: '沙箱终端', tone: 'amber' }
  }
  if (clean.startsWith('agent.') || clean.startsWith('bot.')) {
    return { label: '智能体', tone: 'emerald' }
  }
  if (clean.startsWith('protocol.') || clean.startsWith('workbench.') || clean.startsWith('openapi.')) {
    return { label: '接口协议', tone: 'blue' }
  }
  return { label: '平台配置', tone: 'slate' }
}

export function formatAuditOutcomeBadge(outcome: string): { label: string; tone: AuditBadgeTone } {
  const upper = String(outcome || '').trim().toUpperCase()
  if (upper === 'SUCCESS' || upper === 'OK' || upper === 'ALLOWED') {
    return { label: upper, tone: 'emerald' }
  }
  if (upper === 'DENIED' || upper === 'BLOCKED' || upper === 'FORBIDDEN' || upper === 'REJECTED') {
    return { label: upper, tone: 'amber' }
  }
  if (upper === 'FAILED' || upper === 'ERROR') {
    return { label: upper, tone: 'rose' }
  }
  return { label: upper || 'UNKNOWN', tone: 'slate' }
}

export function formatAuditTimestamp(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return '—'
  const date = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

export function summarizeAuditMetadata(metadata: Record<string, unknown> | null | undefined): string {
  if (!metadata || typeof metadata !== 'object') return '—'
  const entries = Object.entries(metadata)
  if (entries.length === 0) return '—'
  const parts: string[] = []
  for (const [k, v] of entries.slice(0, 3)) {
    let formatted: string
    if (v === null || v === undefined) {
      formatted = 'null'
    } else if (typeof v === 'object') {
      formatted = Array.isArray(v) ? `[${v.length}]` : '{...}'
    } else {
      const s = String(v)
      formatted = s.length > 28 ? `${s.slice(0, 28)}…` : s
    }
    parts.push(`${k}=${formatted}`)
  }
  if (entries.length > 3) {
    parts.push(`+${entries.length - 3}`)
  }
  return parts.join(' · ')
}
