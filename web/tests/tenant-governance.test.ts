import assert from 'node:assert/strict'
import test from 'node:test'
import {
  describeReadOnlyLockSource,
  formatCacheHitRatio,
  formatTokenCount,
  formatUsdCost,
  validateTenantQuotaDraft,
  type TenantQuotaPolicy,
} from '../src/lib/tenant-governance.ts'

const BASE_POLICY: TenantQuotaPolicy = {
  enabled: true,
  force_read_only: false,
  max_concurrent_runs: 4,
  max_concurrent_sandboxes: 2,
  daily_token_limit: 100_000,
  monthly_token_limit: 1_000_000,
  daily_cost_limit_usd: 5,
  monthly_cost_limit_usd: 50,
}

test('validateTenantQuotaDraft accepts valid bounds and rejects inverted limits', () => {
  const ok = validateTenantQuotaDraft(BASE_POLICY)
  assert.equal(ok.ok, true)
  if (ok.ok) {
    assert.equal(ok.payload.daily_token_limit, 100_000)
    assert.equal(ok.payload.monthly_cost_limit_usd, 50)
  }

  const badTokens = validateTenantQuotaDraft({
    ...BASE_POLICY,
    daily_token_limit: 2_000_000,
    monthly_token_limit: 1_000_000,
  })
  assert.equal(badTokens.ok, false)

  const badCost = validateTenantQuotaDraft({
    ...BASE_POLICY,
    daily_cost_limit_usd: 80,
    monthly_cost_limit_usd: 50,
  })
  assert.equal(badCost.ok, false)

  const badInt = validateTenantQuotaDraft({
    ...BASE_POLICY,
    max_concurrent_runs: 1.5,
  })
  assert.equal(badInt.ok, false)
})

test('formatting helpers render compact tokens, USD cost, cache ratio, and lock sources', () => {
  assert.equal(formatTokenCount(0), '0')
  assert.equal(formatTokenCount(1250), '1,250')
  assert.equal(formatTokenCount(15_400), '15.4K')
  assert.equal(formatTokenCount(2_500_000), '2.50M')

  assert.equal(formatUsdCost(0), '$0.00')
  assert.equal(formatUsdCost(0.0042), '$0.0042')
  assert.equal(formatUsdCost(12.345), '$12.35')

  assert.equal(formatCacheHitRatio(0.6789), '67.9%')
  assert.equal(formatCacheHitRatio(1.5), '100.0%')

  assert.equal(describeReadOnlyLockSource('admin_lock'), '管理员会话硬锁')
  assert.equal(describeReadOnlyLockSource('tenant_policy'), '租户全局只读安全锁')
  assert.equal(describeReadOnlyLockSource('session_lock'), '会话持久化只读锁')
  assert.equal(describeReadOnlyLockSource('none'), '未锁定')
})
