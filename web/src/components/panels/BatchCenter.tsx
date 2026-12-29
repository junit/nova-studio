import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Panel, Group, useGroupRef } from 'react-resizable-panels'
import {
  AlertCircle,
  CheckCircle2,
  ChevronUp,
  Clock,
  PanelLeftOpen,
  Play,
  Sparkles,
  X,
} from 'lucide-react'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { ResizableSidebarLayout } from '@/components/common/ApiSidebarShell'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { ResizeHandle } from '@/components/ui/resize-handle'
import { useBatchStore } from '@/stores/batchStore'
import { ApiMeta, useApiStore } from '@/stores/apiStore'
import { useHistoryStore } from '@/stores/historyStore'
import { HistoryPanel } from '@/components/panels/HistoryPanel'
import { downloadWithAuth } from '@/lib/auth'
import { resolveProtocolCapabilities } from '@/lib/workbench-protocol'
import { BatchSidebarTree } from '@/components/panels/batch/BatchSidebarTree'
import {
  BatchTargetSection,
  getApiCategoryInfo,
} from '@/components/panels/batch/BatchTargetSection'
import { BatchDataAndMappingSection } from '@/components/panels/batch/BatchDataAndMappingSection'
import { BatchExecutionControls } from '@/components/panels/batch/BatchExecutionControls'
import { BatchStreamTerminal } from '@/components/panels/batch/BatchStreamTerminal'
import { WorkbenchCopilotModal } from '@/components/panels/workbench/WorkbenchCopilotModal'
import { applyBatchCopilotDraft, buildCopilotApiSpec } from '@/lib/workbench-copilot'

export { getApiCategoryInfo }

export const BatchCenter: React.FC = () => {
  const {
    apiId,
    serviceId,
    environmentId,
    baseTemplateLabel,
    fieldMapping,
    concurrency,
    extractFields,
    preflightResult,
    isPreflighting,
    items,
    delaySec,
    isDryRun,
    activeTaskId,
    isRunning,
    isPaused,
    progress,
    logs,
    presets,
    activePresetId,
    guidance,
    highRiskConfirmed,
    failedItems,
    errorMessage,
    clearError,
    retryFailed,
    setApiId,
    setItems,
    setServiceAndApi,
    setEnvironmentId,
    setFieldMapping,
    setConcurrency,
    setExtractFields,
    clearBaseTemplate,
    runPreflight,
    setDelaySec,
    setDryRun,
    setHighRiskConfirmed,
    loadPresets,
    applyPreset,
    fetchGuidance,
    clearItems,
    clearLogs,
    startBatch,
    pauseBatch,
    resumeBatch,
    stopBatch,
  } = useBatchStore()

  const {
    apis,
    activeServiceId,
    setActiveServiceId,
    cloudServices,
    showToast,
    loadingServiceApis,
    attemptedServices,
    sidebarWidth,
    setSidebarWidth,
  } = useApiStore()

  const activeService = useMemo(
    () => cloudServices.find((s) => s.id === activeServiceId) || null,
    [cloudServices, activeServiceId]
  )
  const batchGroupRef = useGroupRef()
  const prevServiceIdRef = useRef<string | null>(null)
  const mountedSyncRef = useRef(false)

  const currentServiceApis = useMemo(
    () => apis.filter((a) => (a.service_type || 'im') === activeServiceId),
    [apis, activeServiceId]
  )

  const currentServicePresets = useMemo(
    () =>
      presets.filter((p) => {
        if (p.service_type) return p.service_type === activeServiceId
        const targetApi = apis.find((a) => a.api_id === p.api_id)
        if (targetApi) return (targetApi.service_type || 'im') === activeServiceId
        return activeServiceId === 'im'
      }),
    [presets, apis, activeServiceId]
  )

  const isServiceApisLoading = Boolean(
    loadingServiceApis[activeServiceId] ||
      (!attemptedServices[activeServiceId] && currentServiceApis.length === 0)
  )

  const [isSidebarOpen, setIsSidebarOpen] = useState(true)
  const [showStopConfirm, setShowStopConfirm] = useState(false)
  const [isCopilotOpen, setIsCopilotOpen] = useState(false)
  const [batchView, setBatchView] = useState<'runner' | 'history'>('runner')
  const { historyList, fetchHistory } = useHistoryStore()
  const [isTerminalCollapsed, setIsTerminalCollapsed] = useState(false)
  const [isTerminalMaximized, setIsTerminalMaximized] = useState(false)
  const prevTerminalHeightRef = useRef(42)

  // 初次挂载时若从 Workbench 导入了不同服务，优先对齐全局服务视角
  useEffect(() => {
    if (!mountedSyncRef.current) {
      mountedSyncRef.current = true
      if (serviceId && serviceId !== activeServiceId) {
        setActiveServiceId(serviceId)
        prevServiceIdRef.current = serviceId
      } else {
        prevServiceIdRef.current = activeServiceId
      }
    }
    loadPresets()
    fetchHistory()
    if (apiId && (!serviceId || serviceId === activeServiceId)) {
      fetchGuidance(apiId, serviceId || activeServiceId)
    }
  }, [])

  // 响应用户在顶部导航主动切换服务
  useEffect(() => {
    if (!mountedSyncRef.current) return
    if (serviceId && prevServiceIdRef.current === serviceId && activeServiceId !== serviceId) {
      return
    }
    if (prevServiceIdRef.current !== activeServiceId) {
      prevServiceIdRef.current = activeServiceId
    }
    if (currentServiceApis.length > 0) {
      const exists = currentServiceApis.some((a) => a.api_id === apiId)
      if (!exists) {
        setServiceAndApi(activeServiceId, currentServiceApis[0].api_id)
      } else if (serviceId !== activeServiceId) {
        setServiceAndApi(activeServiceId, apiId)
      }
    }
  }, [activeServiceId, currentServiceApis])

  const selectedApi = useMemo(
    () =>
      currentServiceApis.find((a) => a.api_id === apiId) ||
      apis.find((a) => a.api_id === apiId) ||
      currentServiceApis[0] ||
      null,
    [apis, apiId, currentServiceApis]
  )

  const selectedCapabilities = useMemo(
    () => resolveProtocolCapabilities(selectedApi, activeService),
    [selectedApi, activeService]
  )

  const handleSelectApiFromTree = (api: ApiMeta) => {
    setServiceAndApi(activeServiceId, api.api_id)
    setBatchView('runner')
    if (typeof window !== 'undefined' && window.innerWidth < 1024) {
      setIsSidebarOpen(false)
    }
  }

  const handleExportCsv = async (onlyFailed = false) => {
    if (!activeTaskId) return
    try {
      await downloadWithAuth(
        `/api/batch/${activeTaskId}/export/csv${onlyFailed ? '?only_failed=true' : ''}`,
        `${activeTaskId}${onlyFailed ? '_failed' : ''}.csv`
      )
    } catch (error: any) {
      showToast({ type: 'error', message: error.message || '导出失败' })
    }
  }

  const handleToggleTerminalHeight = () => {
    if (!batchGroupRef.current) return
    try {
      const layout = batchGroupRef.current.getLayout()
      const termSize = layout['terminal-panel'] ?? 42
      if (termSize >= 70) {
        const restoreSize =
          prevTerminalHeightRef.current && prevTerminalHeightRef.current < 70
            ? prevTerminalHeightRef.current
            : 42
        batchGroupRef.current.setLayout({
          'config-panel': 100 - restoreSize,
          'terminal-panel': restoreSize,
        })
        setIsTerminalMaximized(false)
      } else {
        prevTerminalHeightRef.current = termSize
        batchGroupRef.current.setLayout({ 'config-panel': 20, 'terminal-panel': 80 })
        setIsTerminalMaximized(true)
      }
    } catch (e) {
      console.warn('Toggle terminal height error:', e)
    }
  }

  const handleStart = () => {
    if (isTerminalCollapsed) setIsTerminalCollapsed(false)
    void startBatch()
  }

  return (
    <div className="flex h-full w-full bg-slate-50/60 dark:bg-slate-950 overflow-hidden">
      <ResizableSidebarLayout
        isOpen={isSidebarOpen}
        sidebarWidth={sidebarWidth}
        onResize={setSidebarWidth}
        onCloseMobile={() => setIsSidebarOpen(false)}
        sidebar={
          <BatchSidebarTree
            service={activeService}
            apis={currentServiceApis}
            presets={currentServicePresets}
            isLoading={isServiceApisLoading}
            selectedApiId={selectedApi?.api_id || null}
            onSelectApi={handleSelectApiFromTree}
            onCollapse={() => setIsSidebarOpen(false)}
          />
        }
      >
        {/* 右侧顶部轻量工具条：展开侧栏 + 任务执行 / 历史台账 */}
        <div className="shrink-0 px-3 sm:px-4 py-1.5 bg-white dark:bg-slate-900 border-b border-slate-200/80 dark:border-slate-800 flex items-center justify-between gap-3 select-none h-11">
          <div className="flex items-center gap-2 min-w-0">
            {!isSidebarOpen && (
              <button
                type="button"
                onClick={() => setIsSidebarOpen(true)}
                className="p-1.5 rounded-lg border border-slate-200 dark:border-slate-750 bg-slate-50 dark:bg-slate-850 text-slate-600 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 transition-colors cursor-pointer shrink-0"
                title="展开接口目录栏"
              >
                <PanelLeftOpen className="h-3.5 w-3.5" />
              </button>
            )}

            <div className="flex items-center rounded-xl bg-slate-100 dark:bg-slate-800/80 p-0.5 border border-slate-200/80 dark:border-slate-750 shadow-inner">
              <button
                type="button"
                onClick={() => setBatchView('runner')}
                className={`flex items-center gap-1.5 px-3 py-1 rounded-lg text-xs font-semibold transition-colors cursor-pointer border ${
                  batchView === 'runner'
                    ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-400 shadow-xs border-slate-200/60 font-bold'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 border-transparent'
                }`}
              >
                <Play className="h-3.5 w-3.5" />
                <span>任务执行</span>
              </button>
              <button
                type="button"
                onClick={() => setBatchView('history')}
                className={`flex items-center gap-1.5 px-3 py-1 rounded-lg text-xs font-semibold transition-colors cursor-pointer border ${
                  batchView === 'history'
                    ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-400 shadow-xs border-slate-200/60 font-bold'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 border-transparent'
                }`}
              >
                <Clock className="h-3.5 w-3.5 text-amber-500" />
                <span>执行历史</span>
                {historyList.length > 0 && (
                  <span className="ml-1 px-1.5 py-0.2 rounded-full text-[10px] font-mono bg-slate-200 dark:bg-slate-600 text-slate-700 dark:text-slate-200 font-bold">
                    {historyList.length}
                  </span>
                )}
              </button>
            </div>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            {batchView === 'runner' && selectedApi && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setIsCopilotOpen(true)}
                className="h-7 gap-1 px-2.5 text-[11px] font-semibold text-violet-700 dark:text-violet-300 border-violet-200 dark:border-violet-800 bg-violet-50/70 hover:bg-violet-100/80 dark:bg-violet-950/40 dark:hover:bg-violet-900/50 cursor-pointer"
                title="AI 批量映射助手（仅生成草稿，绝不自动启动任务）"
              >
                <Sparkles className="h-3 w-3" />
                <span>AI 配映射</span>
              </Button>
            )}
            <div className="hidden sm:flex items-center gap-2 shrink-0">
              {isRunning ? (
                <span className="flex items-center gap-1.5 text-xs font-semibold text-blue-600 dark:text-blue-400 bg-blue-50 dark:bg-blue-950/60 border border-blue-200 dark:border-blue-800 px-2.5 py-1 rounded-lg">
                  <span className="h-2 w-2 rounded-full bg-blue-500 animate-pulse" />
                  <span>
                    任务执行中 ({progress.current}/{progress.total})
                  </span>
                </span>
              ) : activeTaskId ? (
                <span className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
                  <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                  <span>就绪</span>
                </span>
              ) : null}
            </div>
          </div>
        </div>

        {batchView === 'history' ? (
          <div className="flex-1 min-h-0 overflow-hidden">
            <HistoryPanel onSwitchToBatch={() => setBatchView('runner')} isEmbedded />
          </div>
        ) : (
          <div className="flex-1 overflow-hidden relative flex flex-col min-h-0">
            <Group groupRef={batchGroupRef} orientation="vertical" className="flex-1 min-h-0">
              <Panel id="config-panel" defaultSize={58} minSize={25}>
                <div className="flex h-full flex-col overflow-y-auto p-4 space-y-3">
                  {errorMessage && (
                    <div
                      role="alert"
                      className="flex items-center justify-between gap-2 rounded-xl border border-rose-300 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/50 px-3.5 py-2.5 text-xs text-rose-700 dark:text-rose-200"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <AlertCircle className="h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400" />
                        <span className="break-all">{errorMessage}</span>
                      </div>
                      <button
                        type="button"
                        onClick={clearError}
                        className="p-1 rounded-md text-rose-500 hover:bg-rose-200/60 cursor-pointer shrink-0"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  )}

                  <Card className="border-slate-200/90 dark:border-slate-800 dark:bg-slate-900 shadow-xs">
                    <CardContent className="p-3.5 space-y-3">
                      <BatchTargetSection
                        activeServiceId={activeServiceId}
                        activeService={activeService}
                        apiId={apiId}
                        selectedApi={selectedApi}
                        environmentId={environmentId}
                        onEnvironmentChange={setEnvironmentId}
                        baseTemplateLabel={baseTemplateLabel}
                        onClearBaseTemplate={clearBaseTemplate}
                        presets={currentServicePresets}
                        activePresetId={activePresetId}
                        onApplyPreset={(preset) => void applyPreset(preset, true)}
                        onLoadSampleRows={(rows, fileName) => setItems(rows, fileName)}
                        itemsCount={items.length}
                        onClearItems={clearItems}
                        onNotifyError={(msg) => showToast({ type: 'error', message: msg })}
                        onNotifySuccess={(msg) => showToast({ type: 'success', message: msg })}
                      />

                      <BatchDataAndMappingSection
                        selectedApi={selectedApi}
                        capabilities={selectedCapabilities}
                        items={items}
                        fieldMapping={fieldMapping}
                        onFieldMappingChange={setFieldMapping}
                      />

                      <BatchExecutionControls
                        guidance={guidance}
                        delaySec={delaySec}
                        onDelaySecChange={setDelaySec}
                        concurrency={concurrency}
                        onConcurrencyChange={setConcurrency}
                        extractFields={extractFields}
                        onExtractFieldsChange={setExtractFields}
                        isDryRun={isDryRun}
                        onDryRunChange={setDryRun}
                        isRunning={isRunning}
                        isPaused={isPaused}
                        failedItemsCount={failedItems.length}
                        highRiskConfirmed={highRiskConfirmed}
                        onHighRiskConfirmedChange={setHighRiskConfirmed}
                        onSelectNativeAlternative={(id) => setApiId(id)}
                        itemsCount={items.length}
                        preflightResult={preflightResult}
                        isPreflighting={isPreflighting}
                        onRunPreflight={() => void runPreflight()}
                        onStart={handleStart}
                        onPause={() =>
                          pauseBatch().catch((err: any) =>
                            showToast({ type: 'error', message: err.message || '暂停任务失败' })
                          )
                        }
                        onResume={() =>
                          resumeBatch().catch((err: any) =>
                            showToast({ type: 'error', message: err.message || '继续任务失败' })
                          )
                        }
                        onRequestStop={() => setShowStopConfirm(true)}
                        onRetryFailed={retryFailed}
                      />
                    </CardContent>
                  </Card>
                </div>
              </Panel>

              {!isTerminalCollapsed && (
                <>
                  <ResizeHandle
                    direction="vertical"
                    disableDoubleClick
                    onDoubleClick={handleToggleTerminalHeight}
                    title="双击在展开/还原终端面板高度之间切换，也可上下拖拽调整"
                  />
                  <Panel id="terminal-panel" defaultSize={42} minSize={18}>
                    <BatchStreamTerminal
                      activeTaskId={activeTaskId}
                      isDryRun={isDryRun}
                      isRunning={isRunning}
                      isPaused={isPaused}
                      itemsCount={items.length}
                      failedItemsCount={failedItems.length}
                      progress={progress}
                      logs={logs}
                      isMaximized={isTerminalMaximized}
                      onDryRunChange={setDryRun}
                      onStart={handleStart}
                      onPause={() =>
                        pauseBatch().catch((err: any) =>
                          showToast({ type: 'error', message: err.message || '暂停任务失败' })
                        )
                      }
                      onResume={() =>
                        resumeBatch().catch((err: any) =>
                          showToast({ type: 'error', message: err.message || '继续任务失败' })
                        )
                      }
                      onRequestStop={() => setShowStopConfirm(true)}
                      onRetryFailed={retryFailed}
                      onExportCsv={(onlyFailed) => void handleExportCsv(onlyFailed)}
                      onOpenHistory={() => setBatchView('history')}
                      onClearLogs={clearLogs}
                      onToggleHeight={handleToggleTerminalHeight}
                      onCollapse={() => setIsTerminalCollapsed(true)}
                    />
                  </Panel>
                </>
              )}
            </Group>

            {isTerminalCollapsed && (
              <div
                onClick={() => setIsTerminalCollapsed(false)}
                className="h-10 px-4 bg-slate-100 hover:bg-slate-200/80 dark:bg-slate-900 border-t-2 border-emerald-500 flex items-center justify-between cursor-pointer select-none shrink-0 z-20 shadow-sm"
              >
                <div className="flex items-center gap-3">
                  <div className="flex items-center gap-1.5 text-xs font-bold text-slate-800 dark:text-slate-200">
                    <ChevronUp className="h-4 w-4 text-emerald-500 animate-bounce" />
                    <span>执行进度与日志</span>
                    <span className="text-[10px] text-slate-500 font-normal">(已收起，点击展开)</span>
                  </div>
                  {isRunning && (
                    <Badge className="font-mono text-[10px] bg-emerald-50 text-emerald-700 border border-emerald-200">
                      执行中: {progress.percent}% ({progress.current}/{progress.total})
                    </Badge>
                  )}
                </div>
                <ChevronUp className="h-3.5 w-3.5 text-slate-400" />
              </div>
            )}
          </div>
        )}
      </ResizableSidebarLayout>

      {showStopConfirm && (
        <ConfirmationDialog
          title="终止批量调用任务"
          description="确定要终止当前批量调用任务吗？已发出的请求可能无法撤回。"
          confirmLabel="确认终止"
          destructive
          onConfirm={() => {
            setShowStopConfirm(false)
            void stopBatch()
          }}
          onCancel={() => setShowStopConfirm(false)}
        />
      )}

      {selectedApi && (
        <WorkbenchCopilotModal
          open={isCopilotOpen}
          mode="batch"
          serviceId={selectedApi.service_type || activeService?.id || activeServiceId}
          apiId={selectedApi.api_id}
          apiName={selectedApi.name || selectedApi.command || selectedApi.api_id}
          apiSpec={buildCopilotApiSpec(
            selectedApi,
            activeService,
            selectedApi.http_method || 'POST',
            selectedApi.path_template || selectedApi.command || '',
          )}
          batchColumns={
            items.length > 0 && items[0] && typeof items[0] === 'object'
              ? Object.keys(items[0])
              : []
          }
          batchSampleRows={items.slice(0, 3)}
          existingMapping={fieldMapping}
          onClose={() => setIsCopilotOpen(false)}
          onApplyBatch={(draft, options) => {
            const existingCols =
              items.length > 0 && items[0] && typeof items[0] === 'object'
                ? Object.keys(items[0])
                : []
            const sampleCols =
              options.applySampleRows && draft.sample_rows.length > 0
                ? Object.keys(draft.sample_rows[0] || {})
                : existingCols
            const availableColumns = sampleCols.length > 0 ? sampleCols : existingCols
            if (options.applySampleRows && draft.sample_rows.length > 0) {
              setItems(draft.sample_rows, 'copilot-sample.json')
            }
            const merged = applyBatchCopilotDraft(
              fieldMapping,
              extractFields,
              draft,
              availableColumns,
            )
            if (options.applyMapping) {
              setFieldMapping(merged.fieldMapping)
            }
            if (options.applyExtract) {
              setExtractFields(merged.extractFields)
            }
            showToast({
              type: 'success',
              message: '已应用批量配置草稿（未启动执行），建议先点击前置校验',
            })
          }}
        />
      )}
    </div>
  )
}
