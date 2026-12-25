import React, { useEffect, useRef, useState } from 'react'
import {
  AlertCircle,
  CheckCircle2,
  Globe,
  Layers,
  Pencil,
  RefreshCw,
  ShieldAlert,
  Tag,
  Trash2,
  X,
} from 'lucide-react'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { getTagBadgeStyle } from '@/components/common/Header'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { extractApiError } from '@/lib/http'
import { UnifiedProviderProfile, useApiStore } from '@/stores/apiStore'
import { ServiceBasicsTab } from './ServiceBasicsTab'
import { ServiceEndpointsTab } from './ServiceEndpointsTab'
import { ServiceEnvironmentsTab } from './ServiceEnvironmentsTab'
import { protocolBadgeMeta, type UnifiedConfigService } from './unifiedTypes'

interface UnifiedServiceDetailProps {
  serviceId: string
  providerProfiles: UnifiedProviderProfile[]
  onListChanged: () => Promise<void>
  onEditCustom: (serviceId: string) => Promise<void>
  onDeleted: (serviceId: string) => void
  onOpenAccounts: (profileId?: string) => void
  onOpenNetworkSettings: () => void
}

export const UnifiedServiceDetail: React.FC<UnifiedServiceDetailProps> = ({
  serviceId,
  providerProfiles,
  onListChanged,
  onEditCustom,
  onDeleted,
  onOpenAccounts,
  onOpenNetworkSettings,
}) => {
  const { showToast, fetchServiceApis, fetchApis, serviceConfigRevision } = useApiStore()
  const [detail, setDetail] = useState<UnifiedConfigService | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const loadEpochRef = useRef(0)
  const loadAbortRef = useRef<AbortController | null>(null)
  const lastRevisionRef = useRef(serviceConfigRevision)
  const [innerTab, setInnerTab] = useState<'envs' | 'endpoints' | 'basics'>('envs')
  const [banner, setBanner] = useState<{ type: 'success' | 'error'; message: string } | null>(null)
  const [testingEnvId, setTestingEnvId] = useState<string | null>(null)
  const [isSyncing, setIsSyncing] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [isDeleting, setIsDeleting] = useState(false)

  const loadDetail = async () => {
    if (!serviceId) return
    loadAbortRef.current?.abort()
    const controller = new AbortController()
    loadAbortRef.current = controller
    const epoch = ++loadEpochRef.current
    setIsLoading(true)
    setLoadError(null)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(serviceId)}`, {
        signal: controller.signal,
      })
      const json = await res.json().catch(() => ({}))
      if (epoch !== loadEpochRef.current || controller.signal.aborted) return
      if (res.ok && json.status === 'success' && json.data) {
        const nextDetail = json.data as UnifiedConfigService
        if (nextDetail.service_id === serviceId) {
          setDetail(nextDetail)
        }
      } else {
        setLoadError(json.detail || json.message || `加载服务配置失败（HTTP ${res.status}）`)
      }
    } catch (err: any) {
      if (err?.name === 'AbortError' || epoch !== loadEpochRef.current) return
      setLoadError(err?.message || '加载服务配置失败，请重试')
    } finally {
      if (epoch === loadEpochRef.current) {
        setIsLoading(false)
      }
    }
  }

  useEffect(() => {
    setBanner(null)
    setLoadError(null)
    setInnerTab('envs')
    setDetail((prev) => (prev?.service_id === serviceId ? prev : null))
    void loadDetail()
    return () => {
      loadAbortRef.current?.abort()
    }
  }, [serviceId])

  useEffect(() => {
    if (serviceConfigRevision !== lastRevisionRef.current) {
      lastRevisionRef.current = serviceConfigRevision
      void loadDetail()
    }
  }, [serviceConfigRevision])

  const refreshAll = async () => {
    await Promise.all([loadDetail(), onListChanged(), fetchServiceApis(serviceId, { force: true })])
  }

  const handleTest = async (envId?: string) => {
    setTestingEnvId(envId || '__active__')
    setBanner(null)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(serviceId)}/test`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(envId ? { env_id: envId } : {}),
      })
      const json = await res.json().catch(() => ({}))
      const ok = res.ok && Boolean(json.is_ok)
      const msg = ok
        ? `连通成功${json.env_name ? ` [${json.env_name}]` : ''}（HTTP ${json.http_status || 200}，耗时 ${json.cost_ms || 0}ms）`
        : `连通检查未通过：${json.message || json.detail || '请检查地址或凭据'}`
      setBanner({ type: ok ? 'success' : 'error', message: msg })
      showToast({ type: ok ? 'success' : 'error', message: msg })
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '连通性测试失败' })
    } finally {
      setTestingEnvId(null)
    }
  }

  const handleSync = async () => {
    setIsSyncing(true)
    setBanner(null)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(serviceId)}/sync`, {
        method: 'POST',
      })
      if (!res.ok) throw new Error(await extractApiError(res, '同步文档失败'))
      const json = await res.json()
      const d = json.diff || {}
      setBanner({
        type: 'success',
        message: `同步完成：新增 ${d.added || 0}、更新 ${d.updated || 0}、保留高危保护 ${d.preserved_high_risk || 0} 项。`,
      })
      await Promise.all([refreshAll(), fetchApis()])
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '同步失败' })
    } finally {
      setIsSyncing(false)
    }
  }

  const handleDelete = async () => {
    setIsDeleting(true)
    try {
      const res = await fetch(`/api/config/services/${encodeURIComponent(serviceId)}`, { method: 'DELETE' })
      if (!res.ok) throw new Error(await extractApiError(res, '删除服务失败'))
      setConfirmDelete(false)
      showToast({ type: 'info', message: `已删除服务「${detail?.name || serviceId}」` })
      await onListChanged()
      onDeleted(serviceId)
    } catch (err: any) {
      setBanner({ type: 'error', message: err?.message || '删除服务失败' })
    } finally {
      setIsDeleting(false)
    }
  }

  if (loadError && (!detail || detail.service_id !== serviceId)) {
    return (
      <div className="py-12 text-center space-y-3">
        <p className="text-xs text-rose-600 dark:text-rose-400">{loadError}</p>
        <Button size="sm" variant="outline" onClick={() => void loadDetail()}>
          重试
        </Button>
      </div>
    )
  }
  if (!detail || detail.service_id !== serviceId) {
    return <div className="py-12 text-center text-xs text-slate-400">{isLoading ? '正在加载统一服务配置...' : '请选择左侧服务查看配置'}</div>
  }

  const badge = protocolBadgeMeta(detail.protocol_id)

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3 rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 shadow-2xs">
        <div className="space-y-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <h2 className="text-base font-bold text-slate-900 dark:text-slate-100">{detail.name}</h2>
            <Badge variant="outline" className={`text-[10px] ${badge.cls}`}>{badge.label}</Badge>
            <span className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-bold border ${getTagBadgeStyle(detail.active_env_tag || 'PROD')}`}>
              {detail.active_env_tag || 'PROD'} · {detail.active_env_name || '默认环境'}
            </span>
          </div>
          <p className="text-[11px] font-mono text-slate-500 truncate">
            {detail.service_id} · {detail.base_url || '自动路由'} · {detail.api_count || detail.endpoints?.length || 0} 个接口
          </p>
        </div>

        <div className="flex items-center gap-2 shrink-0 flex-wrap">
          <Button type="button" variant="outline" size="sm" disabled={testingEnvId === '__active__'} onClick={() => void handleTest()} className="h-8 gap-1.5 text-xs cursor-pointer">
            <RefreshCw className={`h-3.5 w-3.5 ${testingEnvId === '__active__' ? 'animate-spin' : ''}`} />
            <span>测连通</span>
          </Button>
          {detail.supports_sync && (
            <Button type="button" variant="outline" size="sm" disabled={isSyncing} onClick={() => void handleSync()} className="h-8 gap-1.5 text-xs cursor-pointer">
              <Globe className={`h-3.5 w-3.5 ${isSyncing ? 'animate-spin' : ''}`} />
              <span>同步文档</span>
            </Button>
          )}
          {detail.supports_custom_endpoints && (
            <Button type="button" variant="outline" size="sm" onClick={() => void onEditCustom(detail.service_id)} className="h-8 gap-1.5 text-xs cursor-pointer">
              <Pencil className="h-3.5 w-3.5" />
              <span>编辑参数</span>
            </Button>
          )}
          {!detail.is_builtin && (
            <Button type="button" variant="outline" size="sm" onClick={() => setConfirmDelete(true)} className="h-8 gap-1 text-xs text-rose-600 border-rose-200 dark:border-rose-900/60 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer">
              <Trash2 className="h-3.5 w-3.5" />
              <span>删除</span>
            </Button>
          )}
        </div>
      </div>

      <div
        role="tablist"
        className="flex items-center gap-5 overflow-x-auto overflow-y-hidden border-b border-slate-200 dark:border-slate-800 [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden"
      >
        {(
          [
            ['envs', '环境与连接', undefined, Layers],
            ['endpoints', '接口与风险', detail.endpoints?.length ?? detail.api_count ?? 0, ShieldAlert],
            ['basics', '基本信息', undefined, Tag],
          ] as const
        ).map(([id, label, count, Icon]) => {
          const active = innerTab === id
          return (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setInnerTab(id)}
              className={`relative inline-flex shrink-0 cursor-pointer items-center gap-1.5 pb-2.5 text-xs font-medium transition-colors ${
                active
                  ? 'text-blue-700 dark:text-blue-300'
                  : 'text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-200'
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              <span>{label}</span>
              {typeof count === 'number' && (
                <span className="rounded-full bg-slate-200/70 px-1.5 py-0.5 text-[10px] tabular-nums text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                  {count}
                </span>
              )}
              {active && (
                <span
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-blue-600 dark:bg-blue-400"
                />
              )}
            </button>
          )
        })}
      </div>

      {banner && (
        <div className={`flex items-center justify-between gap-2 rounded-xl border px-4 py-2.5 text-xs font-medium ${banner.type === 'success' ? 'bg-emerald-50 dark:bg-emerald-950/40 text-emerald-800 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800' : 'bg-rose-50 dark:bg-rose-950/40 text-rose-800 dark:text-rose-300 border-rose-200 dark:border-rose-800'}`}>
          <div className="flex items-center gap-2 min-w-0">
            {banner.type === 'success' ? <CheckCircle2 className="h-4 w-4 shrink-0" /> : <AlertCircle className="h-4 w-4 shrink-0" />}
            <span>{banner.message}</span>
          </div>
          <button type="button" onClick={() => setBanner(null)} className="cursor-pointer opacity-70 hover:opacity-100"><X className="h-3.5 w-3.5" /></button>
        </div>
      )}

      {innerTab === 'envs' ? (
        <ServiceEnvironmentsTab
          key={detail.service_id}
          service={detail}
          profiles={providerProfiles}
          onRefresh={refreshAll}
          onOpenAccounts={onOpenAccounts}
          onTestEnv={(envId) => handleTest(envId)}
          testingEnvId={testingEnvId}
          setBanner={setBanner}
          showToast={showToast}
        />
      ) : innerTab === 'endpoints' ? (
        <ServiceEndpointsTab
          key={detail.service_id}
          service={detail}
          onRefresh={refreshAll}
          onEditCustom={onEditCustom}
          setBanner={setBanner}
          showToast={showToast}
        />
      ) : (
        <ServiceBasicsTab
          key={detail.service_id}
          service={detail}
          onRefresh={refreshAll}
          onRequestDelete={() => setConfirmDelete(true)}
          onOpenNetworkSettings={onOpenNetworkSettings}
          setBanner={setBanner}
          showToast={showToast}
        />
      )}

      {confirmDelete && (
        <ConfirmationDialog
          title={`删除服务「${detail.name}」？`}
          description="删除后该服务的接口目录与全部加密环境凭据将无法恢复，请确认。"
          confirmLabel="确认删除"
          destructive
          busy={isDeleting}
          onCancel={() => !isDeleting && setConfirmDelete(false)}
          onConfirm={() => void handleDelete()}
        />
      )}
    </div>
  )
}
