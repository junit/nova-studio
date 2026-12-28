import React, { useEffect, useMemo, useState } from 'react'
import { safeHttpUrl } from '@/lib/safe-url'
import {
  BookOpen,
  ExternalLink,
  Globe,
  Layers,
  Loader2,
  PanelLeftOpen,
  RefreshCw,
  Settings,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  ApiMeta,
  DEFAULT_CLOUD_SERVICES,
  useApiStore,
} from '@/stores/apiStore'
import { resolveProtocolUiAdapter } from '@/lib/protocol-ui-adapters'
import {
  buildDocExampleTabPatch,
  resolveApiProtocol,
  resolveProtocolCapabilities,
} from '@/lib/workbench-protocol'
import { ApiDocsViewer } from '@/components/panels/ApiDocsViewer'
import { CommonSpecsViewer } from '@/components/panels/CommonSpecsViewer'
import { ResizableSidebarLayout } from '@/components/common/ApiSidebarShell'
import { DocsSidebarTree } from '@/components/panels/docs/DocsSidebarTree'
import { DocSyncModal } from '@/components/panels/docs/DocSyncModal'
import { useDocSync } from '@/components/panels/docs/useDocSync'
import type { ExampleItem } from '@/components/panels/docs/types'

interface DocsCenterPanelProps {
  onNavigateToSandbox?: (api: ApiMeta) => void
  onNavigateToSettings?: () => void
}

export const DocsCenterPanel: React.FC<DocsCenterPanelProps> = ({
  onNavigateToSandbox,
  onNavigateToSettings,
}) => {
  const {
    apis,
    activeApi,
    openTab,
    showToast,
    fetchApis,
    fetchServices,
    activeServiceId,
    cloudServices,
    loadingServiceApis,
    attemptedServices,
    sidebarWidth,
    setSidebarWidth,
  } = useApiStore()

  const availableServices =
    cloudServices && cloudServices.length > 0 ? cloudServices : DEFAULT_CLOUD_SERVICES

  const currentService = useMemo(
    () => availableServices.find((s) => s.id === activeServiceId) || availableServices[0],
    [availableServices, activeServiceId]
  )

  const currentServiceApis = useMemo(
    () => apis.filter((a) => (a.service_type || 'im') === activeServiceId),
    [apis, activeServiceId]
  )

  const isServiceApisLoading = Boolean(
    loadingServiceApis[activeServiceId] ||
      (!attemptedServices[activeServiceId] && currentServiceApis.length === 0)
  )

  const protocol = resolveApiProtocol(currentServiceApis[0] || null, currentService)
  const caps = resolveProtocolCapabilities(currentServiceApis[0] || null, currentService)
  const adapter = useMemo(() => resolveProtocolUiAdapter(protocol, caps), [protocol, caps])
  const docConfig = useMemo(
    () => adapter.getDocConfig(currentServiceApis[0] || null, currentService),
    [adapter, currentServiceApis, currentService]
  )
  const usesPathSubtitle = caps.supports_path_params || caps.supports_query_params

  const [selectedApiId, setSelectedApiId] = useState<string | null>(null)
  const [isSidebarOpen, setIsSidebarOpen] = useState(true)
  const [docViewMode, setDocViewMode] = useState<'apis' | 'common_specs'>('apis')
  const [showBatchModal, setShowBatchModal] = useState(false)
  const [isSyncingOpenApi, setIsSyncingOpenApi] = useState(false)
  const [docRefreshToken, setDocRefreshToken] = useState(0)

  const docSync = useDocSync({
    serviceId: currentService.id,
    serviceName: currentService.name,
    enabled: docConfig.supportsDocScraper,
    treeSyncKind: docConfig.supportsTreeSync,
    onIdleAfterSync: () => setDocRefreshToken((n) => n + 1),
  })

  // Switch away from common_specs whenever the current service does not support it
  useEffect(() => {
    if (!docConfig.supportsCommonSpecs) {
      setDocViewMode('apis')
    }
  }, [currentService.id, docConfig.supportsCommonSpecs])

  // Keep a valid selected API for the active service so the right pane opens immediately
  useEffect(() => {
    if (currentServiceApis.length === 0) {
      setSelectedApiId(null)
      return
    }
    if (selectedApiId && currentServiceApis.some((a) => a.api_id === selectedApiId)) {
      return
    }
    if (
      activeApi &&
      (activeApi.service_type || 'im') === activeServiceId &&
      currentServiceApis.some((a) => a.api_id === activeApi.api_id)
    ) {
      setSelectedApiId(activeApi.api_id)
      return
    }
    setSelectedApiId(currentServiceApis[0].api_id)
  }, [activeServiceId, currentServiceApis, activeApi, selectedApiId])

  const selectedApi = useMemo(
    () => currentServiceApis.find((a) => a.api_id === selectedApiId) || null,
    [currentServiceApis, selectedApiId]
  )

  const handleSyncOpenApiSpec = async () => {
    if (isSyncingOpenApi) return
    if (!currentService.docUrl) {
      showToast(
        {
          type: 'info',
          message: '该服务通过本地文件导入，请前往「系统配置」上传新文档更新。',
          actionLabel: '前往配置',
          onAction: onNavigateToSettings,
        },
        5000
      )
      return
    }
    setIsSyncingOpenApi(true)
    try {
      const res = await fetch(
        `/api/openapi/services/${encodeURIComponent(currentService.id)}/sync`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        }
      )
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        showToast({ type: 'error', message: data.detail || 'OpenAPI Spec 同步失败' }, 4000)
        return
      }
      await Promise.all([fetchServices(), fetchApis()])
      const diff = data.diff || {}
      showToast(
        {
          type: 'success',
          message: `${currentService.name} Spec 同步完成：新增 ${diff.added ?? 0} / 更新 ${
            diff.updated ?? 0
          }，保留高危标记 ${diff.preserved_high_risk ?? 0} 条`,
        },
        4500
      )
    } catch (e: any) {
      showToast({ type: 'error', message: e?.message || 'OpenAPI Spec 同步失败' }, 4000)
    } finally {
      setIsSyncingOpenApi(false)
    }
  }

  const handleGoToDebug = (targetApi: ApiMeta, example?: ExampleItem) => {
    if (example) {
      const result = buildDocExampleTabPatch(targetApi, currentService, example)
      openTab(targetApi, result.patch)
      showToast({ type: result.toastType, message: result.toastMessage })
    } else {
      openTab(targetApi)
    }
    onNavigateToSandbox?.(targetApi)
  }

  const handleSelectApi = (api: ApiMeta) => {
    setSelectedApiId(api.api_id)
    setDocViewMode('apis')
    if (typeof window !== 'undefined' && window.innerWidth < 768) {
      setIsSidebarOpen(false)
    }
  }

  const showSidebar = docViewMode === 'apis' && isSidebarOpen

  return (
    <div className="flex h-full w-full overflow-hidden bg-slate-50/40 dark:bg-slate-950">
      <ResizableSidebarLayout
        isOpen={showSidebar}
        sidebarWidth={sidebarWidth}
        onResize={setSidebarWidth}
        onCloseMobile={() => setIsSidebarOpen(false)}
        sidebar={
          <DocsSidebarTree
            service={currentService}
            apis={currentServiceApis}
            isLoading={isServiceApisLoading}
            selectedApiId={selectedApiId}
            onSelectApi={handleSelectApi}
            onCollapse={() => setIsSidebarOpen(false)}
            docSourceKind={docConfig.sourceKind}
            usesPathSubtitle={usesPathSubtitle}
            summary={docSync.summary}
          />
        }
      >
        {/* 右侧精简顶部工具栏（与接口调试左右全高分栏一致） */}
        <header className="shrink-0 h-11 px-3 sm:px-4 bg-white dark:bg-slate-900 border-b border-slate-200/80 dark:border-slate-800 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            {docViewMode === 'apis' && !isSidebarOpen && (
              <button
                type="button"
                onClick={() => setIsSidebarOpen(true)}
                className="p-1.5 rounded-lg border border-slate-200 dark:border-slate-750 bg-slate-50 dark:bg-slate-850 text-slate-600 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 transition-colors cursor-pointer shrink-0"
                title="展开接口目录栏"
              >
                <PanelLeftOpen className="h-3.5 w-3.5" />
              </button>
            )}

            <div className="flex items-center gap-2 min-w-0">
              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-100 dark:bg-slate-800 text-slate-800 dark:text-slate-200 text-xs font-semibold border border-slate-200/80 dark:border-slate-700 shrink-0">
                {docConfig.sourceKind === 'openapi_spec' ? (
                  <Globe className="h-3.5 w-3.5 text-purple-600 dark:text-purple-400" />
                ) : (
                  <BookOpen className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
                )}
                <span>{currentService.name}</span>
                <span className="text-[10px] font-medium text-slate-500 dark:text-slate-400 hidden sm:inline">
                  · {docConfig.libraryBadgeLabel}
                </span>
              </span>

              {currentService.baseUrl && (
                <span
                  className="hidden xl:inline font-mono text-[11px] text-slate-500 dark:text-slate-400 truncate max-w-xs"
                  title={currentService.baseUrl}
                >
                  {currentService.baseUrl}
                </span>
              )}
            </div>

            {docConfig.supportsCommonSpecs && (
              <div className="flex items-center gap-0.5 p-0.5 rounded-lg bg-slate-100 dark:bg-slate-800 border border-slate-200/90 dark:border-slate-700 text-xs font-semibold shrink-0">
                <button
                  type="button"
                  onClick={() => setDocViewMode('apis')}
                  className={`px-2.5 py-1 rounded-md transition-all cursor-pointer ${
                    docViewMode === 'apis'
                      ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                      : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  接口文档
                </button>
                <button
                  type="button"
                  onClick={() => setDocViewMode('common_specs')}
                  className={`flex items-center gap-1 px-2.5 py-1 rounded-md transition-all cursor-pointer ${
                    docViewMode === 'common_specs'
                      ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-400 shadow-2xs font-bold'
                      : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  <span>公共规范</span>
                  <Badge
                    variant="outline"
                    className="text-[9px] py-0 px-1 bg-blue-50 dark:bg-blue-950 text-blue-600 dark:text-blue-400 border-blue-200 dark:border-blue-800 hidden md:inline-flex"
                  >
                    3.0
                  </Badge>
                </button>
              </div>
            )}
          </div>

          {/* 右侧：按协议能力动态展示的操作区 */}
          <div className="flex items-center gap-2 shrink-0">
            {docConfig.supportsSpecSync && (
              <>
                <Button
                  size="sm"
                  onClick={() => void handleSyncOpenApiSpec()}
                  disabled={isSyncingOpenApi}
                  className="h-7.5 text-xs bg-purple-600 hover:bg-purple-500 text-white font-semibold gap-1.5 cursor-pointer"
                  title={
                    currentService.docUrl
                      ? `从 ${currentService.docUrl} 同步最新 OpenAPI 规范`
                      : '前往配置页更新规范文件'
                  }
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${isSyncingOpenApi ? 'animate-spin' : ''}`} />
                  <span className="hidden sm:inline">
                    {isSyncingOpenApi ? '同步中...' : '同步规范'}
                  </span>
                </Button>
                {onNavigateToSettings && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={onNavigateToSettings}
                    className="h-7.5 text-xs border-slate-200 dark:border-slate-750 text-slate-700 dark:text-slate-200 gap-1.5 cursor-pointer"
                  >
                    <Settings className="h-3.5 w-3.5 text-purple-600 dark:text-purple-400" />
                    <span className="hidden md:inline">服务配置</span>
                  </Button>
                )}
              </>
            )}

            {docConfig.supportsDocScraper && docViewMode === 'apis' && (
              <>
                {docSync.syncStatus?.is_running ? (
                  <div className="flex items-center gap-2">
                    <span className="hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-blue-50 dark:bg-blue-950/50 border border-blue-200 dark:border-blue-900 text-[11px] font-mono text-blue-700 dark:text-blue-300">
                      <RefreshCw className="h-3 w-3 animate-spin" />
                      <span>
                        {docSync.syncStatus.completed}/{docSync.syncStatus.total} (
                        {docSync.syncStatus.percent}%)
                      </span>
                    </span>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => void docSync.cancelBatchSync()}
                      className="h-7.5 text-xs border-rose-200 dark:border-rose-800 text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/50 font-semibold cursor-pointer"
                    >
                      终止同步
                    </Button>
                  </div>
                ) : (
                  <>
                    {docConfig.supportsTreeSync && (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => void docSync.syncCatalogTree()}
                        disabled={docSync.isSyncingTree}
                        className="h-7.5 text-xs border-slate-200 dark:border-slate-750 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 font-medium gap-1.5 cursor-pointer"
                        title={`同步${currentService.name}最新官方接口目录`}
                      >
                        <RefreshCw
                          className={`h-3.5 w-3.5 ${docSync.isSyncingTree ? 'animate-spin' : ''}`}
                        />
                        <span className="hidden md:inline">
                          {docSync.isSyncingTree ? '同步目录中...' : '同步目录'}
                        </span>
                      </Button>
                    )}
                    <Button
                      size="sm"
                      onClick={() => {
                        setShowBatchModal(true)
                        void docSync.pollStatus({ refreshSummaryOnIdle: false })
                        void docSync.fetchSummary()
                      }}
                      className="h-7.5 text-xs bg-blue-600 hover:bg-blue-500 text-white font-semibold gap-1.5 cursor-pointer"
                    >
                      <Layers className="h-3.5 w-3.5" />
                      <span className="hidden sm:inline">批量同步</span>
                      {docSync.syncStatus && docSync.syncStatus.error_count > 0 ? (
                        <span className="px-1.5 py-0.2 rounded-full text-[10px] font-mono bg-rose-500 text-white">
                          失败 {docSync.syncStatus.error_count}
                        </span>
                      ) : (
                        docSync.summary && (
                          <span className="text-[10px] font-mono text-blue-100 hidden md:inline">
                            {docSync.summary.synced_percent}%
                          </span>
                        )
                      )}
                    </Button>
                  </>
                )}
              </>
            )}

            {docConfig.sourceKind === 'schema_meta' && onNavigateToSettings && (
              <Button
                variant="outline"
                size="sm"
                onClick={onNavigateToSettings}
                className="h-7.5 text-xs border-slate-200 dark:border-slate-750 text-slate-700 dark:text-slate-200 gap-1.5 cursor-pointer"
              >
                <Settings className="h-3.5 w-3.5 text-indigo-600 dark:text-indigo-400" />
                <span className="hidden sm:inline">服务配置</span>
              </Button>
            )}

            {(() => {
              // 选中接口且内部已有精准官方文档链接时，避免顶栏重复显示
              if (docViewMode === 'apis' && selectedApi && safeHttpUrl(selectedApi.doc_url)) {
                return null
              }
              const safeDocUrl = safeHttpUrl(currentService.docUrl)
              if (!safeDocUrl) return null
              return (
                <a
                  href={safeDocUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 px-2.5 h-7.5 rounded-lg border border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800/80 text-slate-600 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 text-xs font-medium transition-colors shrink-0"
                  title={`在新窗口打开${docConfig.externalDocLabel}`}
                >
                  <span className="hidden lg:inline">{docConfig.externalDocLabel}</span>
                  <ExternalLink className="h-3.5 w-3.5 opacity-80" />
                </a>
              )
            })()}
          </div>
        </header>

        {/* 主体区域 */}
        {docViewMode === 'common_specs' && docConfig.supportsCommonSpecs ? (
          <div className="flex-1 min-h-0 overflow-hidden">
            <CommonSpecsViewer />
          </div>
        ) : (
          <main className="flex-1 min-w-0 h-full overflow-y-auto p-4 sm:p-5 lg:p-6 bg-slate-50/40 dark:bg-slate-950">
            {selectedApi ? (
              <div className="w-full">
                <ApiDocsViewer
                  api={selectedApi}
                  onGoToDebug={() => handleGoToDebug(selectedApi)}
                  onApplyExample={(ex) => handleGoToDebug(selectedApi, ex)}
                  externalSync={docConfig.supportsDocScraper ? docSync : undefined}
                  hideExpandButton={true}
                  refreshToken={docRefreshToken}
                />
              </div>
            ) : isServiceApisLoading ? (
              <div className="h-full flex flex-col items-center justify-center text-slate-400 gap-2">
                <Loader2 className="h-5 w-5 animate-spin text-blue-500" />
                <span className="text-xs">正在加载 {currentService.name} 接口目录...</span>
              </div>
            ) : (
              <div className="h-full flex flex-col items-center justify-center text-center text-slate-400 dark:text-slate-500 gap-3 px-6">
                <BookOpen className="h-10 w-10 opacity-40" />
                <div className="space-y-1">
                  <p className="text-sm font-semibold text-slate-700 dark:text-slate-300">
                    {currentServiceApis.length === 0
                      ? `${currentService.name} 暂无可展示的接口文档`
                      : '请在左侧目录中选择一个接口查看文档'}
                  </p>
                  <p className="text-xs text-slate-400">
                    {currentServiceApis.length === 0
                      ? '请先在服务配置中导入或同步接口定义。'
                      : '支持按名称、路径、方法或 Doc ID 即时搜索筛选。'}
                  </p>
                </div>
                {currentServiceApis.length === 0 && onNavigateToSettings && (
                  <Button
                    type="button"
                    size="sm"
                    onClick={onNavigateToSettings}
                    className="mt-1 h-8 gap-1.5 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
                  >
                    <Settings className="h-3.5 w-3.5" />
                    <span>前往服务配置导入接口</span>
                  </Button>
                )}
              </div>
            )}
          </main>
        )}
      </ResizableSidebarLayout>

      {/* 批量同步弹窗（仅腾讯云爬虫类服务挂载） */}
      {docConfig.supportsDocScraper && (
        <DocSyncModal
          open={showBatchModal}
          onClose={() => setShowBatchModal(false)}
          serviceName={currentService.name}
          summary={docSync.summary}
          syncStatus={docSync.syncStatus}
          syncMode={docSync.syncMode}
          onSyncModeChange={docSync.setSyncMode}
          concurrency={docSync.concurrency}
          onConcurrencyChange={docSync.setConcurrency}
          onStartBatchSync={(force, mode, conc) => void docSync.startBatchSync(force, undefined, mode, conc)}
          onRetryFailed={(ids, opts) => void docSync.retryFailedSync(ids, opts)}
          onCancelBatchSync={() => void docSync.cancelBatchSync()}
        />
      )}
    </div>
  )
}
