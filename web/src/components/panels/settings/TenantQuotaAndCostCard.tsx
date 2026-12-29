import { useCallback, useEffect, useMemo, useState } from 'react'
import { Activity, Coins, Loader2, Lock, RefreshCw, ShieldAlert, Zap } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  formatCacheHitRatio,
  formatTokenCount,
  formatUsdCost,
  validateTenantQuotaDraft,
  type BreakdownUsageItem,
  type TenantLiveQuotaUsage,
  type TenantQuotaPolicy,
  type TenantUsageAnalytics,
} from '@/lib/tenant-governance'

type BreakdownTab = 'model' | 'bot' | 'user'

const EMPTY_POLICY: TenantQuotaPolicy = {
  enabled: false,
  force_read_only: false,
  max_concurrent_runs: 0,
  max_concurrent_sandboxes: 0,
  daily_token_limit: 0,
  monthly_token_limit: 0,
  daily_cost_limit_usd: 0,
  monthly_cost_limit_usd: 0,
}

function usageRatio(current: number, limit: number): number {
  if (!limit || limit <= 0) return 0
  return Math.max(0, Math.min(1, current / limit))
}

function meterColor(ratio: number): string {
  if (ratio >= 1) return 'bg-rose-500'
  if (ratio >= 0.8) return 'bg-amber-500'
  return 'bg-emerald-500'
}

function QuotaMeter({
  label,
  currentLabel,
  limitLabel,
  ratio,
  limited,
}: {
  label: string
  currentLabel: string
  limitLabel: string
  ratio: number
  limited: boolean
}) {
  return (
    <div className="rounded-lg border border-slate-200/80 bg-slate-50/70 p-2.5 dark:border-slate-800 dark:bg-slate-900/50">
      <div className="flex items-center justify-between gap-2 text-[11px]">
        <span className="font-medium text-slate-700 dark:text-slate-200">{label}</span>
        <span className="font-mono text-slate-500 dark:text-slate-400">
          {currentLabel} / {limited ? limitLabel : '不限'}
        </span>
      </div>
      {limited && (
        <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
          <div
            className={`h-full rounded-full transition-all ${meterColor(ratio)}`}
            style={{ width: `${Math.min(100, Math.round(ratio * 100))}%` }}
          />
        </div>
      )}
    </div>
  )
}

export function TenantQuotaAndCostCard() {
  const [policy, setPolicy] = useState<TenantQuotaPolicy>(EMPTY_POLICY)
  const [live, setLive] = useState<TenantLiveQuotaUsage | null>(null)
  const [analytics, setAnalytics] = useState<TenantUsageAnalytics | null>(null)
  const [days, setDays] = useState<7 | 14 | 30>(14)
  const [breakdownTab, setBreakdownTab] = useState<BreakdownTab>('model')
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [forbidden, setForbidden] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const loadAll = useCallback(async (targetDays: number) => {
    setLoading(true)
    setError('')
    setForbidden(false)
    try {
      const [quotaRes, analyticsRes] = await Promise.all([
        fetch('/api/auth/tenant-quota', { credentials: 'same-origin' }),
        fetch(`/api/auth/usage-analytics?days=${targetDays}`, { credentials: 'same-origin' }),
      ])
      if (quotaRes.status === 403 || analyticsRes.status === 403) {
        setForbidden(true)
        return
      }
      if (!quotaRes.ok) {
        const body = await quotaRes.json().catch(() => ({}))
        throw new Error(typeof body?.detail === 'string' ? body.detail : '读取租户配额失败')
      }
      const qData = await quotaRes.json().catch(() => ({}))
      if (qData?.policy && typeof qData.policy === 'object') {
        setPolicy({
          enabled: Boolean(qData.policy.enabled),
          force_read_only: Boolean(qData.policy.force_read_only),
          max_concurrent_runs: Number(qData.policy.max_concurrent_runs ?? 0),
          max_concurrent_sandboxes: Number(qData.policy.max_concurrent_sandboxes ?? 0),
          daily_token_limit: Number(qData.policy.daily_token_limit ?? 0),
          monthly_token_limit: Number(qData.policy.monthly_token_limit ?? 0),
          daily_cost_limit_usd: Number(qData.policy.daily_cost_limit_usd ?? 0),
          monthly_cost_limit_usd: Number(qData.policy.monthly_cost_limit_usd ?? 0),
        })
      }
      if (qData?.live && typeof qData.live === 'object') {
        setLive(qData.live as TenantLiveQuotaUsage)
      }

      if (analyticsRes.ok) {
        const aData = await analyticsRes.json().catch(() => null)
        if (aData && typeof aData === 'object') {
          setAnalytics(aData as TenantUsageAnalytics)
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取租户治理数据失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadAll(days)
  }, [days, loadAll])

  const handleSave = async () => {
    setError('')
    setNotice('')
    const validated = validateTenantQuotaDraft(policy)
    if (validated.ok === false) {
      setError(validated.error)
      return
    }
    setSaving(true)
    try {
      const res = await fetch('/api/auth/tenant-quota', {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(validated.payload),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '保存租户配额失败')
      }
      if (data?.policy) {
        setPolicy((prev) => ({ ...prev, ...data.policy }))
      }
      if (data?.live) {
        setLive(data.live as TenantLiveQuotaUsage)
      }
      setNotice('租户配额与全局只读锁已保存并立即生效')
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存租户配额失败')
    } finally {
      setSaving(false)
    }
  }

  const maxDailyTokens = useMemo(() => {
    const pts = analytics?.daily_trend ?? []
    return Math.max(1, ...pts.map((p) => Number(p.total_tokens || 0)))
  }, [analytics])

  const breakdownRows: BreakdownUsageItem[] = useMemo(() => {
    if (!analytics) return []
    if (breakdownTab === 'bot') return analytics.by_bot || []
    if (breakdownTab === 'user') return analytics.by_user || []
    return analytics.by_model || []
  }, [analytics, breakdownTab])

  if (forbidden) {
    return (
      <section className="rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-950">
        <div className="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
          <ShieldAlert className="h-4 w-4 text-amber-500" />
          <span>租户硬配额、Token 成本看板与全局只读锁仅管理员可查看和修改。</span>
        </div>
      </section>
    )
  }

  return (
    <div className="space-y-4">
      <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs dark:border-slate-800 dark:bg-slate-950">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <Lock className="h-4 w-4 text-indigo-600 dark:text-indigo-400" />
              <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                租户硬配额与全局只读锁
              </h3>
              <Badge variant={policy.enabled ? 'default' : 'secondary'} className="text-[10px]">
                {policy.enabled ? '配额已启用' : '仅记账未拦截'}
              </Badge>
              {policy.force_read_only && (
                <Badge variant="outline" className="border-emerald-300 text-[10px] text-emerald-700 dark:border-emerald-700 dark:text-emerald-300">
                  全局只读锁定
                </Badge>
              )}
            </div>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              控制当前租户的并发任务、并发沙箱与日/月 Token 及估算成本熔断（0 表示不限）；开启全局只读锁后，所有非管理员/管理员发起的运行与沙箱终端均不可写入。
            </p>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={loading}
            onClick={() => void loadAll(days)}
            className="h-8 text-xs cursor-pointer"
          >
            <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </Button>
        </div>

        {error && (
          <div className="mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300">
            {error}
          </div>
        )}
        {notice && (
          <div className="mt-3 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/50 dark:text-emerald-300">
            {notice}
          </div>
        )}

        <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 px-3 py-2 text-xs dark:border-slate-800">
            <div>
              <div className="font-medium text-slate-800 dark:text-slate-100">启用硬配额熔断</div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400">超额返回 HTTP 429</div>
            </div>
            <input
              type="checkbox"
              checked={policy.enabled}
              onChange={(e) => setPolicy((p) => ({ ...p, enabled: e.target.checked }))}
              className="h-4 w-4 accent-indigo-600 cursor-pointer"
            />
          </label>
          <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 px-3 py-2 text-xs dark:border-slate-800">
            <div>
              <div className="font-medium text-slate-800 dark:text-slate-100">租户全局强制只读锁</div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400">覆盖客户端参数，全员只读</div>
            </div>
            <input
              type="checkbox"
              checked={policy.force_read_only}
              onChange={(e) => setPolicy((p) => ({ ...p, force_read_only: e.target.checked }))}
              className="h-4 w-4 accent-emerald-600 cursor-pointer"
            />
          </label>
          <div className="flex items-center justify-end gap-2 sm:col-span-2 lg:col-span-1">
            <Button
              type="button"
              size="sm"
              disabled={saving || loading}
              onClick={() => void handleSave()}
              className="h-8 text-xs cursor-pointer"
            >
              {saving && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
              保存配额策略
            </Button>
          </div>
        </div>

        <div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {[
            { key: 'max_concurrent_runs', label: '最大并发任务数', step: 1, value: policy.max_concurrent_runs },
            { key: 'max_concurrent_sandboxes', label: '最大并发沙箱数', step: 1, value: policy.max_concurrent_sandboxes },
            { key: 'daily_token_limit', label: '每日 Token 上限', step: 1000, value: policy.daily_token_limit },
            { key: 'monthly_token_limit', label: '每月 Token 上限', step: 10000, value: policy.monthly_token_limit },
            { key: 'daily_cost_limit_usd', label: '每日预算上限 (USD)', step: 0.5, value: policy.daily_cost_limit_usd },
            { key: 'monthly_cost_limit_usd', label: '每月预算上限 (USD)', step: 1, value: policy.monthly_cost_limit_usd },
          ].map((field) => (
            <label key={field.key} className="block text-xs">
              <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">
                {field.label}
              </span>
              <input
                type="number"
                min={0}
                step={field.step}
                value={field.value}
                onChange={(e) => {
                  const num = Number(e.target.value)
                  setPolicy((prev) => ({
                    ...prev,
                    [field.key]: Number.isFinite(num) && num >= 0 ? num : 0,
                  }))
                }}
                className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900 outline-none focus:border-indigo-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
              />
            </label>
          ))}
        </div>

        {live && (
          <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            <QuotaMeter
              label="当前并发任务"
              currentLabel={String(live.active_runs)}
              limitLabel={String(policy.max_concurrent_runs)}
              limited={policy.enabled && policy.max_concurrent_runs > 0}
              ratio={usageRatio(live.active_runs, policy.max_concurrent_runs)}
            />
            <QuotaMeter
              label="当前并发沙箱"
              currentLabel={String(live.active_sandboxes)}
              limitLabel={String(policy.max_concurrent_sandboxes)}
              limited={policy.enabled && policy.max_concurrent_sandboxes > 0}
              ratio={usageRatio(live.active_sandboxes, policy.max_concurrent_sandboxes)}
            />
            <QuotaMeter
              label={`今日 Token (${live.day_key})`}
              currentLabel={formatTokenCount(live.daily.total_tokens)}
              limitLabel={formatTokenCount(policy.daily_token_limit)}
              limited={policy.enabled && policy.daily_token_limit > 0}
              ratio={usageRatio(live.daily.total_tokens, policy.daily_token_limit)}
            />
            <QuotaMeter
              label={`本月 Token (${live.month_key})`}
              currentLabel={formatTokenCount(live.monthly.total_tokens)}
              limitLabel={formatTokenCount(policy.monthly_token_limit)}
              limited={policy.enabled && policy.monthly_token_limit > 0}
              ratio={usageRatio(live.monthly.total_tokens, policy.monthly_token_limit)}
            />
            <QuotaMeter
              label="今日估算成本"
              currentLabel={formatUsdCost(live.daily.estimated_cost_usd)}
              limitLabel={formatUsdCost(policy.daily_cost_limit_usd)}
              limited={policy.enabled && policy.daily_cost_limit_usd > 0}
              ratio={usageRatio(live.daily.estimated_cost_usd, policy.daily_cost_limit_usd)}
            />
            <QuotaMeter
              label="本月估算成本"
              currentLabel={formatUsdCost(live.monthly.estimated_cost_usd)}
              limitLabel={formatUsdCost(policy.monthly_cost_limit_usd)}
              limited={policy.enabled && policy.monthly_cost_limit_usd > 0}
              ratio={usageRatio(live.monthly.estimated_cost_usd, policy.monthly_cost_limit_usd)}
            />
          </div>
        )}
      </section>

      <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs dark:border-slate-800 dark:bg-slate-950">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Coins className="h-4 w-4 text-amber-600 dark:text-amber-400" />
            <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              Token 成本与 Prompt Cache 命中率看板
            </h3>
          </div>
          <div className="inline-flex items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px] dark:border-slate-700 dark:bg-slate-900">
            {([7, 14, 30] as const).map((d) => (
              <button
                key={d}
                type="button"
                onClick={() => setDays(d)}
                className={`rounded-md px-2 py-0.5 font-medium cursor-pointer transition-colors ${
                  days === d
                    ? 'bg-white text-slate-900 shadow-2xs dark:bg-slate-800 dark:text-slate-100'
                    : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
                }`}
              >
                {d} 天
              </button>
            ))}
          </div>
        </div>

        <div className="mt-3 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/60 p-3 dark:border-slate-800 dark:bg-slate-900/50">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">窗口累计 Token</div>
            <div className="mt-1 font-mono text-lg font-semibold text-slate-900 dark:text-slate-100">
              {formatTokenCount(analytics?.summary.total_tokens ?? 0)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-400">
              调用 {analytics?.summary.calls ?? 0} 次
            </div>
          </div>
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/60 p-3 dark:border-slate-800 dark:bg-slate-900/50">
            <div className="text-[11px] text-slate-500 dark:text-slate-400">估算模型成本</div>
            <div className="mt-1 font-mono text-lg font-semibold text-slate-900 dark:text-slate-100">
              {formatUsdCost(analytics?.summary.estimated_cost_usd ?? 0)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-400">
              基于参考单价估算
            </div>
          </div>
          <div className="rounded-lg border border-emerald-200/80 bg-emerald-50/50 p-3 dark:border-emerald-900/60 dark:bg-emerald-950/30">
            <div className="flex items-center gap-1 text-[11px] text-emerald-700 dark:text-emerald-300">
              <Zap className="h-3 w-3" />
              <span>Prompt Cache 命中率</span>
            </div>
            <div className="mt-1 font-mono text-lg font-semibold text-emerald-700 dark:text-emerald-300">
              {formatCacheHitRatio(analytics?.summary.cache_hit_ratio ?? 0)}
            </div>
            <div className="mt-0.5 text-[10px] text-emerald-600/80 dark:text-emerald-400/80">
              约省 {formatUsdCost(analytics?.summary.estimated_cache_savings_usd ?? 0)}
            </div>
          </div>
          <div className="rounded-lg border border-slate-200/80 bg-slate-50/60 p-3 dark:border-slate-800 dark:bg-slate-900/50">
            <div className="flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400">
              <Activity className="h-3 w-3" />
              <span>活跃资源</span>
            </div>
            <div className="mt-1 font-mono text-lg font-semibold text-slate-900 dark:text-slate-100">
              {analytics?.summary.active_runs ?? 0} / {analytics?.summary.active_sandboxes ?? 0}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-400">
              并发任务 / 活跃沙箱
            </div>
          </div>
        </div>

        {(analytics?.daily_trend ?? []).length > 0 && (
          <div className="mt-4">
            <div className="mb-1.5 text-[11px] font-medium text-slate-600 dark:text-slate-300">
              近 {analytics?.days ?? days} 天 Token 消耗趋势（悬停查看命中率与成本）
            </div>
            <div className="flex h-24 items-end gap-1 rounded-lg border border-slate-200/70 bg-slate-50/40 px-2 pt-2 pb-1 dark:border-slate-800 dark:bg-slate-900/40">
              {(analytics?.daily_trend ?? []).map((pt) => {
                const heightPct = pt.total_tokens > 0
                  ? Math.max(8, Math.round((pt.total_tokens / maxDailyTokens) * 100))
                  : 2
                const cachedShare = pt.input_tokens > 0 ? Math.round((pt.cached_input_tokens / Math.max(1, pt.total_tokens)) * 100) : 0
                return (
                  <div
                    key={pt.day}
                    title={`${pt.day}\nToken: ${formatTokenCount(pt.total_tokens)}（缓存 ${formatCacheHitRatio(pt.cache_hit_ratio)}）\n成本: ${formatUsdCost(pt.estimated_cost_usd)}`}
                    className="group flex h-full flex-1 flex-col items-center justify-end"
                  >
                    <div
                      className="flex w-full max-w-[26px] flex-col justify-end overflow-hidden rounded-t-xs bg-indigo-500/80 transition-opacity group-hover:opacity-100 dark:bg-indigo-400/80"
                      style={{ height: `${heightPct}%` }}
                    >
                      {cachedShare > 0 && (
                        <div
                          className="w-full bg-emerald-400/90"
                          style={{ height: `${Math.min(100, cachedShare)}%` }}
                        />
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        )}

        <div className="mt-4">
          <div className="mb-2 flex items-center justify-between gap-2">
            <div className="inline-flex items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px] dark:border-slate-700 dark:bg-slate-900">
              {([
                { id: 'model', label: '按模型' },
                { id: 'bot', label: '按智能体' },
                { id: 'user', label: '按用户' },
              ] as const).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setBreakdownTab(tab.id)}
                  className={`rounded-md px-2 py-0.5 font-medium cursor-pointer transition-colors ${
                    breakdownTab === tab.id
                      ? 'bg-white text-slate-900 shadow-2xs dark:bg-slate-800 dark:text-slate-100'
                      : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>
            <span className="text-[10px] text-slate-400">
              绿段为缓存命中 Token，蓝段为新增计算 Token
            </span>
          </div>

          {breakdownRows.length === 0 ? (
            <div className="rounded-lg border border-dashed border-slate-200 py-6 text-center text-xs text-slate-400 dark:border-slate-800">
              当前统计窗口内暂无 Token 消耗记录
            </div>
          ) : (
            <div className="overflow-x-auto rounded-lg border border-slate-200 dark:border-slate-800">
              <table className="w-full text-left text-xs">
                <thead className="bg-slate-50 text-[11px] text-slate-500 dark:bg-slate-900 dark:text-slate-400">
                  <tr>
                    <th className="px-3 py-1.5 font-medium">名称</th>
                    <th className="px-3 py-1.5 text-right font-medium">调用</th>
                    <th className="px-3 py-1.5 text-right font-medium">总 Token</th>
                    <th className="px-3 py-1.5 text-right font-medium">缓存命中率</th>
                    <th className="px-3 py-1.5 text-right font-medium">估算成本</th>
                    <th className="px-3 py-1.5 text-right font-medium">缓存节省</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800/80">
                  {breakdownRows.map((row) => (
                    <tr key={row.key} className="hover:bg-slate-50/70 dark:hover:bg-slate-900/50">
                      <td className="max-w-[200px] truncate px-3 py-1.5 font-mono text-[11px] text-slate-800 dark:text-slate-200">
                        {row.key}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono text-[11px] text-slate-600 dark:text-slate-300">
                        {row.calls}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono text-[11px] text-slate-800 dark:text-slate-200">
                        {formatTokenCount(row.total_tokens)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono text-[11px] text-emerald-700 dark:text-emerald-400">
                        {formatCacheHitRatio(row.cache_hit_ratio)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono text-[11px] text-slate-800 dark:text-slate-200">
                        {formatUsdCost(row.estimated_cost_usd)}
                      </td>
                      <td className="px-3 py-1.5 text-right font-mono text-[11px] text-emerald-600 dark:text-emerald-400">
                        {formatUsdCost(row.estimated_cache_savings_usd)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>
    </div>
  )
}
