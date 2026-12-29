import { useCallback, useEffect, useState } from 'react'
import {
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  Download,
  Loader2,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  buildAuditQueryString,
  formatAuditActionCategory,
  formatAuditOutcomeBadge,
  formatAuditTimestamp,
  summarizeAuditMetadata,
  type AuditBadgeTone,
  type TenantAuditEvent,
  type TenantAuditFacets,
  type TenantAuditQueryResponse,
} from '@/lib/tenant-audit'

const PAGE_SIZE = 20

const TIME_RANGE_OPTIONS: Array<{ label: string; days: number | null }> = [
  { label: '1天', days: 1 },
  { label: '7天', days: 7 },
  { label: '30天', days: 30 },
  { label: '全部', days: null },
]

function toneBadgeClass(tone: AuditBadgeTone): string {
  switch (tone) {
    case 'blue':
      return 'border-blue-200 bg-blue-50 text-blue-700 dark:border-blue-900/60 dark:bg-blue-950/50 dark:text-blue-300'
    case 'emerald':
      return 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/50 dark:text-emerald-300'
    case 'amber':
      return 'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-900/60 dark:bg-amber-950/50 dark:text-amber-300'
    case 'violet':
      return 'border-violet-200 bg-violet-50 text-violet-700 dark:border-violet-900/60 dark:bg-violet-950/50 dark:text-violet-300'
    case 'rose':
      return 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300'
    default:
      return 'border-slate-200 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300'
  }
}

function parseDownloadFilename(contentDisposition: string | null, fallback: string): string {
  if (!contentDisposition) return fallback
  const match = contentDisposition.match(/filename="?([^";]+)"?/i)
  return match && match[1] ? match[1] : fallback
}

export function TenantAuditLogCard() {
  const [days, setDays] = useState<number | null>(7)
  const [searchInput, setSearchInput] = useState('')
  const [search, setSearch] = useState('')
  const [outcome, setOutcome] = useState('')
  const [resourceType, setResourceType] = useState('')
  const [offset, setOffset] = useState(0)

  const [events, setEvents] = useState<TenantAuditEvent[]>([])
  const [total, setTotal] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [facets, setFacets] = useState<TenantAuditFacets>({
    actions: [],
    resource_types: [],
    outcomes: [],
  })
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [exporting, setExporting] = useState<'csv' | 'jsonl' | null>(null)
  const [forbidden, setForbidden] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const loadEvents = useCallback(async () => {
    setLoading(true)
    setError('')
    setForbidden(false)
    try {
      const qs = buildAuditQueryString({
        days,
        search,
        outcome,
        resource_type: resourceType,
        limit: PAGE_SIZE,
        offset,
      })
      const res = await fetch(`/api/auth/audit-events?${qs}`, {
        credentials: 'same-origin',
      })
      if (res.status === 403) {
        setForbidden(true)
        setEvents([])
        setTotal(0)
        return
      }
      if (!res.ok) {
        const body = await res.json().catch(() => ({}))
        throw new Error(String(body?.detail || `加载审计日志失败 (HTTP ${res.status})`))
      }
      const data = (await res.json()) as TenantAuditQueryResponse
      setEvents(Array.isArray(data.events) ? data.events : [])
      setTotal(Number(data.total) || 0)
      setHasMore(Boolean(data.has_more))
      if (data.facets) {
        setFacets({
          actions: Array.isArray(data.facets.actions) ? data.facets.actions : [],
          resource_types: Array.isArray(data.facets.resource_types) ? data.facets.resource_types : [],
          outcomes: Array.isArray(data.facets.outcomes) ? data.facets.outcomes : [],
        })
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载审计日志失败')
    } finally {
      setLoading(false)
    }
  }, [days, search, outcome, resourceType, offset])

  useEffect(() => {
    void loadEvents()
  }, [loadEvents])

  async function handleExport(format: 'csv' | 'jsonl') {
    if (exporting) return
    setExporting(format)
    setError('')
    setNotice('')
    try {
      const qs = buildAuditQueryString(
        {
          days,
          search,
          outcome,
          resource_type: resourceType,
        },
        { format, limit: 2000 },
      )
      const res = await fetch(`/api/auth/audit-events/export?${qs}`, {
        credentials: 'same-origin',
      })
      if (res.status === 403) {
        setForbidden(true)
        return
      }
      if (!res.ok) {
        const body = await res.json().catch(() => ({}))
        throw new Error(String(body?.detail || `导出审计日志失败 (HTTP ${res.status})`))
      }
      const blob = await res.blob()
      const exportedCount = res.headers.get('X-Audit-Export-Count') || ''
      const fallbackName = `nova-audit.${format}`
      const filename = parseDownloadFilename(res.headers.get('Content-Disposition'), fallbackName)
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      link.click()
      link.remove()
      URL.revokeObjectURL(url)
      setNotice(
        exportedCount
          ? `已导出 ${exportedCount} 条 ${format.toUpperCase()} 审计记录`
          : `已导出 ${format.toUpperCase()} 审计记录`,
      )
      void loadEvents()
    } catch (err) {
      setError(err instanceof Error ? err.message : '导出审计日志失败')
    } finally {
      setExporting(null)
    }
  }

  function applySearch() {
    setOffset(0)
    setSearch(searchInput.trim())
  }

  function resetFilters() {
    setDays(7)
    setSearchInput('')
    setSearch('')
    setOutcome('')
    setResourceType('')
    setOffset(0)
    setExpandedId(null)
  }

  const startIdx = total === 0 ? 0 : offset + 1
  const endIdx = Math.min(total, offset + events.length)

  return (
    <section
      aria-label="租户审计日志"
      className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs dark:border-slate-800 dark:bg-slate-950/60"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <ShieldCheck className="h-4 w-4 shrink-0 text-blue-600 dark:text-blue-400" />
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">租户审计日志</h3>
            <Badge
              variant="outline"
              className="border-slate-200 font-mono text-[10px] text-slate-600 dark:border-slate-700 dark:text-slate-300"
            >
              共 {total} 条
            </Badge>
          </div>
          <p className="text-xs text-slate-500 dark:text-slate-400">
            按当前租户严格隔离的只追加安全与配置操作流水，支持筛选与防公式注入导出。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={loading}
            onClick={() => void loadEvents()}
            className="h-7 px-2.5 text-xs cursor-pointer"
          >
            {loading ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <RefreshCw className="mr-1 h-3.5 w-3.5" />
            )}
            刷新
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={exporting !== null || forbidden}
            onClick={() => void handleExport('jsonl')}
            className="h-7 px-2.5 text-xs cursor-pointer"
          >
            {exporting === 'jsonl' ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="mr-1 h-3.5 w-3.5" />
            )}
            导出 JSONL
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={exporting !== null || forbidden}
            onClick={() => void handleExport('csv')}
            className="h-7 px-2.5 text-xs cursor-pointer"
          >
            {exporting === 'csv' ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="mr-1 h-3.5 w-3.5" />
            )}
            导出 CSV
          </Button>
        </div>
      </div>

      {forbidden ? (
        <div className="mt-4 flex items-center gap-2 rounded-lg border border-amber-200 bg-amber-50/70 px-3 py-2.5 text-xs text-amber-800 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-300">
          <ShieldAlert className="h-4 w-4 shrink-0" />
          <span>仅管理员可查看和导出当前租户的审计日志。</span>
        </div>
      ) : (
        <div className="mt-4 space-y-3">
          {/* Filters */}
          <div className="flex flex-col gap-2 rounded-lg border border-slate-200/80 bg-slate-50/70 p-2.5 dark:border-slate-800 dark:bg-slate-900/40">
            <div className="flex flex-wrap items-center gap-2">
              <div className="inline-flex rounded-lg border border-slate-200 bg-white p-0.5 dark:border-slate-700 dark:bg-slate-950">
                {TIME_RANGE_OPTIONS.map((opt) => {
                  const active = days === opt.days
                  return (
                    <button
                      key={opt.label}
                      type="button"
                      onClick={() => {
                        setDays(opt.days)
                        setOffset(0)
                      }}
                      className={`rounded-md px-2 py-1 text-[11px] font-medium cursor-pointer transition-colors ${
                        active
                          ? 'bg-blue-600 text-white'
                          : 'text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800'
                      }`}
                    >
                      {opt.label}
                    </button>
                  )
                })}
              </div>

              <div className="relative min-w-[180px] flex-1">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                <input
                  type="text"
                  value={searchInput}
                  onChange={(e) => setSearchInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') applySearch()
                  }}
                  placeholder="搜索动作、操作人、资源 ID 或摘要…"
                  aria-label="搜索审计日志"
                  className="h-7 w-full rounded-md border border-slate-200 bg-white pl-8 pr-2.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <select
                value={outcome}
                aria-label="按结果筛选审计日志"
                onChange={(e) => {
                  setOutcome(e.target.value)
                  setOffset(0)
                }}
                className="h-7 rounded-md border border-slate-200 bg-white px-2 text-xs text-slate-800 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
              >
                <option value="">全部结果</option>
                <option value="SUCCESS">SUCCESS</option>
                <option value="DENIED">DENIED</option>
                <option value="FAILED">FAILED</option>
                {facets.outcomes
                  .filter((val) => !['SUCCESS', 'DENIED', 'FAILED'].includes(val.toUpperCase()))
                  .map((val) => (
                    <option key={val} value={val}>
                      {val}
                    </option>
                  ))}
              </select>

              <select
                value={resourceType}
                aria-label="按资源类型筛选审计日志"
                onChange={(e) => {
                  setResourceType(e.target.value)
                  setOffset(0)
                }}
                className="h-7 max-w-full rounded-md border border-slate-200 bg-white px-2 text-xs text-slate-800 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
              >
                <option value="">全部资源类型</option>
                {facets.resource_types.map((rt) => (
                  <option key={rt} value={rt}>
                    {rt}
                  </option>
                ))}
              </select>

              <div className="ml-auto flex items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  onClick={applySearch}
                  className="h-7 px-2.5 text-xs cursor-pointer"
                >
                  筛选
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={resetFilters}
                  className="h-7 px-2 text-xs cursor-pointer"
                >
                  重置
                </Button>
              </div>
            </div>
          </div>

          {error && (
            <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">
              {error}
            </p>
          )}
          {notice && (
            <p role="status" className="text-xs text-emerald-700 dark:text-emerald-400">
              {notice}
            </p>
          )}

          {/* Event list */}
          {loading && events.length === 0 ? (
            <div className="flex items-center justify-center gap-2 rounded-lg border border-dashed border-slate-200 py-8 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              <Loader2 className="h-4 w-4 animate-spin" />
              <span>正在加载审计事件…</span>
            </div>
          ) : events.length === 0 ? (
            <div className="rounded-lg border border-dashed border-slate-200 py-8 text-center text-xs text-slate-400 dark:border-slate-800">
              当前筛选条件下暂无审计事件
            </div>
          ) : (
            <div className="divide-y divide-slate-200/80 overflow-hidden rounded-lg border border-slate-200 dark:divide-slate-800 dark:border-slate-800">
              {events.map((ev) => {
                const cat = formatAuditActionCategory(ev.action)
                const out = formatAuditOutcomeBadge(ev.outcome)
                const expanded = expandedId === ev.event_id
                const resourceText = ev.resource_id
                  ? `${ev.resource_type} / ${ev.resource_id}`
                  : ev.resource_type || '—'
                return (
                  <div key={ev.event_id} className="bg-white dark:bg-slate-950/40">
                    <button
                      type="button"
                      onClick={() => setExpandedId(expanded ? null : ev.event_id)}
                      aria-expanded={expanded}
                      className="flex w-full flex-col gap-1.5 px-3 py-2.5 text-left transition-colors hover:bg-slate-50/80 cursor-pointer dark:hover:bg-slate-900/50"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                          <Badge
                            variant="outline"
                            className={`px-1.5 py-0 text-[10px] font-medium ${toneBadgeClass(cat.tone)}`}
                          >
                            {cat.label}
                          </Badge>
                          <span className="break-all font-mono text-xs font-medium text-slate-900 dark:text-slate-100">
                            {ev.action}
                          </span>
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          <Badge
                            variant="outline"
                            className={`px-1.5 py-0 font-mono text-[10px] ${toneBadgeClass(out.tone)}`}
                          >
                            {out.label}
                          </Badge>
                          {expanded ? (
                            <ChevronUp className="h-3.5 w-3.5 text-slate-400" />
                          ) : (
                            <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
                          )}
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400">
                        <span className="font-mono">{formatAuditTimestamp(ev.created_at)}</span>
                        <span className="break-all">
                          操作人：<span className="font-mono text-slate-700 dark:text-slate-300">{ev.actor_subject || '—'}</span>
                        </span>
                        <span className="break-all">
                          资源：<span className="font-mono text-slate-700 dark:text-slate-300">{resourceText}</span>
                        </span>
                      </div>

                      <div className="break-all font-mono text-[10px] text-slate-400 dark:text-slate-500">
                        {summarizeAuditMetadata(ev.metadata)}
                      </div>
                    </button>

                    {expanded && (
                      <div className="border-t border-slate-100 bg-slate-50/70 px-3 py-2.5 dark:border-slate-800 dark:bg-slate-900/60">
                        <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[10px] text-slate-500 dark:text-slate-400">
                          <span className="font-mono break-all">event_id: {ev.event_id}</span>
                          <span className="font-mono">{ev.created_at_iso}</span>
                        </div>
                        <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-all rounded-md border border-slate-200 bg-white p-2 font-mono text-[11px] text-slate-800 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-200">
                          {JSON.stringify(ev.metadata || {}, null, 2)}
                        </pre>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}

          {/* Pagination */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-[11px] text-slate-500 dark:text-slate-400">
            <span className="font-mono">
              第 {startIdx}–{endIdx} 条 / 共 {total} 条
            </span>
            <div className="flex items-center gap-1.5">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={offset <= 0 || loading}
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                className="h-7 px-2 text-xs cursor-pointer"
              >
                <ChevronLeft className="mr-0.5 h-3.5 w-3.5" />
                上一页
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!hasMore || loading}
                onClick={() => setOffset(offset + PAGE_SIZE)}
                className="h-7 px-2 text-xs cursor-pointer"
              >
                下一页
                <ChevronRight className="ml-0.5 h-3.5 w-3.5" />
              </Button>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
