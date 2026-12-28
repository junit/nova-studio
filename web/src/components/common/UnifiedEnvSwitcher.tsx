import React, { useEffect, useRef, useState } from 'react'
import { Check, ChevronDown, Globe, RefreshCw, Sliders } from 'lucide-react'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { CloudService, useApiStore } from '@/stores/apiStore'

function getHost(raw?: string): string {
  const s = (raw || '').trim()
  if (!s) return '自动路由'
  try {
    return new URL(s).host || s
  } catch {
    return s
  }
}

interface UnifiedEnvSwitcherProps {
  activeService: CloudService
  onNavigateSettings: () => void
  getTagBadgeStyle: (tag: string) => string
  isProductionEnvTag: (tag?: string, name?: string) => boolean
}

export const UnifiedEnvSwitcher: React.FC<UnifiedEnvSwitcherProps> = ({
  activeService,
  onNavigateSettings,
  getTagBadgeStyle,
  isProductionEnvTag,
}) => {
  const {
    unifiedProviderProfiles,
    fetchServices,
    fetchServiceApis,
    fetchUnifiedEnvironments,
    fetchApis,
    bumpServiceConfigRevision,
    setSettingsTarget,
    showToast,
  } = useApiStore()

  const [isOpen, setIsOpen] = useState(false)
  const [isSwitching, setIsSwitching] = useState(false)
  const [isProbing, setIsProbing] = useState(false)
  const [isSyncing, setIsSyncing] = useState(false)
  const [probeMap, setProbeMap] = useState<Record<string, { ok: boolean; cost_ms?: number }>>({})
  const [pendingProd, setPendingProd] = useState<{ id: string; name: string; tag: string; detail: string } | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onOutside = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setIsOpen(false)
    }
    document.addEventListener('mousedown', onOutside)
    return () => document.removeEventListener('mousedown', onOutside)
  }, [])

  const envs =
    activeService.environments && activeService.environments.length > 0
      ? activeService.environments
      : [
          {
            id: activeService.activeEnvId || 'default',
            name: activeService.activeEnvName || '默认环境',
            tag: activeService.activeEnvTag || 'PROD',
            base_url: activeService.baseUrl || '',
            auth_type: 'none',
            is_active: true,
          },
        ]

  const activeEnv = envs.find((e) => e.is_active || e.id === activeService.activeEnvId) || envs[0]
  const currentTag = activeEnv?.tag || activeService.activeEnvTag || 'PROD'
  const currentName = activeEnv?.name || activeService.activeEnvName || '默认环境'
  const currentHost = getHost(activeEnv?.base_url || activeService.baseUrl)
  const requiresExplicitBaseUrl =
    activeService.protocol === 'openapi' || activeService.protocol === 'custom_http_rpc'
  const missingUrl = requiresExplicitBaseUrl && !(activeEnv?.base_url || activeService.baseUrl || '').trim()
  const hasInheritedProviderCreds = (() => {
    const profileId = (activeEnv as { provider_profile_id?: string })?.provider_profile_id
    if (profileId && unifiedProviderProfiles.some((p) => p.profile_id === profileId && p.has_credentials)) {
      return true
    }
    const providerHint =
      activeService.provider ||
      (activeService.protocol === 'aliyun_acs3'
        ? 'alibaba_cloud'
        : activeService.protocol === 'api3' || activeService.protocol === 'rest'
        ? 'tencent_cloud'
        : '')
    return Boolean(
      providerHint && unifiedProviderProfiles.some((p) => p.provider === providerHint && p.has_credentials)
    )
  })()
  const needsCreds =
    !hasInheritedProviderCreds &&
    Boolean(activeEnv?.auth_type && activeEnv.auth_type !== 'none') &&
    'has_credentials' in (activeEnv || {}) &&
    (activeEnv as { has_credentials?: boolean }).has_credentials === false
  const probeState = probeMap[activeService.id]
  const statusDotClass =
    probeState?.ok === false
      ? 'bg-rose-500'
      : probeState?.ok === true
      ? 'bg-emerald-500'
      : missingUrl || needsCreds
      ? 'bg-amber-400'
      : 'bg-slate-400 dark:bg-slate-500'
  const statusHint =
    probeState?.ok === false
      ? '连接检查失败'
      : probeState?.ok === true
      ? '已探测连通'
      : missingUrl
      ? '尚未配置服务地址'
      : needsCreds
      ? '尚未配置认证凭据'
      : '尚未探测连通性'
  const canSync = activeService.protocol === 'openapi' && Boolean(activeService.docUrl)

  const commitSwitch = async (envId: string, envName: string) => {
    setIsSwitching(true)
    try {
      const res = await fetch(
        `/api/config/services/${encodeURIComponent(activeService.id)}/environments/${encodeURIComponent(envId)}/activate`,
        { method: 'POST' }
      )
      if (!res.ok) {
        const d = await res.json().catch(() => ({}))
        showToast({ type: 'error', message: d.detail || '切换环境失败' }, 3500)
        return
      }
      await Promise.all([
        fetchServices(),
        fetchUnifiedEnvironments(),
        fetchServiceApis(activeService.id, { force: true }),
      ])
      bumpServiceConfigRevision()
      setProbeMap((prev) => {
        const next = { ...prev }
        delete next[activeService.id]
        return next
      })
      showToast({ type: 'success', message: `已切换「${activeService.shortName || activeService.name}」至「${envName}」` }, 3000)
    } catch (err) {
      showToast(
        { type: 'error', message: err instanceof Error ? err.message : '切换环境网络异常' },
        3500
      )
    } finally {
      setIsSwitching(false)
    }
  }

  const handleSelect = (env: { id: string; name: string; tag?: string; base_url?: string; is_active?: boolean }) => {
    setIsOpen(false)
    if (env.is_active || env.id === activeEnv?.id || isSwitching) return
    if (isProductionEnvTag(env.tag, env.name)) {
      setPendingProd({ id: env.id, name: env.name, tag: env.tag || 'PROD', detail: getHost(env.base_url) })
      return
    }
    void commitSwitch(env.id, env.name)
  }

  const handleProbe = async () => {
    setIsProbing(true)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(activeService.id)}/test`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      const json = await res.json().catch(() => ({}))
      const ok = res.ok && Boolean(json.is_ok)
      const costMs = typeof json.cost_ms === 'number' ? json.cost_ms : undefined
      setProbeMap((prev) => ({ ...prev, [activeService.id]: { ok, cost_ms: costMs } }))
      showToast(
        { type: ok ? 'success' : 'error', message: ok ? `${activeService.name} 连通正常 (${costMs ?? 0}ms)` : json.message || '连接检查失败' },
        3500
      )
    } catch (err) {
      setProbeMap((prev) => ({ ...prev, [activeService.id]: { ok: false } }))
      showToast(
        { type: 'error', message: err instanceof Error ? err.message : '连接检查网络异常' },
        3500
      )
    } finally {
      setIsProbing(false)
    }
  }

  const handleSync = async () => {
    if (!canSync || isSyncing) return
    setIsSyncing(true)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(activeService.id)}/sync`, { method: 'POST' })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        showToast({ type: 'error', message: data.detail || '同步失败' }, 3500)
        return
      }
      await Promise.all([fetchServices(), fetchApis()])
      bumpServiceConfigRevision()
      const d = data.diff || {}
      showToast({ type: 'success', message: `同步完成：新增 ${d.added ?? 0} / 更新 ${d.updated ?? 0}` }, 4000)
    } catch (err) {
      showToast(
        { type: 'error', message: err instanceof Error ? err.message : '同步网络异常' },
        3500
      )
    } finally {
      setIsSyncing(false)
    }
  }

  return (
    <div className="relative min-w-0 max-w-full" ref={menuRef}>
      <div className="flex items-center rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-850 p-0.5 shadow-2xs">
        <button
          type="button"
          onClick={() => setIsOpen((v) => !v)}
          title={`当前环境：${currentName} (${currentHost}) · ${statusHint}`}
          className="flex min-w-0 items-center gap-1.5 rounded-lg px-2 sm:px-2.5 py-1 text-xs text-slate-700 dark:text-slate-200 hover:bg-white dark:hover:bg-slate-800 transition-all cursor-pointer"
        >
          <span className={`h-2 w-2 rounded-full shrink-0 ${statusDotClass}`} />
          <span className={`px-1 sm:px-1.5 py-0.2 rounded text-[9px] sm:text-[10px] font-mono font-bold border ${getTagBadgeStyle(currentTag)}`}>
            {currentTag}
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200 max-w-[72px] xl:max-w-[96px] truncate">{currentName}</span>
          {(missingUrl || needsCreds) && probeState?.ok !== true && (
            <span className="hidden lg:inline shrink-0 rounded bg-amber-50 px-1.5 py-0.2 text-[10px] font-medium text-amber-700 border border-amber-200/80 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800">
              {missingUrl ? '未配地址' : '未配密钥'}
            </span>
          )}
          <span className="hidden 2xl:inline font-mono text-[11px] text-slate-500 dark:text-slate-400 max-w-[140px] truncate">{currentHost}</span>
          <ChevronDown className={`h-3.5 w-3.5 shrink-0 text-slate-400 transition-transform ${isOpen ? 'rotate-180' : ''}`} />
        </button>

        <div className="hidden sm:block h-4 w-px bg-slate-200/80 dark:bg-slate-700 mx-0.5" />

        <button
          type="button"
          disabled={isProbing}
          onClick={() => void handleProbe()}
          title={`测试「${activeService.name}」连通性`}
          className="hidden sm:flex shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-white dark:hover:bg-slate-800 cursor-pointer"
        >
          <RefreshCw className={`h-3 w-3 ${isProbing ? 'animate-spin text-blue-600' : ''}`} />
          <span className="hidden 2xl:inline">{isProbing ? '探测中...' : probeState?.cost_ms !== undefined ? `${probeState.cost_ms}ms` : '测连通'}</span>
        </button>

        {canSync && (
          <button
            type="button"
            disabled={isSyncing}
            onClick={() => void handleSync()}
            title="同步 OpenAPI 文档"
            className="hidden md:flex shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-purple-700 dark:text-purple-300 hover:bg-white dark:hover:bg-slate-800 cursor-pointer"
          >
            <Globe className={`h-3 w-3 ${isSyncing ? 'animate-spin' : ''}`} />
            <span className="hidden 2xl:inline">{isSyncing ? '同步中' : '同步'}</span>
          </button>
        )}
      </div>

      {isOpen && (
        <div className="absolute right-0 top-full mt-2 w-80 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-1.5 shadow-xl z-50">
          <div className="flex items-center justify-between px-3 py-2 border-b border-slate-100 dark:border-slate-800">
            <span className="text-xs font-bold text-slate-700 dark:text-slate-300 truncate">切换环境 · {activeService.shortName || activeService.name}</span>
            <span className="text-[10px] font-mono text-slate-400 shrink-0">{envs.length} 项</span>
          </div>
          <div className="max-h-64 overflow-y-auto py-1 space-y-0.5">
            {envs.map((env) => {
              const active = Boolean(env.is_active) || env.id === activeEnv?.id
              return (
                <button
                  key={env.id}
                  type="button"
                  disabled={isSwitching}
                  onClick={() => handleSelect(env)}
                  className={`w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${active ? 'bg-blue-50/80 dark:bg-blue-950/40 text-blue-950 dark:text-blue-200 border-l-2 border-l-blue-500 font-medium' : 'hover:bg-slate-50 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-300'}`}
                >
                  <div className="w-4 shrink-0 flex justify-center">{active && <Check className="h-4 w-4 text-blue-600" />}</div>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="text-xs font-semibold truncate">{env.name}</span>
                      <span className={`px-1 rounded text-[9px] font-mono font-bold border ${getTagBadgeStyle(env.tag || 'PROD')}`}>{env.tag || 'PROD'}</span>
                    </div>
                    <div className="text-[11px] font-mono text-slate-400 truncate mt-0.5">{getHost(env.base_url)}</div>
                  </div>
                </button>
              )
            })}
          </div>
          <div className="border-t border-slate-100 dark:border-slate-800 pt-1 mt-1">
            <button
              type="button"
              onClick={() => {
                setIsOpen(false)
                setSettingsTarget({ section: 'services', serviceId: activeService.id })
                onNavigateSettings()
              }}
              className="w-full flex items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-50/60 dark:hover:bg-blue-950/40 transition-colors cursor-pointer"
            >
              <Sliders className="h-3.5 w-3.5" />
              <span>管理「{activeService.shortName || activeService.name}」配置 →</span>
            </button>
          </div>
        </div>
      )}

      {pendingProd && (
        <ConfirmationDialog
          title="确认切换到生产环境"
          description={`即将把「${activeService.name}」切换至生产环境 [${pendingProd.tag}] ${pendingProd.name}（${pendingProd.detail}）。`}
          confirmLabel="确认切至生产"
          destructive
          busy={isSwitching}
          onCancel={() => setPendingProd(null)}
          onConfirm={() => {
            const p = pendingProd
            setPendingProd(null)
            void commitSwitch(p.id, p.name)
          }}
        />
      )}
    </div>
  )
}
