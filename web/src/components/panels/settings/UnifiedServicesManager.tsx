import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  ArrowLeft,
  CheckCircle2,
  Cloud,
  FileText,
  Globe,
  MessageSquare,
  Plus,
  RefreshCw,
  Search,
  Video,
  X,
  Zap,
} from 'lucide-react'
import { getTagBadgeStyle } from '@/components/common/Header'
import { Button } from '@/components/ui/button'
import { useApiStore } from '@/stores/apiStore'
import { CloudPresetWizard } from '../connect/CloudPresetWizard'
import { CustomServiceWizard } from '../connect/CustomServiceWizard'
import { DocImportWizard } from '../connect/DocImportWizard'
import type {
  AliyunPreset,
  CustomServiceEditPayload,
  ServicePresetTemplate,
} from '../connect/types'
import { UnifiedServiceDetail } from './UnifiedServiceDetail'
import { protocolBadgeMeta, type UnifiedConfigService } from './unifiedTypes'

interface UnifiedServicesManagerProps {
  initialServiceId?: string
  onOpenAccounts: (profileId?: string) => void
  onOpenNetworkSettings: () => void
}

export const UnifiedServicesManager: React.FC<UnifiedServicesManagerProps> = ({
  initialServiceId,
  onOpenAccounts,
  onOpenNetworkSettings,
}) => {
  const {
    activeServiceId,
    setActiveServiceId,
    unifiedProviderProfiles,
    serviceConfigRevision,
    fetchUnifiedEnvironments,
    fetchServices,
    showToast,
  } = useApiStore()
  const [services, setServices] = useState<UnifiedConfigService[]>([])
  const [selectedServiceId, setSelectedServiceId] = useState<string>(initialServiceId || activeServiceId || 'im')
  const [serviceSearch, setServiceSearch] = useState('')
  const [filterKind, setFilterKind] = useState<string>('all')

  const [aliyunPresets, setAliyunPresets] = useState<AliyunPreset[]>([])
  const [servicePresets, setServicePresets] = useState<ServicePresetTemplate[]>([])
  const [isRefreshing, setIsRefreshing] = useState(false)

  const [isWizardOpen, setIsWizardOpen] = useState(false)
  const [wizardCard, setWizardCard] = useState<'cloud' | 'docs' | 'custom'>('cloud')
  const [editingCustomData, setEditingCustomData] = useState<CustomServiceEditPayload | null>(null)
  const [presetDraft, setPresetDraft] = useState<ServicePresetTemplate | null>(null)
  const [feedback, setFeedback] = useState<{ type: 'success' | 'error'; message: string } | null>(null)
  const prevActiveServiceIdRef = useRef(activeServiceId)
  const lastRevisionRef = useRef(serviceConfigRevision)

  const loadUnifiedList = async () => {
    try {
      const res = await fetch('/api/config/services')
      const json = await res.json().catch(() => ({}))
      if (res.ok && json.status === 'success' && Array.isArray(json.data)) {
        setServices(json.data as UnifiedConfigService[])
      }
    } catch {}
  }

  const loadPresets = async () => {
    try {
      const [aliRes, svcRes] = await Promise.all([
        fetch('/api/protocols/aliyun/presets'),
        fetch('/api/protocols/service-presets'),
      ])
      const [aliJson, svcJson] = await Promise.all([aliRes.json().catch(() => ({})), svcRes.json().catch(() => ({}))])
      if (aliJson.status === 'success' && Array.isArray(aliJson.data)) setAliyunPresets(aliJson.data)
      if (svcJson.status === 'success' && Array.isArray(svcJson.data)) setServicePresets(svcJson.data)
    } catch {}
  }

  const refreshAll = async () => {
    setIsRefreshing(true)
    try {
      await Promise.all([loadUnifiedList(), fetchUnifiedEnvironments(), fetchServices()])
    } finally {
      setIsRefreshing(false)
    }
  }

  useEffect(() => {
    void Promise.all([refreshAll(), loadPresets()])
  }, [])

  useEffect(() => {
    if (initialServiceId) {
      setSelectedServiceId(initialServiceId)
      if (initialServiceId !== activeServiceId) {
        prevActiveServiceIdRef.current = initialServiceId
        setActiveServiceId(initialServiceId)
      }
      setIsWizardOpen(false)
    }
  }, [initialServiceId])

  useEffect(() => {
    if (activeServiceId && activeServiceId !== prevActiveServiceIdRef.current) {
      prevActiveServiceIdRef.current = activeServiceId
      setSelectedServiceId(activeServiceId)
      setIsWizardOpen(false)
      setFeedback(null)
    }
  }, [activeServiceId])

  useEffect(() => {
    if (serviceConfigRevision !== lastRevisionRef.current) {
      lastRevisionRef.current = serviceConfigRevision
      void loadUnifiedList()
    }
  }, [serviceConfigRevision])

  useEffect(() => {
    if (services.length > 0 && !services.some((s) => s.service_id === selectedServiceId)) {
      setSelectedServiceId(services[0].service_id)
    }
  }, [services, selectedServiceId])

  const groupNames = useMemo(
    () => Array.from(new Set(services.map((s) => (s.business_group || '').trim()).filter(Boolean))),
    [services]
  )

  const filteredServices = useMemo(() => {
    const q = serviceSearch.trim().toLowerCase()
    return services.filter((s) => {
      if (filterKind === 'builtin' && !s.is_builtin) return false
      if (filterKind === 'external' && s.is_builtin) return false
      if (filterKind.startsWith('grp:') && (s.business_group || '').trim() !== filterKind.slice(4)) return false
      if (!q) return true
      return [s.service_id, s.name, s.short_name, s.business_group, s.base_url, s.protocol_id, ...(s.tags || [])]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(q))
    })
  }, [services, serviceSearch, filterKind])

  const builtInServices = filteredServices.filter((s) => s.is_builtin)
  const externalServices = filteredServices.filter((s) => !s.is_builtin)

  const handleOpenWizard = (card: 'cloud' | 'docs' | 'custom' = 'cloud') => {
    setEditingCustomData(null)
    setPresetDraft(null)
    setWizardCard(card)
    setFeedback(null)
    setIsWizardOpen(true)
  }

  const handleEditCustom = async (serviceId: string) => {
    setFeedback(null)
    try {
      const res = await fetch(`/api/protocols/custom/services/${encodeURIComponent(serviceId)}`)
      const json = await res.json().catch(() => ({}))
      if (!res.ok || json.status !== 'success' || !json.data) throw new Error(json.detail || '加载服务配置失败')
      setPresetDraft(null)
      setEditingCustomData(json.data as CustomServiceEditPayload)
      setWizardCard('custom')
      setIsWizardOpen(true)
    } catch (err: any) {
      setFeedback({ type: 'error', message: err?.message || '加载自定义服务配置失败' })
    }
  }

  const handleWizardCompleted = async (newServiceId?: string) => {
    await refreshAll()
    if (newServiceId) {
      setActiveServiceId(newServiceId)
      setSelectedServiceId(newServiceId)
    }
    setEditingCustomData(null)
    setPresetDraft(null)
    setIsWizardOpen(false)
  }

  const handleServiceDeleted = (deletedId: string) => {
    const fallback = services.find((s) => s.service_id !== deletedId)?.service_id || 'im'
    setSelectedServiceId(fallback)
    if (activeServiceId === deletedId) setActiveServiceId(fallback)
  }

  const renderRow = (srv: UnifiedConfigService) => {
    const selected = !isWizardOpen && srv.service_id === selectedServiceId
    const badge = protocolBadgeMeta(srv.protocol_id)
    return (
      <button
        key={srv.service_id}
        type="button"
        onClick={() => {
          setSelectedServiceId(srv.service_id)
          if (srv.service_id !== activeServiceId) {
            prevActiveServiceIdRef.current = srv.service_id
            setActiveServiceId(srv.service_id)
          }
          setIsWizardOpen(false)
          setFeedback(null)
        }}
        className={`w-full text-left rounded-xl px-3 py-2.5 transition-all cursor-pointer border ${
          selected
            ? 'bg-blue-50/80 dark:bg-blue-950/40 border-blue-200 dark:border-blue-800 shadow-2xs'
            : 'bg-transparent border-transparent hover:bg-slate-100/80 dark:hover:bg-slate-800/60'
        }`}
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            {srv.protocol_id === 'tc_im_v4' ? (
              <MessageSquare className="h-3.5 w-3.5 text-blue-500 shrink-0" />
            ) : srv.protocol_id === 'tc_api3' ? (
              <Video className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
            ) : (
              <Globe className="h-3.5 w-3.5 text-slate-400 shrink-0" />
            )}
            <span className={`text-xs truncate ${selected ? 'font-bold text-blue-900 dark:text-blue-100' : 'font-medium text-slate-700 dark:text-slate-200'}`}>
              {srv.short_name || srv.name}
            </span>
          </div>
          <span className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border shrink-0 ${getTagBadgeStyle(srv.active_env_tag || 'PROD')}`}>
            {srv.active_env_tag || 'PROD'}
          </span>
        </div>
        <div className="flex items-center justify-between gap-2 mt-1 pl-5 text-[10px] text-slate-400">
          <span className="truncate">
            {badge.label}
            {srv.business_group ? ` · ${srv.business_group}` : ''}
          </span>
          <span className="font-mono shrink-0">{srv.api_count} 接口</span>
        </div>
      </button>
    )
  }

  return (
    <div className="flex h-full flex-col md:flex-row overflow-hidden">
      <aside className="w-full md:w-64 lg:w-68 xl:w-72 border-b md:border-b-0 md:border-r border-slate-200/80 dark:border-slate-800 bg-white/80 dark:bg-slate-900/80 flex flex-col shrink-0 max-h-60 md:max-h-none">
        <div className="p-3 border-b border-slate-100 dark:border-slate-800 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5">
              <span className="text-xs font-bold text-slate-800 dark:text-slate-200">服务清单</span>
              <span className="text-[10px] font-mono bg-slate-100 dark:bg-slate-800 text-slate-500 px-1.5 py-0.5 rounded-full font-semibold">
                {services.length}
              </span>
            </div>
            <div className="flex items-center gap-1">
              <Button type="button" size="sm" variant="ghost" onClick={() => void refreshAll()} disabled={isRefreshing} title="刷新服务列表" className="h-7 w-7 p-0 cursor-pointer">
                <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`} />
              </Button>
              <Button type="button" size="sm" onClick={() => handleOpenWizard('cloud')} className="h-7 px-2.5 text-[11px] gap-1 bg-blue-600 hover:bg-blue-700 text-white cursor-pointer">
                <Plus className="h-3 w-3" /><span>接入新服务</span>
              </Button>
            </div>
          </div>

          <div className="flex items-center gap-1.5">
            <div className="relative flex-1 min-w-0 flex items-center">
              <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
              <input value={serviceSearch} onChange={(e) => setServiceSearch(e.target.value)} placeholder="搜索服务 / 分组..." className="w-full h-7 pl-8 pr-6 text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-850" />
              {serviceSearch && <button type="button" onClick={() => setServiceSearch('')} className="absolute right-1.5 text-slate-400 cursor-pointer"><X className="h-3 w-3" /></button>}
            </div>
            <select aria-label="筛选服务类型" value={filterKind} onChange={(e) => setFilterKind(e.target.value)} className="h-7 max-w-[92px] shrink-0 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-850 px-1.5 text-[11px] cursor-pointer">
              <option value="all">全部</option>
              <option value="builtin">内置云</option>
              <option value="external">已接入</option>
              {groupNames.map((g) => <option key={g} value={`grp:${g}`}>{g}</option>)}
            </select>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-2 space-y-3">
          {builtInServices.length > 0 && (
            <div className="space-y-0.5">
              <div className="px-2 pb-1 text-[10px] font-bold uppercase tracking-wider text-slate-400">内置云服务 ({builtInServices.length})</div>
              {builtInServices.map(renderRow)}
            </div>
          )}
          <div className="space-y-0.5">
            <div className="px-2 pb-1 text-[10px] font-bold uppercase tracking-wider text-slate-400">已接入服务 ({externalServices.length})</div>
            {externalServices.length === 0 ? (
              <div className="px-3 py-4 text-center text-[11px] text-slate-400">暂无已接入服务，点击上方「+ 接入新服务」添加</div>
            ) : (
              externalServices.map(renderRow)
            )}
          </div>
        </div>
      </aside>

      <main className="flex-1 min-w-0 overflow-y-auto bg-slate-50/50 dark:bg-slate-950 p-4 sm:p-6">
        <div className="mx-auto max-w-6xl space-y-4">
          {feedback && (
            <div className={`flex items-center justify-between rounded-xl border px-4 py-2.5 text-xs font-medium ${feedback.type === 'success' ? 'bg-emerald-50 dark:bg-emerald-950/40 text-emerald-800 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800' : 'bg-rose-50 dark:bg-rose-950/40 text-rose-800 dark:text-rose-300 border-rose-200 dark:border-rose-800'}`}>
              <div className="flex items-center gap-2">
                {feedback.type === 'success' ? <CheckCircle2 className="h-4 w-4 shrink-0" /> : <AlertCircle className="h-4 w-4 shrink-0" />}
                <span>{feedback.message}</span>
              </div>
              <button type="button" onClick={() => setFeedback(null)} className="cursor-pointer opacity-70 hover:opacity-100">关闭</button>
            </div>
          )}

          {isWizardOpen ? (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-slate-200/80 dark:border-slate-800 bg-white dark:bg-slate-900 px-4 py-3 shadow-2xs">
                <div>
                  <h2 className="text-base font-bold text-slate-900 dark:text-slate-100">{editingCustomData ? `编辑服务：${editingCustomData.name}` : '接入新服务'}</h2>
                  <p className="text-xs text-slate-500 mt-0.5">选择云产品/SaaS 模板、导入 OpenAPI/Swagger/Postman 文档，或配置私有 HTTP / RPC 网关。</p>
                </div>
                <Button type="button" variant="outline" size="sm" onClick={() => { setIsWizardOpen(false); setEditingCustomData(null); setPresetDraft(null) }} className="h-8 text-xs gap-1 cursor-pointer">
                  <ArrowLeft className="h-3.5 w-3.5" />返回服务详情
                </Button>
              </div>
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                {(
                  [
                    ['cloud', '云产品与开箱模板', '阿里云 / 企微 / 飞书 / 钉钉 / AWS / GCP / Azure', Cloud],
                    ['docs', '导入接口文档', '自动识别 OpenAPI 3 / Swagger 2 / Postman / cURL', FileText],
                    ['custom', '自定义 / 私有业务', '粘贴 cURL、配置参数、测试登录或统一 RPC 网关', Zap],
                  ] as const
                ).map(([id, title, desc, Icon]) => (
                  <button key={id} type="button" onClick={() => setWizardCard(id)} className={`text-left rounded-xl border p-3.5 transition-all cursor-pointer ${wizardCard === id ? 'border-blue-500 bg-blue-50/70 dark:bg-blue-950/30 shadow-xs' : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-slate-300'}`}>
                    <div className="flex items-center gap-2 text-xs font-bold text-slate-900 dark:text-slate-100"><Icon className="h-4 w-4" /><span>{title}</span></div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">{desc}</p>
                  </button>
                ))}
              </div>
              {wizardCard === 'cloud' && (
                <CloudPresetWizard
                  aliyunPresets={aliyunPresets}
                  servicePresets={servicePresets}
                  profiles={unifiedProviderProfiles}
                  onProfilesChanged={refreshAll}
                  onApplyPreset={(tpl) => { setEditingCustomData(null); setPresetDraft(tpl); setWizardCard('custom') }}
                  onCompleted={handleWizardCompleted}
                  setFeedback={setFeedback}
                  showToast={showToast}
                />
              )}
              {wizardCard === 'docs' && (
                <DocImportWizard profiles={unifiedProviderProfiles} onCompleted={handleWizardCompleted} setFeedback={setFeedback} showToast={showToast} />
              )}
              {wizardCard === 'custom' && (
                <CustomServiceWizard
                  profiles={unifiedProviderProfiles}
                  editingData={editingCustomData}
                  presetDraft={presetDraft}
                  onClearEditing={() => setEditingCustomData(null)}
                  onClearPreset={() => setPresetDraft(null)}
                  onCompleted={handleWizardCompleted}
                  setFeedback={setFeedback}
                  showToast={showToast}
                />
              )}
            </div>
          ) : (
            <UnifiedServiceDetail
              key={selectedServiceId}
              serviceId={selectedServiceId}
              providerProfiles={unifiedProviderProfiles}
              onListChanged={refreshAll}
              onEditCustom={handleEditCustom}
              onDeleted={handleServiceDeleted}
              onOpenAccounts={onOpenAccounts}
              onOpenNetworkSettings={onOpenNetworkSettings}
            />
          )}
        </div>
      </main>
    </div>
  )
}
