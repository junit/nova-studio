import React, { useEffect, useMemo, useRef, useState } from 'react'
import { safeHttpUrl } from '@/lib/safe-url'
import {
  AlertCircle,
  ArrowRight,
  Check,
  CheckCircle2,
  Copy,
  ExternalLink,
  FileCode,
  HelpCircle,
  Info,
  Layers,
  Maximize2,
  Minimize2,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  Sparkles,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import { ApiMeta, getCleanApiName, useApiStore } from '@/stores/apiStore'
import { copyText } from '@/lib/clipboard'
import { resolveProtocolUiAdapter } from '@/lib/protocol-ui-adapters'
import {
  buildDocExampleTabPatch,
  getApiHttpMethod,
  getMethodBadgeClasses,
  resolveApiProtocol,
  resolveOpenApiBaseUrl,
  resolveOpenApiPathTemplate,
  resolveProtocolCapabilities,
} from '@/lib/workbench-protocol'
import {
  DocSummary,
  DocSyncStatus,
  ErrorCodeItem,
  ExampleItem,
  parseRateLimitSpec,
  RequestFieldItem,
  ResponseFieldItem,
  StructuredDoc,
  UrlParamItem,
} from './docs/types'
import { useDocSync, type UseDocSyncResult } from './docs/useDocSync'
import { DocSyncModal } from './docs/DocSyncModal'
import { DocRateLimitBadge, DocRateLimitPanel } from './docs/DocRateLimitSection'

export type {
  DocSummary,
  DocSyncStatus,
  ErrorCodeItem,
  ExampleItem,
  RequestFieldItem,
  ResponseFieldItem,
  StructuredDoc,
  UrlParamItem,
}

interface ApiDocsViewerProps {
  api: ApiMeta
  onApplyExample?: (example: ExampleItem) => void
  onGoToDebug?: () => void
  onToggleExpand?: () => void
  isExpanded?: boolean
  hideExpandButton?: boolean
  externalSync?: UseDocSyncResult
  refreshToken?: number
}

const SOURCE_MODE_BADGE: Record<string, { label: string; title: string }> = {
  openapi: { label: 'OpenAPI', title: '通过导入的 OpenAPI 规范自动解析生成' },
  aliyun_acs3: { label: 'ACS3 Meta', title: '基于阿里云 ACS3 接口元数据生成' },
  custom: { label: 'Custom', title: '基于自定义服务接口定义生成' },
  html: { label: '网页 HTML', title: '通过解析官方静态 HTML 网页获得' },
  api: { label: '动态 API', title: '通过动态文档详情接口获得' },
}

export const ApiDocsViewer: React.FC<ApiDocsViewerProps> = ({
  api,
  onApplyExample,
  onGoToDebug,
  onToggleExpand,
  isExpanded = false,
  hideExpandButton = false,
  externalSync,
  refreshToken,
}) => {
  const { updateActiveTab, showToast, cloudServices } = useApiStore()
  const currentService = useMemo(
    () => cloudServices.find((s) => s.id === (api.service_type || 'im')) || null,
    [cloudServices, api.service_type]
  )
  const apiProtocol = resolveApiProtocol(api, currentService)
  const protocolCaps = resolveProtocolCapabilities(api, currentService)
  const adapter = useMemo(
    () => resolveProtocolUiAdapter(apiProtocol, protocolCaps),
    [apiProtocol, protocolCaps]
  )
  const docConfig = useMemo(
    () => adapter.getDocConfig(api, currentService),
    [adapter, api, currentService]
  )
  const httpMethod = getApiHttpMethod(api)
  const baseUrl = resolveOpenApiBaseUrl(api, currentService)
  const pathTemplate = resolveOpenApiPathTemplate(api)

  const [doc, setDoc] = useState<StructuredDoc | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [activeReqExampleIdx, setActiveReqExampleIdx] = useState(0)
  const [activeRespExampleIdx, setActiveRespExampleIdx] = useState(0)
  const [copiedKey, setCopiedKey] = useState<string | null>(null)
  const [errorSearch, setErrorSearch] = useState('')
  const [isSelfModalOpen, setIsSelfModalOpen] = useState(false)
  const [showSimpleNotice, setShowSimpleNotice] = useState(false)
  const [showBatchModal, setShowBatchModal] = useState(false)

  const activeApiIdRef = useRef(api.api_id)
  const mountedRef = useRef(true)
  const autoSyncedRef = useRef<Set<string>>(new Set())

  const fetchDoc = async (showLoading = true, signal?: AbortSignal) => {
    const requestedApiId = api.api_id
    if (showLoading) setIsLoading(true)
    try {
      const res = await fetch(`/api/docs/${encodeURIComponent(requestedApiId)}`, { signal })
      const data = await res.json()
      if (!mountedRef.current || signal?.aborted || activeApiIdRef.current !== requestedApiId) {
        return
      }
      if (data.status === 'success') {
        setDoc(data.data)
        setActiveReqExampleIdx(0)
        setActiveRespExampleIdx(0)
        setShowSimpleNotice(false)
      }
    } catch (e: any) {
      if (e?.name !== 'AbortError') console.error('Failed to load doc', e)
    } finally {
      if (
        showLoading &&
        mountedRef.current &&
        !signal?.aborted &&
        activeApiIdRef.current === requestedApiId
      ) {
        setIsLoading(false)
      }
    }
  }

  const internalSync = useDocSync({
    serviceId: api.service_type || 'im',
    serviceName: currentService?.name || api.service_name || '当前服务',
    enabled: docConfig.supportsDocScraper && !externalSync,
    treeSyncKind: docConfig.supportsTreeSync,
    onSingleSynced: (syncedApiId, syncedDoc) => {
      if (syncedApiId === activeApiIdRef.current && syncedDoc) {
        setDoc(syncedDoc)
      }
    },
    onIdleAfterSync: () => {
      void fetchDoc(false)
    },
  })

  const docSync = externalSync || internalSync
  const isSyncingThis = docSync.syncingApiId === api.api_id

  useEffect(() => {
    mountedRef.current = true
    activeApiIdRef.current = api.api_id
    const controller = new AbortController()
    void fetchDoc(true, controller.signal)
    return () => {
      mountedRef.current = false
      controller.abort()
    }
  }, [api.api_id, api.endpoint])

  useEffect(() => {
    if (!refreshToken) return
    const controller = new AbortController()
    void fetchDoc(false, controller.signal)
    return () => controller.abort()
  }, [refreshToken])

  const handleCopyText = async (text: string, label: string) => {
    if (!text) return
    const ok = await copyText(text)
    if (!ok) {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
      return
    }
    setCopiedKey(text)
    showToast({ type: 'success', message: `已复制 ${label}: ${text}` })
    setTimeout(() => {
      setCopiedKey((prev) => (prev === text ? null : prev))
    }, 1500)
  }

  const renderCopyableFieldName = (
    name: string,
    label = '字段名',
    colorClass = 'text-slate-900 dark:text-slate-100'
  ) => (
    <div
      onClick={() => void handleCopyText(name, label)}
      className={`group/copy inline-flex items-center gap-1.5 font-mono font-bold ${colorClass} hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer transition-colors select-text`}
      title={`点击复制 ${label}`}
    >
      <span>{name}</span>
      {copiedKey === name ? (
        <Check className="h-3 w-3 text-emerald-600 dark:text-emerald-400 shrink-0" />
      ) : (
        <Copy className="h-2.5 w-2.5 opacity-0 group-hover/copy:opacity-80 text-slate-400 hover:text-blue-500 transition-opacity shrink-0" />
      )}
    </div>
  )

  const handleSingleSync = async () => {
    const updated = await docSync.syncSingleApi(api, docSync.syncMode)
    if (updated && activeApiIdRef.current === api.api_id && mountedRef.current) {
      setDoc(updated)
    }
  }

  // 打开未同步官方文档时静默防抖触发一次自动同步（避免并发请求及与批量同步撞车）
  const syncSingleApiRef = useRef(docSync.syncSingleApi)
  syncSingleApiRef.current = docSync.syncSingleApi

  useEffect(() => {
    if (!docConfig.supportsDocScraper || isLoading || !doc) return
    if (doc.api_id !== api.api_id || doc.status !== 'not_synced') return
    if (docSync.syncingApiId || docSync.syncStatus?.is_running) return
    if (autoSyncedRef.current.has(api.api_id)) return
    const targetApi = api
    const timer = window.setTimeout(() => {
      if (!mountedRef.current || activeApiIdRef.current !== targetApi.api_id) return
      if (autoSyncedRef.current.has(targetApi.api_id)) return
      autoSyncedRef.current.add(targetApi.api_id)
      void syncSingleApiRef.current(targetApi, 'auto', { silent: true }).then((updated) => {
        if (updated && activeApiIdRef.current === targetApi.api_id && mountedRef.current) {
          setDoc(updated)
        }
      })
    }, 350)
    return () => window.clearTimeout(timer)
  }, [
    docConfig.supportsDocScraper,
    isLoading,
    doc,
    api,
    docSync.syncingApiId,
    docSync.syncStatus?.is_running,
  ])

  const handleApplyExampleToRequest = (example: ExampleItem) => {
    if (onApplyExample) {
      onApplyExample(example)
      return
    }
    const result = buildDocExampleTabPatch(api, currentService, example)
    updateActiveTab(result.patch)
    showToast({ type: result.toastType, message: result.toastMessage })
  }

  const filteredErrorCodes = useMemo(() => {
    if (!doc?.error_codes) return []
    if (!errorSearch.trim()) return doc.error_codes
    const q = errorSearch.trim().toLowerCase()
    return doc.error_codes.filter(
      (ec) =>
        ec.code.toLowerCase().includes(q) ||
        ec.description.toLowerCase().includes(q) ||
        (ec.solution && ec.solution.toLowerCase().includes(q))
    )
  }, [doc?.error_codes, errorSearch])

  const overviewLines = useMemo(() => {
    if (!doc?.overview) return []
    return doc.overview
      .split('\n')
      .map((l) => l.trim())
      .filter((l) => l && !l.startsWith('以下视频') && l !== '\uFEFF')
  }, [doc?.overview])

  const parsedRateLimit = useMemo(() => parseRateLimitSpec(doc?.rate_limit), [doc?.rate_limit])

  const sectionAnchors = useMemo(() => {
    const anchors: Array<{ id: string; label: string }> = []
    if (overviewLines.length > 0) anchors.push({ id: 'doc-overview', label: '功能说明' })
    if (doc?.url_params && doc.url_params.length > 0) {
      anchors.push({ id: 'doc-url-params', label: 'URL与公共参数' })
    }
    if (doc?.request_examples && doc.request_examples.length > 0) {
      anchors.push({ id: 'doc-req-examples', label: '请求示例' })
    }
    anchors.push({ id: 'doc-req-fields', label: '请求参数' })
    if (doc?.response_examples && doc.response_examples.length > 0) {
      anchors.push({ id: 'doc-resp-examples', label: '应答示例' })
    }
    if (doc?.response_body_fields && doc.response_body_fields.length > 0) {
      anchors.push({ id: 'doc-resp-fields', label: '应答字段' })
    }
    anchors.push({ id: 'doc-error-codes', label: '错误码' })
    return anchors
  }, [doc, overviewLines.length])

  const scrollToSection = (id: string) => {
    document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  if (isLoading) {
    return (
      <div className="flex flex-col items-center justify-center p-12 text-slate-400 space-y-3">
        <RefreshCw className="h-6 w-6 animate-spin text-blue-500" />
        <p className="text-xs font-semibold text-slate-600 dark:text-slate-400">正在载入接口文档...</p>
      </div>
    )
  }

  const isSynced = doc && doc.status === 'synced'
  const endpointDisplay = docConfig.formatEndpointPath(api, baseUrl, pathTemplate)
  const sourceBadge = doc?.source_mode ? SOURCE_MODE_BADGE[doc.source_mode] : null

  return (
    <div className="space-y-4 text-xs text-slate-700 dark:text-slate-300 pb-12">
      {/* 顶部操作与同步状态栏 */}
      <div className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-3.5 shadow-2xs">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 min-w-0 flex-wrap">
            <span
              className={`font-mono text-[9px] font-semibold px-1.5 py-0.5 rounded border shrink-0 ${getMethodBadgeClasses(
                httpMethod,
                'compact'
              )}`}
            >
              {httpMethod}
            </span>
            <h3 className="font-bold text-sm text-slate-900 dark:text-slate-100 truncate">
              {getCleanApiName(doc?.title || api.name, api.command, api.action)}
            </h3>

            {docConfig.sourceKind === 'openapi_spec' ? (
              <Badge
                variant="outline"
                className="bg-purple-50 dark:bg-purple-950/60 text-purple-700 dark:text-purple-300 border-purple-200 dark:border-purple-800 text-[10px] gap-1 px-1.5 py-0 shrink-0"
              >
                <CheckCircle2 className="h-2.5 w-2.5" />
                <span>OpenAPI 规范</span>
              </Badge>
            ) : docConfig.sourceKind === 'schema_meta' ? (
              <Badge
                variant="outline"
                className="bg-indigo-50 dark:bg-indigo-950/60 text-indigo-700 dark:text-indigo-300 border-indigo-200 dark:border-indigo-800 text-[10px] gap-1 px-1.5 py-0 shrink-0"
              >
                <CheckCircle2 className="h-2.5 w-2.5" />
                <span>{apiProtocol === 'aliyun_acs3' ? '阿里云 ACS3 元数据' : '自定义接口定义'}</span>
              </Badge>
            ) : isSynced ? (
              <div className="flex items-center gap-1.5 shrink-0">
                <Badge
                  variant="outline"
                  className="bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-400 border-emerald-200 dark:border-emerald-800 text-[10px] gap-1 px-1.5 py-0"
                >
                  <CheckCircle2 className="h-2.5 w-2.5" />
                  <span>已同步 · {doc?.sync_time}</span>
                </Badge>
                {sourceBadge && (
                  <span
                    className="text-[10px] font-mono font-medium px-1.5 py-0.2 rounded bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-400 border border-slate-200 dark:border-slate-700"
                    title={sourceBadge.title}
                  >
                    {sourceBadge.label}
                  </span>
                )}
              </div>
            ) : (
              <Badge
                variant="outline"
                className="bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-400 border-amber-200 dark:border-amber-800 text-[10px] gap-1 px-1.5 py-0 shrink-0"
              >
                <AlertCircle className="h-2.5 w-2.5" />
                <span>未同步官方结构</span>
              </Badge>
            )}
          </div>

          {/* 操作按钮区 */}
          <div className="flex items-center gap-2 flex-wrap">
            {onGoToDebug && (
              <Button
                size="sm"
                onClick={onGoToDebug}
                className="h-7 text-xs bg-blue-600 hover:bg-blue-500 text-white font-semibold gap-1 cursor-pointer shadow-2xs"
                title="在接口调试工作台中打开该接口"
              >
                <span>前往调试</span>
                <ArrowRight className="h-3 w-3" />
              </Button>
            )}

            {(() => {
              const safeDocUrl = safeHttpUrl(api.doc_url)
              if (!safeDocUrl) return null
              return (
              <a
                href={safeDocUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700 text-slate-600 dark:text-slate-300 font-medium text-xs transition-colors"
                title={`在新窗口打开${docConfig.externalDocLabel}`}
              >
                <span>{docConfig.externalDocLabel}</span>
                <ExternalLink className="h-3 w-3" />
              </a>
              )
            })()}

            {docConfig.supportsDocScraper && (
              <>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => void handleSingleSync()}
                  disabled={isSyncingThis}
                  className="h-7 text-xs border-slate-200 dark:border-slate-750 hover:bg-blue-50 dark:hover:bg-blue-950/40 text-blue-600 dark:text-blue-400 gap-1.5 font-semibold cursor-pointer shadow-2xs"
                  title="重新抓取官方文档并结构化保存（默认智能混合模式）"
                >
                  <RefreshCw className={`h-3 w-3 ${isSyncingThis ? 'animate-spin' : ''}`} />
                  <span>{isSyncingThis ? '同步中...' : '刷新文档'}</span>
                </Button>

                {!externalSync && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      setShowBatchModal(true)
                      void docSync.pollStatus({ refreshSummaryOnIdle: false })
                      void docSync.fetchSummary()
                    }}
                    className="h-7 text-xs border-slate-200 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-300 gap-1.5 font-medium cursor-pointer shadow-2xs"
                    title="打开官方文档批量同步面板"
                  >
                    <Layers className="h-3 w-3 text-blue-600 dark:text-blue-400" />
                    <span>批量同步</span>
                  </Button>
                )}
              </>
            )}

            {!hideExpandButton && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  if (onToggleExpand) onToggleExpand()
                  else setIsSelfModalOpen(true)
                }}
                className="h-7 text-xs border-slate-200 dark:border-slate-700 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-700 dark:text-slate-300 gap-1.5 font-medium cursor-pointer shadow-2xs"
                title="放大阅读该接口文档"
              >
                <Maximize2 className="h-3 w-3 text-slate-500 dark:text-slate-400" />
                <span>{isExpanded ? '还原' : '放大阅读'}</span>
              </Button>
            )}
          </div>
        </div>

        {/* 基础接口调用说明 */}
        <div className="mt-2.5 pt-2.5 border-t border-slate-100 dark:border-slate-800 flex flex-wrap items-center gap-y-1.5 gap-x-4 text-[11px] text-slate-500 dark:text-slate-400 font-mono">
          <div>
            接口协议:{' '}
            <span className="font-bold text-slate-700 dark:text-slate-300">
              {docConfig.protocolDisplayLabel(httpMethod)}
            </span>
          </div>
          <div className="min-w-0">
            {docConfig.endpointLabel}{' '}
            <span className="font-bold text-blue-600 dark:text-blue-400 break-all">
              {endpointDisplay}
            </span>
          </div>
          {parsedRateLimit && (
            <DocRateLimitBadge
              parsedRateLimit={parsedRateLimit}
              showSimpleNotice={showSimpleNotice}
              onToggleSimpleNotice={() => setShowSimpleNotice((prev) => !prev)}
            />
          )}
        </div>

        {showSimpleNotice &&
          parsedRateLimit &&
          !parsedRateLimit.isRichSpec &&
          parsedRateLimit.notices.length > 0 && (
            <div className="mt-2.5 p-2.5 rounded-lg bg-blue-50/50 dark:bg-slate-850 border border-blue-100 dark:border-slate-800 text-[11px] text-slate-700 dark:text-slate-300 space-y-1">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-blue-950 dark:text-blue-300 flex items-center gap-1">
                  <Info className="h-3 w-3 text-blue-500" />
                  接口调频与计费说明
                </span>
                <button
                  type="button"
                  onClick={() => setShowSimpleNotice(false)}
                  className="text-[10px] text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                >
                  收起
                </button>
              </div>
              <ul className="list-disc list-inside space-y-0.5 text-slate-600 dark:text-slate-400 text-[11px]">
                {parsedRateLimit.notices.map((n, idx) => (
                  <li key={idx} className="leading-relaxed">
                    {n}
                  </li>
                ))}
              </ul>
            </div>
          )}

        {/* 轻量章节快捷导航 */}
        <div className="mt-2.5 pt-2 border-t border-slate-100 dark:border-slate-800/80 flex items-center gap-1.5 overflow-x-auto scrollbar-none">
          {sectionAnchors.map((sec) => (
            <button
              key={sec.id}
              type="button"
              onClick={() => scrollToSection(sec.id)}
              className="px-2 py-0.5 rounded-md bg-slate-100/80 dark:bg-slate-800/80 hover:bg-blue-50 dark:hover:bg-blue-950/50 text-slate-600 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 text-[10px] font-medium whitespace-nowrap cursor-pointer transition-colors"
            >
              {sec.label}
            </button>
          ))}
        </div>
      </div>

      {/* 多维配额中心 */}
      {parsedRateLimit && parsedRateLimit.isRichSpec && (
        <DocRateLimitPanel
          apiName={api.name}
          parsedRateLimit={parsedRateLimit}
          onCopy={(text, label) => void handleCopyText(text, label)}
        />
      )}

      {/* 功能说明 */}
      {overviewLines.length > 0 && (
        <div
          id="doc-overview"
          className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-2.5 shadow-2xs"
        >
          <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
            <Info className="h-3.5 w-3.5 text-blue-500 dark:text-blue-400" />
            <span>功能说明</span>
          </div>
          <ul className="space-y-2 bg-slate-50/70 dark:bg-slate-950/60 p-3.5 rounded-lg border border-slate-100 dark:border-slate-800 font-sans text-xs">
            {overviewLines.map((line, idx) => {
              const isCaution = line.startsWith('注意：')
              const isInfo = line.startsWith('说明：') || line.startsWith('提示：')
              if (isCaution || isInfo) {
                const tag = line.slice(0, 3)
                const content = line.slice(3)
                return (
                  <li
                    key={idx}
                    className={`flex items-start gap-2.5 p-3 rounded-lg border text-xs my-1 font-medium shadow-2xs ${
                      isCaution
                        ? 'bg-amber-50/50 dark:bg-amber-950/20 border-amber-200/70 dark:border-amber-800/50 text-slate-800 dark:text-slate-200'
                        : 'bg-blue-50/50 dark:bg-blue-950/20 border-blue-200/70 dark:border-blue-900/50 text-slate-800 dark:text-slate-200'
                    }`}
                  >
                    {isCaution ? (
                      <AlertCircle className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
                    ) : (
                      <Info className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400 shrink-0 mt-0.5" />
                    )}
                    <span
                      className={`font-semibold text-[10px] px-1.5 py-0.5 rounded shrink-0 ${
                        isCaution
                          ? 'bg-amber-100 dark:bg-amber-900/60 text-amber-900 dark:text-amber-200'
                          : 'bg-blue-100 dark:bg-blue-900/60 text-blue-900 dark:text-blue-200'
                      }`}
                    >
                      {tag}
                    </span>
                    <span className="leading-relaxed flex-1 text-slate-700 dark:text-slate-300 font-normal">
                      {content}
                    </span>
                  </li>
                )
              }
              return (
                <li
                  key={idx}
                  className="flex items-start gap-2.5 text-slate-700 dark:text-slate-300 leading-relaxed"
                >
                  <span className="h-1.5 w-1.5 rounded-full bg-blue-500/80 dark:bg-blue-400 shrink-0 mt-1.5" />
                  <span className="flex-1">{line}</span>
                </li>
              )
            })}
          </ul>
        </div>
      )}

      {/* 请求 URL 示例 */}
      {doc?.request_url_sample && (
        <div className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-2.5 shadow-2xs">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
              <ExternalLink className="h-3.5 w-3.5 text-blue-500 dark:text-blue-400" />
              <span>请求 URL 示例 (Endpoint Sample)</span>
            </div>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => void handleCopyText(doc.request_url_sample!.trim(), '请求 URL 示例')}
              className="h-6 px-2 text-[11px] gap-1 text-slate-600 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer"
            >
              <Copy className="h-3 w-3" />
              <span>复制 URL</span>
            </Button>
          </div>
          <div className="rounded-lg bg-slate-50 dark:bg-slate-850 p-2.5 border border-slate-200/80 dark:border-slate-800 font-mono text-[11px] text-slate-800 dark:text-slate-200 break-all select-text">
            {doc.request_url_sample.trim()}
          </div>
        </div>
      )}

      {/* URL / 公共参数说明 */}
      {doc?.url_params && doc.url_params.length > 0 && (
        <div
          id="doc-url-params"
          className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 shadow-2xs"
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
              <Info className="h-3.5 w-3.5 text-indigo-500 dark:text-indigo-400" />
              <span>{docConfig.urlParamsSectionTitle}</span>
            </div>
            <span className="text-[11px] font-mono text-slate-400 dark:text-slate-500">
              共 {doc.url_params.length} 项参数
            </span>
          </div>

          <div className="rounded-lg border border-slate-200 dark:border-slate-800 overflow-x-auto shadow-2xs">
            <table className="w-full text-left text-xs border-collapse">
              <thead className="bg-slate-50/90 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-400 font-semibold">
                <tr>
                  <th className="py-2.5 px-3 w-44 whitespace-nowrap">参数名</th>
                  <th className="py-2.5 px-3">说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 text-[11px]">
                {doc.url_params.map((up, idx) => (
                  <tr
                    key={idx}
                    className="hover:bg-slate-50/70 dark:hover:bg-slate-850/60 transition-colors"
                  >
                    <td className="py-2.5 px-3 whitespace-nowrap align-top">
                      {renderCopyableFieldName(
                        up.name,
                        'URL 参数名',
                        'text-indigo-700 dark:text-indigo-400'
                      )}
                    </td>
                    <td className="py-2.5 px-3 text-slate-600 dark:text-slate-300 leading-relaxed font-sans select-text">
                      {up.description}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* 请求示例 */}
      {doc?.request_examples && doc.request_examples.length > 0 && (
        <div
          id="doc-req-examples"
          className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 shadow-2xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
              <FileCode className="h-3.5 w-3.5 text-blue-500 dark:text-blue-400" />
              <span>请求包体示例 (Request Body)</span>
            </div>

            {doc.request_examples.length > 1 && (
              <div className="flex items-center gap-1 bg-slate-100 dark:bg-slate-800 p-0.5 rounded-lg max-w-full overflow-x-auto">
                {doc.request_examples.map((ex, idx) => (
                  <button
                    key={idx}
                    type="button"
                    onClick={() => setActiveReqExampleIdx(idx)}
                    className={`px-2.5 py-1 text-[11px] font-medium rounded-md transition-all whitespace-nowrap cursor-pointer ${
                      activeReqExampleIdx === idx
                        ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 shadow-2xs font-semibold'
                        : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                    }`}
                  >
                    {ex.title || `场景 ${idx + 1}`}
                  </button>
                ))}
              </div>
            )}
          </div>

          {doc.request_examples[activeReqExampleIdx] && (
            <div className="space-y-2">
              <JsonCodeEditor
                value={
                  doc.request_examples[activeReqExampleIdx].clean_json ||
                  doc.request_examples[activeReqExampleIdx].content
                }
                readOnly={true}
                maxHeight="380px"
                minHeight="140px"
                label={doc.request_examples[activeReqExampleIdx].title || '请求示例'}
                extraActions={
                  <Button
                    size="sm"
                    onClick={() =>
                      handleApplyExampleToRequest(doc.request_examples[activeReqExampleIdx])
                    }
                    className="h-6 px-2.5 bg-blue-600 hover:bg-blue-500 text-white text-xs cursor-pointer shadow-xs gap-1 font-semibold"
                    title="将此示例自动填入工作台对应参数区并调试"
                  >
                    <Send className="h-3 w-3" />
                    <span className="text-[11px]">应用到请求体</span>
                  </Button>
                }
              />

              {doc.request_examples[activeReqExampleIdx].title && (
                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                  场景说明:{' '}
                  <span className="font-medium text-slate-700 dark:text-slate-300">
                    {doc.request_examples[activeReqExampleIdx].title}
                  </span>
                </p>
              )}
            </div>
          )}
        </div>
      )}

      {/* 请求字段说明 */}
      <div
        id="doc-req-fields"
        className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 shadow-2xs"
      >
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
            <Sparkles className="h-3.5 w-3.5 text-blue-500 dark:text-blue-400" />
            <span>请求包字段说明 (Request Parameters)</span>
          </div>
          <span className="text-[11px] font-mono text-slate-400 dark:text-slate-500">
            共 {doc?.request_body_fields?.length || 0} 项参数
          </span>
        </div>

        {doc?.request_body_fields && doc.request_body_fields.length > 0 ? (
          <div className="rounded-lg border border-slate-200 dark:border-slate-800 overflow-x-auto shadow-2xs">
            <table className="w-full text-left text-xs border-collapse">
              <thead className="bg-slate-50/90 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-400 font-semibold">
                <tr>
                  <th className="py-2.5 px-3 w-44 whitespace-nowrap">字段名</th>
                  <th className="py-2.5 px-3 w-28 whitespace-nowrap">类型</th>
                  <th className="py-2.5 px-3 w-28 whitespace-nowrap">属性</th>
                  <th className="py-2.5 px-3">说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 text-[11px]">
                {doc.request_body_fields.map((field, idx) => {
                  const isRequired = field.required === '必填'
                  const isOptional = field.required === '选填'
                  const isCommon = field.required === '公共参数'
                  const isCustomReq = !isRequired && !isOptional && !isCommon && field.required
                  return (
                    <tr
                      key={idx}
                      className="hover:bg-slate-50/70 dark:hover:bg-slate-850/60 transition-colors"
                    >
                      <td className="py-2.5 px-3 whitespace-nowrap align-top">
                        {renderCopyableFieldName(field.name, '请求字段名')}
                      </td>
                      <td className="py-2.5 px-3 font-mono text-slate-500 dark:text-slate-400 whitespace-nowrap align-top">
                        <span className="inline-block px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border border-slate-200/60 dark:border-slate-750 font-mono text-[10px]">
                          {field.type || 'String'}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 whitespace-nowrap align-top">
                        {isRequired && (
                          <span className="inline-flex items-center px-2 py-0.5 rounded bg-rose-50 dark:bg-rose-950/60 text-rose-700 dark:text-rose-400 font-bold border border-rose-200 dark:border-rose-800 whitespace-nowrap text-[11px]">
                            必填
                          </span>
                        )}
                        {isOptional && (
                          <span className="inline-flex items-center px-2 py-0.5 rounded bg-slate-50 dark:bg-slate-800 text-slate-500 dark:text-slate-400 font-medium border border-slate-200 dark:border-slate-700 whitespace-nowrap text-[11px]">
                            选填
                          </span>
                        )}
                        {isCommon && (
                          <span
                            className="inline-flex items-center px-2 py-0.5 rounded bg-purple-50 dark:bg-purple-950/60 text-purple-700 dark:text-purple-400 font-semibold border border-purple-200 dark:border-purple-800 whitespace-nowrap text-[10px]"
                            title="公共参数由调用引擎或 SDK 自动填充，无需手动传入"
                          >
                            公共参数
                          </span>
                        )}
                        {isCustomReq && (
                          <span
                            className="inline-flex items-center px-2 py-0.5 rounded bg-amber-50 dark:bg-amber-950/60 text-amber-800 dark:text-amber-400 font-medium border border-amber-200 dark:border-amber-800 whitespace-nowrap text-[10px]"
                            title={field.required}
                          >
                            {field.required}
                          </span>
                        )}
                      </td>
                      <td className="py-2.5 px-3 text-slate-600 dark:text-slate-300 leading-relaxed font-sans">
                        {field.description}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-xs text-slate-400 dark:text-slate-500 italic py-2">
            该接口无需特别请求包体参数，或参数已展示在上方 Path / Query / Header 列表中。
          </p>
        )}
      </div>

      {/* 应答示例 */}
      {doc?.response_examples && doc.response_examples.length > 0 && (
        <div
          id="doc-resp-examples"
          className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 shadow-2xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
              <FileCode className="h-3.5 w-3.5 text-emerald-500 dark:text-emerald-400" />
              <span>应答包体示例 (Response Body)</span>
            </div>

            {doc.response_examples.length > 1 && (
              <div className="flex items-center gap-1 bg-slate-100 dark:bg-slate-800 p-0.5 rounded-lg max-w-full overflow-x-auto">
                {doc.response_examples.map((ex, idx) => (
                  <button
                    key={idx}
                    type="button"
                    onClick={() => setActiveRespExampleIdx(idx)}
                    className={`px-2.5 py-1 text-[11px] font-medium rounded-md transition-all whitespace-nowrap cursor-pointer ${
                      activeRespExampleIdx === idx
                        ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 shadow-2xs font-semibold'
                        : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                    }`}
                  >
                    {ex.title || `应答 ${idx + 1}`}
                  </button>
                ))}
              </div>
            )}
          </div>

          {doc.response_examples[activeRespExampleIdx] && (
            <JsonCodeEditor
              value={
                doc.response_examples[activeRespExampleIdx].clean_json ||
                doc.response_examples[activeRespExampleIdx].content
              }
              readOnly={true}
              maxHeight="380px"
              minHeight="140px"
              label={doc.response_examples[activeRespExampleIdx].title || '应答示例'}
            />
          )}
        </div>
      )}

      {/* 应答字段说明 */}
      {doc?.response_body_fields && doc.response_body_fields.length > 0 && (
        <div
          id="doc-resp-fields"
          className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 shadow-2xs"
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
              <Sparkles className="h-3.5 w-3.5 text-emerald-500 dark:text-emerald-400" />
              <span>应答包字段说明 (Response Parameters)</span>
            </div>
            <span className="text-[11px] font-mono text-slate-400 dark:text-slate-500">
              共 {doc.response_body_fields.length} 项参数
            </span>
          </div>

          <div className="rounded-lg border border-slate-200 dark:border-slate-800 overflow-x-auto shadow-2xs">
            <table className="w-full text-left text-xs border-collapse">
              <thead className="bg-slate-50/90 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-400 font-semibold">
                <tr>
                  <th className="py-2.5 px-3 w-48">字段名</th>
                  <th className="py-2.5 px-3 w-28">类型</th>
                  <th className="py-2.5 px-3">说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 text-[11px]">
                {doc.response_body_fields.map((field, idx) => (
                  <tr
                    key={idx}
                    className="hover:bg-slate-50/70 dark:hover:bg-slate-850/60 transition-colors"
                  >
                    <td className="py-2.5 px-3 whitespace-nowrap align-top">
                      {renderCopyableFieldName(field.name, '应答字段名')}
                    </td>
                    <td className="py-2.5 px-3 font-mono text-slate-500 dark:text-slate-400 whitespace-nowrap align-top">
                      <span className="inline-block px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border border-slate-200/60 dark:border-slate-750 font-mono text-[10px]">
                        {field.type || 'String'}
                      </span>
                    </td>
                    <td className="py-2.5 px-3 text-slate-600 dark:text-slate-300 leading-relaxed font-sans">
                      {field.description}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* 错误码 */}
      <div
        id="doc-error-codes"
        className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-3 shadow-2xs"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
            <ShieldAlert className="h-3.5 w-3.5 text-rose-500" />
            <span>状态码 / 错误码速查 (Error Codes)</span>
            <Badge
              variant="outline"
              className="text-[10px] ml-1 bg-slate-50 dark:bg-slate-800 text-slate-500 dark:text-slate-400 font-mono border-slate-200 dark:border-slate-700"
            >
              {filteredErrorCodes.length} 项
            </Badge>
          </div>

          {doc?.error_codes && doc.error_codes.length > 5 && (
            <div className="relative w-56">
              <Search className="absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400" />
              <Input
                value={errorSearch}
                onChange={(e) => setErrorSearch(e.target.value)}
                placeholder="搜索错误码或关键字..."
                className="pl-8 pr-7 h-7 text-xs bg-slate-50 dark:bg-slate-850 border-slate-200 dark:border-slate-750 text-slate-800 dark:text-slate-100 focus-visible:ring-blue-500"
              />
              {errorSearch && (
                <button
                  type="button"
                  onClick={() => setErrorSearch('')}
                  className="absolute right-2 top-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
          )}
        </div>

        {filteredErrorCodes.length > 0 ? (
          <div className="rounded-lg border border-slate-200 dark:border-slate-800 overflow-x-auto shadow-2xs">
            <table className="w-full text-left text-xs border-collapse">
              <thead className="bg-slate-50/90 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-600 dark:text-slate-400 font-semibold">
                <tr>
                  <th className="py-2.5 px-3 w-32">错误码</th>
                  <th className="py-2.5 px-3 w-72">含义说明</th>
                  <th className="py-2.5 px-3">处理 / 排查建议</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 text-[11px]">
                {filteredErrorCodes.map((ec, idx) => (
                  <tr
                    key={idx}
                    className="hover:bg-slate-50/70 dark:hover:bg-slate-850/60 transition-colors"
                  >
                    <td className="py-2.5 px-3 whitespace-nowrap align-top">
                      {renderCopyableFieldName(ec.code, '错误码', 'text-rose-700 dark:text-rose-400')}
                    </td>
                    <td className="py-2.5 px-3 font-semibold text-slate-800 dark:text-slate-200 leading-relaxed font-sans select-text">
                      {ec.description}
                    </td>
                    <td className="py-2.5 px-3 text-slate-600 dark:text-slate-400 leading-relaxed font-sans select-text">
                      {ec.solution || '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-xs text-slate-400 dark:text-slate-500 italic py-2">
            {errorSearch
              ? '未找到符合条件的错误码'
              : '文档中未列出独立错误码表格，请参考通用状态码或服务说明。'}
          </p>
        )}
      </div>

      {/* 关联回调说明 */}
      {doc?.callbacks && doc.callbacks.length > 0 && (
        <div className="rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 p-4 space-y-2.5 shadow-2xs">
          <div className="flex items-center gap-1.5 text-xs font-bold text-slate-900 dark:text-slate-100">
            <HelpCircle className="h-3.5 w-3.5 text-purple-500 dark:text-purple-400" />
            <span>可能触发的服务端回调 (Callbacks)</span>
          </div>
          <div className="flex flex-wrap gap-2 pt-1">
            {doc.callbacks.map((cb, idx) => (
              <span
                key={idx}
                className="px-2.5 py-1 rounded-lg bg-purple-50 dark:bg-purple-950/60 border border-purple-200 dark:border-purple-800 text-purple-700 dark:text-purple-300 text-xs font-medium"
              >
                {cb}
              </span>
            ))}
          </div>
        </div>
      )}

      {/* 批量同步弹窗（仅独立使用时挂载） */}
      {!externalSync && docConfig.supportsDocScraper && (
        <DocSyncModal
          open={showBatchModal}
          onClose={() => setShowBatchModal(false)}
          serviceName={currentService?.name || api.service_name || '当前服务'}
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

      {/* 沉浸式放大阅读弹窗 */}
      {isSelfModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-4 sm:p-6 animate-in fade-in duration-150">
          <div className="w-full max-w-6xl h-[92vh] bg-white dark:bg-slate-900 rounded-2xl shadow-2xl border border-slate-200 dark:border-slate-800 flex flex-col overflow-hidden">
            <div className="p-4 border-b border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-950/80 flex items-center justify-between">
              <div className="flex items-center gap-2 min-w-0">
                <FileCode className="h-4 w-4 text-blue-500 dark:text-blue-400 shrink-0" />
                <h3 className="font-bold text-slate-900 dark:text-slate-100 text-sm truncate">
                  {getCleanApiName(doc?.title || api.name, api.command, api.action)} - 沉浸式文档阅读
                </h3>
                <span className="font-mono text-xs text-slate-400 dark:text-slate-500 shrink-0 hidden sm:inline">
                  {endpointDisplay}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  onClick={() => setIsSelfModalOpen(false)}
                  variant="ghost"
                  className="h-7 px-2.5 text-xs text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 gap-1 cursor-pointer"
                >
                  <Minimize2 className="h-3.5 w-3.5" />
                  <span>退出放大</span>
                </Button>
                <button
                  type="button"
                  onClick={() => setIsSelfModalOpen(false)}
                  className="p-1 rounded-lg text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <div className="flex-1 overflow-y-auto p-6 bg-slate-50/30 dark:bg-slate-950/60">
              <ApiDocsViewer
                api={api}
                onApplyExample={onApplyExample}
                onGoToDebug={onGoToDebug}
                onToggleExpand={() => setIsSelfModalOpen(false)}
                isExpanded={true}
                externalSync={docSync}
              />
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
