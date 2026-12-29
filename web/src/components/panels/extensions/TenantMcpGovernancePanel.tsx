import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  Activity,
  AlertTriangle,
  History,
  Loader2,
  Power,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useApiStore } from '@/stores/apiStore'
import { extRequest } from './types'

interface TenantMcpHealth {
  failures: number
  opened_until: number
  retry_at: number
  circuit_open: boolean
}

interface TenantMcpAsset {
  id: string
  name: string
  owner_subject: string
  visibility: 'personal' | 'shared'
  enabled: boolean
  version: number
  credential_version: number
  transport: string
  mode: string
  auth_type: string
  url: string
  description: string
  template_id?: string | null
  binding_count: number
  policy_count: number
  enabled_tool_count: number
  approval_grant_count: number
  catalog_synced_at?: number | null
  catalog_tool_count: number
  catalog_stale: boolean
  health: TenantMcpHealth
  created_at: number
  updated_at: number
}

interface TenantMcpSummary {
  total: number
  enabled: number
  disabled: number
  shared: number
  personal: number
  circuit_open: number
}

interface TenantMcpAuditRecord {
  id: number
  asset_id: string
  asset_name?: string | null
  actor_subject: string
  asset_owner_subject?: string | null
  action: string
  created_at: number
}

type StatusFilter = 'all' | 'enabled' | 'disabled' | 'circuit_open'
type VisFilter = 'all' | 'personal' | 'shared'

const ACTION_LABELS: Record<string, string> = {
  save: '保存配置',
  delete: '删除连接',
  'catalog.sync': '同步目录',
  'tool.policy': '更新工具策略',
  'tool.call': '调用工具',
  'tool.approval_grant': '授予始终允许',
  'tool.approval_revoke': '撤销始终允许',
  'credentials.update': '更新凭据',
  'credentials.rotate': '轮换凭据',
  'oauth.authorized': 'OAuth 授权',
  'oauth.revoke.requested': '申请吊销 OAuth',
  'oauth.disconnected': '断开 OAuth',
  'bot.bind': '绑定智能体',
  'bot.unbind': '解绑智能体',
  'bot.template.bind': '绑定共享模板',
  'bot.template.unbind': '解绑共享模板',
  'bot.tools': '更新智能体工具范围',
  'connection.test': '测试连接',
  'admin.disable': '管理员紧急停用',
  'admin.enable': '管理员恢复启用',
}

function formatActionLabel(action: string): string {
  if (action.startsWith('tool.call:')) return '调用工具'
  return ACTION_LABELS[action] || action
}

function formatTimestamp(ts?: number | null): string {
  if (!ts) return '—'
  try {
    return new Date(ts * 1000).toLocaleString('zh-CN', {
      hour12: false,
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    })
  } catch {
    return '—'
  }
}

function authBadge(authType: string): string {
  switch (authType) {
    case 'oauth':
      return 'OAuth 2.0'
    case 'bearer':
      return 'Bearer'
    case 'api-key':
      return 'API Key'
    case 'headers':
      return '自定义头'
    case 'client-credentials':
    case 'private-key-jwt':
    case 'enterprise':
      return '企业 OAuth'
    default:
      return '无认证'
  }
}

function ToggleReasonDialog({
  asset,
  mode,
  busy,
  onCancel,
  onConfirm,
}: {
  asset: TenantMcpAsset
  mode: 'disable' | 'enable'
  busy: boolean
  onCancel: () => void
  onConfirm: (reason: string) => void
}) {
  const [reason, setReason] = useState('')
  const dialogRef = useRef<HTMLDialogElement>(null)
  const cancelRef = useRef<HTMLButtonElement>(null)
  const titleId = useId()
  const descId = useId()
  const reasonId = useId()
  const isDisable = mode === 'disable'

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    dialogRef.current?.showModal()
    cancelRef.current?.focus()
    return () => {
      dialogRef.current?.close()
      if (previous?.isConnected) previous.focus()
    }
  }, [])

  return createPortal(
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      aria-describedby={descId}
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) onCancel()
      }}
      className="m-auto w-[min(28rem,calc(100vw-2rem))] rounded-xl border border-slate-200 bg-white p-5 text-slate-900 shadow-xl backdrop:bg-slate-950/50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
    >
      <h2 id={titleId} className="text-base font-semibold">
        {isDisable ? `紧急停用「${asset.name}」？` : `恢复启用「${asset.name}」？`}
      </h2>
      <p id={descId} className="mt-2 text-xs leading-5 text-slate-600 dark:text-slate-400">
        {isDisable
          ? '停用将立即推进配置版本、熔断正在进行的智能体调用并取消关联活动任务。配置、密钥与绑定关系会保留，可随时恢复。'
          : '恢复后将推进配置版本，相关成员需在需要时重新同步工具目录后方可恢复调用。'}
      </p>
      <div className="mt-4 space-y-1.5">
        <label htmlFor={reasonId} className="block text-xs font-medium text-slate-700 dark:text-slate-300">
          操作原因（可选，将记入平台审计）
        </label>
        <input
          id={reasonId}
          type="text"
          maxLength={240}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder={isDisable ? '例如：上游接口异常或安全排查' : '例如：问题已修复，恢复服务'}
          className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-xs text-slate-900 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/20 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />
      </div>
      <div className="mt-5 flex justify-end gap-2">
        <Button type="button" ref={cancelRef} variant="outline" size="sm" disabled={busy} onClick={onCancel}>
          取消
        </Button>
        <Button
          type="button"
          variant={isDisable ? 'destructive' : 'default'}
          size="sm"
          disabled={busy}
          onClick={() => onConfirm(reason.trim())}
        >
          {busy ? '处理中…' : isDisable ? '确认停用' : '确认恢复'}
        </Button>
      </div>
    </dialog>,
    document.body,
  )
}

export const TenantMcpGovernancePanel: React.FC = () => {
  const showToast = useApiStore((state) => state.showToast)
  const [assets, setAssets] = useState<TenantMcpAsset[]>([])
  const [summary, setSummary] = useState<TenantMcpSummary>({
    total: 0,
    enabled: 0,
    disabled: 0,
    shared: 0,
    personal: 0,
    circuit_open: 0,
  })
  const [auditRecords, setAuditRecords] = useState<TenantMcpAuditRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [auditLoading, setAuditLoading] = useState(false)
  const [error, setError] = useState('')
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [visFilter, setVisFilter] = useState<VisFilter>('all')
  const [auditAsset, setAuditAsset] = useState<{ id: string; name: string } | null>(null)
  const [toggleTarget, setToggleTarget] = useState<{ asset: TenantMcpAsset; mode: 'disable' | 'enable' } | null>(null)
  const [toggling, setToggling] = useState(false)

  const loadAssets = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const data = await extRequest<{ assets: TenantMcpAsset[]; summary: TenantMcpSummary }>('/admin/mcp?limit=200', {
        cache: 'no-store',
      })
      setAssets(Array.isArray(data?.assets) ? data.assets : [])
      if (data?.summary) {
        setSummary(data.summary)
      }
    } catch (err: any) {
      setError(String(err?.message || err))
    } finally {
      setLoading(false)
    }
  }, [])

  const loadAudit = useCallback(async (assetId?: string | null) => {
    setAuditLoading(true)
    try {
      const qs = new URLSearchParams({ limit: '50' })
      if (assetId) qs.set('asset_id', assetId)
      const data = await extRequest<{ records: TenantMcpAuditRecord[] }>(`/admin/mcp/audit?${qs.toString()}`, {
        cache: 'no-store',
      })
      setAuditRecords(Array.isArray(data?.records) ? data.records : [])
    } catch (err: any) {
      showToast({ type: 'error', message: `加载租户 MCP 审计失败：${String(err?.message || err)}` })
    } finally {
      setAuditLoading(false)
    }
  }, [showToast])

  useEffect(() => {
    void loadAssets()
    void loadAudit(null)
  }, [loadAssets, loadAudit])

  const filteredAssets = useMemo(() => {
    const q = search.trim().toLowerCase()
    return assets.filter((item) => {
      if (statusFilter === 'enabled' && !item.enabled) return false
      if (statusFilter === 'disabled' && item.enabled) return false
      if (statusFilter === 'circuit_open' && !item.health?.circuit_open) return false
      if (visFilter !== 'all' && item.visibility !== visFilter) return false
      if (!q) return true
      return `${item.name} ${item.owner_subject} ${item.url}`.toLowerCase().includes(q)
    })
  }, [assets, search, statusFilter, visFilter])

  const handleFocusAudit = (asset: TenantMcpAsset) => {
    setAuditAsset({ id: asset.id, name: asset.name })
    void loadAudit(asset.id)
  }

  const handleClearAuditFilter = () => {
    setAuditAsset(null)
    void loadAudit(null)
  }

  const handleConfirmToggle = async (reason: string) => {
    if (!toggleTarget || toggling) return
    const { asset, mode } = toggleTarget
    setToggling(true)
    try {
      await extRequest(`/admin/mcp/${encodeURIComponent(asset.id)}/${mode}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          expected_version: asset.version,
          reason,
        }),
      })
      showToast({
        type: 'success',
        message: mode === 'disable' ? `已紧急停用「${asset.name}」` : `已恢复启用「${asset.name}」`,
      })
      setToggleTarget(null)
      await Promise.all([loadAssets(), loadAudit(auditAsset?.id || null)])
    } catch (err: any) {
      showToast({ type: 'error', message: String(err?.message || err) })
    } finally {
      setToggling(false)
    }
  }

  return (
    <div className="space-y-4">
      {error && (
        <div className="flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>加载租户 MCP 总览失败：{error}</span>
        </div>
      )}

      {/* KPI cards */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-200/90 bg-white px-4 py-3 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          <p className="text-[11px] font-medium text-slate-500 dark:text-slate-400">总连接数</p>
          <p className="mt-1 text-xl font-semibold tabular-nums text-slate-900 dark:text-slate-100">{summary.total}</p>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
            共享 {summary.shared} · 个人 {summary.personal}
          </p>
        </div>
        <div className="rounded-xl border border-slate-200/90 bg-white px-4 py-3 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          <p className="text-[11px] font-medium text-slate-500 dark:text-slate-400">运行中</p>
          <p className="mt-1 text-xl font-semibold tabular-nums text-emerald-600 dark:text-emerald-400">{summary.enabled}</p>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">允许成员与智能体调用</p>
        </div>
        <div className="rounded-xl border border-slate-200/90 bg-white px-4 py-3 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          <p className="text-[11px] font-medium text-slate-500 dark:text-slate-400">已停用</p>
          <p className="mt-1 text-xl font-semibold tabular-nums text-slate-600 dark:text-slate-300">{summary.disabled}</p>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">已冻结或被管理员停用</p>
        </div>
        <div className="rounded-xl border border-slate-200/90 bg-white px-4 py-3 shadow-2xs dark:border-slate-800 dark:bg-slate-900">
          <p className="text-[11px] font-medium text-slate-500 dark:text-slate-400">熔断异常</p>
          <p className={`mt-1 text-xl font-semibold tabular-nums ${summary.circuit_open > 0 ? 'text-rose-600 dark:text-rose-400' : 'text-slate-900 dark:text-slate-100'}`}>
            {summary.circuit_open}
          </p>
          <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">连续失败触发断路器</p>
        </div>
      </div>

      {/* Inventory table card */}
      <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 px-4 py-3 dark:border-slate-800">
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="筛选 MCP 运行状态"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as StatusFilter)}
              className="h-8 cursor-pointer rounded-lg border border-slate-200 bg-slate-50/70 px-2.5 text-xs text-slate-800 focus-visible:border-blue-500 focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950/60 dark:text-slate-100"
            >
              <option value="all">全部状态</option>
              <option value="enabled">运行中</option>
              <option value="disabled">已停用</option>
              <option value="circuit_open">熔断异常</option>
            </select>
            <select
              aria-label="筛选 MCP 归属类型"
              value={visFilter}
              onChange={(e) => setVisFilter(e.target.value as VisFilter)}
              className="h-8 cursor-pointer rounded-lg border border-slate-200 bg-slate-50/70 px-2.5 text-xs text-slate-800 focus-visible:border-blue-500 focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950/60 dark:text-slate-100"
            >
              <option value="all">全部归属</option>
              <option value="shared">共享模板</option>
              <option value="personal">个人连接</option>
            </select>
          </div>
          <div className="flex w-full items-center gap-2 sm:w-auto">
            <div className="relative flex-1 sm:w-64">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="搜索名称、所属人或端点…"
                aria-label="搜索租户 MCP 连接"
                className="h-8 w-full rounded-lg border border-slate-200 bg-slate-50/70 pl-8 pr-3 text-xs text-slate-800 placeholder:text-slate-400 focus-visible:border-blue-500 focus-visible:bg-white focus-visible:outline-none dark:border-slate-700 dark:bg-slate-950/60 dark:text-slate-100 dark:focus-visible:bg-slate-950"
              />
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 text-xs cursor-pointer"
              onClick={() => {
                void loadAssets()
                void loadAudit(auditAsset?.id || null)
              }}
            >
              <RefreshCw className={`mr-1 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
              刷新
            </Button>
          </div>
        </div>

        {loading && assets.length === 0 ? (
          <div className="flex items-center justify-center gap-2 py-12 text-xs text-slate-500">
            <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
            正在加载租户 MCP 清单…
          </div>
        ) : filteredAssets.length === 0 ? (
          <div className="py-10 text-center text-xs text-slate-500 dark:text-slate-400">
            没有符合当前筛选条件的 MCP 连接。
          </div>
        ) : (
          <div className="divide-y divide-slate-100 dark:divide-slate-800">
            {filteredAssets.map((asset) => {
              const isShared = asset.visibility === 'shared'
              const isCircuitOpen = Boolean(asset.health?.circuit_open)
              return (
                <div
                  key={asset.id}
                  className="flex flex-col gap-3 px-4 py-3.5 transition-colors hover:bg-slate-50/70 dark:hover:bg-slate-800/30 lg:flex-row lg:items-center lg:justify-between"
                >
                  <div className="min-w-0 flex-1 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-semibold text-slate-900 dark:text-slate-100">{asset.name}</span>
                      <span
                        className={`inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium ${
                          isShared
                            ? 'bg-blue-50 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300'
                            : 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300'
                        }`}
                      >
                        {isShared ? '共享模板' : '个人连接'}
                      </span>
                      {asset.enabled ? (
                        <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300">
                          <ShieldCheck className="h-3 w-3" />
                          运行中
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 rounded-full bg-slate-200/80 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                          <Power className="h-3 w-3" />
                          已停用
                        </span>
                      )}
                      {isCircuitOpen && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">
                          <ShieldAlert className="h-3 w-3" />
                          熔断中 · 失败 {asset.health.failures} 次
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-slate-500 dark:text-slate-400">
                      <span>所属：{isShared ? '租户共享' : asset.owner_subject}</span>
                      <span>{asset.transport.toUpperCase()} · {authBadge(asset.auth_type)}</span>
                      {asset.url && <span className="max-w-md truncate font-mono" title={asset.url}>{asset.url}</span>}
                      <span>v{asset.version}</span>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 pt-0.5 text-[11px]">
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        已启用工具 {asset.enabled_tool_count}/{asset.catalog_tool_count}
                      </span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        始终允许 {asset.approval_grant_count}
                      </span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                        绑定智能体 {asset.binding_count}
                      </span>
                      {asset.catalog_stale && asset.enabled && (
                        <span className="rounded bg-amber-50 px-1.5 py-0.5 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300">
                          目录待同步
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="h-8 text-xs cursor-pointer"
                      onClick={() => handleFocusAudit(asset)}
                    >
                      <History className="mr-1 h-3.5 w-3.5" />
                      查看审计
                    </Button>
                    {asset.enabled ? (
                      <Button
                        type="button"
                        variant="destructive"
                        size="sm"
                        className="h-8 text-xs cursor-pointer"
                        onClick={() => setToggleTarget({ asset, mode: 'disable' })}
                      >
                        紧急停用
                      </Button>
                    ) : (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-8 text-xs cursor-pointer"
                        onClick={() => setToggleTarget({ asset, mode: 'enable' })}
                      >
                        恢复启用
                      </Button>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {/* Tenant MCP audit trail */}
      <div className="overflow-hidden rounded-xl border border-slate-200/90 bg-white shadow-2xs dark:border-slate-800 dark:bg-slate-900">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3 dark:border-slate-800">
          <div className="flex items-center gap-2 text-xs font-semibold text-slate-800 dark:text-slate-100">
            <Activity className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
            <span>租户 MCP 审计流水</span>
            {auditAsset && (
              <span className="inline-flex items-center gap-1 rounded-full bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700 dark:bg-blue-950/50 dark:text-blue-300">
                {auditAsset.name}
                <button
                  type="button"
                  aria-label="清除审计筛选"
                  onClick={handleClearAuditFilter}
                  className="cursor-pointer rounded-full hover:text-blue-900 dark:hover:text-blue-100"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            )}
          </div>
          {auditLoading && <Loader2 className="h-3.5 w-3.5 animate-spin text-slate-400" />}
        </div>

        {auditRecords.length === 0 ? (
          <div className="py-8 text-center text-xs text-slate-500 dark:text-slate-400">暂无 MCP 审计记录。</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-100 bg-slate-50/70 text-[11px] text-slate-500 dark:border-slate-800 dark:bg-slate-950/40 dark:text-slate-400">
                <tr>
                  <th className="px-4 py-2 font-medium">时间</th>
                  <th className="px-4 py-2 font-medium">动作</th>
                  <th className="px-4 py-2 font-medium">连接</th>
                  <th className="px-4 py-2 font-medium">操作人</th>
                  <th className="px-4 py-2 font-medium">归属人</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                {auditRecords.map((rec) => (
                  <tr key={rec.id} className="hover:bg-slate-50/50 dark:hover:bg-slate-800/30">
                    <td className="whitespace-nowrap px-4 py-2 font-mono text-[11px] text-slate-500 dark:text-slate-400">
                      {formatTimestamp(rec.created_at)}
                    </td>
                    <td className="whitespace-nowrap px-4 py-2">
                      <span
                        className={`inline-flex rounded px-1.5 py-0.5 text-[11px] font-medium ${
                          rec.action === 'admin.disable'
                            ? 'bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300'
                            : rec.action === 'admin.enable'
                              ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
                              : 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300'
                        }`}
                      >
                        {formatActionLabel(rec.action)}
                      </span>
                    </td>
                    <td className="max-w-[14rem] truncate px-4 py-2 text-slate-800 dark:text-slate-200" title={rec.asset_name || rec.asset_id}>
                      {rec.asset_name || rec.asset_id}
                    </td>
                    <td className="whitespace-nowrap px-4 py-2 text-slate-600 dark:text-slate-300">{rec.actor_subject}</td>
                    <td className="whitespace-nowrap px-4 py-2 text-slate-500 dark:text-slate-400">
                      {rec.asset_owner_subject || '共享'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {toggleTarget && (
        <ToggleReasonDialog
          asset={toggleTarget.asset}
          mode={toggleTarget.mode}
          busy={toggling}
          onCancel={() => setToggleTarget(null)}
          onConfirm={(reason) => void handleConfirmToggle(reason)}
        />
      )}
    </div>
  )
}
