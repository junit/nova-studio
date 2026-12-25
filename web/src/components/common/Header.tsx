import React, { useEffect, useState, useRef } from 'react'
import { safeHttpUrl } from '@/lib/safe-url'
import {
  Terminal,
  Layers,
  History,
  Settings,
  ShieldCheck,
  Activity,
  RefreshCw,
  ExternalLink,
  CheckCircle2,
  AlertCircle,
  ChevronDown,
  Check,
  Server,
  Tag,
  Sliders,
  BookOpen,
  Sun,
  Moon,
  Bot,
  Database,
  Sparkles,
  MessageSquare,
  Video,
  Globe,
  Search,
  X,
  Link2,
  Cloud,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { useApiStore, DEFAULT_CLOUD_SERVICES, CloudService } from '@/stores/apiStore'
import { getServiceProtocolMeta } from '@/lib/protocol-ui-adapters'
import { useThemeStore } from '@/stores/themeStore'
import { getServiceBadgeClasses } from '@/lib/defaults'
import { UnifiedEnvSwitcher } from '@/components/common/UnifiedEnvSwitcher'

export function isProductionEnvTag(tag?: string, name?: string): boolean {
  const upperTag = (tag || '').trim().toUpperCase()
  if (upperTag === 'PROD' || upperTag === 'PRODUCTION') return true
  const rawName = (name || '').trim()
  return rawName.includes('生产') || rawName.includes('正式')
}

function getBaseUrlHost(rawUrl?: string): string {
  const trimmed = (rawUrl || '').trim()
  if (!trimmed) return '未配置地址'
  try {
    return new URL(trimmed).host || trimmed
  } catch {
    return trimmed
  }
}

interface HeaderProps {
  activeTab: 'sandbox' | 'docs' | 'batch' | 'agent' | 'knowledge' | 'settings'
  setActiveTab: (tab: 'sandbox' | 'docs' | 'batch' | 'agent' | 'knowledge' | 'settings') => void
  onPrefetchTab?: (tab: 'sandbox' | 'docs' | 'batch' | 'agent' | 'knowledge' | 'settings') => void
}

export const getTagBadgeStyle = (tag: string) => {
  const upper = (tag || '').toUpperCase()
  if (upper === 'PROD' || upper.includes('生产') || upper.includes('正式')) {
    return 'bg-rose-50 dark:bg-rose-950/60 text-rose-700 dark:text-rose-400 border-rose-200 dark:border-rose-800'
  }
  if (upper === 'DEV' || upper.includes('开发') || upper.includes('沙箱')) {
    return 'bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-400 border-emerald-200 dark:border-emerald-800'
  }
  if (upper === 'TEST' || upper.includes('测试')) {
    return 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-400 border-blue-200 dark:border-blue-800'
  }
  if (upper === 'STAGE' || upper === 'STAGING' || upper === 'PRE' || upper === 'UAT' || upper.includes('预发') || upper.includes('验收')) {
    return 'bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-400 border-amber-200 dark:border-amber-800'
  }
  return 'bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-700'
}

export const Header: React.FC<HeaderProps> = ({ activeTab, setActiveTab, onPrefetchTab }) => {
  const {
    apis,
    activeServiceId,
    setActiveServiceId,
    showToast,
    cloudServices,
    loadedServices,
    fetchUnifiedEnvironments,
    protocolCapabilities,
    fetchProtocolCapabilities,
  } = useApiStore()
  const availableServices = (cloudServices && cloudServices.length > 0) ? cloudServices : DEFAULT_CLOUD_SERVICES
  const { isDark, toggleTheme } = useThemeStore()
  const [isServiceMenuOpen, setIsServiceMenuOpen] = useState(false)
  const [serviceSearch, setServiceSearch] = useState('')
  const [openApiGroupFilter, setOpenApiGroupFilter] = useState<string>('__all__')
  const serviceMenuRef = useRef<HTMLDivElement>(null)
  const isApiWorkspace = activeTab === 'sandbox' || activeTab === 'docs' || activeTab === 'batch'

  useEffect(() => {
    if (!isApiWorkspace) {
      setIsServiceMenuOpen(false)
      setServiceSearch('')
    }
  }, [isApiWorkspace])

  useEffect(() => {
    fetchProtocolCapabilities()
    fetchUnifiedEnvironments()
  }, [fetchProtocolCapabilities, fetchUnifiedEnvironments])

  // Close dropdowns on outside click
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (serviceMenuRef.current && !serviceMenuRef.current.contains(event.target as Node)) {
        setIsServiceMenuOpen(false)
        setServiceSearch('')
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  const getServiceApiCount = (s: CloudService) => {
    const loadedCount = apis.filter((a) => (a.service_type || 'im') === s.id).length
    if (loadedServices[s.id] && loadedCount > 0) return loadedCount
    return s.api_count ?? loadedCount
  }

  const activeService = availableServices.find((s) => s.id === activeServiceId) || availableServices[0]
  const activeProtocol = activeService.protocol || 'rest'
  const isOpenApiActive = activeProtocol === 'openapi'
  const isCustomRpcActive = activeProtocol === 'custom_http_rpc'
  const isAliyunActive = activeProtocol === 'aliyun_acs3' || activeService.provider === 'alibaba_cloud'
  const activeProtoCaps = protocolCapabilities[activeProtocol] || activeService.capabilities
  const serviceApisCount = getServiceApiCount(activeService)

  const isInternalOrCustomSvc = (s: CloudService) => s.protocol === 'openapi' || s.protocol === 'custom_http_rpc'
  const allOpenApiServices = availableServices.filter(isInternalOrCustomSvc)
  const openApiGroups = Array.from(
    new Set(allOpenApiServices.map((s) => (s.businessGroup || '').trim()).filter(Boolean))
  )
  const hasUngroupedOpenApi = allOpenApiServices.some((s) => !(s.businessGroup || '').trim())

  const filteredServices = availableServices.filter((service) => {
    const q = serviceSearch.trim().toLowerCase()
    if (!q) return true
    return [
      service.id,
      service.name,
      service.shortName,
      service.tag,
      service.description,
      service.baseUrl,
      service.businessGroup,
      service.provider,
      ...(service.tags || []),
    ]
      .filter(Boolean)
      .some((val) => String(val).toLowerCase().includes(q))
  })
  const isAliyunSvc = (s: CloudService) => s.protocol === 'aliyun_acs3' || s.provider === 'alibaba_cloud'
  const tencentServices = filteredServices.filter((s) => !isInternalOrCustomSvc(s) && !isAliyunSvc(s))
  const aliyunServices = filteredServices.filter(isAliyunSvc)
  const openApiServicesMatched = filteredServices.filter(isInternalOrCustomSvc)
  const openApiServices = openApiServicesMatched.filter((s) => {
    if (openApiGroupFilter === '__all__') return true
    const grp = (s.businessGroup || '').trim()
    if (openApiGroupFilter === '__ungrouped__') return !grp
    return grp === openApiGroupFilter
  })
  const hasAnyOpenApi = allOpenApiServices.length > 0
  const showServiceSearch = availableServices.length >= 4 || hasAnyOpenApi

  const handleSelectService = (serviceId: string) => {
    setIsServiceMenuOpen(false)
    setServiceSearch('')
    if (serviceId === activeServiceId) {
      return
    }
    const target = availableServices.find((s) => s.id === serviceId)
    setActiveServiceId(serviceId)
    showToast({
      type: 'success',
      message: `已切换全局业务至「${target?.name || serviceId}」`,
    }, 3000)
  }

  return (
    <header className="sticky top-0 z-40 flex h-14 w-full items-center justify-between lg:grid lg:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] lg:items-center border-b border-slate-200/80 dark:border-slate-800 bg-white/95 dark:bg-slate-900/95 px-3 sm:px-5 backdrop-blur-md transition-colors gap-2">
      {/* Brand logo & Workspace/Service Switcher Dropdown (API 工作区显示服务切换，其余工作区保持纯净品牌栏) */}
      {isApiWorkspace ? (
      <div className="relative min-w-0 max-w-full lg:justify-self-start" ref={serviceMenuRef}>
        <button
          type="button"
          onClick={() => {
            const next = !isServiceMenuOpen
            setIsServiceMenuOpen(next)
            if (!next) setServiceSearch('')
          }}
          className="group flex max-w-full min-w-0 items-center gap-2 sm:gap-2.5 px-2 py-1 -ml-1 rounded-xl hover:bg-slate-100/90 dark:hover:bg-slate-800/80 transition-all cursor-pointer text-left border border-transparent hover:border-slate-200/80 dark:hover:border-slate-750"
            title="点击切换当前服务（腾讯云 / 阿里云 / OpenAPI / 自定义 HTTP）"
        >
          {/* Logo App Icon with dynamic gradient */}
          <div
            className={`flex h-8 w-8 sm:h-9 sm:w-9 items-center justify-center rounded-xl text-white shadow-md shrink-0 transition-transform group-hover:scale-105 ${
              isOpenApiActive || isCustomRpcActive || activeService.badgeColor === 'purple'
                ? 'bg-gradient-to-tr from-purple-600 to-violet-600 shadow-purple-500/20'
                : isAliyunActive
                ? 'bg-gradient-to-tr from-orange-500 to-amber-500 shadow-orange-500/20'
                : activeService.badgeColor === 'emerald'
                ? 'bg-gradient-to-tr from-emerald-600 to-teal-600 shadow-emerald-500/20'
                : 'bg-gradient-to-tr from-blue-600 to-indigo-600 shadow-blue-500/20'
            }`}
          >
            {isOpenApiActive || isCustomRpcActive ? (
              <Globe className="h-4 w-4 sm:h-5 sm:w-5" />
            ) : isAliyunActive ? (
              <Cloud className="h-4 w-4 sm:h-5 sm:w-5" />
            ) : activeService.iconName === 'video' ? (
              <Video className="h-4 w-4 sm:h-5 sm:w-5" />
            ) : (
              <Terminal className="h-4 w-4 sm:h-5 sm:w-5" />
            )}
          </div>

          {/* Title, Badge & Dropdown Chevron */}
          <div className="min-w-0">
            <div className="flex items-center gap-1.5 sm:gap-2">
              <span className="text-xs sm:text-sm font-bold tracking-tight text-slate-900 dark:text-slate-100 whitespace-nowrap">
                Nova Studio
              </span>
              <span className="hidden md:inline max-w-[120px] 2xl:max-w-[190px] truncate text-xs font-semibold text-slate-500 dark:text-slate-400">
                · {activeService.shortName || activeService.name}
              </span>
              <Badge
                variant="secondary"
                className={`font-mono text-[9px] px-1.5 py-0 border ${getServiceBadgeClasses(activeService.badgeColor)}`}
              >
                {activeService.tag}
              </Badge>
              <ChevronDown
                className={`h-3.5 w-3.5 text-slate-400 group-hover:text-slate-700 dark:group-hover:text-slate-200 transition-transform duration-200 ${
                  isServiceMenuOpen ? 'rotate-180' : ''
                }`}
              />
            </div>
            <p className="hidden xl:block text-[10px] text-slate-400 dark:text-slate-500 font-medium leading-none mt-0.5">
              {isOpenApiActive
                ? `OpenAPI · ${serviceApisCount} 个接口`
                : isCustomRpcActive
                ? `自定义 HTTP / RPC · ${serviceApisCount} 个接口`
                : isAliyunActive
                ? `${activeProtoCaps?.display_name || '阿里云 ACS3'} · ${serviceApisCount} 个接口`
                : activeService.protocol === 'api3'
                ? `腾讯云 API 3.0 · ${serviceApisCount} 个接口`
                : `腾讯云 REST API · ${serviceApisCount} 个接口`}
            </p>
          </div>
        </button>

        {/* Service Dropdown Menu Popup positioned directly under Logo */}
        {isServiceMenuOpen && (
          <div className="absolute left-0 top-full mt-2 w-80 sm:w-96 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-1.5 shadow-xl shadow-slate-900/10 dark:shadow-slate-950/60 z-50 animate-in fade-in zoom-in-95 duration-150">
            <div className="flex items-center justify-between px-3 py-2 border-b border-slate-100 dark:border-slate-800">
              <span className="text-xs font-bold text-slate-700 dark:text-slate-300">切换服务</span>
              <span className="text-[10px] font-mono text-slate-400 dark:text-slate-500">
                {availableServices.length} 个服务
              </span>
            </div>

            {showServiceSearch && (
              <div className="px-2 pt-2 pb-1">
                <div className="relative flex items-center">
                  <Search className="absolute left-2.5 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
                  <input
                    type="text"
                    value={serviceSearch}
                    onChange={(e) => setServiceSearch(e.target.value)}
                    placeholder="按服务名称、service_id 或地址过滤..."
                    className="w-full h-8 pl-8 pr-7 rounded-lg bg-slate-50 dark:bg-slate-950 border border-slate-200 dark:border-slate-800 text-xs text-slate-800 dark:text-slate-200 focus:outline-hidden focus:border-blue-500"
                  />
                  {serviceSearch && (
                    <button
                      type="button"
                      onClick={() => setServiceSearch('')}
                      className="absolute right-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              </div>
            )}

            <div className="max-h-96 overflow-y-auto py-1 space-y-2">
              {filteredServices.length === 0 ? (
                <div className="py-6 text-center text-xs text-slate-400">
                  未匹配到与「{serviceSearch}」相关的服务
                </div>
              ) : (
                <>
                  {tencentServices.length > 0 && (
                    <div className="space-y-0.5">
                      <div className="px-2.5 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400 dark:text-slate-500 flex items-center justify-between">
                        <span>☁️ 腾讯云服务</span>
                        <span className="font-mono">{tencentServices.length}</span>
                      </div>
                      {tencentServices.map((service) => {
                        const isActive = service.id === activeServiceId
                        const count = apis.filter((a) => (a.service_type || 'im') === service.id).length || service.api_count || 0
                        const isEmerald = service.badgeColor === 'emerald'

                        return (
                          <button
                            key={service.id}
                            type="button"
                            onClick={() => handleSelectService(service.id)}
                            className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                              isActive
                                ? isEmerald
                                  ? 'bg-emerald-50/80 dark:bg-emerald-950/40 text-emerald-950 dark:text-emerald-200 border-l-2 border-l-emerald-500 font-medium'
                                  : 'bg-blue-50/80 dark:bg-blue-950/40 text-blue-950 dark:text-blue-200 border-l-2 border-l-blue-500 font-medium'
                                : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                            }`}
                          >
                            <div className="flex items-center gap-2.5 min-w-0 flex-1">
                              <div className="w-4 shrink-0 flex items-center justify-center">
                                {isActive && (
                                  <Check
                                    className={`h-4 w-4 ${
                                      isEmerald
                                        ? 'text-emerald-600 dark:text-emerald-400'
                                        : 'text-blue-600 dark:text-blue-400'
                                    }`}
                                  />
                                )}
                              </div>

                              <div
                                className={`h-7 w-7 rounded-lg flex items-center justify-center shrink-0 ${
                                  isEmerald
                                    ? 'bg-emerald-100 dark:bg-emerald-950/80 text-emerald-600 dark:text-emerald-400'
                                    : 'bg-blue-100 dark:bg-blue-950/80 text-blue-600 dark:text-blue-400'
                                }`}
                              >
                                {service.iconName === 'video' ? <Video className="h-3.5 w-3.5" /> : service.iconName === 'message' ? <MessageSquare className="h-3.5 w-3.5" /> : <Server className="h-3.5 w-3.5" />}
                              </div>

                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-1.5">
                                  <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                                    {service.name}
                                  </span>
                                  <span
                                    className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border ${getServiceBadgeClasses(service.badgeColor)}`}
                                  >
                                    {service.tag}
                                  </span>
                                </div>
                                <p className="text-[11px] text-slate-400 dark:text-slate-500 line-clamp-1 mt-0.5">
                                  {service.description}
                                </p>
                              </div>

                              <Badge variant="outline" className="font-mono text-[10px] shrink-0 ml-1">
                                {count} APIs
                              </Badge>
                            </div>
                          </button>
                        )
                      })}
                    </div>
                  )}

                  {aliyunServices.length > 0 && (
                    <div className="space-y-0.5 pt-1 border-t border-slate-100 dark:border-slate-800/80">
                      <div className="px-2.5 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-orange-600 dark:text-orange-400 flex items-center justify-between">
                        <span>☁️ 阿里云服务 (ACS3)</span>
                        <span className="font-mono">{aliyunServices.length}</span>
                      </div>
                      {aliyunServices.map((service) => {
                        const isActive = service.id === activeServiceId
                        const count = getServiceApiCount(service)
                        return (
                          <button
                            key={service.id}
                            type="button"
                            onClick={() => handleSelectService(service.id)}
                            className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                              isActive
                                ? 'bg-orange-50/90 dark:bg-orange-950/40 text-orange-950 dark:text-orange-200 border-l-2 border-l-orange-500 font-medium'
                                : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                            }`}
                          >
                            <div className="flex items-center gap-2.5 min-w-0 flex-1">
                              <div className="w-4 shrink-0 flex items-center justify-center">
                                {isActive && <Check className="h-4 w-4 text-orange-600 dark:text-orange-400" />}
                              </div>
                              <div className="h-7 w-7 rounded-lg flex items-center justify-center shrink-0 bg-orange-100 dark:bg-orange-950/80 text-orange-600 dark:text-orange-400">
                                <Cloud className="h-3.5 w-3.5" />
                              </div>
                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-1.5">
                                  <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                                    {service.name}
                                  </span>
                                  <span className="px-1 py-0.2 rounded text-[9px] font-mono font-bold border bg-orange-50 dark:bg-orange-950/60 text-orange-700 dark:text-orange-300 border-orange-200 dark:border-orange-800">
                                    {service.tag}
                                  </span>
                                </div>
                                <p className="text-[11px] text-slate-400 dark:text-slate-500 line-clamp-1 mt-0.5">
                                  {service.description}
                                </p>
                              </div>
                              <Badge variant="outline" className="font-mono text-[10px] shrink-0 ml-1 border-orange-200 dark:border-orange-800 text-orange-700 dark:text-orange-300">
                                {count} APIs
                              </Badge>
                            </div>
                          </button>
                        )
                      })}
                    </div>
                  )}

                  {openApiServicesMatched.length > 0 && (
                    <div className="space-y-1 pt-1 border-t border-slate-100 dark:border-slate-800/80">
                      <div className="px-2.5 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-purple-600 dark:text-purple-400 flex items-center justify-between">
                        <span>🔌 内部与自定义服务</span>
                        <span className="font-mono">{openApiServices.length}</span>
                      </div>

                      {openApiGroups.length > 0 && (
                        <div className="px-2 pb-1 flex items-center gap-1 flex-wrap">
                          <button
                            type="button"
                            onClick={() => setOpenApiGroupFilter('__all__')}
                            className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors cursor-pointer ${
                              openApiGroupFilter === '__all__'
                                ? 'bg-purple-600 text-white'
                                : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                            }`}
                          >
                            全部
                          </button>
                          {openApiGroups.map((grp) => (
                            <button
                              key={grp}
                              type="button"
                              onClick={() => setOpenApiGroupFilter(grp)}
                              className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors cursor-pointer ${
                                openApiGroupFilter === grp
                                  ? 'bg-purple-600 text-white'
                                  : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                              }`}
                            >
                              {grp}
                            </button>
                          ))}
                          {hasUngroupedOpenApi && (
                            <button
                              type="button"
                              onClick={() => setOpenApiGroupFilter('__ungrouped__')}
                              className={`px-2 py-0.5 rounded-md text-[10px] font-medium transition-colors cursor-pointer ${
                                openApiGroupFilter === '__ungrouped__'
                                  ? 'bg-purple-600 text-white'
                                  : 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                              }`}
                            >
                              未分组
                            </button>
                          )}
                        </div>
                      )}

                      {openApiServices.length === 0 ? (
                        <div className="px-3 py-2 text-[11px] text-slate-400">该分组下暂无匹配服务</div>
                      ) : (
                      openApiServices.map((service) => {
                        const isActive = service.id === activeServiceId
                        const count = getServiceApiCount(service)
                        return (
                          <button
                            key={service.id}
                            type="button"
                            onClick={() => handleSelectService(service.id)}
                            className={`w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors cursor-pointer ${
                              isActive
                                ? 'bg-purple-50/90 dark:bg-purple-950/40 text-purple-950 dark:text-purple-200 border-l-2 border-l-purple-500 font-medium'
                                : 'hover:bg-slate-50 dark:hover:bg-slate-800/80 text-slate-700 dark:text-slate-300'
                            }`}
                          >
                            <div className="flex items-center gap-2.5 min-w-0 flex-1">
                              <div className="w-4 shrink-0 flex items-center justify-center">
                                {isActive && <Check className="h-4 w-4 text-purple-600 dark:text-purple-400" />}
                              </div>

                              <div className="h-7 w-7 rounded-lg flex items-center justify-center shrink-0 bg-purple-100 dark:bg-purple-950/80 text-purple-600 dark:text-purple-400">
                                <Globe className="h-3.5 w-3.5" />
                              </div>

                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-1 flex-wrap">
                                  <span className="text-xs font-semibold truncate text-slate-800 dark:text-slate-200">
                                    {service.name}
                                  </span>
                                  {service.businessGroup && (
                                    <span className="px-1 py-0.2 rounded text-[9px] font-medium bg-indigo-50 dark:bg-indigo-950/60 text-indigo-700 dark:text-indigo-300 border border-indigo-200 dark:border-indigo-800">
                                      {service.businessGroup}
                                    </span>
                                  )}
                                  {service.activeEnvTag && (
                                    <span className={`px-1 py-0.2 rounded text-[9px] font-mono font-bold border ${getTagBadgeStyle(service.activeEnvTag)}`}>
                                      {service.activeEnvTag}
                                    </span>
                                  )}
                                </div>
                                <div className="flex items-center gap-1.5 mt-0.5 min-w-0">
                                  <p className="text-[11px] text-slate-400 dark:text-slate-500 truncate font-mono">
                                    {service.baseUrl ? getBaseUrlHost(service.baseUrl) : service.id}
                                  </p>
                                  {(service.tags || []).slice(0, 2).map((tag) => (
                                    <span
                                      key={tag}
                                      className="px-1 rounded text-[9px] bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 shrink-0"
                                    >
                                      #{tag}
                                    </span>
                                  ))}
                                </div>
                              </div>

                              <Badge variant="outline" className="font-mono text-[10px] shrink-0 ml-1 border-purple-200 dark:border-purple-800 text-purple-700 dark:text-purple-300">
                                {count} APIs
                              </Badge>
                            </div>
                          </button>
                        )
                      })
                      )}
                    </div>
                  )}
                </>
              )}
            </div>

            <div className="border-t border-slate-100 dark:border-slate-800 pt-1.5 mt-1">
              <button
                type="button"
                onClick={() => {
                  setIsServiceMenuOpen(false)
                  setServiceSearch('')
                  useApiStore.getState().setSettingsTarget({ section: 'services' })
                  setActiveTab('settings')
                }}
                className="w-full flex items-center justify-between px-3 py-1.5 rounded-lg text-xs font-medium text-purple-600 dark:text-purple-400 hover:bg-purple-50 dark:hover:bg-purple-950/40 transition-colors cursor-pointer"
              >
                <span className="flex items-center gap-1.5">
                  <Link2 className="h-3.5 w-3.5" />
                  <span>管理服务配置与账号凭据</span>
                </span>
                <span className="text-[10px] text-slate-400">设置页 →</span>
              </button>
            </div>
          </div>
        )}
      </div>
      ) : (
      <div className="flex items-center gap-2 sm:gap-2.5 px-2 py-1 -ml-1 min-w-0 max-w-full lg:justify-self-start select-none">
        <div
          className={`flex h-8 w-8 sm:h-9 sm:w-9 items-center justify-center rounded-xl text-white shadow-md shrink-0 ${
            activeTab === 'knowledge'
              ? 'bg-gradient-to-tr from-sky-600 to-cyan-500 shadow-sky-500/20'
              : activeTab === 'settings'
              ? 'bg-gradient-to-tr from-slate-700 to-slate-600 shadow-slate-500/20'
              : 'bg-gradient-to-tr from-blue-600 to-indigo-600 shadow-blue-500/20'
          }`}
        >
          {activeTab === 'knowledge' ? (
            <Database className="h-4 w-4 sm:h-5 sm:w-5" />
          ) : activeTab === 'settings' ? (
            <Settings className="h-4 w-4 sm:h-5 sm:w-5" />
          ) : (
            <Bot className="h-4 w-4 sm:h-5 sm:w-5" />
          )}
        </div>
        <div className="min-w-0">
          <div className="flex items-center gap-1.5 sm:gap-2">
            <span className="text-xs sm:text-sm font-bold tracking-tight text-slate-900 dark:text-slate-100 whitespace-nowrap">
              Nova Studio
            </span>
          </div>
          <p className="hidden xl:block text-[10px] text-slate-400 dark:text-slate-500 font-medium leading-none mt-0.5">
            {activeTab === 'knowledge'
              ? '共享知识库中心'
              : activeTab === 'settings'
              ? '系统配置与平台治理'
              : '智能助手工作台'}
          </p>
        </div>
      </div>
      )}

      {/* Center Navigation Tabs (桌面端 Apifox / Postman 风格导航，屏幕小于 1024px 收纳到底部原生栏) */}
      <nav className="hidden lg:flex lg:justify-self-center items-center gap-1 rounded-xl bg-slate-100/90 dark:bg-slate-950/70 p-1 border border-slate-200/60 dark:border-slate-800 shadow-inner shrink-0">
        <button
          onClick={() => setActiveTab('sandbox')}
          onMouseEnter={() => onPrefetchTab?.('sandbox')}
          onFocus={() => onPrefetchTab?.('sandbox')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'sandbox'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Terminal className="h-3.5 w-3.5" />
          <span>接口调试</span>
        </button>

        <button
          onClick={() => setActiveTab('docs')}
          onMouseEnter={() => onPrefetchTab?.('docs')}
          onFocus={() => onPrefetchTab?.('docs')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'docs'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <BookOpen className="h-3.5 w-3.5" />
          <span>文档中心</span>
        </button>

        <button
          onClick={() => setActiveTab('batch')}
          onMouseEnter={() => onPrefetchTab?.('batch')}
          onFocus={() => onPrefetchTab?.('batch')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'batch'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Layers className="h-3.5 w-3.5" />
          <span>批量调用</span>
        </button>

        <button
          onClick={() => setActiveTab('agent')}
          onMouseEnter={() => onPrefetchTab?.('agent')}
          onFocus={() => onPrefetchTab?.('agent')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'agent'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Bot className="h-3.5 w-3.5 text-blue-500" />
          <span>智能助手</span>
          <span className="h-1.5 w-1.5 rounded-full bg-blue-500 animate-pulse" />
        </button>

        <button
          onClick={() => setActiveTab('knowledge')}
          onMouseEnter={() => onPrefetchTab?.('knowledge')}
          onFocus={() => onPrefetchTab?.('knowledge')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'knowledge'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Database className="h-3.5 w-3.5" />
          <span>知识库</span>
        </button>

        <button
          onClick={() => setActiveTab('settings')}
          onMouseEnter={() => onPrefetchTab?.('settings')}
          onFocus={() => onPrefetchTab?.('settings')}
          className={`flex items-center gap-1.5 rounded-lg px-2.5 xl:px-3.5 py-1.5 text-xs font-semibold transition-colors duration-150 cursor-pointer border ${
            activeTab === 'settings'
              ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 shadow-xs dark:shadow-sm border-slate-200/60 dark:border-slate-700'
              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-200/50 dark:hover:bg-slate-800/50 border-transparent'
          }`}
        >
          <Settings className="h-3.5 w-3.5" />
          <span>系统配置</span>
        </button>
      </nav>

      {/* Right status & tools */}
      <div className="flex items-center justify-end gap-1.5 sm:gap-2.5 min-w-0 max-w-full lg:justify-self-end">
        {isApiWorkspace && (
          <UnifiedEnvSwitcher
            activeService={activeService}
            onNavigateSettings={() => setActiveTab('settings')}
            getTagBadgeStyle={getTagBadgeStyle}
            isProductionEnvTag={isProductionEnvTag}
          />
        )}

        {/* Global Command Palette Trigger (⌘K) */}
        <button
          type="button"
          onClick={() => window.dispatchEvent(new CustomEvent('nova:open-command-palette'))}
          title="打开全局命令面板 (⌘K / Ctrl+K)"
          aria-label="打开全局命令面板"
          className="hidden sm:inline-flex items-center gap-1.5 h-8 px-2.5 rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-850 text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-white dark:hover:bg-slate-750 transition-all cursor-pointer shadow-2xs shrink-0 text-[11px]"
        >
          <Search className="h-3.5 w-3.5" />
          <span className="hidden xl:inline">跳转</span>
          <kbd className="rounded bg-slate-200/70 dark:bg-slate-800 px-1 py-0.5 text-[9px] font-mono text-slate-500 dark:text-slate-400 leading-none">
            ⌘K
          </kbd>
        </button>

        {/* Theme Mode Toggle Button */}
        <button
          type="button"
          onClick={toggleTheme}
          title={isDark ? '当前为深色模式，点击切换为明亮模式' : '当前为明亮模式，点击切换为深色模式'}
          className="flex h-8 w-8 items-center justify-center rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-850 text-slate-600 dark:text-slate-300 hover:text-orange-600 dark:hover:text-amber-400 hover:bg-white dark:hover:bg-slate-750 transition-all cursor-pointer shadow-2xs shrink-0"
        >
          {isDark ? (
            <Sun className="h-4 w-4 text-amber-400 transition-transform duration-300 rotate-0 hover:rotate-45" />
          ) : (
            <Moon className="h-4 w-4 text-slate-600 hover:text-indigo-600 transition-transform duration-300" />
          )}
        </button>

        {/* Official / Spec Doc Link (仅在 API 工作区且存在 docUrl 或阿里云内置文档入口时展示) */}
        {isApiWorkspace && (() => {
          const safeDocUrl = safeHttpUrl(activeService.docUrl || (isAliyunActive ? 'https://next.api.aliyun.com' : ''))
          if (!safeDocUrl) return null
          return (
          <a
            href={safeDocUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="hidden lg:flex items-center gap-1 text-xs font-medium text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 transition-colors shrink-0"
          >
            <span>
              {isOpenApiActive
                ? 'OpenAPI 规范'
                : isAliyunActive
                ? '阿里云文档'
                : getServiceProtocolMeta(activeService).isExternal
                ? '外部文档'
                : '官方文档'}
            </span>
            <ExternalLink className="h-3 w-3" />
          </a>
          )
        })()}
      </div>

    </header>
  )
}
