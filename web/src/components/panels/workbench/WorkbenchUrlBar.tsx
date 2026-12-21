import React from 'react'
import { safeHttpUrl } from '@/lib/safe-url'
import {
  Code,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  Layers,
  Send,
  Sparkles,
  Terminal,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  ApiMeta,
  CloudService,
  getCleanApiName,
  OpenApiEnvSummary,
  WorkbenchRequestTab,
} from '@/stores/apiStore'
import { getMethodBadgeClasses } from '@/lib/workbench-protocol'
import type { ProtocolEndpointDisplay } from '@/lib/protocol-ui-adapters'
import { PresetsPopover, type WorkbenchPreset } from '@/components/panels/workbench/PresetsPopover'

export interface WorkbenchUrlBarProps {
  activeApi: ApiMeta
  activeService: CloudService | null
  activeServiceId: string
  activeOpenApiEnv: OpenApiEnvSummary | null
  isAdhocTab: boolean
  adhocMethod: string
  adhocUrl: string
  httpMethod: string
  endpointDisplay: ProtocolEndpointDisplay
  queryString?: string
  missingPathParams?: string[]
  fullUrl: string
  usesPartitionedEditor: boolean
  activeVariableCount: number
  headersCount: number
  paramsCount: number
  hasAutoQueryParams: boolean
  timeoutSec: number
  isPreviewMode: boolean
  isInvoking: boolean
  sendDisabled: boolean
  onAdhocMethodChange: (method: string) => void
  onAdhocUrlChange: (url: string) => void
  onTimeoutChange: (sec: number) => void
  onTogglePreview: () => void
  onDisablePreview: () => void
  onSend: () => void
  onCancel: () => void
  onCopyText: (text: string, successMessage: string) => void
  onSwitchRequestTab: (tab: WorkbenchRequestTab) => void
  onOpenVarsModal: () => void
  onOpenImportCurl: () => void
  onOpenCodegen: () => void
  onSetBatch: () => void
  getCurrentPresetSnapshot: () => { payload: Record<string, any>; request_options: Record<string, any> }
  onApplyPreset: (preset: WorkbenchPreset) => void
  onNotify: (type: 'success' | 'error' | 'info' | 'warning', message: string) => void
}

const BADGE_TONE_CLASSES: Record<'emerald' | 'orange' | 'blue', string> = {
  emerald:
    'bg-emerald-50 dark:bg-emerald-950/40 text-emerald-700 dark:text-emerald-400 border-emerald-200 dark:border-emerald-800/60',
  orange:
    'bg-orange-50 dark:bg-orange-950/40 text-orange-700 dark:text-orange-300 border-orange-200 dark:border-orange-800/60',
  blue: 'bg-blue-50 dark:bg-blue-950/40 text-blue-700 dark:text-blue-300 border-blue-200 dark:border-blue-800/60',
}

export const WorkbenchUrlBar: React.FC<WorkbenchUrlBarProps> = ({
  activeApi,
  activeService,
  activeServiceId,
  activeOpenApiEnv,
  isAdhocTab,
  adhocMethod,
  adhocUrl,
  httpMethod,
  endpointDisplay,
  queryString,
  missingPathParams,
  fullUrl,
  usesPartitionedEditor,
  activeVariableCount,
  headersCount,
  paramsCount,
  hasAutoQueryParams,
  timeoutSec,
  isPreviewMode,
  isInvoking,
  sendDisabled,
  onAdhocMethodChange,
  onAdhocUrlChange,
  onTimeoutChange,
  onTogglePreview,
  onDisablePreview,
  onSend,
  onCancel,
  onCopyText,
  onSwitchRequestTab,
  onOpenVarsModal,
  onOpenImportCurl,
  onOpenCodegen,
  onSetBatch,
  getCurrentPresetSnapshot,
  onApplyPreset,
  onNotify,
}) => {
  const showParamsChip = usesPartitionedEditor || hasAutoQueryParams

  return (
    <div className="flex flex-col border-b border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 px-3 sm:px-5 pt-3 pb-2.5 shadow-2xs gap-2 sm:gap-2.5 shrink-0">
      {/* 面包屑与快捷动作 */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0 flex-1 truncate">
          {isAdhocTab ? (
            <div className="flex items-center gap-2 text-xs min-w-0">
              <span className="font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300 border border-blue-200/80 dark:border-blue-800/70 shrink-0">
                Quick HTTP
              </span>
              <h2 className="text-xs font-bold text-slate-900 dark:text-slate-100 tracking-tight truncate">
                临时自由请求
              </h2>
            </div>
          ) : (() => {
            let parts =
              activeApi.path && activeApi.path.length > 0
                ? [...activeApi.path]
                : ([activeApi.category, activeApi.subcategory].filter(Boolean) as string[])
            if (
              parts.length > 1 &&
              activeService &&
              (parts[0] === activeService.name || parts[0] === activeService.shortName)
            ) {
              parts = parts.slice(1)
            }
            const cleanName = getCleanApiName(activeApi.name, activeApi.command, activeApi.action)
            return (
              <div className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400 font-medium truncate min-w-0">
                {parts.length > 0 && (
                  <span className="hidden sm:inline-flex items-center gap-1 truncate text-slate-400">
                    {parts.map((seg, idx) => (
                      <React.Fragment key={idx}>
                        <span className="truncate">{seg}</span>
                        <span>/</span>
                      </React.Fragment>
                    ))}
                  </span>
                )}
                <h2 className="text-xs font-bold text-slate-900 dark:text-slate-100 tracking-tight truncate">
                  {cleanName}
                </h2>
              </div>
            )
          })()}
          {activeApi.doc_id && (
            <button
              type="button"
              onClick={() => onCopyText(String(activeApi.doc_id), `已复制文档 ID: ${activeApi.doc_id}`)}
              className="font-mono text-[10px] text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 px-1.5 py-0.5 rounded border border-slate-200/70 dark:border-slate-750 cursor-pointer flex items-center gap-1 transition-colors shrink-0"
              title="点击复制文档 ID"
            >
              <span>#{activeApi.doc_id}</span>
              <Copy className="h-2.5 w-2.5 opacity-60" />
            </button>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0 overflow-x-auto">
          <PresetsPopover
            serviceId={isAdhocTab ? '__adhoc__' : activeApi.service_type || activeServiceId}
            apiId={isAdhocTab ? 'quick_http' : activeApi.api_id}
            getCurrentSnapshot={getCurrentPresetSnapshot}
            onApplyPreset={onApplyPreset}
            onNotify={(type, message) => onNotify(type, message)}
          />

          <Button
            variant="outline"
            size="sm"
            onClick={onOpenVarsModal}
            className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800 shrink-0 cursor-pointer"
            title="管理 {{变量名}} 业务变量"
          >
            <span className="font-mono text-[10px] text-blue-600 dark:text-blue-400">{'{{}}'}</span>
            <span>变量</span>
            {activeVariableCount > 0 && (
              <span className="font-mono text-[10px] px-1 rounded-full bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-300">
                {activeVariableCount}
              </span>
            )}
          </Button>

          {usesPartitionedEditor && (
            <Button
              variant="outline"
              size="sm"
              onClick={onOpenImportCurl}
              className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800 shrink-0 cursor-pointer"
              title="粘贴 cURL 命令自动回填当前调试参数"
            >
              <Terminal className="h-3 w-3" />
              <span>导入 cURL</span>
            </Button>
          )}

          <Button
            variant="outline"
            size="sm"
            onClick={onOpenCodegen}
            className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 border-slate-200 dark:border-slate-750 hover:border-blue-300 dark:hover:border-blue-600 bg-white dark:bg-slate-800 shrink-0 cursor-pointer"
            title="生成 cURL / Python / JavaScript / Go / Java 调用代码"
          >
            <Code className="h-3 w-3" />
            <span>生成代码</span>
          </Button>

          {!isAdhocTab && (
            <Button
              variant="outline"
              size="sm"
              onClick={onSetBatch}
              className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 border-slate-200 dark:border-slate-750 hover:border-blue-300 dark:hover:border-blue-600 bg-white dark:bg-slate-800 shrink-0 cursor-pointer"
              title="将此接口设为批量任务中心目标"
            >
              <Layers className="h-3 w-3" />
              <span>批量调用</span>
            </Button>
          )}

          {!isAdhocTab && (() => {
            const safeDocUrl = safeHttpUrl(activeApi.doc_url)
            if (!safeDocUrl) return null
            return (
            <a
              href={safeDocUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 h-7 px-2.5 rounded-lg border border-slate-200 dark:border-slate-750 text-[11px] font-semibold text-slate-600 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 hover:border-blue-300 dark:hover:border-blue-600 bg-white dark:bg-slate-800 shadow-2xs transition-colors shrink-0"
              title="在新标签页中打开接口文档"
            >
              <span>文档</span>
              <ExternalLink className="h-3 w-3" />
            </a>
            )
          })()}
        </div>
      </div>

      {/* URL 地址栏 + 发送控制 */}
      <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
        <div className="flex-1 flex items-center rounded-xl border border-slate-300/90 dark:border-slate-750 bg-white dark:bg-slate-925 shadow-2xs hover:border-slate-400 dark:hover:border-slate-600 focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/15 transition-all overflow-hidden min-w-0">
          {isAdhocTab ? (
            <select
              aria-label="HTTP 方法"
              value={adhocMethod}
              onChange={(e) => onAdhocMethodChange(e.target.value.toUpperCase())}
              className={`font-mono font-bold text-xs px-2.5 py-1.5 border-r shrink-0 cursor-pointer focus:outline-none ${getMethodBadgeClasses(
                adhocMethod,
                'pill'
              )}`}
            >
              {['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'].map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          ) : (
            <div
              className={`flex items-center gap-1 font-mono font-bold text-xs px-2.5 sm:px-3 py-1.5 border-r select-none shrink-0 ${getMethodBadgeClasses(
                httpMethod,
                'pill'
              )}`}
            >
              <span>{httpMethod}</span>
            </div>
          )}

          <div className="flex-1 flex items-center px-2.5 sm:px-3 py-1.5 font-mono text-xs text-slate-800 dark:text-slate-200 truncate min-w-0 gap-0.5">
            {isAdhocTab ? (
              <input
                type="text"
                aria-label="临时请求 URL"
                value={adhocUrl}
                onChange={(e) => onAdhocUrlChange(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    onSend()
                  }
                }}
                placeholder="输入完整 URL，如 https://httpbin.org/get 或 {{base_url}}/v1/users"
                className="w-full bg-transparent font-mono text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none"
              />
            ) : (
              <>
                {endpointDisplay.schemePrefix && (
                  <span className="text-slate-400 dark:text-slate-500 select-none">
                    {endpointDisplay.schemePrefix}
                  </span>
                )}
                {endpointDisplay.missingBaseUrl ? (
                  <span className="text-amber-600 dark:text-amber-400 text-[11px]">
                    (未配置环境 Base URL)
                  </span>
                ) : (
                  <span className="font-semibold text-slate-700 dark:text-slate-300 truncate max-w-[45%]">
                    {endpointDisplay.host}
                  </span>
                )}
                {endpointDisplay.path && (
                  <span
                    className={`truncate ${
                      endpointDisplay.path === '/'
                        ? 'text-slate-400 dark:text-slate-500 select-none'
                        : 'text-blue-600 dark:text-blue-400 font-semibold'
                    }`}
                  >
                    {endpointDisplay.path}
                  </span>
                )}
                {queryString && (
                  <span className="text-slate-400 dark:text-slate-500 truncate">
                    ?{queryString}
                  </span>
                )}
                {endpointDisplay.badge && (
                  <span
                    className={`inline-flex items-center gap-1 ml-2 font-mono text-[10px] px-1.5 py-0.5 rounded border font-semibold shrink-0 ${
                      BADGE_TONE_CLASSES[endpointDisplay.badge.tone]
                    }`}
                  >
                    {endpointDisplay.badge.label && (
                      <span className="opacity-80">{endpointDisplay.badge.label}</span>
                    )}
                    <span className="font-bold">{endpointDisplay.badge.value}</span>
                  </span>
                )}
                {missingPathParams && missingPathParams.length > 0 && (
                  <button
                    type="button"
                    onClick={() => onSwitchRequestTab('params')}
                    className="ml-2 inline-flex items-center px-1.5 py-0.2 rounded text-[10px] font-sans font-semibold bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800 shrink-0 cursor-pointer hover:bg-amber-100"
                    title="点击前往 Params 标签填写必填 Path 参数"
                  >
                    待填 Path: {missingPathParams.join(', ')}
                  </button>
                )}
              </>
            )}
          </div>

          {usesPartitionedEditor && !isAdhocTab && activeOpenApiEnv && (
            <span
              className="hidden md:inline-flex items-center gap-1 mr-1.5 px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-[10px] font-mono text-slate-600 dark:text-slate-300 border border-slate-200/80 dark:border-slate-700 shrink-0"
              title={`当前环境: ${activeOpenApiEnv.name} (${activeOpenApiEnv.base_url})`}
            >
              {activeOpenApiEnv.tag && (
                <span className="font-bold text-blue-600 dark:text-blue-400">
                  {activeOpenApiEnv.tag}
                </span>
              )}
              <span className="truncate max-w-[90px]">{activeOpenApiEnv.name}</span>
            </span>
          )}

          <button
            type="button"
            onClick={() => onCopyText(fullUrl, `已复制接口 URL: ${fullUrl}`)}
            className="mr-1.5 p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0"
            title="复制接口完整 URL"
          >
            <Copy className="h-3.5 w-3.5" />
          </button>

          <button
            type="button"
            onClick={() => onSwitchRequestTab(showParamsChip ? 'params' : 'headers')}
            className="mr-2 hidden sm:flex items-center gap-1 px-2 py-0.5 rounded-md bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-750 text-slate-600 dark:text-slate-300 font-mono text-[11px] border border-slate-200/60 dark:border-slate-750 transition-colors cursor-pointer shrink-0"
            title={showParamsChip ? '查看与配置参数' : '查看与配置 Headers'}
          >
            {showParamsChip ? (
              <>
                <span className="text-blue-600 dark:text-blue-400 font-bold">?</span>
                <span>{paramsCount} params</span>
              </>
            ) : (
              <>
                <span className="text-emerald-600 dark:text-emerald-400 font-bold">H</span>
                <span>{headersCount} headers</span>
              </>
            )}
          </button>
        </div>

        <div className="flex items-center gap-2 justify-end shrink-0">
          <select
            value={timeoutSec}
            onChange={(e) => onTimeoutChange(Number(e.target.value) || 30)}
            aria-label="请求超时时间"
            title="单次请求超时时间（秒）"
            className="hidden sm:block h-9 px-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-850 text-[11px] font-mono text-slate-600 dark:text-slate-300 cursor-pointer shrink-0"
          >
            <option value={10}>10s</option>
            <option value={30}>30s</option>
            <option value={60}>60s</option>
            <option value={120}>120s</option>
          </select>

          <button
            type="button"
            onClick={onTogglePreview}
            className={`flex-1 sm:flex-initial flex items-center justify-center gap-1.5 h-9 px-3 rounded-xl border text-xs font-semibold transition-all cursor-pointer select-none shrink-0 ${
              isPreviewMode
                ? 'bg-violet-50 dark:bg-violet-950/50 text-violet-700 dark:text-violet-300 border-violet-300 dark:border-violet-700 ring-2 ring-violet-500/20 shadow-2xs'
                : 'bg-slate-50 dark:bg-slate-850 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700'
            }`}
            title={
              isPreviewMode
                ? '【预览模式已开启】执行时不发真实网络请求，点击切换为真实发包'
                : '【真实请求模式】点击开启预览模式（仅校验并生成报文）'
            }
          >
            {isPreviewMode ? (
              <Eye className="h-3.5 w-3.5 text-violet-600 dark:text-violet-400 shrink-0" />
            ) : (
              <EyeOff className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500 shrink-0" />
            )}
            <span className="whitespace-nowrap">{isPreviewMode ? '预览模式 (开启)' : '预览模式'}</span>
          </button>

          {isInvoking ? (
            <Button
              size="sm"
              onClick={onCancel}
              className="flex-1 sm:flex-initial h-9 px-4 sm:px-5 rounded-xl font-bold text-xs gap-1.5 cursor-pointer bg-slate-800 hover:bg-slate-700 dark:bg-slate-200 dark:hover:bg-slate-300 text-white dark:text-slate-900 shrink-0"
              title="立即中止当前进行中的请求"
            >
              <X className="h-3.5 w-3.5 shrink-0" />
              <span className="whitespace-nowrap">取消请求</span>
            </Button>
          ) : (
            <Button
              size="sm"
              onClick={onSend}
              disabled={sendDisabled}
              className={`flex-1 sm:flex-initial h-9 px-4 sm:px-5 rounded-xl font-bold text-xs gap-1.5 cursor-pointer transition-all text-white shrink-0 ${
                isPreviewMode
                  ? 'bg-violet-600 hover:bg-violet-700 shadow-xs shadow-violet-500/20'
                  : 'bg-orange-500 hover:bg-orange-600 shadow-xs shadow-orange-500/20'
              }`}
              title={
                isPreviewMode
                  ? '【预览执行】参数校验与报文构建，不向服务端发起真实网络请求 (⌘↵)'
                  : '【发送请求】向目标服务端发起真实 API 调用 (⌘↵)'
              }
            >
              {isPreviewMode ? (
                <Sparkles className="h-3.5 w-3.5 shrink-0" />
              ) : (
                <Send className="h-3.5 w-3.5 shrink-0" />
              )}
              <span className="whitespace-nowrap">{isPreviewMode ? '预览执行' : '发送'}</span>
              <kbd
                className={`hidden sm:inline-block ml-1 font-mono text-[10px] px-1 rounded ${
                  isPreviewMode ? 'bg-violet-700/60 text-violet-100' : 'bg-orange-600/60 text-orange-100'
                }`}
              >
                ⌘↵
              </kbd>
            </Button>
          )}
        </div>
      </div>

      {/* 预览模式生效提示条（无持续闪动噪音） */}
      {isPreviewMode && (
        <div className="flex items-center justify-between rounded-lg bg-violet-50/90 dark:bg-violet-950/60 border border-violet-200/90 dark:border-violet-800/80 px-3 py-1.5 text-xs text-violet-800 dark:text-violet-200">
          <div className="flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-violet-600 shrink-0" />
            <span>
              <strong>预览模式已开启</strong>：仅在本地校验入参并构建请求报文，<strong>不发起真实网络请求</strong>。
            </span>
          </div>
          <button
            type="button"
            onClick={onDisablePreview}
            className="text-[11px] text-violet-600 dark:text-violet-400 hover:text-violet-900 dark:hover:text-violet-100 underline font-semibold ml-2 cursor-pointer shrink-0"
          >
            关闭预览模式
          </button>
        </div>
      )}
    </div>
  )
}
