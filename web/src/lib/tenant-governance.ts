export interface ModelPricingEntry {
  input_per_1m: number
  cached_input_per_1m: number
  output_per_1m: number
}

export interface TenantQuotaPolicy {
  enabled: boolean
  force_read_only: boolean
  max_concurrent_runs: number
  max_concurrent_sandboxes: number
  daily_token_limit: number
  monthly_token_limit: number
  daily_cost_limit_usd: number
  monthly_cost_limit_usd: number
  model_pricing?: Record<string, ModelPricingEntry>
}

export interface UsageBucketMetrics {
  calls: number
  input_tokens: number
  cached_input_tokens: number
  output_tokens: number
  total_tokens: number
  cache_hit_ratio: number
  estimated_cost_usd: number
  estimated_cache_savings_usd: number
}

export interface TenantLiveQuotaUsage {
  day_key: string
  month_key: string
  active_runs: number
  active_sandboxes: number
  daily: UsageBucketMetrics
  monthly: UsageBucketMetrics
}

export interface DailyUsagePoint extends UsageBucketMetrics {
  day: string
}

export interface BreakdownUsageItem extends UsageBucketMetrics {
  key: string
}

export interface TenantUsageAnalytics {
  days: number
  summary: UsageBucketMetrics & {
    active_runs: number
    active_sandboxes: number
    today: UsageBucketMetrics
    month: UsageBucketMetrics
  }
  daily_trend: DailyUsagePoint[]
  by_model: BreakdownUsageItem[]
  by_bot: BreakdownUsageItem[]
  by_user: BreakdownUsageItem[]
}

export type ReadOnlyLockSource =
  | 'none'
  | 'user_role'
  | 'tenant_policy'
  | 'admin_lock'
  | 'session_lock'

export interface SessionReadOnlyLockState {
  effective_read_only: boolean
  source: ReadOnlyLockSource
  locked: boolean
  locked_by: string
  locked_by_admin: boolean
  can_unlock: boolean
  reason: string
  updated_at: number
}

export function validateTenantQuotaDraft(
  draft: TenantQuotaPolicy,
): { ok: true; payload: TenantQuotaPolicy } | { ok: false; error: string } {
  const checkInt = (label: string, value: number, low: number, high: number): string | null => {
    if (!Number.isInteger(value) || value < low || value > high) {
      return `${label}必须是 ${low} 到 ${high} 之间的整数`
    }
    return null
  }
  const checkNum = (label: string, value: number, low: number, high: number): string | null => {
    if (!Number.isFinite(value) || value < low || value > high) {
      return `${label}必须在 ${low} 到 ${high} 之间`
    }
    return null
  }

  const err =
    checkInt('最大并发任务数', draft.max_concurrent_runs, 0, 500)
    || checkInt('最大并发沙箱数', draft.max_concurrent_sandboxes, 0, 200)
    || checkInt('每日 Token 上限', draft.daily_token_limit, 0, 10_000_000_000)
    || checkInt('每月 Token 上限', draft.monthly_token_limit, 0, 100_000_000_000)
    || checkNum('每日预算上限 (USD)', draft.daily_cost_limit_usd, 0, 1_000_000)
    || checkNum('每月预算上限 (USD)', draft.monthly_cost_limit_usd, 0, 10_000_000)

  if (err) return { ok: false, error: err }
  if (
    draft.daily_token_limit > 0
    && draft.monthly_token_limit > 0
    && draft.daily_token_limit > draft.monthly_token_limit
  ) {
    return { ok: false, error: '每日 Token 上限不能大于每月 Token 上限' }
  }
  if (
    draft.daily_cost_limit_usd > 0
    && draft.monthly_cost_limit_usd > 0
    && draft.daily_cost_limit_usd > draft.monthly_cost_limit_usd
  ) {
    return { ok: false, error: '每日预算上限不能大于每月预算上限' }
  }

  return {
    ok: true,
    payload: {
      enabled: Boolean(draft.enabled),
      force_read_only: Boolean(draft.force_read_only),
      max_concurrent_runs: draft.max_concurrent_runs,
      max_concurrent_sandboxes: draft.max_concurrent_sandboxes,
      daily_token_limit: draft.daily_token_limit,
      monthly_token_limit: draft.monthly_token_limit,
      daily_cost_limit_usd: Number(draft.daily_cost_limit_usd.toFixed(6)),
      monthly_cost_limit_usd: Number(draft.monthly_cost_limit_usd.toFixed(6)),
    },
  }
}

export function formatTokenCount(tokens: number): string {
  const n = Number.isFinite(tokens) && tokens > 0 ? tokens : 0
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)}B`
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`
  return Math.round(n).toLocaleString('en-US')
}

export function formatUsdCost(usd: number): string {
  const v = Number.isFinite(usd) && usd > 0 ? usd : 0
  if (v === 0) return '$0.00'
  if (v < 0.01) return `$${v.toFixed(4)}`
  if (v < 100) return `$${v.toFixed(2)}`
  return `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

export function formatCacheHitRatio(ratio: number): string {
  const r = Number.isFinite(ratio) ? Math.max(0, Math.min(1, ratio)) : 0
  return `${(r * 100).toFixed(1)}%`
}

export function describeReadOnlyLockSource(source: ReadOnlyLockSource | string): string {
  switch (source) {
    case 'user_role':
      return '只读角色强制锁定'
    case 'tenant_policy':
      return '租户全局只读安全锁'
    case 'admin_lock':
      return '管理员会话硬锁'
    case 'session_lock':
      return '会话持久化只读锁'
    default:
      return '未锁定'
  }
}
