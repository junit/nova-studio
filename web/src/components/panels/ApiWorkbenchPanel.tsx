import React, { useState, useEffect, useMemo, useRef } from 'react'
import { Group, Panel, useGroupRef } from 'react-resizable-panels'
import {
  BookOpen,
  Clock,
  Loader2,
  Minimize2,
  Plus,
  Sparkles,
  Terminal,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ResizeHandle } from '@/components/ui/resize-handle'
import {
  useApiStore,
  ApiMeta,
  ApiTab,
  ApiField,
  WorkbenchRequestTab,
  WorkbenchResponseTab,
  initializeFormData,
  getCleanApiName,
} from '@/stores/apiStore'
import { useBatchStore } from '@/stores/batchStore'
import { ApiDocsViewer } from '@/components/panels/ApiDocsViewer'
import { WorkbenchTabBar } from '@/components/panels/workbench/WorkbenchTabBar'
import { WorkbenchUrlBar } from '@/components/panels/workbench/WorkbenchUrlBar'
import { WorkbenchRequestPane } from '@/components/panels/workbench/WorkbenchRequestPane'
import {
  WorkbenchResponseCollapsedBar,
  WorkbenchResponsePane,
} from '@/components/panels/workbench/WorkbenchResponsePane'
import type { WorkbenchPreset } from '@/components/panels/workbench/PresetsPopover'
import { VariablesModal } from '@/components/panels/workbench/VariablesModal'
import { ImportCurlModal } from '@/components/panels/workbench/ImportCurlModal'
import { CodegenModal } from '@/components/panels/workbench/CodegenModal'
import { WorkbenchCopilotModal } from '@/components/panels/workbench/WorkbenchCopilotModal'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import {
  applySingleCopilotDraftToLegacy,
  applySingleCopilotDraftToPartitioned,
  buildCopilotApiSpec,
  mergeCopilotAssertions,
  sanitizeDraftForCopilot,
  summarizeLastResponseForCopilot,
} from '@/lib/workbench-copilot'
import {
  extractBaseRequestOptionsFromDraft,
  extractBaseRequestOptionsFromLegacyPayload,
} from '@/lib/batch-protocol'
import { applyParsedCurlToDraft } from '@/lib/curl-parser'
import { evaluateAssertions } from '@/lib/workbench-assertions'
import { resolveProtocolUiAdapter } from '@/lib/protocol-ui-adapters'
import {
  buildVariableMap,
  interpolateDeep,
  interpolateRequestDraft,
  interpolateString,
  type WorkbenchVariable,
} from '@/lib/workbench-variables'
import { DEFAULT_SDK_APP_ID, DEFAULT_TC_REGION, DEFAULT_TIM_DOMAIN } from '@/lib/defaults'
import { copyText } from '@/lib/clipboard'
import { readAppStorage, writeAppStorage } from '@/lib/storage'
import {
  buildDocExampleTabPatch,
  buildOpenApiRequestOptions,
  buildOpenApiUrlPreviewFromDraft,
  classifyInvokeResponse,
  createInitialOpenApiDraft,
  getActiveOpenApiEnv,
  getApiHttpMethod,
  getDefaultRequestTab,
  getOpenApiAuthQueryParam,
  hasRealCurlCredentials,
  maskCurlCredentials,
  OpenApiRequestDraft,
  resolveApiProtocol,
  resolveOpenApiBaseUrl,
  resolveOpenApiPathTemplate,
  resolveProtocolCapabilities,
} from '@/lib/workbench-protocol'

export type FieldTypeCategory = 'string' | 'number' | 'boolean' | 'list' | 'json'

export function getFieldTypeCategory(typeStr?: string, val?: any): FieldTypeCategory {
  if (val !== undefined && val !== null) {
    if (typeof val === 'boolean') return 'boolean'
    if (typeof val === 'number') return 'number'
    if (Array.isArray(val)) return 'list'
    if (typeof val === 'object') return 'json'
  }
  const raw = (typeStr || '').trim()
  const t = raw.toLowerCase()
  if (t === 'boolean' || t === 'bool') return 'boolean'
  if (t.includes('array') || t.includes('list') || raw.endsWith('[]')) return 'list'
  if (
    t === 'number' ||
    t === 'int' ||
    t === 'integer' ||
    t === 'float' ||
    t === 'double' ||
    t.includes('int64') ||
    t.includes('uint')
  ) {
    return 'number'
  }
  if (t.includes('object') || t.includes('json') || t.includes('map') || t.includes('dict')) {
    return 'json'
  }
  return 'string'
}

export function sanitizePayloadTypes(
  payload: Record<string, any>,
  fields?: ApiField[]
): Record<string, any> {
  if (!payload || typeof payload !== 'object') return {}
  const result: Record<string, any> = { ...payload }
  const fieldMap = new Map<string, ApiField>()
  ;(fields || []).forEach((f) => fieldMap.set(f.name, f))

  for (const [key, val] of Object.entries(result)) {
    const field = fieldMap.get(key)
    const category = getFieldTypeCategory(field?.type, val)

    if (category === 'number' && typeof val === 'string') {
      const trimmed = val.trim()
      const num = Number(trimmed)
      const looksLikeInteger = /^[+-]?\d+$/.test(trimmed)
      if (!isNaN(num) && Number.isFinite(num) && !(looksLikeInteger && !Number.isSafeInteger(num))) {
        result[key] = num
      }
    } else if (category === 'boolean' && typeof val === 'string') {
      result[key] = val.toLowerCase() === 'true' || val === '1'
    } else if (category === 'list' && typeof val === 'string') {
      const trimmed = val.trim()
      if (trimmed.startsWith('[') && trimmed.endsWith(']')) {
        try {
          result[key] = JSON.parse(trimmed)
        } catch {}
      }
    } else if (category === 'json' && typeof val === 'string') {
      const trimmed = val.trim()
      if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
        try {
          result[key] = JSON.parse(trimmed)
        } catch {}
      }
    }
  }
  return result
}

function readSavedResponseSplit(): number {
  if (typeof localStorage === 'undefined') return 48
  try {
    const saved = Number(readAppStorage(localStorage, 'workbench_response_split'))
    if (Number.isFinite(saved) && saved >= 20 && saved <= 80) return Math.round(saved)
  } catch {}
  return 48
}

interface ApiWorkbenchPanelProps {
  onSwitchToBatch?: () => void
  onNavigateToSettings?: (serviceId?: string) => void
}

export const ApiWorkbenchPanel: React.FC<ApiWorkbenchPanelProps> = ({
  onSwitchToBatch,
  onNavigateToSettings,
}) => {
  const {
    apis,
    activeApi,
    tabs,
    activeTabId,
    activeServiceId,
    cloudServices,
    unifiedProviderProfiles,
    loadingServiceApis,
    attemptedServices,
    isSidebarOpen,
    toggleSidebar,
    workbenchOrientation,
    setWorkbenchOrientation,
    openTab,
    openAdhocTab,
    closeTab,
    closeOtherTabs,
    closeTabsToRight,
    closeAllTabs,
    setActiveTabId,
    updateTab,
    showToast,
    isInvoking,
    invokeResponse,
    invokeSingleApi,
    cancelSingleApi,
    isPreviewMode,
    setPreviewMode,
    togglePreviewMode,
    clearTabInvokeHistory,
    restoreTabInvokeHistory,
    getRecentApis,
    getFrequentApis,
    ensureAllApisLoaded,
  } = useApiStore()
  const { importFromWorkbench } = useBatchStore()

  const currentTab = useMemo(() => tabs.find((t) => t.id === activeTabId) || null, [tabs, activeTabId])

  const [formData, setFormData] = useState<Record<string, any>>({})
  const [jsonText, setJsonText] = useState<string>('{}')
  const [jsonError, setJsonError] = useState<string | null>(null)
  const [requestDraft, setRequestDraft] = useState<OpenApiRequestDraft | null>(null)
  const [requestTab, setRequestTab] = useState<WorkbenchRequestTab>('body')
  const [bodyMode, setBodyMode] = useState<'form' | 'json'>('form')
  const [responseTab, setResponseTab] = useState<WorkbenchResponseTab>('pretty')
  const [syncedTabKey, setSyncedTabKey] = useState<string>('')
  const [copied, setCopied] = useState(false)
  const [copiedCurl, setCopiedCurl] = useState(false)
  const [showPlainCurl, setShowPlainCurl] = useState(false)
  const [isResponseCollapsed, setIsResponseCollapsed] = useState(false)
  const [isResponseMaximized, setIsResponseMaximized] = useState(false)
  const [responseSizePct, setResponseSizePct] = useState<number>(readSavedResponseSplit)
  const [isDocsModalOpen, setIsDocsModalOpen] = useState(false)
  const [isVarsModalOpen, setIsVarsModalOpen] = useState(false)
  const [varPrefill, setVarPrefill] = useState<{ key: string; value: string; sourcePath?: string } | null>(null)
  const [isImportCurlOpen, setIsImportCurlOpen] = useState(false)
  const [isCodegenOpen, setIsCodegenOpen] = useState(false)
  const [isCopilotOpen, setIsCopilotOpen] = useState(false)
  const [timeoutSec, setTimeoutSec] = useState<number>(30)
  const [variables, setVariables] = useState<WorkbenchVariable[]>([])
  const [pendingHighRiskConfirm, setPendingHighRiskConfirm] = useState<{
    api: ApiMeta
    payload: Record<string, any>
    requestOptions?: Record<string, any>
    detail?: string
  } | null>(null)
  const [isConfirmingHighRisk, setIsConfirmingHighRisk] = useState(false)
  const [dismissedReadinessKeys, setDismissedReadinessKeys] = useState<Record<string, boolean>>({})
  const [isDesktop, setIsDesktop] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : true
  )

  const workbenchGroupRef = useGroupRef()
  const prevResponseSizeRef = useRef<number>(responseSizePct)
  const handleSendRef = useRef<() => Promise<void> | void>(() => {})

  useEffect(() => {
    const onResize = () => setIsDesktop(window.innerWidth >= 1024)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const effectiveOrientation: 'vertical' | 'horizontal' = isDesktop ? workbenchOrientation : 'vertical'

  const isAdhocTab = Boolean(currentTab?.isAdhoc || activeApi?.service_type === '__adhoc__')
  const adhocMethod = (currentTab?.adhocMethod || activeApi?.http_method || 'GET').toUpperCase()
  const adhocUrl = currentTab?.adhocUrl || ''
  const activeAssertions = useMemo(() => currentTab?.assertions || [], [currentTab?.assertions])

  const activeService = useMemo(() => {
    if (isAdhocTab) return null
    if (!activeApi) return cloudServices.find((s) => s.id === activeServiceId) || null
    return cloudServices.find((s) => s.id === (activeApi.service_type || activeServiceId)) || null
  }, [isAdhocTab, activeApi, cloudServices, activeServiceId])

  const apiProtocol = resolveApiProtocol(activeApi, activeService)
  const protocolCaps = resolveProtocolCapabilities(activeApi, activeService)
  const adapter = useMemo(
    () => resolveProtocolUiAdapter(apiProtocol, protocolCaps),
    [apiProtocol, protocolCaps]
  )
  const usesPartitionedEditor =
    isAdhocTab ||
    protocolCaps.supports_path_params ||
    protocolCaps.supports_query_params ||
    protocolCaps.supports_custom_headers
  const httpMethod = isAdhocTab ? adhocMethod : getApiHttpMethod(activeApi)
  const activeOpenApiEnv = useMemo(
    () => (usesPartitionedEditor && !isAdhocTab ? getActiveOpenApiEnv(activeService) : null),
    [usesPartitionedEditor, isAdhocTab, activeService]
  )
  const activeServiceEnv = useMemo(() => {
    const envs = activeService?.environments || []
    if (envs.length === 0) return null
    return envs.find((e) => e.is_active || e.id === activeService?.activeEnvId) || envs[0]
  }, [activeService])

  const currentTabSyncKey = currentTab ? `${currentTab.id}::${currentTab.dataVersion ?? 0}` : ''
  const isStateSynced = Boolean(currentTab && syncedTabKey === currentTabSyncKey)
  const effectiveFormData = isStateSynced ? formData : currentTab?.formData || {}
  const effectiveJsonText = isStateSynced ? jsonText : currentTab?.jsonText || '{}'
  const effectiveJsonError = isStateSynced ? jsonError : currentTab?.jsonError || null
  const effectiveRequestTab: WorkbenchRequestTab = isStateSynced
    ? requestTab
    : currentTab?.requestTab || (activeApi ? getDefaultRequestTab(activeApi) : 'body')
  const effectiveBodyMode: 'form' | 'json' = isStateSynced
    ? bodyMode
    : currentTab?.bodyMode || 'form'
  const effectiveResponseTab: WorkbenchResponseTab = isStateSynced
    ? responseTab
    : currentTab?.responseTab || 'pretty'

  const effectiveFields = useMemo<ApiField[]>(() => {
    const predefined = activeApi?.fields || []
    const existingNames = new Set(predefined.map((f) => f.name))
    const extraFields: ApiField[] = []
    if (effectiveFormData && typeof effectiveFormData === 'object') {
      Object.entries(effectiveFormData).forEach(([key, val]) => {
        if (!existingNames.has(key)) {
          let inferredType = 'string'
          if (typeof val === 'number') inferredType = Number.isInteger(val) ? 'int' : 'number'
          else if (typeof val === 'boolean') inferredType = 'boolean'
          else if (Array.isArray(val)) inferredType = 'list'
          else if (typeof val === 'object' && val !== null) inferredType = 'json'
          extraFields.push({
            name: key,
            label: key,
            type: inferredType,
            required: false,
            default: val,
            placeholder: `参数 ${key}`,
            help_text: '从示例或外部报文中自动提取的参数',
            aliases: [],
          })
        }
      })
    }
    const normalizedPredefined = predefined.map((f) => {
      const currentVal = effectiveFormData?.[f.name] ?? f.default
      if (currentVal !== undefined && currentVal !== null && typeof currentVal === 'object') {
        if (Array.isArray(currentVal) && f.type !== 'list') return { ...f, type: 'list' }
        if (!Array.isArray(currentVal) && f.type !== 'json') return { ...f, type: 'json' }
      }
      return f
    })
    return [...normalizedPredefined, ...extraFields]
  }, [activeApi?.fields, effectiveFormData])

  // Sync local editor state when switching tabs or restoring snapshots
  useEffect(() => {
    if (!currentTab) {
      setSyncedTabKey('')
      return
    }
    setFormData(currentTab.formData || {})
    setJsonText(currentTab.jsonText || '{}')
    setJsonError(currentTab.jsonError || null)
    setRequestTab(currentTab.requestTab || getDefaultRequestTab(currentTab.api))
    setBodyMode(currentTab.bodyMode || 'form')
    setResponseTab(currentTab.responseTab || 'pretty')
    const tabIsAdhoc = Boolean(currentTab.isAdhoc || currentTab.api.service_type === '__adhoc__')
    const tabService = tabIsAdhoc
      ? null
      : cloudServices.find((s) => s.id === (currentTab.api.service_type || activeServiceId)) || null
    const tabCaps = resolveProtocolCapabilities(currentTab.api, tabService)
    const tabUsesPartitioned =
      tabIsAdhoc ||
      tabCaps.supports_path_params ||
      tabCaps.supports_query_params ||
      tabCaps.supports_custom_headers
    setRequestDraft(
      tabUsesPartitioned
        ? currentTab.requestDraft || createInitialOpenApiDraft(currentTab.api)
        : null
    )
    setSyncedTabKey(`${currentTab.id}::${currentTab.dataVersion ?? 0}`)
  }, [currentTab?.id, currentTab?.dataVersion])

  // ESC closes non-self-managed workbench modals (VariablesModal & CodegenModal manage their own Escape)
  useEffect(() => {
    const handleEsc = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (isDocsModalOpen) setIsDocsModalOpen(false)
      if (isImportCurlOpen) setIsImportCurlOpen(false)
    }
    window.addEventListener('keydown', handleEsc)
    return () => window.removeEventListener('keydown', handleEsc)
  }, [isDocsModalOpen, isImportCurlOpen])

  // ⌘+Enter / Ctrl+Enter always invokes latest handleSend via ref (skip when any modal/dialog is open)
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        if (typeof document !== 'undefined' && document.querySelector('[role="dialog"], [aria-modal="true"]')) {
          return
        }
        e.preventDefault()
        void handleSendRef.current()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])

  const loadVariablesEpochRef = useRef(0)
  const loadVariablesAbortRef = useRef<AbortController | null>(null)
  const loadVariables = async () => {
    const sid = isAdhocTab ? '' : (activeService?.id || activeServiceId || '').trim()
    const eid = isAdhocTab ? '' : (activeServiceEnv?.id || '').trim()
    loadVariablesAbortRef.current?.abort()
    const controller = new AbortController()
    loadVariablesAbortRef.current = controller
    const epoch = ++loadVariablesEpochRef.current
    try {
      const res = await fetch(
        `/api/workbench/variables?service_id=${encodeURIComponent(sid)}&env_id=${encodeURIComponent(eid)}`,
        { signal: controller.signal }
      )
      if (!res.ok || epoch !== loadVariablesEpochRef.current || controller.signal.aborted) return
      const data = await res.json()
      if (epoch !== loadVariablesEpochRef.current || controller.signal.aborted) return
      setVariables(Array.isArray(data?.data) ? data.data : [])
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        // Keep current variable list on transient read failure
      }
    }
  }

  useEffect(() => {
    void loadVariables()
    return () => {
      loadVariablesAbortRef.current?.abort()
    }
  }, [isAdhocTab, activeService?.id, activeServiceEnv?.id])

  const currentVarMap = useMemo(
    () =>
      buildVariableMap(
        variables,
        isAdhocTab ? '' : activeService?.id || activeServiceId,
        isAdhocTab ? '' : activeServiceEnv?.id
      ),
    [variables, isAdhocTab, activeService?.id, activeServiceId, activeServiceEnv?.id]
  )
  const activeVariableCount = useMemo(() => Object.keys(currentVarMap).length, [currentVarMap])

  const effectiveRequestDraft = useMemo(() => {
    if (!usesPartitionedEditor || !activeApi) return null
    if (!isStateSynced) {
      return currentTab?.requestDraft || createInitialOpenApiDraft(activeApi)
    }
    return requestDraft || currentTab?.requestDraft || createInitialOpenApiDraft(activeApi)
  }, [usesPartitionedEditor, activeApi, isStateSynced, requestDraft, currentTab?.requestDraft])

  const adhocUrlParts = useMemo(() => {
    const trimmed = adhocUrl.trim()
    if (!trimmed) {
      return { baseUrl: '', pathTemplate: '/', inlineQueryRows: [] as OpenApiRequestDraft['queryParams'] }
    }
    const m = trimmed.match(/^(https?:\/\/[^/?#]+|\{\{[^}]+\}\})(\/[^?#]*)?(\?[^#]*)?/i)
    const rawQuery = m?.[3] ? m[3].slice(1) : ''
    const inlineQueryRows: OpenApiRequestDraft['queryParams'] = []
    if (rawQuery) {
      const sp = new URLSearchParams(rawQuery)
      let idx = 0
      sp.forEach((value, key) => {
        inlineQueryRows.push({ id: `inline_q_${idx++}`, enabled: true, key, value })
      })
    }
    if (!m) return { baseUrl: trimmed, pathTemplate: '/', inlineQueryRows }
    return { baseUrl: m[1] || '', pathTemplate: m[2] || '/', inlineQueryRows }
  }, [adhocUrl])

  const draftForUrlAndCurl = useMemo(() => {
    if (!effectiveRequestDraft) return null
    if (!isAdhocTab || adhocUrlParts.inlineQueryRows.length === 0) return effectiveRequestDraft
    const existingPairs = new Set(
      (effectiveRequestDraft.queryParams || [])
        .filter((r) => r.enabled && r.key.trim())
        .map((r) => `${r.key.trim()}=${r.value}`)
    )
    const prefixRows = adhocUrlParts.inlineQueryRows.filter(
      (r) => !existingPairs.has(`${r.key}=${r.value}`)
    )
    if (prefixRows.length === 0) return effectiveRequestDraft
    return {
      ...effectiveRequestDraft,
      queryParams: [...prefixRows, ...(effectiveRequestDraft.queryParams || [])],
    }
  }, [effectiveRequestDraft, isAdhocTab, adhocUrlParts.inlineQueryRows])

  const endpointHost =
    apiProtocol === 'api3'
      ? activeServiceEnv?.base_url ||
        activeService?.baseUrl ||
        activeApi?.endpoint ||
        `${activeApi?.service_name || activeApi?.service_type || 'live'}.tencentcloudapi.com`
      : activeServiceEnv?.base_url || activeService?.baseUrl || DEFAULT_TIM_DOMAIN

  const openApiBaseUrl = useMemo(() => {
    if (isAdhocTab) return adhocUrlParts.baseUrl
    if (!usesPartitionedEditor) return ''
    return resolveOpenApiBaseUrl(activeApi, activeService)
  }, [isAdhocTab, adhocUrlParts.baseUrl, usesPartitionedEditor, activeApi, activeService])

  const openApiPathTemplate = useMemo(() => {
    if (isAdhocTab) return adhocUrlParts.pathTemplate
    if (!usesPartitionedEditor) return ''
    return resolveOpenApiPathTemplate(activeApi)
  }, [isAdhocTab, adhocUrlParts.pathTemplate, usesPartitionedEditor, activeApi])

  const openApiUrlInfo = useMemo(() => {
    if (!usesPartitionedEditor || !activeApi || !draftForUrlAndCurl) return null
    return buildOpenApiUrlPreviewFromDraft({
      baseUrl: openApiBaseUrl,
      pathTemplate: openApiPathTemplate,
      draft: draftForUrlAndCurl,
      api: activeApi,
      service: activeService,
    })
  }, [usesPartitionedEditor, activeApi, draftForUrlAndCurl, openApiBaseUrl, openApiPathTemplate, activeService])

  const openApiAuthQueryParam = useMemo(() => {
    if (!usesPartitionedEditor || isAdhocTab || apiProtocol === 'aliyun_acs3') return null
    if (effectiveRequestDraft?.auth.mode === 'api_key' && effectiveRequestDraft.auth.apiKeyIn === 'query') {
      return {
        key: (effectiveRequestDraft.auth.apiKeyName || 'api_key').trim() || 'api_key',
        value: '<api_key>',
        desc: '本次调试临时覆盖的 Query API Key',
      }
    }
    if (effectiveRequestDraft?.auth.mode && effectiveRequestDraft.auth.mode !== 'inherit') {
      return null
    }
    return getOpenApiAuthQueryParam(activeService)
  }, [usesPartitionedEditor, isAdhocTab, apiProtocol, activeService, effectiveRequestDraft?.auth])

  const fullCommand = useMemo(() => {
    if (!activeApi) return ''
    if (usesPartitionedEditor) return openApiPathTemplate
    if (apiProtocol === 'api3') return activeApi.command
    if (activeApi.command?.startsWith('v4/')) return activeApi.command
    const svc = activeApi.service_name ? `${activeApi.service_name}/` : ''
    return `v4/${svc}${activeApi.command}`
  }, [activeApi, usesPartitionedEditor, apiProtocol, openApiPathTemplate])

  const fullUrl = useMemo(() => {
    if (!activeApi) return ''
    if (isAdhocTab) return openApiUrlInfo?.fullUrl || adhocUrl.trim()
    if (usesPartitionedEditor) return openApiUrlInfo?.fullUrl || ''
    if (apiProtocol === 'api3') return `https://${endpointHost}/`
    return `https://${endpointHost}/${fullCommand}`
  }, [activeApi, isAdhocTab, adhocUrl, usesPartitionedEditor, apiProtocol, openApiUrlInfo, endpointHost, fullCommand])

  const adapterCtx = useMemo(() => {
    if (!activeApi) return null
    const hasBody = Boolean(
      effectiveRequestDraft &&
        effectiveRequestDraft.bodyMode !== 'none' &&
        !['GET', 'HEAD', 'OPTIONS'].includes(httpMethod)
    )
    const serializedBody =
      bodyMode === 'json'
        ? jsonText
        : JSON.stringify(sanitizePayloadTypes(formData, activeApi.fields), null, 2)
    return {
      api: activeApi,
      service: activeService,
      activeEnv: activeServiceEnv,
      endpointHost,
      fullCommand,
      fullUrl,
      httpMethod,
      openApiBaseUrl,
      openApiPathTemplate,
      draft: draftForUrlAndCurl,
      jsonText: serializedBody,
      defaultSdkAppId: String(DEFAULT_SDK_APP_ID),
      defaultRegion: DEFAULT_TC_REGION,
      hasBody,
    }
  }, [
    activeApi,
    activeService,
    activeServiceEnv,
    endpointHost,
    fullCommand,
    fullUrl,
    httpMethod,
    openApiBaseUrl,
    openApiPathTemplate,
    effectiveRequestDraft,
    draftForUrlAndCurl,
    bodyMode,
    jsonText,
    formData,
  ])

  const endpointDisplay = useMemo(() => {
    if (!adapterCtx) return { host: '' }
    const base = adapter.getEndpointDisplay(adapterCtx)
    if (usesPartitionedEditor && openApiUrlInfo) {
      return {
        ...base,
        host: openApiUrlInfo.baseUrl,
        path: openApiUrlInfo.resolvedPath || openApiPathTemplate,
        missingBaseUrl: !openApiUrlInfo.baseUrl,
      }
    }
    return base
  }, [adapter, adapterCtx, usesPartitionedEditor, openApiUrlInfo, openApiPathTemplate])

  const autoHeaders = useMemo(() => (adapterCtx ? adapter.getAutoHeaders(adapterCtx) : []), [adapter, adapterCtx])
  const autoQueryParams = useMemo(() => (adapterCtx ? adapter.getAutoQueryParams(adapterCtx) : []), [adapter, adapterCtx])
  const paramsEmptyNotice = useMemo(
    () => (adapterCtx ? adapter.getParamsEmptyNotice(adapterCtx) : null),
    [adapter, adapterCtx]
  )
  const curlCommand = useMemo(() => (adapterCtx ? adapter.buildCurl(adapterCtx) : ''), [adapter, adapterCtx])

  const effectiveCurlCommand = useMemo(
    () => (currentTab?.isModified ? curlCommand : invokeResponse?.curl_command || curlCommand),
    [currentTab?.isModified, invokeResponse?.curl_command, curlCommand]
  )
  const hasRealCredentials = useMemo(
    () => hasRealCurlCredentials(effectiveCurlCommand),
    [effectiveCurlCommand]
  )
  const maskedCurlCommand = useMemo(
    () => maskCurlCredentials(effectiveCurlCommand),
    [effectiveCurlCommand]
  )

  const responseInfo = useMemo(
    () => classifyInvokeResponse(invokeResponse, apiProtocol),
    [invokeResponse, apiProtocol]
  )
  const assertionSummary = useMemo(
    () => evaluateAssertions(activeAssertions, responseInfo, invokeResponse, currentVarMap),
    [activeAssertions, responseInfo, invokeResponse, currentVarMap]
  )
  const errorDiagnostic = useMemo(
    () =>
      invokeResponse
        ? adapter.getErrorDiagnostic({
            invokeResponse,
            isOk: responseInfo.isOk,
            isDryRun: responseInfo.isDryRun,
            statusLabel: responseInfo.statusLabel,
            errorMessage: responseInfo.errorMessage,
            serviceId: isAdhocTab ? '__adhoc__' : activeApi?.service_type,
          })
        : null,
    [adapter, invokeResponse, responseInfo, isAdhocTab, activeApi?.service_type]
  )

  const responseSize = useMemo(() => {
    if (!invokeResponse) return '0 B'
    if (typeof responseInfo.responseSizeBytes === 'number') {
      const bytes = responseInfo.responseSizeBytes
      if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
      if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`
      return `${bytes} B`
    }
    try {
      const bytes = new Blob([JSON.stringify(invokeResponse.response || invokeResponse)]).size
      return bytes > 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${bytes} B`
    } catch {
      return '0 B'
    }
  }, [invokeResponse, responseInfo.responseSizeBytes])

  const openApiParamsCount = useMemo(() => {
    const draftRef = draftForUrlAndCurl || effectiveRequestDraft
    if (!usesPartitionedEditor || !draftRef) return autoQueryParams.length
    const pathCount = Object.keys(draftRef.pathParams || {}).length
    const queryCount = (draftRef.queryParams || []).filter((r) => r.enabled && r.key.trim()).length
    return pathCount + queryCount + (openApiAuthQueryParam ? 1 : 0)
  }, [usesPartitionedEditor, draftForUrlAndCurl, effectiveRequestDraft, openApiAuthQueryParam, autoQueryParams.length])

  const openApiHeadersCount = useMemo(() => {
    if (!usesPartitionedEditor || !effectiveRequestDraft) return autoHeaders.length
    const customCount = (effectiveRequestDraft.headers || []).filter((r) => r.enabled && r.key.trim()).length
    return customCount + autoHeaders.length
  }, [usesPartitionedEditor, effectiveRequestDraft, autoHeaders.length])

  const openApiCookiesCount = useMemo(() => {
    if (!usesPartitionedEditor || !effectiveRequestDraft) return 0
    return (effectiveRequestDraft.cookies || []).filter((r) => r.enabled && r.key.trim()).length
  }, [usesPartitionedEditor, effectiveRequestDraft])

  const handleRequestDraftChange = (nextDraft: OpenApiRequestDraft) => {
    setRequestDraft(nextDraft)
    if (currentTab) {
      if (isAdhocTab && adhocUrlParts.inlineQueryRows.length > 0) {
        updateTab(currentTab.id, {
          requestDraft: nextDraft,
          adhocUrl: adhocUrl.replace(/\?[^#]*/, ''),
          isModified: true,
        })
      } else {
        updateTab(currentTab.id, { requestDraft: nextDraft, isModified: true })
      }
    }
  }

  const handleTreeFormChange = (nextVal: any) => {
    const next = nextVal && typeof nextVal === 'object' && !Array.isArray(nextVal) ? nextVal : {}
    const nextJson = JSON.stringify(next, null, 2)
    setFormData(next)
    setJsonText(nextJson)
    setJsonError(null)
    if (currentTab) {
      updateTab(currentTab.id, { formData: next, jsonText: nextJson, jsonError: null, isModified: true })
    }
  }

  const handleJsonChange = (text: string) => {
    setJsonText(text)
    let normalizedForm: Record<string, any> | null = null
    let err: string | null = null
    try {
      const parsed = JSON.parse(text)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        err = '请求参数 JSON 根节点必须是对象（{ ... }）'
        setJsonError(err)
      } else {
        normalizedForm = { ...parsed }
        setFormData(normalizedForm)
        setJsonError(null)
      }
    } catch (e: any) {
      err = e.message
      setJsonError(e.message)
    }
    if (currentTab) {
      updateTab(currentTab.id, {
        formData: normalizedForm || formData,
        jsonText: text,
        jsonError: err,
        isModified: true,
      })
    }
  }

  const handleSetBodyMode = (mode: 'form' | 'json') => {
    if (mode === 'json' && bodyMode === 'form') {
      const sanitized = sanitizePayloadTypes(formData, effectiveFields)
      const prettyJson = JSON.stringify(sanitized, null, 2)
      setFormData(sanitized)
      setJsonText(prettyJson)
      setJsonError(null)
      if (currentTab) updateTab(currentTab.id, { formData: sanitized, jsonText: prettyJson, jsonError: null, bodyMode: mode })
    } else if (mode === 'form' && bodyMode === 'json') {
      try {
        const parsed = JSON.parse(jsonText)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          setJsonError('无法切换到表单模式: 请求参数 JSON 根节点必须是对象（{ ... }）')
          return
        }
        setFormData(parsed)
        setJsonError(null)
        if (currentTab) updateTab(currentTab.id, { formData: parsed, jsonError: null, bodyMode: mode })
      } catch (e: any) {
        setJsonError('无法切换到表单模式: 当前 JSON 存在语法错误 (' + e.message + ')')
        return
      }
    }
    setBodyMode(mode)
    if (currentTab) updateTab(currentTab.id, { bodyMode: mode })
  }

  const handleReset = () => {
    if (!activeApi || !currentTab) return
    const initialData = initializeFormData(activeApi)
    const text = JSON.stringify(initialData, null, 2)
    const freshDraft = usesPartitionedEditor ? createInitialOpenApiDraft(activeApi) : undefined
    setFormData(initialData)
    setJsonText(text)
    setJsonError(null)
    if (freshDraft) setRequestDraft(freshDraft)
    updateTab(currentTab.id, {
      formData: initialData,
      jsonText: text,
      jsonError: null,
      requestDraft: freshDraft,
      isModified: false,
    })
  }

  const handleSetRequestTab = (tab: WorkbenchRequestTab) => {
    setRequestTab(tab)
    if (currentTab) updateTab(currentTab.id, { requestTab: tab })
  }

  const handleSetResponseTab = (tab: WorkbenchResponseTab) => {
    setResponseTab(tab)
    if (currentTab) updateTab(currentTab.id, { responseTab: tab })
  }

  const handleApplyDocExample = (example: any) => {
    if (!activeApi || !currentTab) return
    const result = buildDocExampleTabPatch(
      activeApi,
      activeService,
      example,
      usesPartitionedEditor ? effectiveRequestDraft : null
    )
    if (result.nextDraft) {
      setRequestDraft(result.nextDraft)
      setRequestTab(result.targetTab)
      updateTab(currentTab.id, result.patch)
    } else if (result.patch.formData) {
      handleTreeFormChange(result.patch.formData)
      handleSetRequestTab(result.targetTab)
    } else {
      setJsonText(result.patch.jsonText ?? '')
      handleSetRequestTab(result.targetTab)
      updateTab(currentTab.id, result.patch)
    }
    showToast({
      type: result.toastType,
      message: result.toastMessage,
    })
  }

  const handleApplyPreset = (preset: WorkbenchPreset) => {
    if (!activeApi) return
    const opts = preset.request_options || {}
    const restoredAssertions = Array.isArray(opts.assertions) ? opts.assertions : []
    if (usesPartitionedEditor) {
      const base = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
      const toKv = (arr: any, prefix: string) =>
        Array.isArray(arr)
          ? arr.map((r: any, idx: number) => ({
              id: `${prefix}_p_${Date.now()}_${idx}`,
              enabled: r?.enabled !== false,
              key: String(r?.key || ''),
              value: Array.isArray(r?.value) ? r.value.join(', ') : String(r?.value ?? ''),
              style: r?.style,
              explode: r?.explode,
            }))
          : []
      const rawFormRows = opts.body_form_data ?? opts.body_form_fields ?? opts.form_fields
      const restoredFormData = Array.isArray(rawFormRows)
        ? rawFormRows.map((r: any, idx: number) => ({
            id: `fd_p_${Date.now()}_${idx}`,
            enabled: r?.enabled !== false,
            key: String(r?.key || ''),
            type: (String(r?.type || r?.kind || 'text').toLowerCase() === 'file' ? 'file' : 'text') as
              | 'text'
              | 'file',
            value: r?.value !== undefined && r?.value !== null ? String(r.value) : '',
          }))
        : base.bodyFormData
      const nextDraft: OpenApiRequestDraft = {
        ...base,
        pathParams:
          opts.path_params && typeof opts.path_params === 'object'
            ? { ...base.pathParams, ...opts.path_params }
            : base.pathParams,
        queryParams: Array.isArray(opts.query_params) ? toKv(opts.query_params, 'q') : base.queryParams,
        headers: Array.isArray(opts.headers) ? toKv(opts.headers, 'h') : base.headers,
        cookies: Array.isArray(opts.cookies) ? toKv(opts.cookies, 'c') : base.cookies,
        bodyMode: opts.body_mode || base.bodyMode,
        contentType: opts.content_type || base.contentType,
        bodyJsonText:
          opts.body_json !== undefined ? JSON.stringify(opts.body_json, null, 2) : base.bodyJsonText,
        bodyJsonError: null,
        bodyRawText: typeof opts.body_raw === 'string' ? opts.body_raw : base.bodyRawText,
        bodyUrlEncoded: Array.isArray(opts.body_urlencoded)
          ? toKv(opts.body_urlencoded, 'ue')
          : base.bodyUrlEncoded,
        bodyFormData: restoredFormData,
      }
      handleRequestDraftChange(nextDraft)
      if (currentTab) {
        const patch: Partial<ApiTab> = { assertions: restoredAssertions }
        if (isAdhocTab && typeof opts.adhoc_url === 'string') patch.adhocUrl = opts.adhoc_url
        if (isAdhocTab && typeof opts.adhoc_method === 'string') {
          patch.adhocMethod = opts.adhoc_method.toUpperCase()
          patch.api = { ...currentTab.api, http_method: opts.adhoc_method.toUpperCase() }
        }
        updateTab(currentTab.id, patch)
      }
      return
    }
    const nextPayload = preset.payload && typeof preset.payload === 'object' ? preset.payload : {}
    handleTreeFormChange(nextPayload)
    if (currentTab) updateTab(currentTab.id, { assertions: restoredAssertions })
  }

  const getCurrentPresetSnapshot = () => {
    if (!activeApi) return { payload: {}, request_options: {} }
    if (usesPartitionedEditor && effectiveRequestDraft) {
      const { requestOptions } = buildOpenApiRequestOptions(effectiveRequestDraft, activeApi)
      requestOptions.assertions = activeAssertions
      if (isAdhocTab) {
        requestOptions.adhoc_url = adhocUrl
        requestOptions.adhoc_method = adhocMethod
      }
      return { payload: {}, request_options: requestOptions }
    }
    const sanitized =
      bodyMode === 'json'
        ? (() => {
            try {
              return JSON.parse(jsonText || '{}')
            } catch {
              return formData
            }
          })()
        : sanitizePayloadTypes(formData, effectiveFields)
    return { payload: sanitized, request_options: { assertions: activeAssertions } }
  }

  const executeSingleInvoke = async (
    targetApi: ApiMeta,
    payload: Record<string, any>,
    options?: {
      confirmHighRisk?: boolean
      approvedHighRiskPaths?: string[]
      requestOptions?: Record<string, any>
      envId?: string
      timeoutSec?: number
      adhocUrl?: string
      adhocMethod?: string
    }
  ) => {
    const res = await invokeSingleApi(targetApi.api_id, payload, isPreviewMode, {
      ...options,
      timeoutSec: options?.timeoutSec ?? timeoutSec,
      serviceId: targetApi.service_type || activeServiceId,
    })
    if (res?.requiresConfirmation && !options?.confirmHighRisk) {
      setPendingHighRiskConfirm({
        api: targetApi,
        payload,
        requestOptions: options?.requestOptions,
        detail: typeof res.detail === 'string' ? res.detail : undefined,
      })
      return
    }
    if (currentTab) {
      updateTab(currentTab.id, { isModified: false })
    }
  }

  const handleSend = async () => {
    if (!activeApi || isInvoking) return
    if (isResponseCollapsed) setIsResponseCollapsed(false)

    if (isAdhocTab) {
      const urlInterp = interpolateString(adhocUrl.trim(), currentVarMap)
      const resolvedUrl = urlInterp.output.trim()
      if (!/^https?:\/\/[^\s/?#]+/i.test(resolvedUrl)) {
        showToast({ type: 'error', message: '请输入合法的 http:// 或 https:// 请求地址' })
        return
      }
      const rawDraft = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
      const { draft: interpolatedDraft, missingKeys } = interpolateRequestDraft(rawDraft, currentVarMap)
      const allMissing = Array.from(new Set([...urlInterp.missingKeys, ...missingKeys]))
      if (allMissing.length > 0) {
        showToast({
          type: 'warning',
          message: `存在未定义的业务变量：${allMissing.map((k) => `{{${k}}}`).join(', ')}`,
        })
      }
      const { requestOptions, error } = buildOpenApiRequestOptions(interpolatedDraft, activeApi)
      if (error) {
        handleRequestDraftChange({ ...rawDraft, bodyJsonError: error })
        handleSetRequestTab('body')
        showToast({ type: 'error', message: error })
        return
      }
      requestOptions.timeout = timeoutSec
      await executeSingleInvoke(activeApi, {}, { requestOptions, timeoutSec, adhocUrl: resolvedUrl, adhocMethod })
      return
    }

    if (usesPartitionedEditor) {
      const rawDraft = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
      const { draft: interpolatedDraft, missingKeys } = interpolateRequestDraft(rawDraft, currentVarMap)
      if (missingKeys.length > 0) {
        showToast({
          type: 'warning',
          message: `存在未定义的业务变量：${missingKeys.map((k) => `{{${k}}}`).join(', ')}`,
        })
      }
      const { requestOptions, error } = buildOpenApiRequestOptions(interpolatedDraft, activeApi)
      if (error) {
        handleRequestDraftChange({ ...rawDraft, bodyJsonError: error })
        handleSetRequestTab('body')
        showToast({ type: 'error', message: error })
        return
      }
      requestOptions.timeout = timeoutSec
      if (!isPreviewMode && activeApi.is_high_risk) {
        setPendingHighRiskConfirm({ api: activeApi, payload: {}, requestOptions })
        return
      }
      await executeSingleInvoke(activeApi, {}, { requestOptions, timeoutSec })
      return
    }

    let payload: Record<string, any> = formData
    if (bodyMode === 'json') {
      try {
        const parsed = JSON.parse(jsonText)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          setJsonError('请求参数 JSON 根节点必须是对象（{ ... }）')
          handleSetRequestTab('body')
          return
        }
        payload = parsed
      } catch (e: any) {
        setJsonError('JSON 语法错误: ' + e.message)
        handleSetRequestTab('body')
        return
      }
    } else {
      payload = sanitizePayloadTypes(formData, effectiveFields)
    }
    const interpolated = interpolateDeep(payload, currentVarMap)
    if (interpolated.missingKeys.length > 0) {
      showToast({
        type: 'warning',
        message: `存在未定义的业务变量：${interpolated.missingKeys.map((k) => `{{${k}}}`).join(', ')}`,
      })
    }
    payload = interpolated.output
    if (!isPreviewMode && activeApi.is_high_risk) {
      setPendingHighRiskConfirm({ api: activeApi, payload, requestOptions: { timeout: timeoutSec } })
      return
    }
    await executeSingleInvoke(activeApi, payload, { requestOptions: { timeout: timeoutSec }, timeoutSec })
  }
  handleSendRef.current = handleSend

  const handleCopyWithToast = async (content: string, successMessage?: string) => {
    const ok = await copyText(content)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 1800)
      if (successMessage) showToast({ type: 'success', message: successMessage })
    } else {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
    }
  }

  const handleCopyExecutableCurl = async () => {
    const ok = await copyText(effectiveCurlCommand)
    if (!ok) {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
      return
    }
    setCopiedCurl(true)
    setTimeout(() => setCopiedCurl(false), 1800)
    showToast({
      type: hasRealCredentials ? 'warning' : 'success',
      message: hasRealCredentials
        ? '已复制包含实时有效鉴权凭据的可执行命令，请妥善保管勿外泄！'
        : '已复制 cURL 命令',
    })
  }

  const handleCopyMaskedCurl = async () => {
    const ok = await copyText(maskedCurlCommand)
    if (!ok) {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
      return
    }
    setCopiedCurl(true)
    setTimeout(() => setCopiedCurl(false), 1800)
    showToast({ type: 'success', message: '已复制脱敏 cURL 模板' })
  }

  const handleToggleResponseMaximize = () => {
    if (!workbenchGroupRef.current) return
    try {
      const layout = workbenchGroupRef.current.getLayout()
      const respSize = layout['response-panel'] ?? responseSizePct
      if (respSize >= 70 || isResponseMaximized) {
        const restore = prevResponseSizeRef.current < 70 ? prevResponseSizeRef.current : 48
        workbenchGroupRef.current.setLayout({ 'request-panel': 100 - restore, 'response-panel': restore })
        setIsResponseMaximized(false)
      } else {
        prevResponseSizeRef.current = respSize
        workbenchGroupRef.current.setLayout({ 'request-panel': 20, 'response-panel': 80 })
        setIsResponseMaximized(true)
      }
    } catch {}
  }

  const handlePanelLayoutChange = (layout: Record<string, number>) => {
    const nextResp = layout['response-panel']
    if (typeof nextResp === 'number' && Number.isFinite(nextResp)) {
      const rounded = Math.round(nextResp)
      setIsResponseMaximized(rounded >= 70)
      if (rounded >= 20 && rounded < 70) {
        prevResponseSizeRef.current = rounded
        setResponseSizePct(rounded)
        try {
          writeAppStorage(localStorage, 'workbench_response_split', String(rounded))
        } catch {}
      }
    }
  }

  if (tabs.length === 0 || !activeApi || !currentTab) {
    const currentServiceApisCount = apis.filter((a) => (a.service_type || 'im') === activeServiceId).length
    const isInitialServiceLoading = Boolean(
      loadingServiceApis[activeServiceId] || (!attemptedServices[activeServiceId] && currentServiceApisCount === 0)
    )
    if (isInitialServiceLoading) {
      return (
        <div className="flex h-full w-full flex-col items-center justify-center bg-slate-50/70 dark:bg-slate-950/70 p-8 text-center text-slate-500">
          <Loader2 className="h-7 w-7 text-blue-500 animate-spin mb-3" />
          <p className="text-xs font-medium">正在加载接口工作台...</p>
        </div>
      )
    }
    const recentApis = getRecentApis().slice(0, 6)
    const frequentApis = getFrequentApis().slice(0, 6)
    return (
      <div className="flex h-full w-full flex-col bg-slate-50/70 dark:bg-slate-950/70 overflow-hidden">
        <WorkbenchTabBar
          tabs={tabs}
          apis={apis}
          activeTabId={activeTabId}
          isSidebarOpen={isSidebarOpen}
          onToggleSidebar={toggleSidebar}
          onSelectTab={setActiveTabId}
          onOpenApi={openTab}
          onOpenAdhocTab={() => openAdhocTab()}
          onCloseTab={closeTab}
          onCloseOtherTabs={closeOtherTabs}
          onCloseTabsToRight={closeTabsToRight}
          onCloseAllTabs={closeAllTabs}
          onEnsureAllApisLoaded={() => void ensureAllApisLoaded()}
        />
        <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-slate-500 overflow-y-auto">
          <div className="max-w-xl flex flex-col items-center space-y-5">
            <div className="flex h-16 w-16 items-center justify-center rounded-2xl bg-orange-100/70 dark:bg-orange-950/40 border border-orange-200/80 dark:border-orange-900/40 text-orange-600 dark:text-orange-400">
              <Terminal className="h-8 w-8" />
            </div>
            <div className="space-y-1.5">
              <h3 className="text-base font-bold text-slate-800 dark:text-slate-200">暂无打开的接口标签页</h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 max-w-md">
                请从左侧接口导航树点击任意接口开始调试，或新建临时自由 HTTP 请求。
              </p>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => openAdhocTab()}
              className="h-8 gap-1.5 text-xs bg-white dark:bg-slate-800 border-blue-200 dark:border-blue-800 text-blue-600 dark:text-blue-400 cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新建临时 HTTP 请求</span>
            </Button>
            {recentApis.length > 0 && (
              <div className="w-full flex flex-col items-center gap-2 pt-1">
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-600 dark:text-slate-300">
                  <Clock className="h-3.5 w-3.5 text-blue-500" />
                  <span>最近打开</span>
                </div>
                <div className="flex flex-wrap items-center justify-center gap-2">
                  {recentApis.map((api) => (
                    <Button
                      key={`recent-${api.api_id}`}
                      variant="outline"
                      size="sm"
                      onClick={() => openTab(api)}
                      className="h-8 text-xs bg-white dark:bg-slate-800 gap-1.5 cursor-pointer"
                    >
                      <span>{getCleanApiName(api.name, api.command, api.action)}</span>
                    </Button>
                  ))}
                </div>
              </div>
            )}
            {frequentApis.length > 0 && (
              <div className="w-full flex flex-col items-center gap-2 pt-1">
                <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-600 dark:text-slate-300">
                  <Sparkles className="h-3.5 w-3.5 text-orange-500" />
                  <span>常用高频接口</span>
                </div>
                <div className="flex flex-wrap items-center justify-center gap-2">
                  {frequentApis.map((api) => (
                    <Button
                      key={`freq-${api.api_id}`}
                      variant="outline"
                      size="sm"
                      onClick={() => openTab(api)}
                      className="h-8 text-xs bg-white dark:bg-slate-800 gap-1.5 cursor-pointer"
                    >
                      <Plus className="h-3 w-3 text-orange-500" />
                      <span>{getCleanApiName(api.name, api.command, api.action)}</span>
                    </Button>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="flex h-full w-full flex-col bg-white dark:bg-slate-900 overflow-hidden">
      <WorkbenchTabBar
        tabs={tabs}
        apis={apis}
        activeTabId={activeTabId}
        isSidebarOpen={isSidebarOpen}
        onToggleSidebar={toggleSidebar}
        onSelectTab={setActiveTabId}
        onOpenApi={openTab}
        onOpenAdhocTab={() => openAdhocTab()}
        onCloseTab={closeTab}
        onCloseOtherTabs={closeOtherTabs}
        onCloseTabsToRight={closeTabsToRight}
        onCloseAllTabs={closeAllTabs}
        onEnsureAllApisLoaded={() => void ensureAllApisLoaded()}
      />

      <WorkbenchUrlBar
        activeApi={activeApi}
        activeService={activeService}
        activeServiceId={activeServiceId}
        isAdhocTab={isAdhocTab}
        adhocMethod={adhocMethod}
        adhocUrl={adhocUrl}
        httpMethod={httpMethod}
        endpointDisplay={endpointDisplay}
        queryString={openApiUrlInfo?.queryString}
        missingPathParams={openApiUrlInfo?.missingPathParams}
        fullUrl={fullUrl}
        usesPartitionedEditor={usesPartitionedEditor}
        activeVariableCount={activeVariableCount}
        headersCount={openApiHeadersCount}
        paramsCount={openApiParamsCount}
        hasAutoQueryParams={autoQueryParams.length > 0}
        timeoutSec={timeoutSec}
        isPreviewMode={isPreviewMode}
        isInvoking={isInvoking}
        sendDisabled={
          usesPartitionedEditor
            ? Boolean(effectiveRequestDraft?.bodyMode === 'json' && effectiveRequestDraft?.bodyJsonError)
            : requestTab === 'body' && bodyMode === 'json' && Boolean(jsonError)
        }
        onAdhocMethodChange={(nextMethod) => {
          updateTab(currentTab.id, {
            adhocMethod: nextMethod,
            isModified: true,
            api: { ...currentTab.api, http_method: nextMethod },
          })
        }}
        onAdhocUrlChange={(val) => updateTab(currentTab.id, { adhocUrl: val, isModified: true })}
        onTimeoutChange={setTimeoutSec}
        onTogglePreview={togglePreviewMode}
        onDisablePreview={() => setPreviewMode(false)}
        onSend={() => void handleSend()}
        onCancel={() => cancelSingleApi(currentTab.id)}
        onCopyText={(text, msg) => void handleCopyWithToast(text, msg)}
        onSwitchRequestTab={handleSetRequestTab}
        onOpenVarsModal={() => {
          setVarPrefill(null)
          setIsVarsModalOpen(true)
        }}
        onOpenImportCurl={() => setIsImportCurlOpen(true)}
        onOpenCodegen={() => setIsCodegenOpen(true)}
        onOpenCopilot={() => setIsCopilotOpen(true)}
        onSetBatch={() => {
          const svcId = activeApi.service_type || activeService?.id || null
          const baseOptions = usesPartitionedEditor
            ? extractBaseRequestOptionsFromDraft(effectiveRequestDraft, activeApi)
            : extractBaseRequestOptionsFromLegacyPayload(
                effectiveFormData,
                effectiveJsonText,
                effectiveBodyMode
              )
          importFromWorkbench({
            apiId: activeApi.api_id,
            serviceId: svcId,
            environmentId: activeOpenApiEnv?.id || activeService?.activeEnvId || null,
            baseRequestOptions: baseOptions,
            templateLabel: baseOptions
              ? `${getCleanApiName(activeApi.name, activeApi.command, activeApi.action)} (${activeOpenApiEnv?.name || '当前环境'})`
              : null,
          })
          showToast({
            type: 'success',
            message: baseOptions
              ? '已将接口、环境与脱敏请求模板导入批量调用'
              : '已切换批量调用目标接口与环境',
          })
          onSwitchToBatch?.()
        }}
        getCurrentPresetSnapshot={getCurrentPresetSnapshot}
        onApplyPreset={handleApplyPreset}
        onNotify={(type, message) => showToast({ type, message })}
      />

      {(() => {
        if (isAdhocTab || isPreviewMode) return null
        const targetServiceId = activeService?.id || activeServiceId
        const envProfileId = (activeServiceEnv as { provider_profile_id?: string } | null)?.provider_profile_id
        const providerHint =
          activeService?.provider ||
          (activeService?.protocol === 'aliyun_acs3'
            ? 'alibaba_cloud'
            : activeService?.protocol === 'api3' || activeService?.protocol === 'rest'
            ? 'tencent_cloud'
            : '')
        const hasInheritedProviderCreds =
          Boolean(
            envProfileId &&
              unifiedProviderProfiles.some((p) => p.profile_id === envProfileId && p.has_credentials)
          ) ||
          Boolean(
            providerHint &&
              unifiedProviderProfiles.some((p) => p.provider === providerHint && p.has_credentials)
          )
        const envNeedsCreds =
          !hasInheritedProviderCreds &&
          Boolean(activeServiceEnv?.auth_type && activeServiceEnv.auth_type !== 'none') &&
          'has_credentials' in (activeServiceEnv || {}) &&
          (activeServiceEnv as { has_credentials?: boolean }).has_credentials === false
        const missingUrl = Boolean(endpointDisplay.missingBaseUrl)
        if (!missingUrl && !envNeedsCreds) return null
        const readinessKey = `${targetServiceId}::${activeServiceEnv?.id || 'default'}`
        if (dismissedReadinessKeys[readinessKey]) return null
        const reasonText =
          missingUrl && envNeedsCreds
            ? '当前环境尚未配置 Base URL 与认证凭据'
            : missingUrl
            ? '当前环境尚未配置 Base URL'
            : '当前环境尚未配置认证凭据'
        return (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-200/90 bg-amber-50/90 px-3 sm:px-5 py-1.5 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200 shrink-0">
            <span>
              <strong>{reasonText}</strong>，直接发送真实请求可能失败。
            </span>
            <div className="flex items-center gap-2 shrink-0">
              {onNavigateToSettings && (
                <button
                  type="button"
                  onClick={() => onNavigateToSettings(targetServiceId)}
                  className="rounded-md border border-amber-300 bg-white/90 px-2 py-0.5 text-[11px] font-semibold text-amber-800 hover:bg-amber-100 dark:border-amber-800 dark:bg-slate-900/60 dark:text-amber-200 cursor-pointer"
                >
                  去配置服务环境
                </button>
              )}
              <button
                type="button"
                onClick={() => setPreviewMode(true)}
                className="text-[11px] font-semibold text-violet-700 hover:underline dark:text-violet-300 cursor-pointer"
              >
                先切预览模式
              </button>
              <button
                type="button"
                onClick={() =>
                  setDismissedReadinessKeys((prev) => ({ ...prev, [readinessKey]: true }))
                }
                aria-label="关闭环境提示"
                className="rounded p-0.5 text-amber-600/80 hover:bg-amber-200/50 dark:text-amber-300 cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )
      })()}

      <div className="flex-1 overflow-hidden relative flex flex-col">
        <Group
          key={effectiveOrientation}
          groupRef={workbenchGroupRef}
          orientation={effectiveOrientation}
          onLayoutChange={handlePanelLayoutChange}
          className="flex-1 min-h-0"
        >
          <Panel id="request-panel" defaultSize={100 - responseSizePct} minSize={20}>
            <WorkbenchRequestPane
              key={currentTab.id}
              activeApi={activeApi}
              activeService={activeService}
              requestTab={effectiveRequestTab}
              bodyMode={effectiveBodyMode}
              formData={effectiveFormData}
              bodyFormFields={effectiveFields}
              jsonText={effectiveJsonText}
              jsonError={effectiveJsonError}
              usesPartitionedEditor={usesPartitionedEditor}
              isAdhocTab={isAdhocTab}
              protocolCaps={protocolCaps}
              adapter={adapter}
              effectiveRequestDraft={draftForUrlAndCurl || effectiveRequestDraft}
              activeEnvAuthType={activeOpenApiEnv?.auth_type}
              paramsCount={openApiParamsCount}
              headersCount={openApiHeadersCount}
              cookiesCount={openApiCookiesCount}
              assertions={activeAssertions}
              autoQueryParams={autoQueryParams}
              autoHeaders={autoHeaders}
              paramsEmptyNotice={paramsEmptyNotice}
              onSetRequestTab={handleSetRequestTab}
              onSetBodyMode={handleSetBodyMode}
              onRequestDraftChange={handleRequestDraftChange}
              onTreeFormChange={handleTreeFormChange}
              onJsonChange={handleJsonChange}
              onAssertionsChange={(next) => updateTab(currentTab.id, { assertions: next, isModified: true })}
              onReset={handleReset}
              onApplyDocExample={handleApplyDocExample}
              onExpandDocs={() => setIsDocsModalOpen(true)}
            />
          </Panel>

          {!isResponseCollapsed && (
            <>
              <ResizeHandle
                direction={effectiveOrientation === 'horizontal' ? 'horizontal' : 'vertical'}
                disableDoubleClick={true}
                onDoubleClick={handleToggleResponseMaximize}
                title="拖拽调整分栏比例，双击最大化/还原响应区"
              />
              <Panel id="response-panel" defaultSize={responseSizePct} minSize={20}>
                <WorkbenchResponsePane
                  currentTab={currentTab}
                  invokeResponse={invokeResponse}
                  responseInfo={responseInfo}
                  responseSize={responseSize}
                  responseTab={effectiveResponseTab}
                  usesPartitionedEditor={usesPartitionedEditor}
                  isPreviewMode={isPreviewMode}
                  isResponseMaximized={isResponseMaximized}
                  orientation={effectiveOrientation}
                  activeAssertionsCount={activeAssertions.length}
                  assertionSummary={assertionSummary}
                  errorDiagnostic={errorDiagnostic}
                  effectiveCurlCommand={effectiveCurlCommand}
                  maskedCurlCommand={maskedCurlCommand}
                  hasRealCredentials={hasRealCredentials}
                  showPlainCurl={showPlainCurl}
                  copied={copied}
                  copiedCurl={copiedCurl}
                  onSetResponseTab={handleSetResponseTab}
                  onSwitchRequestTab={handleSetRequestTab}
                  onToggleMaximize={handleToggleResponseMaximize}
                  onToggleOrientation={() =>
                    setWorkbenchOrientation(workbenchOrientation === 'vertical' ? 'horizontal' : 'vertical')
                  }
                  onCollapse={() => setIsResponseCollapsed(true)}
                  onTogglePlainCurl={() => setShowPlainCurl((v) => !v)}
                  onCopy={(txt) => void handleCopyWithToast(txt)}
                  onCopyExecutableCurl={() => void handleCopyExecutableCurl()}
                  onCopyMaskedCurl={() => void handleCopyMaskedCurl()}
                  onClearResponse={() => {
                    updateTab(currentTab.id, { invokeResponse: null })
                    useApiStore.setState({ invokeResponse: null })
                  }}
                  onExtractVariable={(suggestedKey, val, sourcePath) => {
                    setVarPrefill({ key: suggestedKey, value: val, sourcePath })
                    setIsVarsModalOpen(true)
                  }}
                  onClearHistory={clearTabInvokeHistory}
                  onRestoreHistory={(tabId, item, restorePayload) => {
                    restoreTabInvokeHistory(tabId, item, restorePayload)
                    if (restorePayload) {
                      showToast({
                        type: 'success',
                        message: `已恢复该次请求的完整参数并切换回执 [${item.timeStr}]`,
                      })
                    }
                  }}
                />
              </Panel>
            </>
          )}
        </Group>

        {isResponseCollapsed && (
          <WorkbenchResponseCollapsedBar
            invokeResponse={invokeResponse}
            responseInfo={responseInfo}
            responseSize={responseSize}
            onExpand={() => setIsResponseCollapsed(false)}
          />
        )}
      </div>

      {/* 沉浸式文档弹窗 */}
      {isDocsModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-2 sm:p-6">
          <div className="w-full max-w-6xl h-[92vh] bg-white dark:bg-slate-900 rounded-2xl shadow-2xl border border-slate-200 dark:border-slate-800 flex flex-col overflow-hidden">
            <div className="p-4 border-b border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-950/80 flex items-center justify-between">
              <div className="flex items-center gap-2.5 min-w-0">
                <BookOpen className="h-4 w-4 text-orange-500 shrink-0" />
                <h3 className="font-bold text-slate-900 dark:text-slate-100 text-sm truncate">
                  {activeApi.name} - 沉浸式接口文档
                </h3>
                <span className="font-mono text-xs text-slate-500 bg-slate-100 dark:bg-slate-800 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-700 shrink-0 hidden sm:inline">
                  {activeApi.command}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  onClick={() => setIsDocsModalOpen(false)}
                  variant="ghost"
                  className="h-7 px-2.5 text-xs gap-1 cursor-pointer"
                >
                  <Minimize2 className="h-3.5 w-3.5" />
                  <span>退出 (ESC)</span>
                </Button>
                <button
                  type="button"
                  onClick={() => setIsDocsModalOpen(false)}
                  className="p-1 rounded-lg text-slate-400 hover:text-slate-600 cursor-pointer"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <div className="flex-1 overflow-y-auto p-6 bg-slate-50/40 dark:bg-slate-950/60">
              <ApiDocsViewer
                api={activeApi}
                onApplyExample={(ex) => {
                  handleApplyDocExample(ex)
                  setIsDocsModalOpen(false)
                }}
                onToggleExpand={() => setIsDocsModalOpen(false)}
                isExpanded={true}
              />
            </div>
          </div>
        </div>
      )}

      {pendingHighRiskConfirm && (
        <ConfirmationDialog
          title={`确认执行高危接口「${pendingHighRiskConfirm.api.name}」？`}
          description={
            pendingHighRiskConfirm.detail ||
            `即将对 [${activeServiceEnv?.tag || activeService?.activeEnvTag || 'ENV'}] ${
              activeServiceEnv?.name || activeService?.activeEnvName || '默认环境'
            } 发起真实调用：${pendingHighRiskConfirm.api.api_id}（${
              pendingHighRiskConfirm.api.command
            }）。高危操作可能造成不可逆的数据变更或删除，请核对参数后确认执行。`
          }
          confirmLabel="确认执行"
          destructive
          busy={isConfirmingHighRisk}
          onCancel={() => {
            if (!isConfirmingHighRisk) setPendingHighRiskConfirm(null)
          }}
          onConfirm={async () => {
            const target = pendingHighRiskConfirm
            if (!target || isConfirmingHighRisk) return
            setIsConfirmingHighRisk(true)
            try {
              setPendingHighRiskConfirm(null)
              await executeSingleInvoke(target.api, target.payload, {
                confirmHighRisk: true,
                approvedHighRiskPaths: [target.api.api_id],
                requestOptions: target.requestOptions,
              })
            } finally {
              setIsConfirmingHighRisk(false)
            }
          }}
        />
      )}

      <VariablesModal
        open={isVarsModalOpen}
        onClose={() => {
          setIsVarsModalOpen(false)
          setVarPrefill(null)
        }}
        serviceId={isAdhocTab ? '' : activeService?.id || activeServiceId}
        serviceName={isAdhocTab ? '' : activeService?.shortName || activeService?.name}
        envId={isAdhocTab ? '' : activeServiceEnv?.id || ''}
        envName={isAdhocTab ? '' : activeServiceEnv?.name}
        variables={variables}
        prefill={varPrefill}
        onChanged={() => void loadVariables()}
        onNotify={(type, message) => showToast({ type, message })}
      />

      <ImportCurlModal
        open={isImportCurlOpen}
        onClose={() => setIsImportCurlOpen(false)}
        onImport={(parsed) => {
          const base = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
          const nextDraft = applyParsedCurlToDraft(parsed, base, activeApi)
          handleRequestDraftChange(nextDraft)
          if (isAdhocTab) {
            const cleanUrl = (parsed.url || '').split('?')[0]
            updateTab(currentTab.id, {
              adhocMethod: (parsed.method || 'GET').toUpperCase(),
              adhocUrl: cleanUrl || parsed.url || '',
              api: { ...currentTab.api, http_method: (parsed.method || 'GET').toUpperCase() },
            })
          }
          showToast({
            type: 'success',
            message: `已从 cURL 导入 ${parsed.queryParams.length} Query / ${parsed.headers.length} Headers / Body(${parsed.bodyMode})`,
          })
        }}
      />

      <CodegenModal
        open={isCodegenOpen}
        onClose={() => setIsCodegenOpen(false)}
        maskedCurl={maskedCurlCommand}
        executableCurl={effectiveCurlCommand}
        hasRealCredentials={hasRealCredentials}
        onNotify={(type, message) => showToast({ type, message })}
      />

      <WorkbenchCopilotModal
        open={isCopilotOpen}
        mode="single"
        serviceId={isAdhocTab ? '__adhoc__' : activeApi.service_type || activeService?.id || activeServiceId}
        apiId={isAdhocTab ? 'quick_http' : activeApi.api_id}
        apiName={getCleanApiName(activeApi.name, activeApi.command, activeApi.action)}
        apiSpec={buildCopilotApiSpec(
          activeApi,
          activeService,
          httpMethod,
          endpointDisplay.path || activeApi.path_template || activeApi.command || '',
        )}
        currentDraft={sanitizeDraftForCopilot(
          usesPartitionedEditor ? effectiveRequestDraft : null,
          effectiveFormData,
          effectiveJsonText,
          effectiveBodyMode,
        )}
        lastResponse={summarizeLastResponseForCopilot(invokeResponse)}
        onClose={() => setIsCopilotOpen(false)}
        onApplySingle={(draft, options) => {
          if (options.applyParams) {
            if (usesPartitionedEditor) {
              const base = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
              const nextDraft = applySingleCopilotDraftToPartitioned(base, draft, activeApi)
              handleRequestDraftChange(nextDraft)
            } else {
              const nextForm = applySingleCopilotDraftToLegacy(effectiveFormData, draft)
              handleTreeFormChange(nextForm)
            }
          }
          if (options.applyAssertions && draft.assertions.length > 0) {
            const nextAssertions = mergeCopilotAssertions(activeAssertions, draft.assertions)
            updateTab(currentTab.id, { assertions: nextAssertions, isModified: true })
          }
          showToast({
            type: 'success',
            message: '已回填参数草稿（未发起请求），请核对后发送',
          })
        }}
      />
    </div>
  )
}

export default ApiWorkbenchPanel
