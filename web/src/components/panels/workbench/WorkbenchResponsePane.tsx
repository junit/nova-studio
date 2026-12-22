import React, { useEffect, useRef, useState } from 'react'
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Columns2,
  Copy,
  Eye,
  EyeOff,
  History,
  Maximize2,
  Minimize2,
  Rows2,
  Send,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Terminal,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import { ProtocolResponseViewer } from '@/components/panels/ProtocolResponseViewer'
import { AssertionsResultView } from '@/components/panels/workbench/AssertionsResultView'
import type {
  ApiTab,
  InvokeHistoryItem,
  WorkbenchRequestTab,
  WorkbenchResponseTab,
} from '@/stores/apiStore'
import type { ClassifiedInvokeResponse } from '@/lib/workbench-protocol'
import {
  AssertionSummary,
  describeAssertionRule,
} from '@/lib/workbench-assertions'
import type { ProtocolErrorDiagnostic } from '@/lib/protocol-ui-adapters'

export interface WorkbenchResponsePaneProps {
  currentTab: ApiTab
  invokeResponse: any
  responseInfo: ClassifiedInvokeResponse
  responseSize: string
  responseTab: WorkbenchResponseTab
  usesPartitionedEditor: boolean
  isPreviewMode: boolean
  isResponseMaximized: boolean
  orientation: 'vertical' | 'horizontal'
  activeAssertionsCount: number
  assertionSummary: AssertionSummary | null
  errorDiagnostic: ProtocolErrorDiagnostic | null
  effectiveCurlCommand: string
  maskedCurlCommand: string
  hasRealCredentials: boolean
  showPlainCurl: boolean
  copied: boolean
  copiedCurl: boolean
  onSetResponseTab: (tab: WorkbenchResponseTab) => void
  onSwitchRequestTab: (tab: WorkbenchRequestTab) => void
  onToggleMaximize: () => void
  onToggleOrientation: () => void
  onCollapse: () => void
  onTogglePlainCurl: () => void
  onCopy: (content: string) => void
  onCopyExecutableCurl: () => void
  onCopyMaskedCurl: () => void
  onClearResponse: () => void
  onExtractVariable: (suggestedKey: string, value: string, sourcePath: string) => void
  onClearHistory: (tabId: string) => void
  onRestoreHistory: (tabId: string, item: InvokeHistoryItem, restorePayload: boolean) => void
}

export const WorkbenchResponsePane: React.FC<WorkbenchResponsePaneProps> = ({
  currentTab,
  invokeResponse,
  responseInfo,
  responseSize,
  responseTab,
  usesPartitionedEditor,
  isPreviewMode,
  isResponseMaximized,
  orientation,
  activeAssertionsCount,
  assertionSummary,
  errorDiagnostic,
  effectiveCurlCommand,
  maskedCurlCommand,
  hasRealCredentials,
  showPlainCurl,
  copied,
  copiedCurl,
  onSetResponseTab,
  onSwitchRequestTab,
  onToggleMaximize,
  onToggleOrientation,
  onCollapse,
  onTogglePlainCurl,
  onCopy,
  onCopyExecutableCurl,
  onCopyMaskedCurl,
  onClearResponse,
  onExtractVariable,
  onClearHistory,
  onRestoreHistory,
}) => {
  const [isHistoryOpen, setIsHistoryOpen] = useState(false)
  const historyRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onOutside = (e: MouseEvent) => {
      if (historyRef.current && !historyRef.current.contains(e.target as Node)) {
        setIsHistoryOpen(false)
      }
    }
    if (isHistoryOpen) document.addEventListener('mousedown', onOutside)
    return () => document.removeEventListener('mousedown', onOutside)
  }, [isHistoryOpen])

  const handleCopyActiveTab = () => {
    const targetData =
      responseTab === 'assertions'
        ? assertionSummary && assertionSummary.total > 0
          ? assertionSummary.results
              .map(
                (r) =>
                  `[${r.passed ? 'PASS' : 'FAIL'}] ${describeAssertionRule(r.rule)} (实际: ${
                    r.actual || '(空)'
                  }${r.rule.operator === 'exists' ? '' : `, 期望: ${r.expectedResolved || '(空)'}`}) — ${
                    r.message
                  }`
              )
              .join('\n')
          : '暂无断言结果'
        : responseTab === 'curl'
        ? hasRealCredentials && showPlainCurl
          ? effectiveCurlCommand
          : maskedCurlCommand
        : responseTab === 'headers'
        ? responseInfo.responseHeaders || {}
        : responseTab === 'cookies'
        ? responseInfo.responseCookies || []
        : responseTab === 'sent'
        ? invokeResponse?.sent_payload || {}
        : responseTab === 'raw'
        ? invokeResponse?.response || invokeResponse
        : responseInfo.prettyPayload ?? invokeResponse
    onCopy(typeof targetData === 'string' ? targetData : JSON.stringify(targetData, null, 2))
  }

  return (
    <div className="flex h-full flex-col bg-slate-50/50 dark:bg-slate-950 text-slate-800 dark:text-slate-100 overflow-hidden">
      {/* Response Status Header（去掉整栏双击误触，改用显式操作按钮） */}
      <div
        className={`flex flex-wrap items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-white/95 dark:bg-slate-900/90 px-3 sm:px-4 py-2 select-none shadow-2xs gap-2 shrink-0 ${
          orientation === 'vertical' ? 'border-t' : ''
        }`}
      >
        <div className="flex flex-wrap items-center gap-1.5 sm:gap-2 min-w-0">
          <span className="text-xs font-bold text-slate-800 dark:text-slate-200 shrink-0">
            Response
          </span>

          {invokeResponse && (
            <div className="flex flex-wrap items-center gap-1.5">
              {responseInfo.isDryRun ? (
                <Badge className="font-mono text-[10px] px-2 py-0.5 bg-violet-50 text-violet-700 border border-violet-200 dark:bg-violet-600/30 dark:text-violet-300 dark:border-violet-500/50">
                  <Sparkles className="h-3 w-3 mr-1 text-violet-600 dark:text-violet-400" />
                  PREVIEW
                </Badge>
              ) : (
                <Badge
                  variant="outline"
                  className={`font-mono text-[10px] px-2 py-0.5 font-bold shadow-2xs ${
                    responseInfo.isOk
                      ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800/60 dark:bg-emerald-950/40 dark:text-emerald-400'
                      : 'border-rose-300 bg-rose-50 text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300'
                  }`}
                >
                  {responseInfo.isOk ? (
                    <span className="flex items-center gap-1">
                      <CheckCircle2 className="h-3 w-3" />
                      {responseInfo.statusLabel}
                    </span>
                  ) : (
                    <span className="flex items-center gap-1">
                      <AlertTriangle className="h-3 w-3 shrink-0" />
                      {responseInfo.statusLabel}
                    </span>
                  )}
                </Badge>
              )}

              {assertionSummary && assertionSummary.total > 0 && (
                <button
                  type="button"
                  onClick={() => onSetResponseTab('assertions')}
                  className={`inline-flex items-center gap-1 font-mono text-[10px] px-2 py-0.5 rounded-full border font-semibold cursor-pointer transition-colors ${
                    assertionSummary.failed === 0
                      ? 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:border-emerald-800/60 dark:bg-emerald-950/40 dark:text-emerald-300'
                      : 'border-rose-300 bg-rose-50 text-rose-700 hover:bg-rose-100 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300'
                  }`}
                  title="点击查看断言校验明细"
                >
                  {assertionSummary.failed === 0 ? (
                    <>
                      <CheckCircle2 className="h-3 w-3" />
                      <span>{`断言 ${assertionSummary.passed}/${assertionSummary.total}`}</span>
                    </>
                  ) : (
                    <>
                      <AlertTriangle className="h-3 w-3" />
                      <span>{`断言 ${assertionSummary.failed} 失败`}</span>
                    </>
                  )}
                </button>
              )}

              {(responseInfo.envName || responseInfo.envTag) && (
                <span
                  className="font-mono text-[10px] text-slate-600 dark:text-slate-300 bg-slate-100 dark:bg-slate-850 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-750"
                  title={responseInfo.executedUrl ? `请求地址: ${responseInfo.executedUrl}` : undefined}
                >
                  {responseInfo.envTag ? `${responseInfo.envTag} · ` : ''}
                  {responseInfo.envName || ''}
                </span>
              )}

              {invokeResponse.cost_ms !== undefined && (
                <span className="font-mono text-[11px] text-slate-600 dark:text-slate-400 flex items-center gap-1 bg-slate-100 dark:bg-slate-850 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-750 tabular-nums">
                  <Clock className="h-3 w-3 text-amber-500" />
                  {invokeResponse.cost_ms} ms
                </span>
              )}

              <span className="font-mono text-[11px] text-slate-600 dark:text-slate-400 bg-slate-100 dark:bg-slate-850 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-750 tabular-nums">
                {responseSize}
              </span>

              {usesPartitionedEditor && responseInfo.responseContentType && (
                <span className="hidden md:inline-block font-mono text-[10px] text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-slate-850 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-750 truncate max-w-[180px]">
                  {responseInfo.responseContentType}
                </span>
              )}
            </div>
          )}

          {currentTab.invokeHistory && currentTab.invokeHistory.length > 0 && (
            <div className="relative" ref={historyRef}>
              <button
                type="button"
                onClick={() => setIsHistoryOpen((v) => !v)}
                className="flex items-center gap-1 text-[11px] font-mono px-2 py-0.5 rounded-lg bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-750 text-slate-700 dark:text-slate-200 border border-slate-200 dark:border-slate-700 transition-colors cursor-pointer"
                title="查看当前接口的历史调试响应"
              >
                <History className="h-3 w-3 text-blue-500" />
                <span>历史 ({currentTab.invokeHistory.length})</span>
                <ChevronDown className="h-3 w-3 opacity-60" />
              </button>

              {isHistoryOpen && (
                <div className="absolute left-0 top-full mt-1.5 w-84 max-w-[90vw] rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xl z-50 p-2 space-y-1.5">
                  <div className="flex items-center justify-between px-1 pb-1.5 text-[10px] font-bold text-slate-400 border-b border-slate-100 dark:border-slate-800">
                    <span>历史调用响应 (最多 15 次)</span>
                    <button
                      type="button"
                      onClick={() => {
                        onClearHistory(currentTab.id)
                        setIsHistoryOpen(false)
                      }}
                      className="text-rose-500 hover:text-rose-600 cursor-pointer"
                    >
                      清空历史
                    </button>
                  </div>
                  <div className="max-h-64 overflow-y-auto space-y-1 pr-0.5">
                    {currentTab.invokeHistory.map((rec) => {
                      const isSelected = invokeResponse === rec.response
                      return (
                        <div
                          key={rec.id}
                          onClick={() => {
                            onRestoreHistory(currentTab.id, rec, false)
                            setIsHistoryOpen(false)
                          }}
                          className={`flex items-center justify-between p-2 rounded-lg text-xs transition-colors cursor-pointer border ${
                            isSelected
                              ? 'bg-blue-50/80 border-blue-200 dark:bg-blue-950/40 dark:border-blue-800'
                              : 'border-transparent hover:bg-slate-50 dark:hover:bg-slate-800/80'
                          }`}
                        >
                          <div className="flex items-center gap-2 min-w-0">
                            <span
                              className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                                rec.isOk ? 'bg-emerald-500' : 'bg-rose-500'
                              }`}
                            />
                            <span className="font-mono text-[11px] text-slate-500 shrink-0">
                              {rec.timeStr}
                            </span>
                            <Badge
                              variant="outline"
                              className={`font-mono text-[9px] px-1.5 py-0 shrink-0 font-semibold ${
                                rec.isOk
                                  ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800/60 dark:bg-emerald-950/40 dark:text-emerald-400'
                                  : 'border-rose-300 bg-rose-50 text-rose-700 dark:border-rose-900/60 dark:bg-rose-950/50 dark:text-rose-300'
                              }`}
                            >
                              {rec.dryRun
                                ? 'PREVIEW'
                                : rec.statusLabel || (rec.isOk ? '200 OK' : `ERR ${rec.errorCode}`)}
                            </Badge>
                          </div>
                          <div className="flex items-center gap-1.5 shrink-0">
                            <span className="font-mono text-[10px] text-slate-400 tabular-nums">
                              {rec.costMs}ms
                            </span>
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation()
                                onRestoreHistory(currentTab.id, rec, true)
                                setIsHistoryOpen(false)
                              }}
                              className="text-[10px] text-blue-600 dark:text-blue-400 hover:underline px-1 py-0.5 rounded hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer font-medium"
                              title="还原该次请求的完整参数"
                            >
                              还原入参
                            </button>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>

        {/* Sub-view tabs & explicit layout actions */}
        <div className="flex items-center gap-1.5 shrink-0 overflow-x-auto w-full sm:w-auto justify-between sm:justify-end">
          <div className="flex items-center rounded-lg bg-slate-100 dark:bg-slate-850 p-0.5 text-xs font-medium border border-slate-200 dark:border-slate-750">
            <button
              type="button"
              onClick={() => onSetResponseTab('pretty')}
              className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                responseTab === 'pretty'
                  ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              Pretty
            </button>
            {(activeAssertionsCount > 0 || responseTab === 'assertions') && (
              <button
                type="button"
                onClick={() => onSetResponseTab('assertions')}
                className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer flex items-center gap-1 ${
                  responseTab === 'assertions'
                    ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <span>断言</span>
                {assertionSummary && assertionSummary.total > 0 && (
                  <span
                    className={`font-mono text-[9px] font-bold ${
                      assertionSummary.failed === 0
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-rose-600 dark:text-rose-400'
                    }`}
                  >
                    {`${assertionSummary.passed}/${assertionSummary.total}`}
                  </span>
                )}
              </button>
            )}
            {(responseInfo.responseHeaders || responseTab === 'headers') && (
              <button
                type="button"
                onClick={() => onSetResponseTab('headers')}
                className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer flex items-center gap-1 ${
                  responseTab === 'headers'
                    ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <span>Headers</span>
                {responseInfo.responseHeaders && (
                  <span className="font-mono text-[9px] text-slate-400">
                    {Object.keys(responseInfo.responseHeaders).length}
                  </span>
                )}
              </button>
            )}
            {((responseInfo.responseCookies && responseInfo.responseCookies.length > 0) ||
              responseTab === 'cookies') && (
              <button
                type="button"
                onClick={() => onSetResponseTab('cookies')}
                className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer flex items-center gap-1 ${
                  responseTab === 'cookies'
                    ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <span>Cookies</span>
                {responseInfo.responseCookies && (
                  <span className="font-mono text-[9px] text-slate-400">
                    {responseInfo.responseCookies.length}
                  </span>
                )}
              </button>
            )}
            <button
              type="button"
              onClick={() => onSetResponseTab('sent')}
              className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                responseTab === 'sent'
                  ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              Sent
            </button>
            <button
              type="button"
              onClick={() => onSetResponseTab('curl')}
              className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                responseTab === 'curl'
                  ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              cURL
            </button>
            <button
              type="button"
              onClick={() => onSetResponseTab('raw')}
              className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                responseTab === 'raw'
                  ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              Raw
            </button>
          </div>

          {(invokeResponse || responseTab === 'curl') && (
            <Button
              variant="ghost"
              size="sm"
              onClick={handleCopyActiveTab}
              className="h-7 px-2 text-xs text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-white gap-1 cursor-pointer"
            >
              {copied ? (
                <Check className="h-3 w-3 text-emerald-600" />
              ) : (
                <Copy className="h-3 w-3" />
              )}
              <span className="hidden md:inline">{copied ? '已复制' : '复制'}</span>
            </Button>
          )}

          {/* 显式布局控制按钮：上下/左右分栏、最大化/还原、收起 */}
          <div className="flex items-center gap-0.5 pl-1 border-l border-slate-200 dark:border-slate-800">
            <button
              type="button"
              onClick={onToggleOrientation}
              title={orientation === 'vertical' ? '切换为左右分栏' : '切换为上下分栏'}
              aria-label={orientation === 'vertical' ? '切换为左右分栏' : '切换为上下分栏'}
              className="hidden lg:inline-flex items-center justify-center p-1.5 rounded text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              {orientation === 'vertical' ? (
                <Columns2 className="h-3.5 w-3.5" />
              ) : (
                <Rows2 className="h-3.5 w-3.5" />
              )}
            </button>
            <button
              type="button"
              onClick={onToggleMaximize}
              title={isResponseMaximized ? '还原响应面板高度' : '最大化响应面板'}
              aria-label={isResponseMaximized ? '还原响应面板高度' : '最大化响应面板'}
              className="inline-flex items-center justify-center p-1.5 rounded text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              {isResponseMaximized ? (
                <Minimize2 className="h-3.5 w-3.5" />
              ) : (
                <Maximize2 className="h-3.5 w-3.5" />
              )}
            </button>
            <button
              type="button"
              onClick={onCollapse}
              title="收起响应面板"
              aria-label="收起响应面板"
              className="inline-flex items-center justify-center p-1.5 rounded text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer transition-colors"
            >
              <ChevronDown className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </div>

      {/* Response Body Area */}
      <div className="flex-1 min-h-0 flex flex-col p-3 sm:p-4 font-mono text-xs overflow-hidden">
        {invokeResponse || responseTab === 'curl' || responseTab === 'assertions' ? (
          <div className="flex-1 min-h-0 flex flex-col h-full">
            {invokeResponse?.dry_run && (
              <div className="mb-3 shrink-0 rounded-xl bg-violet-50 dark:bg-violet-950/70 border border-violet-200 dark:border-violet-800/80 p-3 text-xs text-violet-800 dark:text-violet-200 font-sans shadow-2xs">
                <div className="flex items-center gap-2 font-bold text-violet-900 dark:text-violet-300 mb-0.5">
                  <Sparkles className="h-4 w-4 text-violet-600 dark:text-violet-400" />
                  <span>预览模式执行成功：已完成入参校验与报文组装，未发起网络请求</span>
                </div>
                <p className="text-[11px] text-violet-700/90 dark:text-violet-300/90">
                  可在「Sent」与「cURL」中复核报文，确认无误后关闭右上角「预览模式」发起真实调用。
                </p>
              </div>
            )}

            {/* 协议适配器驱动的统一错误诊断卡（不含跨产品硬编码话术） */}
            {errorDiagnostic && (
              <div className="mb-3 shrink-0 rounded-xl bg-rose-50/90 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-900/70 p-3 text-xs text-rose-900 dark:text-rose-200 font-sans shadow-2xs space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 font-bold min-w-0">
                    <AlertTriangle className="h-4 w-4 text-rose-600 dark:text-rose-400 shrink-0" />
                    <span className="truncate">{errorDiagnostic.title}</span>
                  </div>
                  {errorDiagnostic.badge && (
                    <Badge
                      variant="outline"
                      className="font-mono text-[9px] bg-rose-100 dark:bg-rose-900/80 text-rose-700 dark:text-rose-300 border-rose-300 dark:border-rose-800 shrink-0"
                    >
                      {errorDiagnostic.badge}
                    </Badge>
                  )}
                </div>
                {errorDiagnostic.message && (
                  <div className="text-[11px] font-mono text-rose-800 dark:text-rose-300 bg-white/70 dark:bg-slate-900/70 p-2 rounded border border-rose-200/50 dark:border-rose-900/40 break-words">
                    {errorDiagnostic.message}
                  </div>
                )}
                <p className="text-[11px] text-rose-800/90 dark:text-rose-200/90">
                  {errorDiagnostic.suggestion}
                </p>
              </div>
            )}

            {responseTab === 'assertions' && (
              <AssertionsResultView
                summary={assertionSummary}
                isDryRun={Boolean(responseInfo.isDryRun)}
                totalConfigured={activeAssertionsCount}
                onEditRules={() => onSwitchRequestTab('assertions')}
              />
            )}

            {responseTab === 'pretty' && invokeResponse && (
              invokeResponse.status === 'cancelled' ? (
                <div className="flex-1 min-h-0 flex items-center justify-center rounded-xl border border-dashed border-slate-200 dark:border-slate-800 text-xs text-slate-500 dark:text-slate-400 font-sans">
                  请求已手动取消。
                </div>
              ) : (
                <ProtocolResponseViewer
                  responseInfo={responseInfo}
                  rawFallback={invokeResponse}
                  apiName={currentTab.api.command || currentTab.api.api_id}
                  onClear={onClearResponse}
                  onExtractVariable={onExtractVariable}
                />
              )
            )}

            {responseTab === 'cookies' && invokeResponse && (
              <div className="flex-1 min-h-0 overflow-auto">
                {responseInfo.responseCookies && responseInfo.responseCookies.length > 0 ? (
                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 font-semibold font-sans">
                        <tr>
                          <th className="py-2 px-3 w-48">Cookie Name</th>
                          <th className="py-2 px-3">Value</th>
                          <th className="py-2 px-3">Attributes</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100 dark:divide-slate-800 font-mono text-[11px]">
                        {responseInfo.responseCookies.map((c, idx) => (
                          <tr key={`${c.name}-${idx}`}>
                            <td className="py-2 px-3 font-semibold text-slate-800 dark:text-slate-200 whitespace-nowrap">
                              {c.name}
                            </td>
                            <td className="py-2 px-3 text-slate-700 dark:text-slate-300 break-all">
                              {c.value}
                            </td>
                            <td className="py-2 px-3 text-slate-500 dark:text-slate-400 break-all">
                              {c.attributes || '-'}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <div className="text-xs text-slate-400 py-6 text-center font-sans">
                    当前响应未返回 Set-Cookie。
                  </div>
                )}
              </div>
            )}

            {responseTab === 'headers' && invokeResponse && (
              <div className="flex-1 min-h-0 overflow-auto">
                {responseInfo.responseHeaders ? (
                  <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 font-semibold font-sans">
                        <tr>
                          <th className="py-2 px-3 w-56">Response Header</th>
                          <th className="py-2 px-3">Value</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100 dark:divide-slate-800 font-mono text-[11px]">
                        {Object.entries(responseInfo.responseHeaders).map(([k, v]) => (
                          <tr key={k}>
                            <td className="py-2 px-3 font-semibold text-slate-800 dark:text-slate-200 whitespace-nowrap">
                              {k}
                            </td>
                            <td className="py-2 px-3 text-slate-600 dark:text-slate-300 break-all">
                              {v}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <div className="text-xs text-slate-400 py-6 text-center font-sans">
                    当前响应无 HTTP Headers 数据。
                  </div>
                )}
              </div>
            )}

            {responseTab === 'sent' && invokeResponse && (
              <div className="flex-1 min-h-0 flex flex-col space-y-2 h-full">
                <p className="text-[11px] text-slate-500 font-sans shrink-0">
                  {invokeResponse.dry_run
                    ? '预览模式构建出的标准发送报文包体：'
                    : '实际发送至网关的报文数据包：'}
                </p>
                <div className="flex-1 min-h-0 flex flex-col h-full">
                  <JsonCodeEditor
                    value={JSON.stringify(invokeResponse.sent_payload || {}, null, 2)}
                    readOnly={true}
                    showLineNumbers={true}
                    className="flex-1 h-full min-h-[160px]"
                    label="发送报文 Payload"
                  />
                </div>
              </div>
            )}

            {responseTab === 'curl' && (
              <div className="flex-1 min-h-0 flex flex-col space-y-2 h-full">
                <div className="flex items-center justify-between font-sans text-[11px] text-slate-500 shrink-0 flex-wrap gap-2">
                  <div className="flex items-center gap-1.5">
                    <span>可在终端中直接执行：</span>
                    {hasRealCredentials ? (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-400 border border-amber-200/60 dark:border-amber-800/60">
                        <ShieldAlert className="h-3 w-3" />
                        包含实时有效凭据
                      </span>
                    ) : invokeResponse?.credentials_redacted ? (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400 border border-slate-200 dark:border-slate-700">
                        <ShieldCheck className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                        企业权限脱敏保护
                      </span>
                    ) : usesPartitionedEditor ? (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300 border border-slate-200 dark:border-slate-700">
                        <ShieldCheck className="h-3 w-3 text-emerald-600" />
                        鉴权凭据已脱敏保护
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-blue-50 text-blue-600 dark:bg-blue-950/40 dark:text-blue-400 border border-blue-200/60 dark:border-blue-800/60">
                        模板（预览执行可注入实时签名）
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    {hasRealCredentials && (
                      <>
                        <button
                          type="button"
                          onClick={onTogglePlainCurl}
                          className="flex items-center gap-1 px-2 py-0.5 rounded text-[11px] text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 border border-slate-200 dark:border-slate-750 cursor-pointer"
                        >
                          {showPlainCurl ? <EyeOff className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
                          <span>{showPlainCurl ? '隐藏明文' : '显示明文'}</span>
                        </button>
                        <button
                          type="button"
                          onClick={onCopyMaskedCurl}
                          className="px-2 py-0.5 rounded text-[11px] text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 border border-slate-200 dark:border-slate-750 cursor-pointer"
                        >
                          复制脱敏模板
                        </button>
                      </>
                    )}
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={onCopyExecutableCurl}
                      className="h-6 px-2.5 text-[11px] font-medium text-orange-600 border-orange-200 hover:bg-orange-50 gap-1 cursor-pointer"
                    >
                      {copiedCurl ? (
                        <Check className="h-3 w-3 text-emerald-600" />
                      ) : (
                        <Terminal className="h-3 w-3" />
                      )}
                      <span>{copiedCurl ? '已复制' : hasRealCredentials ? '复制真实命令' : '复制命令'}</span>
                    </Button>
                  </div>
                </div>
                <pre className="flex-1 min-h-0 text-amber-800 dark:text-amber-300 leading-relaxed overflow-auto whitespace-pre bg-white dark:bg-slate-900/60 p-4 rounded-xl border border-slate-200/80 dark:border-slate-800 font-mono text-xs select-all">
                  {showPlainCurl ? effectiveCurlCommand : maskedCurlCommand}
                </pre>
              </div>
            )}

            {responseTab === 'raw' && invokeResponse && (
              <div className="flex-1 min-h-0 flex flex-col h-full">
                <JsonCodeEditor
                  value={JSON.stringify(invokeResponse.response || invokeResponse)}
                  readOnly={true}
                  showLineNumbers={false}
                  className="flex-1 h-full min-h-[160px]"
                  label="原生应答 (RAW)"
                />
              </div>
            )}
          </div>
        ) : (
          <div className="flex flex-col items-center justify-center h-full min-h-[160px] text-center text-slate-400 dark:text-slate-500">
            <Send className="h-7 w-7 text-slate-300 dark:text-slate-700 stroke-1 mb-2" />
            <p className="text-xs font-semibold text-slate-600 dark:text-slate-400">
              {isPreviewMode
                ? '点击「模拟执行」或按 ⌘ + Enter 预览校验（不发网络请求）'
                : '点击「发送」或按 ⌘ + Enter 获取响应结果'}
            </p>
            <p className="text-[11px] text-slate-400 dark:text-slate-600 mt-1">
              支持耗时统计、状态码判定、响应过滤、断言校验与 cURL 导出
            </p>
          </div>
        )}
      </div>
    </div>
  )
}

export const WorkbenchResponseCollapsedBar: React.FC<{
  invokeResponse: any
  responseInfo: ClassifiedInvokeResponse
  responseSize: string
  onExpand: () => void
}> = ({ invokeResponse, responseInfo, responseSize, onExpand }) => (
  <div
    onClick={onExpand}
    className="h-10 px-4 bg-slate-100 hover:bg-slate-200/80 dark:bg-slate-900 dark:hover:bg-slate-850 border-t border-slate-200 dark:border-slate-800 flex items-center justify-between cursor-pointer select-none transition-colors shrink-0 z-20"
    title="点击展开 Response 响应面板"
  >
    <div className="flex items-center gap-3">
      <div className="flex items-center gap-1.5 text-xs font-bold text-slate-800 dark:text-slate-200">
        <ChevronUp className="h-4 w-4 text-blue-500" />
        <span>Response</span>
        <span className="text-[10px] text-slate-500 font-normal">(已收起)</span>
      </div>
      {invokeResponse && (
        <div className="flex items-center gap-2">
          {responseInfo.isDryRun ? (
            <Badge className="font-mono text-[9px] px-1.5 py-0 bg-violet-50 text-violet-700 border border-violet-200 dark:bg-violet-600/30 dark:text-violet-300">
              PREVIEW
            </Badge>
          ) : (
            <span
              className={`text-[11px] font-mono font-bold flex items-center gap-1 ${
                responseInfo.isOk ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'
              }`}
            >
              {responseInfo.isOk ? <CheckCircle2 className="h-3 w-3" /> : <AlertTriangle className="h-3 w-3" />}
              {responseInfo.statusLabel}
            </span>
          )}
          {invokeResponse.cost_ms !== undefined && (
            <span className="font-mono text-[10px] text-slate-600 dark:text-slate-400 bg-white dark:bg-slate-850 px-1.5 py-0.2 rounded border border-slate-200 dark:border-slate-750 tabular-nums">
              {invokeResponse.cost_ms} ms
            </span>
          )}
          <span className="font-mono text-[10px] text-slate-600 dark:text-slate-400 bg-white dark:bg-slate-850 px-1.5 py-0.2 rounded border border-slate-200 dark:border-slate-750 tabular-nums">
            {responseSize}
          </span>
        </div>
      )}
    </div>
    <span className="flex items-center gap-1 text-xs text-blue-600 dark:text-blue-400 font-semibold">
      <span>展开面板</span>
      <Maximize2 className="h-3.5 w-3.5" />
    </span>
  </div>
)
