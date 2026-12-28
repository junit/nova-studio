import { useCallback, useEffect, useState } from 'react'
import { Check, Copy, Gauge, KeyRound, Loader2, Plus, RefreshCw, ShieldAlert, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import {
  API_KEY_SCOPE_PRESETS,
  formatTimestampShort,
  validateCreateApiKeyDraft,
  validateRateLimitDraft,
  type ApiKeyRecord,
  type ApiKeyScopeMeta,
  type RateLimitPolicy,
} from '@/lib/auth-governance'

export function AuthGovernanceSettingsCard() {
  const [scopes, setScopes] = useState<ApiKeyScopeMeta[]>([])
  const [keys, setKeys] = useState<ApiKeyRecord[]>([])
  const [loadingKeys, setLoadingKeys] = useState(false)
  const [keyError, setKeyError] = useState('')
  const [keyNotice, setKeyNotice] = useState('')

  // Create API key form state
  const [showCreate, setShowCreate] = useState(false)
  const [newName, setNewName] = useState('')
  const [selectedScopes, setSelectedScopes] = useState<string[]>(['bots:read', 'knowledge:read'])
  const [expiresInDays, setExpiresInDays] = useState('')
  const [rateLimitRpm, setRateLimitRpm] = useState('0')
  const [creating, setCreating] = useState(false)
  const [revealedKey, setRevealedKey] = useState<{ apiKey: string; name: string } | null>(null)
  const [copiedKey, setCopiedKey] = useState(false)

  // Revoke confirmation state
  const [revokeTarget, setRevokeTarget] = useState<ApiKeyRecord | null>(null)
  const [revokingId, setRevokingId] = useState<string | null>(null)

  // Global rate limit state
  const [ratePolicy, setRatePolicy] = useState<RateLimitPolicy>({
    enabled: false,
    user_rpm: 120,
    write_rpm: 60,
    tenant_rpm: 600,
  })
  const [loadingRate, setLoadingRate] = useState(false)
  const [rateForbidden, setRateForbidden] = useState(false)
  const [savingRate, setSavingRate] = useState(false)
  const [rateError, setRateError] = useState('')
  const [rateNotice, setRateNotice] = useState('')

  const loadKeysAndScopes = useCallback(async () => {
    setLoadingKeys(true)
    setKeyError('')
    try {
      const [scopeRes, keysRes] = await Promise.all([
        fetch('/api/auth/api-keys/scopes', { credentials: 'same-origin' }),
        fetch('/api/auth/api-keys', { credentials: 'same-origin' }),
      ])
      if (scopeRes.ok) {
        const sData = await scopeRes.json().catch(() => ({}))
        if (Array.isArray(sData?.scopes)) setScopes(sData.scopes)
      }
      if (!keysRes.ok) {
        const err = await keysRes.json().catch(() => ({}))
        throw new Error(typeof err?.detail === 'string' ? err.detail : '读取 API Key 列表失败')
      }
      const kData = await keysRes.json().catch(() => ({}))
      setKeys(Array.isArray(kData?.keys) ? kData.keys : [])
    } catch (err) {
      setKeyError(err instanceof Error ? err.message : '读取 API Key 失败')
    } finally {
      setLoadingKeys(false)
    }
  }, [])

  const loadRateLimit = useCallback(async () => {
    setLoadingRate(true)
    setRateError('')
    setRateForbidden(false)
    try {
      const res = await fetch('/api/auth/rate-limit', { credentials: 'same-origin' })
      if (res.status === 403) {
        setRateForbidden(true)
        return
      }
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new Error(typeof err?.detail === 'string' ? err.detail : '读取全站限流策略失败')
      }
      const data = await res.json().catch(() => ({}))
      if (data?.policy && typeof data.policy === 'object') {
        setRatePolicy({
          enabled: Boolean(data.policy.enabled),
          user_rpm: Number(data.policy.user_rpm ?? 120),
          write_rpm: Number(data.policy.write_rpm ?? 60),
          tenant_rpm: Number(data.policy.tenant_rpm ?? 600),
        })
      }
    } catch (err) {
      setRateError(err instanceof Error ? err.message : '读取全站限流策略失败')
    } finally {
      setLoadingRate(false)
    }
  }, [])

  useEffect(() => {
    void loadKeysAndScopes()
    void loadRateLimit()
  }, [loadKeysAndScopes, loadRateLimit])

  const toggleScope = (scopeId: string) => {
    setSelectedScopes((prev) =>
      prev.includes(scopeId) ? prev.filter((item) => item !== scopeId) : [...prev, scopeId],
    )
  }

  const handleCreateKey = async () => {
    setKeyError('')
    setKeyNotice('')
    const validation = validateCreateApiKeyDraft({
      name: newName,
      scopes: selectedScopes,
      expiresInDays,
      rateLimitRpm,
    })
    if (validation.ok === false) {
      setKeyError(validation.error)
      return
    }
    setCreating(true)
    try {
      const res = await fetch('/api/auth/api-keys', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(validation.payload),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '创建 API Key 失败')
      }
      if (typeof data?.api_key === 'string' && data.api_key) {
        setRevealedKey({ apiKey: data.api_key, name: validation.payload.name })
        setCopiedKey(false)
      }
      setNewName('')
      setExpiresInDays('')
      setRateLimitRpm('0')
      setShowCreate(false)
      setKeyNotice(`已创建 API Key「${validation.payload.name}」，请立即复制并妥善保存明文`)
      await loadKeysAndScopes()
    } catch (err) {
      setKeyError(err instanceof Error ? err.message : '创建 API Key 失败')
    } finally {
      setCreating(false)
    }
  }

  const handleRevokeConfirmed = async () => {
    if (!revokeTarget) return
    const target = revokeTarget
    setRevokeTarget(null)
    setRevokingId(target.key_id)
    setKeyError('')
    setKeyNotice('')
    try {
      const res = await fetch(`/api/auth/api-keys/${encodeURIComponent(target.key_id)}`, {
        method: 'DELETE',
        credentials: 'same-origin',
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '吊销 API Key 失败')
      }
      setKeyNotice(`已吊销 API Key「${target.name}」`)
      await loadKeysAndScopes()
    } catch (err) {
      setKeyError(err instanceof Error ? err.message : '吊销 API Key 失败')
    } finally {
      setRevokingId(null)
    }
  }

  const handleCopyRevealed = async () => {
    if (!revealedKey) return
    try {
      await navigator.clipboard.writeText(revealedKey.apiKey)
      setCopiedKey(true)
      setTimeout(() => setCopiedKey(false), 1800)
    } catch {
      setKeyError('复制失败，请手动选中复制明文密钥')
    }
  }

  const handleSaveRateLimit = async () => {
    setRateError('')
    setRateNotice('')
    const validation = validateRateLimitDraft(ratePolicy)
    if (validation.ok === false) {
      setRateError(validation.error)
      return
    }
    setSavingRate(true)
    try {
      const res = await fetch('/api/auth/rate-limit', {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(validation.payload),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : '保存限流策略失败')
      }
      if (data?.policy) setRatePolicy(data.policy)
      setRateNotice('全站 API 限流策略已保存并即时生效（跨节点共享）')
    } catch (err) {
      setRateError(err instanceof Error ? err.message : '保存限流策略失败')
    } finally {
      setSavingRate(false)
    }
  }

  return (
    <div className="space-y-4">
      {/* Part A: Scoped API Keys */}
      <div className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900 dark:text-slate-100">
              <KeyRound className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
              <span>作用域 API Key 管理</span>
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              签发带最小权限作用域与独立 RPM 配额的 <code className="font-mono">nsk_</code> 访问密钥，库内仅存 SHA-256 哈希。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={loadingKeys}
              onClick={() => void loadKeysAndScopes()}
              className="h-8 px-2.5 text-xs"
            >
              <RefreshCw className={`h-3.5 w-3.5 mr-1 ${loadingKeys ? 'animate-spin' : ''}`} />
              刷新
            </Button>
            <Button
              type="button"
              size="sm"
              onClick={() => setShowCreate((prev) => !prev)}
              className="h-8 px-3 text-xs"
            >
              <Plus className="h-3.5 w-3.5 mr-1" />
              {showCreate ? '收起表单' : '新建 API Key'}
            </Button>
          </div>
        </div>

        {revealedKey && (
          <div className="rounded-xl border border-amber-300 dark:border-amber-800 bg-amber-50/80 dark:bg-amber-950/30 p-3 space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs font-medium text-amber-800 dark:text-amber-200">
              <span>请立即复制「{revealedKey.name}」的完整密钥（关闭后无法再次查看）</span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => {
                  setRevealedKey(null)
                  setCopiedKey(false)
                }}
                className="h-7 px-2.5 text-[11px]"
              >
                我已妥善保存，关闭明文
              </Button>
            </div>
            <div className="flex items-center gap-2">
              <code className="flex-1 overflow-x-auto rounded-lg bg-white dark:bg-slate-950 border border-amber-200 dark:border-amber-900 px-2.5 py-1.5 text-xs font-mono text-slate-900 dark:text-slate-100 select-all">
                {revealedKey.apiKey}
              </code>
              <Button
                type="button"
                size="sm"
                variant="secondary"
                onClick={() => void handleCopyRevealed()}
                className="h-8 px-2.5 text-xs shrink-0"
              >
                {copiedKey ? <Check className="h-3.5 w-3.5 mr-1 text-emerald-600" /> : <Copy className="h-3.5 w-3.5 mr-1" />}
                {copiedKey ? '已复制' : '复制'}
              </Button>
            </div>
          </div>
        )}

        {keyError && (
          <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/30 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
            {keyError}
          </div>
        )}
        {keyNotice && (
          <div className="rounded-lg border border-emerald-200 dark:border-emerald-900 bg-emerald-50 dark:bg-emerald-950/30 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
            {keyNotice}
          </div>
        )}

        {showCreate && (
          <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/50 p-3.5 space-y-3">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-slate-700 dark:text-slate-300">名称 *</label>
                <input
                  type="text"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  placeholder="例如：ci-readonly-key"
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/30"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-slate-700 dark:text-slate-300">有效期（天，可选）</label>
                <input
                  type="number"
                  min={1}
                  max={3650}
                  value={expiresInDays}
                  onChange={(e) => setExpiresInDays(e.target.value)}
                  placeholder="留空表示永不过期"
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/30"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-slate-700 dark:text-slate-300">单 Key 限流（RPM，0 不限）</label>
                <input
                  type="number"
                  min={0}
                  max={60000}
                  value={rateLimitRpm}
                  onChange={(e) => setRateLimitRpm(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-blue-500/30"
                />
              </div>
            </div>

            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[11px] font-medium text-slate-700 dark:text-slate-300">权限作用域 *</span>
                {API_KEY_SCOPE_PRESETS.map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    onClick={() => setSelectedScopes([...preset.scopes])}
                    className="rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-0.5 text-[10px] text-slate-600 dark:text-slate-300 hover:border-blue-400 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer"
                  >
                    预设：{preset.label}
                  </button>
                ))}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {scopes.map((scope) => {
                  const active = selectedScopes.includes(scope.id)
                  return (
                    <button
                      key={scope.id}
                      type="button"
                      title={scope.description}
                      onClick={() => toggleScope(scope.id)}
                      className={`rounded-lg border px-2 py-1 text-[11px] transition-colors cursor-pointer ${
                        active
                          ? 'border-emerald-500 bg-emerald-50 dark:bg-emerald-950/40 text-emerald-700 dark:text-emerald-300 font-medium'
                          : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                      }`}
                    >
                      <span>{scope.title}</span>
                      <code className="ml-1 text-[10px] opacity-70 font-mono">{scope.id}</code>
                    </button>
                  )
                })}
              </div>
            </div>

            <div className="flex items-center justify-end gap-2">
              <Button type="button" size="sm" variant="ghost" onClick={() => setShowCreate(false)} className="h-7 px-2.5 text-xs">
                取消
              </Button>
              <Button type="button" size="sm" disabled={creating} onClick={() => void handleCreateKey()} className="h-7 px-3 text-xs">
                {creating && <Loader2 className="h-3 w-3 animate-spin mr-1" />}
                签发密钥
              </Button>
            </div>
          </div>
        )}

        {loadingKeys && keys.length === 0 ? (
          <div className="flex items-center gap-2 text-xs text-slate-500 py-4">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            <span>正在加载 API Key 列表...</span>
          </div>
        ) : keys.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-6 text-center text-xs text-slate-500 dark:text-slate-400">
            暂未签发任何活跃 API Key
          </div>
        ) : (
          <div className="divide-y divide-slate-100 dark:divide-slate-800 rounded-xl border border-slate-200 dark:border-slate-800 overflow-hidden">
            {keys.map((item) => (
              <div key={item.key_id} className="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 p-3 text-xs bg-white dark:bg-slate-900">
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold text-slate-800 dark:text-slate-100">{item.name}</span>
                    <code className="rounded bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-mono text-slate-600 dark:text-slate-300">
                      {item.key_prefix}...
                    </code>
                    {item.rate_limit_rpm > 0 && (
                      <Badge variant="outline" className="text-[10px]">
                        {item.rate_limit_rpm} RPM
                      </Badge>
                    )}
                    <Badge variant={item.status === 'active' ? 'secondary' : 'outline'} className="text-[10px]">
                      {item.status === 'active' ? '活跃' : item.status === 'expired' ? '已过期' : '已吊销'}
                    </Badge>
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {item.scopes.map((sc) => (
                      <span
                        key={sc}
                        className="rounded bg-emerald-50 dark:bg-emerald-950/40 border border-emerald-200 dark:border-emerald-900 px-1.5 py-0.5 text-[10px] font-mono text-emerald-700 dark:text-emerald-300"
                      >
                        {sc}
                      </span>
                    ))}
                  </div>
                  <div className="text-[10px] text-slate-500 dark:text-slate-400">
                    创建于 {formatTimestampShort(item.created_at)}
                    {' · '}最近使用 {formatTimestampShort(item.last_used_at)}
                    {item.expires_at ? ` · 过期于 ${formatTimestampShort(item.expires_at)}` : ' · 永不过期'}
                  </div>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={revokingId === item.key_id || item.status !== 'active'}
                  onClick={() => setRevokeTarget(item)}
                  className="h-7 px-2.5 text-xs text-rose-600 hover:text-rose-700 hover:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-950/40 shrink-0 self-start sm:self-center"
                >
                  {revokingId === item.key_id ? <Loader2 className="h-3 w-3 animate-spin mr-1" /> : <Trash2 className="h-3 w-3 mr-1" />}
                  吊销
                </Button>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Part B: Unified API Rate Limit Policy */}
      <div className="rounded-2xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 sm:p-5 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900 dark:text-slate-100">
              <Gauge className="h-4 w-4 text-blue-600 dark:text-blue-400" />
              <span>服务端全站 API 限流策略</span>
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              基于数据库原子计数（SQLite / PostgreSQL），零 Redis 即可在多节点间共享配额；超限返回 HTTP 429。
            </p>
          </div>
          {!rateForbidden && (
            <Button
              type="button"
              size="sm"
              disabled={savingRate || loadingRate}
              onClick={() => void handleSaveRateLimit()}
              className="h-8 px-3 text-xs"
            >
              {savingRate && <Loader2 className="h-3.5 w-3.5 animate-spin mr-1" />}
              保存限流策略
            </Button>
          )}
        </div>

        {rateForbidden ? (
          <div className="flex items-center gap-2 rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-950/40 px-3 py-2.5 text-xs text-slate-600 dark:text-slate-400">
            <ShieldAlert className="h-4 w-4 shrink-0 text-amber-500" />
            <span>仅租户管理员可查看和修改全站 API 限流策略。</span>
          </div>
        ) : (
          <>
            {rateError && (
              <div className="rounded-lg border border-rose-200 dark:border-rose-900 bg-rose-50 dark:bg-rose-950/30 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
                {rateError}
              </div>
            )}
            {rateNotice && (
              <div className="rounded-lg border border-emerald-200 dark:border-emerald-900 bg-emerald-50 dark:bg-emerald-950/30 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
                {rateNotice}
              </div>
            )}
            <label className="inline-flex items-center gap-2 text-xs font-medium text-slate-800 dark:text-slate-200 cursor-pointer">
              <input
                type="checkbox"
                checked={ratePolicy.enabled}
                onChange={(e) => setRatePolicy((prev) => ({ ...prev, enabled: e.target.checked }))}
                className="rounded border-slate-300 dark:border-slate-700"
              />
              <span>启用全站统一每分钟请求限流</span>
            </label>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-slate-700 dark:text-slate-300">每用户 RPM</label>
                <input
                  type="number"
                  min={1}
                  max={60000}
                  value={ratePolicy.user_rpm}
                  onChange={(e) => setRatePolicy((prev) => ({ ...prev, user_rpm: Number(e.target.value) }))}
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-slate-700 dark:text-slate-300">写操作 RPM</label>
                <input
                  type="number"
                  min={1}
                  max={60000}
                  value={ratePolicy.write_rpm}
                  onChange={(e) => setRatePolicy((prev) => ({ ...prev, write_rpm: Number(e.target.value) }))}
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[11px] font-medium text-slate-700 dark:text-slate-300">每租户 RPM</label>
                <input
                  type="number"
                  min={1}
                  max={300000}
                  value={ratePolicy.tenant_rpm}
                  onChange={(e) => setRatePolicy((prev) => ({ ...prev, tenant_rpm: Number(e.target.value) }))}
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100"
                />
              </div>
            </div>
          </>
        )}
      </div>

      {revokeTarget && (
        <ConfirmationDialog
          title={`吊销 API Key「${revokeTarget.name}」？`}
          description="吊销后使用该密钥的请求将立即收到 HTTP 401，且无法恢复。"
          confirmLabel="确认吊销"
          destructive
          onCancel={() => setRevokeTarget(null)}
          onConfirm={() => void handleRevokeConfirmed()}
        />
      )}
    </div>
  )
}
