import React, { useState, useEffect, useMemo, useRef } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { Group, Panel, useGroupRef } from 'react-resizable-panels'
import {
  Send,
  ExternalLink,
  Layers,
  RotateCcw,
  Code,
  FileText,
  Copy,
  Check,
  CheckCircle2,
  AlertTriangle,
  Clock,
  Sparkles,
  Terminal,
  FileCode,
  ChevronDown,
  ChevronUp,
  ChevronRight,
  Info,
  Maximize2,
  Minimize2,
  BookOpen,
  Trash2,
  Eye,
  EyeOff,
  ShieldCheck,
  ShieldAlert,
  X,
  Plus,
  Search,
  History,
  Loader2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { ResizeHandle } from '@/components/ui/resize-handle'
import {
  useApiStore,
  ApiMeta,
  ApiTab,
  ApiField,
  WorkbenchRequestTab,
  WorkbenchResponseTab,
  initializeFormData,
  smartMatchApi,
  getCleanApiName,
} from '@/stores/apiStore'
import { useBatchStore } from '@/stores/batchStore'
import { ApiDocsViewer } from '@/components/panels/ApiDocsViewer'
import { PartitionedRequestEditor } from '@/components/panels/PartitionedRequestEditor'
import { ProtocolResponseViewer } from '@/components/panels/ProtocolResponseViewer'
import { SchemaTreeForm } from '@/components/panels/SchemaTreeForm'
import { PresetsPopover, type WorkbenchPreset } from '@/components/panels/workbench/PresetsPopover'
import { VariablesModal } from '@/components/panels/workbench/VariablesModal'
import { ImportCurlModal } from '@/components/panels/workbench/ImportCurlModal'
import { CodegenModal } from '@/components/panels/workbench/CodegenModal'
import { AssertionsEditor } from '@/components/panels/workbench/AssertionsEditor'
import { AssertionsResultView } from '@/components/panels/workbench/AssertionsResultView'
import {
  ParamGridRow,
  ParamGridTable,
  ParamTypePill,
} from '@/components/panels/workbench/ParamGridTable'
import { applyParsedCurlToDraft } from '@/lib/curl-parser'
import { describeAssertionRule, evaluateAssertions } from '@/lib/workbench-assertions'
import {
  buildVariableMap,
  interpolateDeep,
  interpolateRequestDraft,
  interpolateString,
  type WorkbenchVariable,
} from '@/lib/workbench-variables'
import { ConfirmationDialog } from '@/components/common/ConfirmationDialog'
import { JsonCodeEditor } from '@/components/common/JsonCodeEditor'
import { DEFAULT_SDK_APP_ID, DEFAULT_TC_REGION, DEFAULT_TIM_DOMAIN } from '@/lib/defaults'
import { copyText } from '@/lib/clipboard'
import {
  buildAliyunAcs3CurlFromDraft,
  buildAliyunAcs3Headers,
  buildOpenApiAuthHeaders,
  buildOpenApiCurlFromDraft,
  buildOpenApiRequestOptions,
  buildOpenApiUrlPreviewFromDraft,
  classifyInvokeResponse,
  createInitialOpenApiDraft,
  getActiveOpenApiEnv,
  getApiHttpMethod,
  getDefaultRequestTab,
  getMethodBadgeClasses,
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
  // If actual runtime value is non-empty, use it as ground truth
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
  )
    return 'number'
  if (
    t === 'json' ||
    t === 'object' ||
    t === 'dict' ||
    t === 'map' ||
    (raw.length > 0 &&
      raw[0] === raw[0].toUpperCase() &&
      raw !== 'String' &&
      raw !== 'Integer' &&
      raw !== 'Float' &&
      raw !== 'Boolean')
  )
    return 'json'
  return 'string'
}

export function sanitizePayloadTypes(
  rawPayload: Record<string, any>,
  fields?: ApiField[]
): Record<string, any> {
  if (!rawPayload || typeof rawPayload !== 'object') return {}
  const result: Record<string, any> = { ...rawPayload }
  const fieldMap = new Map<string, ApiField>()
  if (fields) {
    for (const f of fields) {
      fieldMap.set(f.name, f)
    }
  }

  for (const [key, val] of Object.entries(result)) {
    // Explicitly preserve null and empty string (needed for PATCH/clear semantics)
    if (val === null || val === '') continue
    if (val === undefined) {
      delete result[key]
      continue
    }
    const field = fieldMap.get(key)
    const category = field
      ? getFieldTypeCategory(field.type, val)
      : getFieldTypeCategory(undefined, val)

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

interface ApiWorkbenchPanelProps {
  onSwitchToBatch?: () => void
}

export const ApiWorkbenchPanel: React.FC<ApiWorkbenchPanelProps> = ({
  onSwitchToBatch,
}) => {
  const {
    apis,
    activeApi,
    tabs,
    activeTabId,
    activeServiceId,
    cloudServices,
    loadingServiceApis,
    attemptedServices,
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
  } = useApiStore()
  const { setApiId } = useBatchStore()

  const currentTab = useMemo(() => {
    return tabs.find((t) => t.id === activeTabId) || null
  }, [tabs, activeTabId])

  // Response 调用历史下拉状态 (Postman风格)
  const [isResponseHistoryOpen, setIsResponseHistoryOpen] = useState<boolean>(false)
  const responseHistoryDropdownRef = useRef<HTMLDivElement>(null)

  // P0/P1 工作台增强状态：超时、业务变量、cURL 导入、多语言代码生成
  const [timeoutSec, setTimeoutSec] = useState<number>(30)
  const [variables, setVariables] = useState<WorkbenchVariable[]>([])
  const [isVarsModalOpen, setIsVarsModalOpen] = useState<boolean>(false)
  const [varPrefill, setVarPrefill] = useState<{ key: string; value: string; sourcePath?: string } | null>(null)
  const [isImportCurlOpen, setIsImportCurlOpen] = useState<boolean>(false)
  const [isCodegenOpen, setIsCodegenOpen] = useState<boolean>(false)

  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (
        responseHistoryDropdownRef.current &&
        !responseHistoryDropdownRef.current.contains(e.target as Node)
      ) {
        setIsResponseHistoryOpen(false)
      }
    }
    if (isResponseHistoryOpen) {
      document.addEventListener('mousedown', handleClickOutside)
    }
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [isResponseHistoryOpen])

  // Tab 下拉搜索与右键菜单状态
  const [showTabDropdown, setShowTabDropdown] = useState<boolean>(false)
  const [tabSearchQuery, setTabSearchQuery] = useState<string>('')
  const dropdownRef = useRef<HTMLDivElement>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const tabsContainerRef = useRef<HTMLDivElement>(null)
  const activeTabRef = useRef<HTMLDivElement>(null)

  // Response 分隔面板拖拽与双击展开/还原控制
  const workbenchGroupRef = useGroupRef()
  const prevResponseHeightRef = useRef<number>(48)
  const isResponseMaximizedRef = useRef<boolean>(false)

  const handleToggleResponseHeight = () => {
    if (!workbenchGroupRef.current) return
    try {
      const layout = workbenchGroupRef.current.getLayout()
      const respSize = layout['response-panel'] ?? 48
      if (respSize >= 70) {
        // 当前为最大化状态：恢复到先前记录的高度或默认 48%
        const restoreSize = (prevResponseHeightRef.current && prevResponseHeightRef.current < 70)
          ? prevResponseHeightRef.current
          : 48
        workbenchGroupRef.current.setLayout({
          'request-panel': 100 - restoreSize,
          'response-panel': restoreSize,
        })
        isResponseMaximizedRef.current = false
      } else {
        // 放大展开 Response 窗格至 80%
        prevResponseHeightRef.current = respSize
        workbenchGroupRef.current.setLayout({
          'request-panel': 20,
          'response-panel': 80,
        })
        isResponseMaximizedRef.current = true
      }
    } catch (e) {
      console.warn('Toggle response height error:', e)
    }
  }

  // 当 activeTabId 变化（打开新标签或切换已有标签）时，自动平滑滚动定位到该标签
  useEffect(() => {
    if (activeTabId && activeTabRef.current) {
      requestAnimationFrame(() => {
        activeTabRef.current?.scrollIntoView({
          behavior: 'smooth',
          block: 'nearest',
          inline: 'nearest',
        })
      })
    }
  }, [activeTabId, tabs.length])

  interface ContextMenuState {
    visible: boolean
    x: number
    y: number
    tab: ApiTab | null
  }
  const [contextMenu, setContextMenu] = useState<ContextMenuState>({
    visible: false,
    x: 0,
    y: 0,
    tab: null,
  })

  // 过滤已打开的 Tab 和其它未打开的 API
  const filteredOpenTabs = useMemo(() => {
    if (!tabSearchQuery.trim()) return tabs
    return tabs.filter((t) => smartMatchApi(t.api, tabSearchQuery))
  }, [tabs, tabSearchQuery])

  const availableApis = useMemo(() => {
    const openIds = new Set(tabs.map((t) => t.apiId))
    const list = apis.filter((a) => !openIds.has(a.api_id))
    if (!tabSearchQuery.trim()) return list
    return list.filter((a) => smartMatchApi(a, tabSearchQuery))
  }, [apis, tabs, tabSearchQuery])

  // 右键菜单打开处理器
  const handleTabContextMenu = (e: React.MouseEvent, tab: ApiTab) => {
    e.preventDefault()
    e.stopPropagation()
    const menuWidth = 190
    const menuHeight = 240
    const x = e.clientX + menuWidth > window.innerWidth ? window.innerWidth - menuWidth - 8 : e.clientX
    const y = e.clientY + menuHeight > window.innerHeight ? window.innerHeight - menuHeight - 8 : e.clientY
    setContextMenu({
      visible: true,
      x,
      y,
      tab,
    })
  }

  // 全局点击自动关闭右键菜单和下拉弹窗
  useEffect(() => {
    const handleGlobalClick = (e: MouseEvent) => {
      if (contextMenu.visible) {
        setContextMenu((prev) => ({ ...prev, visible: false }))
      }
      if (
        showTabDropdown &&
        dropdownRef.current &&
        !dropdownRef.current.contains(e.target as Node)
      ) {
        setShowTabDropdown(false)
      }
    }
    window.addEventListener('mousedown', handleGlobalClick)
    return () => window.removeEventListener('mousedown', handleGlobalClick)
  }, [contextMenu.visible, showTabDropdown])

  // Postman/Apifox 请求与响应 Tab 状态
  const [requestTab, setRequestTab] = useState<WorkbenchRequestTab>('body')
  const [bodyMode, setBodyMode] = useState<'form' | 'json'>('form')
  const [responseTab, setResponseTab] = useState<WorkbenchResponseTab>('pretty')
  const [requestDraft, setRequestDraft] = useState<OpenApiRequestDraft | null>(null)

  const [formData, setFormData] = useState<Record<string, any>>({})
  const [jsonText, setJsonText] = useState<string>('{}')
  const [jsonError, setJsonError] = useState<string | null>(null)
  const [copied, setCopied] = useState<boolean>(false)
  const [copiedCurl, setCopiedCurl] = useState<boolean>(false)
  const [isResponseCollapsed, setIsResponseCollapsed] = useState<boolean>(false)
  const [isDocsModalOpen, setIsDocsModalOpen] = useState<boolean>(false)
  const [pendingHighRiskConfirm, setPendingHighRiskConfirm] = useState<{
    api: ApiMeta
    payload: Record<string, any>
    requestOptions?: Record<string, any>
    detail?: string
  } | null>(null)
  const [isConfirmingHighRisk, setIsConfirmingHighRisk] = useState<boolean>(false)

  // 动态融合预定义字段与当前 payload 中的所有字段，确保所有参数在表单模式下均清晰可视并可编辑
  const effectiveFields = useMemo(() => {
    const predefined = activeApi?.fields || []
    const predefinedNames = new Set(predefined.map((f) => f.name))
    const extraFields: ApiField[] = []

    if (formData && typeof formData === 'object' && !Array.isArray(formData)) {
      Object.entries(formData).forEach(([key, val]) => {
        if (!predefinedNames.has(key)) {
          let inferredType = 'string'
          if (typeof val === 'boolean') {
            inferredType = 'boolean'
          } else if (typeof val === 'number') {
            inferredType = 'number'
          } else if (Array.isArray(val)) {
            inferredType = 'list'
          } else if (typeof val === 'object' && val !== null) {
            inferredType = 'json'
          }
          extraFields.push({
            name: key,
            label: key,
            type: inferredType,
            required: false,
            default: val,
            placeholder: `参数 ${key}`,
            help_text: '从官方示例或外部载入报文中自动提取的参数',
            aliases: [],
          })
        }
      })
    }

    const normalizedPredefined = predefined.map((f) => {
      const currentVal = formData?.[f.name] ?? f.default
      if (currentVal !== undefined && currentVal !== null) {
        if (typeof currentVal === 'object') {
          if (Array.isArray(currentVal) && f.type !== 'list') {
            return { ...f, type: 'list' }
          } else if (!Array.isArray(currentVal) && f.type !== 'json') {
            return { ...f, type: 'json' }
          }
        }
      }
      return f
    })

    return [...normalizedPredefined, ...extraFields]
  }, [activeApi?.fields, formData])

  const handleSendRef = useRef<() => Promise<void> | void>(() => {})

  // ESC 快捷键关闭各类调试弹窗
  useEffect(() => {
    const handleEsc = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (isDocsModalOpen) setIsDocsModalOpen(false)
      if (isVarsModalOpen) {
        setIsVarsModalOpen(false)
        setVarPrefill(null)
      }
      if (isImportCurlOpen) setIsImportCurlOpen(false)
      if (isCodegenOpen) setIsCodegenOpen(false)
    }
    window.addEventListener('keydown', handleEsc)
    return () => window.removeEventListener('keydown', handleEsc)
  }, [isDocsModalOpen, isVarsModalOpen, isImportCurlOpen, isCodegenOpen])

  // 快捷键 ⌘+Enter / Ctrl+Enter 发送请求或执行预览（通过 ref 始终读取最新闭包状态）
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault()
        void handleSendRef.current()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])

  // 当切换 Tab 或外部载入数据（如从文档中心应用示例）时，恢复表单数据、JSON 文本与子 Tab 状态
  useEffect(() => {
    if (currentTab) {
      setFormData(currentTab.formData || {})
      setJsonText(currentTab.jsonText || '{}')
      setJsonError(currentTab.jsonError || null)
      if (currentTab.requestTab) setRequestTab(currentTab.requestTab)
      if (currentTab.bodyMode) setBodyMode(currentTab.bodyMode)
      if (currentTab.responseTab) setResponseTab(currentTab.responseTab)
      const tabService =
        cloudServices.find((s) => s.id === (currentTab.api.service_type || activeServiceId)) || null
      const tabCaps = resolveProtocolCapabilities(currentTab.api, tabService)
      const tabUsesPartitioned =
        tabCaps.supports_path_params ||
        tabCaps.supports_query_params ||
        tabCaps.supports_custom_headers
      if (tabUsesPartitioned) {
        setRequestDraft(
          currentTab.requestDraft || createInitialOpenApiDraft(currentTab.api)
        )
      } else {
        setRequestDraft(null)
      }
    }
  }, [currentTab?.id, currentTab?.dataVersion])

  const handleRequestDraftChange = (nextDraft: OpenApiRequestDraft) => {
    setRequestDraft(nextDraft)
    if (currentTab) {
      updateTab(currentTab.id, {
        requestDraft: nextDraft,
        isModified: true,
      })
    }
  }

  const handleTreeFormChange = (nextVal: any) => {
    const next = nextVal && typeof nextVal === 'object' && !Array.isArray(nextVal) ? nextVal : {}
    const nextJson = JSON.stringify(next, null, 2)
    setFormData(next)
    setJsonText(nextJson)
    setJsonError(null)
    if (currentTab) {
      updateTab(currentTab.id, {
        formData: next,
        jsonText: nextJson,
        jsonError: null,
        isModified: true,
      })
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
        if (isImRest && !normalizedForm.Text && parsed?.MsgBody?.[0]?.MsgContent?.Text) {
          normalizedForm.Text = parsed.MsgBody[0].MsgContent.Text
        }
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

  const handlePrettifyJson = () => {
    try {
      const parsed = JSON.parse(jsonText)
      const prettified = JSON.stringify(parsed, null, 2)
      setJsonText(prettified)
      setJsonError(null)
      if (currentTab) {
        updateTab(currentTab.id, { jsonText: prettified, jsonError: null })
      }
    } catch (e: any) {
      setJsonError(e.message)
    }
  }

  const handleReset = () => {
    if (activeApi && currentTab) {
      const initialData = initializeFormData(activeApi)
      const text = JSON.stringify(initialData, null, 2)
      const freshRequestDraft = usesPartitionedEditor ? createInitialOpenApiDraft(activeApi) : undefined
      setFormData(initialData)
      setJsonText(text)
      setJsonError(null)
      if (freshRequestDraft) {
        setRequestDraft(freshRequestDraft)
      }
      updateTab(currentTab.id, {
        formData: initialData,
        jsonText: text,
        jsonError: null,
        requestDraft: freshRequestDraft,
        isModified: false,
      })
    }
  }

  const handleSetRequestTab = (tab: WorkbenchRequestTab) => {
    setRequestTab(tab)
    if (currentTab) {
      updateTab(currentTab.id, { requestTab: tab })
    }
  }

  const handleApplyDocExample = (example: any) => {
    const raw = example.clean_json || example.content
    if (usesPartitionedEditor && activeApi) {
      const baseDraft = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
      try {
        const parsed = JSON.parse(raw)
        const prettyJson = JSON.stringify(parsed, null, 2)
        let nextDraft: OpenApiRequestDraft = { ...baseDraft }
        let targetReqTab: WorkbenchRequestTab = getDefaultRequestTab(activeApi)

        if (Array.isArray(parsed) || typeof parsed !== 'object' || parsed === null) {
          nextDraft = {
            ...nextDraft,
            bodyMode: 'json',
            contentType: nextDraft.contentType || 'application/json',
            bodyJsonText: prettyJson,
            bodyJsonError: null,
            jsonSubMode: 'json',
          }
          targetReqTab = 'body'
        } else {
          const nextPathParams = { ...nextDraft.pathParams }
          const pathKeys = new Set(Object.keys(nextPathParams))
          const queryKeys = new Set(nextDraft.queryParams.map((r) => r.key))
          const headerKeys = new Set(nextDraft.headers.map((r) => r.key))
          const cookieKeys = new Set(nextDraft.cookies.map((r) => r.key))
          const remainingBody: Record<string, any> = {}

          for (const [k, v] of Object.entries(parsed)) {
            const valStr = Array.isArray(v)
              ? v.map((item) => String(item ?? '')).join(', ')
              : typeof v === 'object' && v !== null
              ? JSON.stringify(v)
              : String(v ?? '')
            if (pathKeys.has(k)) {
              nextPathParams[k] = valStr
            } else if (queryKeys.has(k)) {
              nextDraft.queryParams = nextDraft.queryParams.map((r) =>
                r.key === k ? { ...r, value: valStr, enabled: true } : r
              )
            } else if (headerKeys.has(k)) {
              nextDraft.headers = nextDraft.headers.map((r) =>
                r.key === k ? { ...r, value: valStr, enabled: true } : r
              )
            } else if (cookieKeys.has(k)) {
              nextDraft.cookies = nextDraft.cookies.map((r) =>
                r.key === k ? { ...r, value: valStr, enabled: true } : r
              )
            } else {
              remainingBody[k] = v
            }
          }
          nextDraft.pathParams = nextPathParams
          if (Object.keys(remainingBody).length > 0) {
            nextDraft.bodyMode = 'json'
            nextDraft.contentType = nextDraft.contentType || 'application/json'
            nextDraft.bodyJsonText = JSON.stringify(remainingBody, null, 2)
            nextDraft.bodyJsonError = null
            targetReqTab = 'body'
          } else {
            targetReqTab = 'params'
          }
        }

        setRequestDraft(nextDraft)
        setRequestTab(targetReqTab)
        if (currentTab) {
          updateTab(currentTab.id, {
            requestDraft: nextDraft,
            isModified: true,
            requestTab: targetReqTab,
            dataVersion: Date.now(),
          })
        }
        showToast({
          type: 'success',
          message: `已载入示例「${example.title}」至请求编辑器`,
        })
      } catch {
        const nextDraft: OpenApiRequestDraft = {
          ...baseDraft,
          bodyMode: 'raw',
          bodyRawText: raw,
        }
        setRequestDraft(nextDraft)
        setRequestTab('body')
        if (currentTab) {
          updateTab(currentTab.id, {
            requestDraft: nextDraft,
            isModified: true,
            requestTab: 'body',
            dataVersion: Date.now(),
          })
        }
      }
      return
    }

    const targetReqTab: WorkbenchRequestTab = 'body'
    try {
      const parsed = JSON.parse(raw)
      const normalizedForm = { ...parsed }
      if (isImRest && !normalizedForm.Text && parsed.MsgBody?.[0]?.MsgContent?.Text) {
        normalizedForm.Text = parsed.MsgBody[0].MsgContent.Text
      }
      if (isImRest && !normalizedForm.Tags && parsed.UserTags?.[0]?.Tags) {
        normalizedForm.Tags = parsed.UserTags[0].Tags
      }
      const prettyJson = JSON.stringify(parsed, null, 2)
      setFormData(normalizedForm)
      setJsonText(prettyJson)
      setJsonError(null)
      setRequestTab(targetReqTab)
      setBodyMode('form')
      if (currentTab) {
        updateTab(currentTab.id, {
          formData: normalizedForm,
          jsonText: prettyJson,
          jsonError: null,
          isModified: true,
          requestTab: targetReqTab,
          bodyMode: 'form',
          dataVersion: Date.now(),
        })
      }
      showToast({
        type: 'success',
        message: `已载入示例「${example.title}」至请求参数，表单与 JSON 均已同步`,
      })
    } catch {
      setJsonText(raw)
      setRequestTab('body')
      setBodyMode('json')
      if (currentTab) {
        updateTab(currentTab.id, {
          jsonText: raw,
          isModified: true,
          requestTab: 'body',
          bodyMode: 'json',
          dataVersion: Date.now(),
        })
      }
    }
  }

  const handleSetBodyMode = (mode: 'form' | 'json') => {
    if (mode === 'json' && bodyMode === 'form') {
      const sanitized = sanitizePayloadTypes(formData, effectiveFields)
      const prettyJson = JSON.stringify(sanitized, null, 2)
      setFormData(sanitized)
      setJsonText(prettyJson)
      setJsonError(null)
      if (currentTab) {
        updateTab(currentTab.id, {
          formData: sanitized,
          jsonText: prettyJson,
          jsonError: null,
          bodyMode: mode,
        })
      }
    } else if (mode === 'form' && bodyMode === 'json') {
      try {
        const parsed = JSON.parse(jsonText)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          setJsonError('无法切换到表单模式: 请求参数 JSON 根节点必须是对象（{ ... }）')
          return
        }
        const normalizedForm = { ...parsed }
        if (isImRest && !normalizedForm.Text && parsed.MsgBody?.[0]?.MsgContent?.Text) {
          normalizedForm.Text = parsed.MsgBody[0].MsgContent.Text
        }
        setFormData(normalizedForm)
        setJsonError(null)
        if (currentTab) {
          updateTab(currentTab.id, {
            formData: normalizedForm,
            jsonError: null,
            bodyMode: mode,
          })
        }
      } catch (e: any) {
        setJsonError('无法切换到表单模式: 当前 JSON 存在语法错误 (' + e.message + ')')
        return
      }
    }
    setBodyMode(mode)
    if (currentTab) {
      updateTab(currentTab.id, { bodyMode: mode })
    }
  }

  const handleSetResponseTab = (tab: WorkbenchResponseTab) => {
    setResponseTab(tab)
    if (currentTab) {
      updateTab(currentTab.id, { responseTab: tab })
    }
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
    if (currentTab && currentTab.apiId === targetApi.api_id) {
      updateTab(currentTab.id, { invokeResponse: res })
    }
  }

  const handleSend = async () => {
    if (!activeApi || isInvoking) return
    if (isResponseCollapsed) {
      setIsResponseCollapsed(false)
    }
    const isAdhocSend = Boolean(currentTab?.isAdhoc || activeApi.service_type === '__adhoc__')
    const targetService = isAdhocSend
      ? null
      : cloudServices.find((s) => s.id === (activeApi.service_type || activeServiceId)) || null
    const targetCaps = resolveProtocolCapabilities(activeApi, targetService)
    const targetUsesPartitioned =
      isAdhocSend ||
      targetCaps.supports_path_params ||
      targetCaps.supports_query_params ||
      targetCaps.supports_custom_headers
    const varMap = buildVariableMap(
      variables,
      isAdhocSend ? '' : targetService?.id || activeServiceId,
      isAdhocSend ? '' : activeServiceEnv?.id
    )

    if (isAdhocSend) {
      const rawUrl = (currentTab?.adhocUrl || '').trim()
      const urlInterp = interpolateString(rawUrl, varMap)
      const resolvedUrl = urlInterp.output.trim()
      if (!/^https?:\/\/[^\s/?#]+/i.test(resolvedUrl)) {
        showToast({ type: 'error', message: '请输入合法的 http:// 或 https:// 请求地址' })
        return
      }
      const rawDraft = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
      const { draft: interpolatedDraft, missingKeys } = interpolateRequestDraft(rawDraft, varMap)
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
      const adhocMethod = (currentTab?.adhocMethod || activeApi.http_method || 'GET').toUpperCase()
      await executeSingleInvoke(activeApi, {}, { requestOptions, timeoutSec, adhocUrl: resolvedUrl, adhocMethod })
      return
    }

    if (targetUsesPartitioned) {
      const rawDraft = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
      const { draft: interpolatedDraft, missingKeys } = interpolateRequestDraft(rawDraft, varMap)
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
    const interpolated = interpolateDeep(payload, varMap)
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

  const handleCopy = async (content: string) => {
    const ok = await copyText(content)
    if (ok) {
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    } else {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
    }
  }

  const handleSetBatch = () => {
    if (activeApi) {
      setApiId(activeApi.api_id)
      if (onSwitchToBatch) onSwitchToBatch()
    }
  }

  const isAdhocTab = Boolean(currentTab?.isAdhoc || activeApi?.service_type === '__adhoc__')
  const adhocMethod = (currentTab?.adhocMethod || activeApi?.http_method || 'GET').toUpperCase()
  const adhocUrl = currentTab?.adhocUrl || ''
  const activeAssertions = useMemo(() => currentTab?.assertions || [], [currentTab?.assertions])
  const enabledAssertionsCount = useMemo(
    () => activeAssertions.filter((r) => r.enabled).length,
    [activeAssertions]
  )

  const activeService = useMemo(() => {
    if (isAdhocTab) return null
    if (!activeApi) return cloudServices.find((s) => s.id === activeServiceId) || null
    return cloudServices.find((s) => s.id === (activeApi.service_type || activeServiceId)) || null
  }, [isAdhocTab, activeApi, cloudServices, activeServiceId])

  const apiProtocol = resolveApiProtocol(activeApi, activeService)
  const protocolCaps = resolveProtocolCapabilities(activeApi, activeService)
  const isOpenApi = apiProtocol === 'openapi'
  const isCustomHttpRpc = apiProtocol === 'custom_http_rpc'
  const isGenericHttp = isOpenApi || isCustomHttpRpc
  const isAliyunAcs3 = apiProtocol === 'aliyun_acs3'
  const isApi3 = apiProtocol === 'api3'
  const isImRest = apiProtocol === 'rest'
  const usesPartitionedEditor =
    isAdhocTab ||
    protocolCaps.supports_path_params ||
    protocolCaps.supports_query_params ||
    protocolCaps.supports_custom_headers
  const httpMethod = isAdhocTab ? adhocMethod : getApiHttpMethod(activeApi)
  const activeOpenApiEnv = useMemo(
    () => (isGenericHttp || isAliyunAcs3 ? getActiveOpenApiEnv(activeService) : null),
    [isGenericHttp, isAliyunAcs3, activeService]
  )

  const activeServiceEnv = useMemo(() => {
    const envs = activeService?.environments || []
    if (envs.length === 0) return null
    return envs.find((e) => e.is_active || e.id === activeService?.activeEnvId) || envs[0]
  }, [activeService])

  const loadVariables = async () => {
    const sid = isAdhocTab ? '' : (activeService?.id || activeServiceId || '').trim()
    const eid = isAdhocTab ? '' : (activeServiceEnv?.id || '').trim()
    try {
      const res = await fetch(
        `/api/workbench/variables?service_id=${encodeURIComponent(sid)}&env_id=${encodeURIComponent(eid)}`
      )
      if (!res.ok) return
      const data = await res.json()
      setVariables(Array.isArray(data?.data) ? data.data : [])
    } catch {
      // Non-blocking background sync
    }
  }

  useEffect(() => {
    void loadVariables()
  }, [isAdhocTab, activeService?.id, activeServiceEnv?.id])

  const currentVarMap = useMemo(() => {
    return buildVariableMap(
      variables,
      isAdhocTab ? '' : activeService?.id || activeServiceId,
      isAdhocTab ? '' : activeServiceEnv?.id
    )
  }, [variables, isAdhocTab, activeService?.id, activeServiceId, activeServiceEnv?.id])

  const activeVariableCount = useMemo(() => Object.keys(currentVarMap).length, [currentVarMap])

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
      const rawFormRows =
        opts.body_form_data ?? opts.body_form_fields ?? opts.form_fields
      const restoredFormData = Array.isArray(rawFormRows)
        ? rawFormRows.map((r: any, idx: number) => ({
            id: `fd_p_${Date.now()}_${idx}`,
            enabled: r?.enabled !== false,
            key: String(r?.key || ''),
            type: (String(r?.type || r?.kind || 'text').toLowerCase() === 'file'
              ? 'file'
              : 'text') as 'text' | 'file',
            value: r?.value !== undefined && r?.value !== null ? String(r.value) : '',
          }))
        : base.bodyFormData
      const nextDraft: OpenApiRequestDraft = {
        ...base,
        pathParams: opts.path_params && typeof opts.path_params === 'object' ? { ...base.pathParams, ...opts.path_params } : base.pathParams,
        queryParams: Array.isArray(opts.query_params) ? toKv(opts.query_params, 'q') : base.queryParams,
        headers: Array.isArray(opts.headers) ? toKv(opts.headers, 'h') : base.headers,
        cookies: Array.isArray(opts.cookies) ? toKv(opts.cookies, 'c') : base.cookies,
        bodyMode: opts.body_mode || base.bodyMode,
        contentType: opts.content_type || base.contentType,
        bodyJsonText:
          opts.body_json !== undefined ? JSON.stringify(opts.body_json, null, 2) : base.bodyJsonText,
        bodyJsonError: null,
        bodyRawText: typeof opts.body_raw === 'string' ? opts.body_raw : base.bodyRawText,
        bodyUrlEncoded: Array.isArray(opts.body_urlencoded) ? toKv(opts.body_urlencoded, 'ue') : base.bodyUrlEncoded,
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
    if (currentTab) {
      updateTab(currentTab.id, { assertions: restoredAssertions })
    }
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
    return {
      payload: sanitized,
      request_options: { assertions: activeAssertions },
    }
  }

  const endpointHost = isApi3
    ? (activeServiceEnv?.base_url || activeService?.baseUrl || activeApi?.endpoint || `${activeApi?.service_name || activeApi?.service_type || 'live'}.tencentcloudapi.com`)
    : (activeServiceEnv?.base_url || activeService?.baseUrl || DEFAULT_TIM_DOMAIN)

  const effectiveRequestDraft = useMemo(() => {
    if (!usesPartitionedEditor || !activeApi) return null
    return requestDraft || currentTab?.requestDraft || createInitialOpenApiDraft(activeApi)
  }, [usesPartitionedEditor, activeApi, requestDraft, currentTab?.requestDraft])

  const adhocUrlParts = useMemo(() => {
    const trimmed = adhocUrl.trim()
    if (!trimmed) return { baseUrl: '', pathTemplate: '/', inlineQueryRows: [] as OpenApiRequestDraft['queryParams'] }
    const m = trimmed.match(/^(https?:\/\/[^/?#]+|\{\{[^}]+\}\})(\/[^?#]*)?(\?[^#]*)?/i)
    const rawQuery = m?.[3] ? m[3].slice(1) : ''
    const inlineQueryRows: OpenApiRequestDraft['queryParams'] = []
    if (rawQuery) {
      const sp = new URLSearchParams(rawQuery)
      let idx = 0
      sp.forEach((value, key) => {
        inlineQueryRows.push({
          id: `inline_q_${idx++}`,
          enabled: true,
          key,
          value,
        })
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
    if (!isGenericHttp) return null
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
  }, [isGenericHttp, activeService, effectiveRequestDraft?.auth])

  // 拼接完整的 URL
  const fullCommand = useMemo(() => {
    if (!activeApi) return ''
    if (usesPartitionedEditor) {
      return openApiPathTemplate
    }
    if (isApi3) {
      return activeApi.command
    }
    if (activeApi.command?.startsWith('v4/')) return activeApi.command
    const svc = activeApi.service_name ? `${activeApi.service_name}/` : ''
    return `v4/${svc}${activeApi.command}`
  }, [activeApi, usesPartitionedEditor, isApi3, openApiPathTemplate])

  const fullUrl = useMemo(() => {
    if (!activeApi) return ''
    if (isAdhocTab) {
      return openApiUrlInfo?.fullUrl || adhocUrl.trim()
    }
    if (usesPartitionedEditor) {
      return openApiUrlInfo?.fullUrl || ''
    }
    if (isApi3) {
      // 腾讯云 API 3.0 POST 规范中，URL 路径统一为根路径 /，Action 通过 Header (X-TC-Action) 传递
      return `https://${endpointHost}/`
    }
    return `https://${endpointHost}/${fullCommand}`
  }, [activeApi, isAdhocTab, adhocUrl, usesPartitionedEditor, isApi3, openApiUrlInfo, endpointHost, fullCommand])

  // 生成标准的 cURL 调用命令
  const curlCommand = useMemo(() => {
    if (!activeApi) return ''
    let payloadObj: Record<string, any> = formData
    if (bodyMode === 'json') {
      try {
        const parsed = JSON.parse(jsonText)
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          payloadObj = parsed
        }
      } catch {}
    } else {
      payloadObj = sanitizePayloadTypes(formData, activeApi?.fields)
    }

    if (isAliyunAcs3 && effectiveRequestDraft) {
      return buildAliyunAcs3CurlFromDraft({
        baseUrl: openApiBaseUrl,
        pathTemplate: openApiPathTemplate,
        httpMethod,
        draft: effectiveRequestDraft,
        api: activeApi,
        service: activeService,
      })
    }

    if (isGenericHttp && draftForUrlAndCurl) {
      return buildOpenApiCurlFromDraft({
        baseUrl: openApiBaseUrl,
        pathTemplate: openApiPathTemplate,
        httpMethod,
        draft: draftForUrlAndCurl,
        api: activeApi,
        service: activeService,
      })
    }

    const currentPayload =
      bodyMode === 'json'
        ? jsonText
        : JSON.stringify(payloadObj, null, 2)

    if (isApi3) {
      const endpoint = activeServiceEnv?.base_url || activeService?.baseUrl || activeApi.endpoint || `${activeApi.service_name || activeApi.service_type || 'live'}.tencentcloudapi.com`
      const action = activeApi.action || activeApi.command
      const version = activeApi.version || ''
      const region = activeServiceEnv?.region || DEFAULT_TC_REGION
      const secId = 'YOUR_SECRET_ID'
      return `curl -X POST "https://${endpoint}" \\\n  -H "Content-Type: application/json; charset=utf-8" \\\n  -H "X-TC-Action: ${action}" \\\n  -H "X-TC-Version: ${version}" \\\n  -H "X-TC-Region: ${region}" \\\n  -H "X-TC-Timestamp: $(date +%s)" \\\n  -H "Authorization: TC3-HMAC-SHA256 Credential=${secId}/..." \\\n  -d '${currentPayload}'`
    }

    const sdkappid = activeServiceEnv?.auth_config?.sdkappid || DEFAULT_SDK_APP_ID
    const admin = activeServiceEnv?.auth_config?.admin_user || 'administrator'
    const queryUrl = `${fullUrl}?sdkappid=${sdkappid}&identifier=${admin}&usersig=USER_SIG_HERE&random=99999999&contenttype=json`
    return `curl -X POST "${queryUrl}" \\\n  -H "Content-Type: application/json;charset=utf-8" \\\n  -d '${currentPayload}'`
  }, [
    fullUrl,
    activeApi,
    isGenericHttp,
    isAliyunAcs3,
    isApi3,
    openApiBaseUrl,
    openApiPathTemplate,
    httpMethod,
    activeService,
    activeServiceEnv,
    effectiveRequestDraft,
    draftForUrlAndCurl,
    bodyMode,
    jsonText,
    formData,
  ])

  const [showPlainCurl, setShowPlainCurl] = useState<boolean>(false)

  const effectiveCurlCommand = useMemo(() => {
    return invokeResponse?.curl_command || curlCommand
  }, [invokeResponse?.curl_command, curlCommand])

  // 判断当前 cURL 命令是否包含已生成的真实有效签名或认证凭据
  const hasRealCredentials = useMemo(() => {
    return hasRealCurlCredentials(effectiveCurlCommand)
  }, [effectiveCurlCommand])

  // 脱敏后的 cURL 命令（用于屏幕默认安全展示与安全分享模板）
  const maskedCurlCommand = useMemo(() => {
    return maskCurlCredentials(effectiveCurlCommand)
  }, [effectiveCurlCommand])

  // 复制可执行的真实命令（含实时签名，用于终端脱机运行）
  const handleCopyExecutableCurl = async () => {
    const ok = await copyText(effectiveCurlCommand)
    if (!ok) {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
      return
    }
    setCopiedCurl(true)
    setTimeout(() => setCopiedCurl(false), 2000)

    if (hasRealCredentials) {
      showToast({
        type: 'warning',
        message: isImRest
          ? '⚠️ 已复制包含管理员实时有效签名（UserSig）的可执行命令，可直接在终端脱机运行。凭据具备最高权限，请妥善保管勿外泄！'
          : '⚠️ 已复制包含实时有效鉴权凭据的可执行命令，请妥善保管勿外泄！',
      })
    } else if (effectiveCurlCommand.includes('USER_SIG_HERE') || effectiveCurlCommand.includes('<redacted>')) {
      showToast({
        type: 'info',
        message: usesPartitionedEditor
          ? '已复制 cURL 命令（鉴权凭据已作安全脱敏保护，实际发包时由服务端 Vault 自动注入）。'
          : '已复制 cURL 模板。提示：点击「预览执行」或「发送」可自动注入实时签名。',
      })
    } else {
      showToast({
        type: 'success',
        message: '已复制 cURL 命令',
      })
    }
  }

  // 复制脱敏命令模板（用于分享、工单提交与归档）
  const handleCopyMaskedCurl = async () => {
    const ok = await copyText(maskedCurlCommand)
    if (!ok) {
      showToast({ type: 'error', message: '复制失败，请检查剪贴板权限后重试' })
      return
    }
    setCopiedCurl(true)
    setTimeout(() => setCopiedCurl(false), 2000)
    showToast({
      type: 'success',
      message: '已复制脱敏 cURL 模板（适合工单提交与公开分享）',
    })
  }

  const handleCopyCurl = handleCopyExecutableCurl

  const responseInfo = useMemo(() => {
    return classifyInvokeResponse(invokeResponse, apiProtocol)
  }, [invokeResponse, apiProtocol])

  const assertionSummary = useMemo(() => {
    return evaluateAssertions(activeAssertions, responseInfo, invokeResponse, currentVarMap)
  }, [activeAssertions, responseInfo, invokeResponse, currentVarMap])

  // 计算应答报文大小
  const responseSize = useMemo(() => {
    if (!invokeResponse) return '0 B'
    if (typeof responseInfo.responseSizeBytes === 'number') {
      const bytes = responseInfo.responseSizeBytes
      if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(2) + ' MB'
      if (bytes >= 1024) return (bytes / 1024).toFixed(1) + ' KB'
      return bytes + ' B'
    }
    try {
      const str = JSON.stringify(invokeResponse.response || invokeResponse)
      const bytes = new Blob([str]).size
      if (bytes > 1024) return (bytes / 1024).toFixed(1) + ' KB'
      return bytes + ' B'
    } catch {
      return '0 B'
    }
  }, [invokeResponse, responseInfo.responseSizeBytes])

  // 根据当前 API 服务协议类型（OpenAPI / 阿里云 ACS3 / 腾讯云 API 3.0 / 即时通信 IM REST）动态生成请求头表 (Headers)
  const effectiveHeaders = useMemo(() => {
    const hasBody = Boolean(
      effectiveRequestDraft &&
        effectiveRequestDraft.bodyMode !== 'none' &&
        !['GET', 'HEAD', 'OPTIONS'].includes(httpMethod)
    )
    if (isAliyunAcs3) {
      return buildAliyunAcs3Headers(activeApi, activeService, hasBody)
    }
    if (isGenericHttp) {
      return buildOpenApiAuthHeaders(activeService, hasBody)
    }

    if (isApi3 && activeApi) {
      const endpoint = activeServiceEnv?.base_url || activeService?.baseUrl || activeApi.endpoint || `${activeApi.service_name || activeApi.service_type || 'live'}.tencentcloudapi.com`
      const action = activeApi.action || activeApi.command
      const version = activeApi.version || ''
      const region = activeServiceEnv?.region || DEFAULT_TC_REGION
      const secId = activeServiceEnv?.has_credentials
        ? '已配置加密凭据 (Vault)'
        : '未配置 (请在系统配置中填写)'

      return [
        {
          key: 'Content-Type',
          value: 'application/json; charset=utf-8',
          desc: '报文编码类型 (必选)。API 3.0 POST 统一采用 UTF-8 编码的 JSON 格式',
          required: true,
        },
        {
          key: 'Host',
          value: endpoint,
          desc: '目标服务器域名 (必选)。API 3.0 服务接入点',
          required: true,
        },
        {
          key: 'X-TC-Action',
          value: action,
          desc: `操作的接口名称 (必选)。例如 ${action}`,
          required: true,
        },
        {
          key: 'X-TC-Version',
          value: version,
          desc: `操作的 API 版本 (必选)。本产品当前固定为 ${version}`,
          required: true,
        },
        {
          key: 'X-TC-Timestamp',
          value: '$(date +%s) (当前 UNIX 秒级时间戳)',
          desc: '当前 UNIX 时间戳 (必选)。记录发起 API 请求的时间，与服务器时间差不能超过5分钟',
          required: true,
        },
        {
          key: 'X-TC-Region',
          value: region,
          desc: '地域参数 (根据接口要求传递)。用来标识希望操作哪个地域的数据',
          required: false,
        },
        {
          key: 'Authorization',
          value: `TC3-HMAC-SHA256 Credential=${secId}/..., SignedHeaders=content-type;host;x-tc-action, Signature=...`,
          desc: 'HTTP 标准身份认证头部 (必选)。由 TC3-HMAC-SHA256 签名算法根据密钥、时间戳与报文哈希自动计算',
          required: true,
        },
        {
          key: 'X-TC-Language',
          value: 'zh-CN',
          desc: '指定接口返回语言 (可选)。取值：zh-CN (中文) 或 en-US (英文)',
          required: false,
        },
      ]
    }

    // 默认即时通信 IM 服务端通信标准协议请求头
    return [
      {
        key: 'Content-Type',
        value: 'application/json;charset=utf-8',
        desc: '腾讯云 IM 要求必须为 UTF-8 编码的 JSON 报文',
        required: true,
      },
      {
        key: 'Accept',
        value: 'application/json',
        desc: '期望返回 JSON 格式结果',
        required: true,
      },
    ]
  }, [isGenericHttp, isAliyunAcs3, isApi3, activeApi, activeService, activeServiceEnv, effectiveRequestDraft?.bodyMode, httpMethod])

  // 根据当前 API 服务协议类型动态生成 URL Query 参数表 (Params)
  const effectiveQueryParams = useMemo(() => {
    if (usesPartitionedEditor || (isApi3 && activeApi)) {
      // OpenAPI / 阿里云 ACS3 使用独立可编辑 Path/Query 表单；腾讯云 API 3.0 无 URL Query 参数
      return []
    }

    // 默认即时通信 IM 官方 5 大标准 URL Query 入参
    return [
      {
        key: 'sdkappid',
        value: String(activeServiceEnv?.auth_config?.sdkappid || DEFAULT_SDK_APP_ID),
        desc: '腾讯云 IM 应用 SDKAppID',
        required: true,
      },
      {
        key: 'identifier',
        value: String(activeServiceEnv?.auth_config?.admin_user || 'administrator'),
        desc: 'App 管理员用户账号',
        required: true,
      },
      {
        key: 'usersig',
        value: 'eJx1j... (系统自动根据密钥实时计算并附带)',
        desc: '管理员安全鉴权签名',
        required: true,
      },
      {
        key: 'random',
        value: '99999999 (32位无符号整数，实时随机生成)',
        desc: '请求随机数，用于防重放机制',
        required: true,
      },
      {
        key: 'contenttype',
        value: 'json',
        desc: '固定报文类型 (json)',
        required: true,
      },
    ]
  }, [usesPartitionedEditor, isApi3, activeApi, activeServiceEnv])

  const openApiParamsCount = useMemo(() => {
    if (!usesPartitionedEditor || !effectiveRequestDraft) return 0
    const pathCount = Object.keys(effectiveRequestDraft.pathParams || {}).length
    const queryCount = (effectiveRequestDraft.queryParams || []).filter(
      (r) => r.enabled && r.key.trim() !== ''
    ).length
    return pathCount + queryCount + (openApiAuthQueryParam ? 1 : 0)
  }, [usesPartitionedEditor, effectiveRequestDraft, openApiAuthQueryParam])

  const openApiHeadersCount = useMemo(() => {
    if (!usesPartitionedEditor || !effectiveRequestDraft) return 0
    const customCount = (effectiveRequestDraft.headers || []).filter(
      (r) => r.enabled && r.key.trim() !== ''
    ).length
    return effectiveHeaders.length + customCount
  }, [usesPartitionedEditor, effectiveHeaders, effectiveRequestDraft])

  const openApiCookiesCount = useMemo(() => {
    if (!usesPartitionedEditor || !effectiveRequestDraft) return 0
    return (effectiveRequestDraft.cookies || []).filter((r) => r.enabled && r.key.trim() !== '').length
  }, [usesPartitionedEditor, effectiveRequestDraft])

  const bodyFormFields = effectiveFields

  if (tabs.length === 0 || !activeApi || !currentTab) {
    const currentServiceApisCount = apis.filter((a) => (a.service_type || 'im') === activeServiceId).length
    const isInitialServiceLoading = Boolean(
      loadingServiceApis[activeServiceId] || (!attemptedServices[activeServiceId] && currentServiceApisCount === 0)
    )
    if (isInitialServiceLoading) {
      return (
        <div className="flex h-full w-full flex-col items-center justify-center bg-slate-50/70 dark:bg-slate-950/70 p-8 text-center text-slate-500 dark:text-slate-400 select-none">
          <Loader2 className="h-7 w-7 text-blue-500 animate-spin mb-3" />
          <p className="text-xs font-medium">正在加载接口工作台...</p>
        </div>
      )
    }
    const recentApis = getRecentApis().slice(0, 6)
    const frequentApis = getFrequentApis().slice(0, 6)

    return (
      <div className="flex h-full w-full flex-col items-center justify-center bg-slate-50/70 dark:bg-slate-950/70 p-8 text-center text-slate-500 dark:text-slate-400 select-none overflow-y-auto">
        <div className="max-w-xl flex flex-col items-center space-y-5">
          <div className="flex h-16 w-16 items-center justify-center rounded-2xl bg-orange-100/70 dark:bg-orange-950/40 border border-orange-200/80 dark:border-orange-900/40 text-orange-600 dark:text-orange-400 shadow-2xs">
            <Terminal className="h-8 w-8" />
          </div>
          <div className="space-y-1.5">
            <h3 className="text-base font-bold text-slate-800 dark:text-slate-200">暂无打开的接口标签页</h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 leading-relaxed max-w-md">
              支持类似 Postman / Apifox 的多标签页隔离调试。请从左侧接口导航树中点击任意接口以打开多标签调试，或新建临时自由 HTTP 请求。
            </p>
          </div>

          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => openAdhocTab()}
            className="h-8 gap-1.5 text-xs bg-white dark:bg-slate-800 border-blue-200 dark:border-blue-800 text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer"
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
                    className="h-8 text-xs bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200 hover:text-blue-600 dark:hover:text-blue-400 hover:border-blue-300 dark:hover:border-blue-600 border-slate-200 dark:border-slate-700 shadow-2xs gap-1.5"
                  >
                    <span className="text-[10px] px-1 py-0.5 rounded bg-blue-50 dark:bg-blue-950/50 text-blue-600 dark:text-blue-400 font-mono">
                      {api.subcategory || api.category}
                    </span>
                    <span>{getCleanApiName(api.name, api.command, api.action)}</span>
                  </Button>
                ))}
              </div>
            </div>
          )}

          <div className="w-full flex flex-col items-center gap-2 pt-1">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-600 dark:text-slate-300">
              <Sparkles className="h-3.5 w-3.5 text-orange-500" />
              <span>常用高频接口推荐</span>
            </div>
            <div className="flex flex-wrap items-center justify-center gap-2">
              {frequentApis.map((api) => (
                <Button
                  key={`freq-${api.api_id}`}
                  variant="outline"
                  size="sm"
                  onClick={() => openTab(api)}
                  className="h-8 text-xs bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200 hover:text-orange-600 dark:hover:text-orange-400 hover:border-orange-300 dark:hover:border-orange-600 border-slate-200 dark:border-slate-700 shadow-2xs gap-1.5"
                >
                  <Plus className="h-3 w-3 text-orange-500" />
                  <span>{getCleanApiName(api.name, api.command, api.action)}</span>
                </Button>
              ))}
            </div>
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="flex h-full w-full flex-col bg-white dark:bg-slate-900 overflow-hidden">
      {/* 0. Postman / Apifox 风格多标签栏 (Tabs Bar: 无滚动条、带新增与下拉搜索列表) */}
      <div className="relative flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/90 dark:bg-slate-950/80 px-2 pt-1.5 select-none shrink-0 gap-1">
        {/* Tabs List (自适应压缩宽度、无滚动条、激活项自动平滑聚焦) */}
        <div
          ref={tabsContainerRef}
          className="flex items-center gap-1 overflow-x-auto min-w-0 flex-1 [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden scroll-smooth"
        >
          {tabs.map((tab) => {
            const isActive = tab.id === activeTabId
            const tabMethod = tab.isAdhoc ? (tab.adhocMethod || 'GET').toUpperCase() : getApiHttpMethod(tab.api)
            const cleanTabName = tab.isAdhoc
              ? (() => {
                  const raw = (tab.adhocUrl || '').trim()
                  if (!raw) return '临时请求'
                  const m = raw.match(/^(?:https?:\/\/)?([^/?#]+)(\/[^?#]*)?/i)
                  if (m && m[2] && m[2] !== '/') return m[2]
                  return m?.[1] || raw
                })()
              : getCleanApiName(tab.api.name, tab.api.command, tab.api.action)
            return (
              <div
                key={tab.id}
                ref={isActive ? activeTabRef : null}
                onClick={() => setActiveTabId(tab.id)}
                onContextMenu={(e) => handleTabContextMenu(e, tab)}
                title={tab.isAdhoc ? `临时请求: ${tab.adhocUrl || '(未填写 URL)'}` : `${cleanTabName} (${tab.api.command})`}
                className={`group relative flex items-center gap-1.5 h-8 px-2 rounded-t-lg text-xs transition-all cursor-pointer border-t-2 flex-1 shrink ${
                  isActive
                    ? 'min-w-[136px] max-w-[200px] bg-white dark:bg-slate-900 border-t-blue-500 text-slate-900 dark:text-slate-100 font-semibold shadow-2xs z-10'
                    : 'min-w-[118px] max-w-[180px] bg-slate-200/40 dark:bg-slate-900/40 hover:bg-slate-200/80 dark:hover:bg-slate-800/80 border-t-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <span
                  className={`font-mono text-[9px] font-semibold px-1 py-0.2 rounded shrink-0 transition-colors border ${getMethodBadgeClasses(
                    tabMethod,
                    isActive ? 'active' : 'compact'
                  )}`}
                >
                  {tabMethod}
                </span>

                <span className="truncate flex-1 text-[11px] min-w-0" title={cleanTabName}>
                  {cleanTabName}
                </span>

                {tab.isModified && (
                  <span
                    title="草稿参数已变更"
                    className="h-1.5 w-1.5 rounded-full bg-amber-500 shrink-0"
                  />
                )}

                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    closeTab(tab.id)
                  }}
                  title="关闭标签页"
                  className={`rounded-full p-0.5 text-slate-400 dark:text-slate-500 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/80 dark:hover:bg-slate-750 transition-all cursor-pointer shrink-0 ml-auto ${
                    isActive ? 'block opacity-70 hover:opacity-100' : 'hidden group-hover:block'
                  }`}
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
            )
          })}

          {/* 新增标签按钮 (+) */}
          <button
            type="button"
            onClick={() => {
              setShowTabDropdown(true)
              setTimeout(() => searchInputRef.current?.focus(), 50)
            }}
            title="新建标签页 / 快捷打开接口"
            className="flex items-center justify-center h-7 w-7 rounded-md text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/80 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0 ml-0.5 active:scale-95"
          >
            <Plus className="h-4 w-4" />
          </button>

          {/* 新建临时自由 HTTP 请求 Tab */}
          <button
            type="button"
            onClick={() => openAdhocTab()}
            title="打开临时自由 HTTP 请求（无需提前注册服务）"
            className="flex items-center gap-1 h-7 px-2 rounded-md text-[11px] font-semibold text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-200/80 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0 whitespace-nowrap active:scale-95"
          >
            <Plus className="h-3 w-3" />
            <span>临时请求</span>
          </button>
        </div>

        {/* Tab 下拉展开按钮 (弹出可搜索的标签与全部接口列表) */}
        <div className="relative flex items-center shrink-0 pl-1 pb-1">
          <button
            type="button"
            onClick={() => {
              setShowTabDropdown(!showTabDropdown)
              if (!showTabDropdown) {
                void useApiStore.getState().ensureAllApisLoaded()
                setTimeout(() => searchInputRef.current?.focus(), 50)
              }
            }}
            title="已打开标签列表与全局搜索"
            className={`flex items-center gap-1.5 h-7 px-2 rounded-lg border transition-all cursor-pointer text-xs font-semibold ${
              showTabDropdown
                ? 'bg-white dark:bg-slate-800 text-blue-600 dark:text-blue-400 border-blue-300 dark:border-blue-500 shadow-2xs'
                : 'bg-white/80 dark:bg-slate-850 border-slate-200 dark:border-slate-750 text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white hover:bg-white dark:hover:bg-slate-800 hover:border-slate-300 dark:hover:border-slate-600'
            }`}
          >
            <span className="font-mono text-[11px] font-bold text-slate-500 dark:text-slate-400">{tabs.length}</span>
            <ChevronDown
              className={`h-3.5 w-3.5 transition-transform duration-150 ${
                showTabDropdown ? 'rotate-180 text-blue-600 dark:text-blue-400' : 'text-slate-400 dark:text-slate-500'
              }`}
            />
          </button>

          {/* 下拉弹出可搜索的标签列表与全部接口 (Apifox / Postman 风格) */}
          <AnimatePresence>
            {showTabDropdown && (
              <motion.div
                ref={dropdownRef}
                initial={{ opacity: 0, y: -4, scale: 0.98 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={{ opacity: 0, y: -4, scale: 0.98 }}
                transition={{ duration: 0.12 }}
                className="absolute top-9 right-0 z-50 w-80 max-w-[calc(100vw-24px)] max-h-[460px] flex flex-col rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-xl shadow-slate-900/10 dark:shadow-slate-950/60 overflow-hidden"
              >
                {/* 搜索框 */}
                <div className="p-2 border-b border-slate-100 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60 flex items-center gap-1.5">
                  <Search className="h-3.5 w-3.5 text-slate-400 shrink-0 ml-1" />
                  <input
                    ref={searchInputRef}
                    value={tabSearchQuery}
                    onChange={(e) => setTabSearchQuery(e.target.value)}
                    placeholder={`搜索标签页或全量 ${apis.length || '所有'} 个接口...`}
                    className="w-full bg-transparent text-xs text-slate-800 dark:text-slate-200 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none"
                  />
                  {tabSearchQuery && (
                    <button
                      onClick={() => setTabSearchQuery('')}
                      className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 p-0.5 cursor-pointer"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  )}
                </div>

                {/* 列表内容区 */}
                <div className="flex-1 overflow-y-auto p-1.5 space-y-2.5 [scrollbar-width:none]">
                  {/* 已打开的标签页列表 */}
                  <div>
                    <div className="flex items-center justify-between px-2 py-1 text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase tracking-wider">
                      <span>已打开标签页</span>
                      <span className="font-mono">{filteredOpenTabs.length}</span>
                    </div>
                    {filteredOpenTabs.length === 0 ? (
                      <div className="text-center py-2 text-[11px] text-slate-400 dark:text-slate-500">
                        无匹配的已打开标签
                      </div>
                    ) : (
                      <div className="space-y-0.5">
                        {filteredOpenTabs.map((t) => {
                          const isActive = t.id === activeTabId
                          return (
                            <div
                              key={t.id}
                              onClick={() => {
                                setActiveTabId(t.id)
                                setShowTabDropdown(false)
                              }}
                              className={`group flex items-center justify-between px-2.5 py-1.5 rounded-lg text-xs cursor-pointer transition-colors ${
                                isActive
                                  ? 'bg-blue-50/80 dark:bg-blue-950/40 text-blue-900 dark:text-blue-200 font-semibold border-l-2 border-l-blue-500'
                                  : 'text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                              }`}
                            >
                              <div className="flex items-center gap-1.5 min-w-0 flex-1">
                                <span
                                  className={`font-mono text-[9px] font-semibold border px-1 py-0.2 rounded shrink-0 ${getMethodBadgeClasses(
                                    getApiHttpMethod(t.api),
                                    'compact'
                                  )}`}
                                >
                                  {getApiHttpMethod(t.api)}
                                </span>
                                <span className="truncate text-xs">{getCleanApiName(t.api.name, t.api.command, t.api.action)}</span>
                                {t.isModified && (
                                  <span className="h-1.5 w-1.5 rounded-full bg-amber-500 shrink-0" title="已修改" />
                                )}
                              </div>
                              <div className="flex items-center gap-1 shrink-0 ml-1">
                                {isActive && (
                                  <span className="text-[10px] text-blue-600 dark:text-blue-400 bg-blue-100/60 dark:bg-blue-950/50 px-1.5 py-0.2 rounded font-mono">
                                    当前
                                  </span>
                                )}
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation()
                                    closeTab(t.id)
                                  }}
                                  title="关闭标签页"
                                  className="p-1 text-slate-400 hover:text-rose-600 rounded-md hover:bg-slate-200/60 dark:hover:bg-slate-700 opacity-60 group-hover:opacity-100 transition-opacity cursor-pointer"
                                >
                                  <X className="h-3 w-3" />
                                </button>
                              </div>
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </div>

                  {/* 其它接口快捷打开 */}
                  {availableApis.length > 0 && (
                    <div className="border-t border-slate-100 dark:border-slate-800 pt-1.5">
                      <div className="flex items-center justify-between px-2 py-1 text-[10px] font-bold text-slate-400 dark:text-slate-500 uppercase tracking-wider">
                        <span>{tabSearchQuery ? '搜索结果接口' : '快捷打开其它接口'}</span>
                        <span className="font-mono">{availableApis.length}</span>
                      </div>
                      <div className="space-y-0.5 max-h-48 overflow-y-auto [scrollbar-width:none]">
                        {availableApis.slice(0, 30).map((api) => (
                          <div
                            key={api.api_id}
                            onClick={() => {
                              openTab(api)
                              setShowTabDropdown(false)
                            }}
                            className="flex items-center justify-between px-2.5 py-1.5 rounded-lg text-xs cursor-pointer text-slate-700 dark:text-slate-300 hover:bg-blue-50/80 dark:hover:bg-blue-950/40 hover:text-blue-900 dark:hover:text-blue-200 transition-colors group"
                          >
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5">
                                <span className="font-mono text-[9px] font-semibold text-slate-400 dark:text-slate-500 group-hover:text-blue-600 dark:group-hover:text-blue-400">
                                  [{api.category}]
                                </span>
                                <span className="truncate text-xs font-medium">{getCleanApiName(api.name, api.command, api.action)}</span>
                              </div>
                              <p className="font-mono text-[10px] text-slate-400 dark:text-slate-500 truncate pl-0.5">
                                {api.command}
                              </p>
                            </div>
                            <Plus className="h-3.5 w-3.5 text-slate-300 dark:text-slate-600 group-hover:text-blue-600 dark:group-hover:text-blue-400 shrink-0 ml-1.5" />
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
      </div>

      {/* 1. Apifox / Postman 经典顶部标题与操作栏 */}
      <div className="flex flex-col border-b border-slate-200/90 dark:border-slate-800 bg-white dark:bg-slate-900 px-3 sm:px-5 pt-3 pb-2.5 shadow-2xs gap-2 sm:gap-2.5">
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
              let parts = (activeApi.path && activeApi.path.length > 0)
                ? [...activeApi.path]
                : [activeApi.category, activeApi.subcategory].filter(Boolean) as string[]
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
                onClick={async () => {
                  const ok = await copyText(String(activeApi.doc_id))
                  showToast({
                    type: ok ? 'success' : 'error',
                    message: ok ? `已复制文档 ID: ${activeApi.doc_id}` : '复制失败，请检查剪贴板权限后重试',
                  })
                }}
                className="font-mono text-[10px] text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700 px-1.5 py-0.5 rounded border border-slate-200/70 dark:border-slate-750 cursor-pointer flex items-center gap-1 transition-colors shrink-0"
                title="点击复制文档 ID"
              >
                <span>#{activeApi.doc_id}</span>
                <Copy className="h-2.5 w-2.5 opacity-60" />
              </button>
            )}
          </div>

          <div className="flex items-center gap-1.5 shrink-0 overflow-x-auto">
            {/* 调试用例保存 / 切换 */}
            <PresetsPopover
              serviceId={isAdhocTab ? '__adhoc__' : activeApi.service_type || activeServiceId}
              apiId={isAdhocTab ? 'quick_http' : activeApi.api_id}
              getCurrentSnapshot={getCurrentPresetSnapshot}
              onApplyPreset={handleApplyPreset}
              onNotify={(type, message) => showToast({ type, message })}
            />

            {/* 业务变量管理 */}
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setVarPrefill(null)
                setIsVarsModalOpen(true)
              }}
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

            {/* cURL 反向导入 */}
            {usesPartitionedEditor && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => setIsImportCurlOpen(true)}
                className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800 shrink-0 cursor-pointer"
                title="粘贴 cURL 命令自动回填当前调试参数"
              >
                <Terminal className="h-3 w-3" />
                <span>导入 cURL</span>
              </Button>
            )}

            {/* 多语言代码生成（cURL / Python / JS / Go / Java） */}
            <Button
              variant="outline"
              size="sm"
              onClick={() => setIsCodegenOpen(true)}
              className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 border-slate-200 dark:border-slate-750 hover:border-blue-300 dark:hover:border-blue-600 bg-white dark:bg-slate-800 shrink-0 cursor-pointer"
              title="生成 cURL / Python / JavaScript / Go / Java 调用代码"
            >
              <Code className="h-3 w-3" />
              <span>生成代码</span>
            </Button>

            {/* 以此接口建批量调用 */}
            {!isAdhocTab && (
              <Button
                variant="outline"
                size="sm"
                onClick={handleSetBatch}
                className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 border-slate-200 dark:border-slate-750 hover:border-blue-300 dark:hover:border-blue-600 bg-white dark:bg-slate-800 shrink-0"
                title="将此接口设为批量任务中心目标"
              >
                <Layers className="h-3 w-3" />
                <span>批量调用</span>
              </Button>
            )}

            {/* 官方文档跳转 */}
            {!isAdhocTab && activeApi.doc_url && (
              <a
                href={activeApi.doc_url}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 h-7 px-2.5 rounded-lg border border-slate-200 dark:border-slate-750 text-[11px] font-semibold text-slate-600 dark:text-slate-300 hover:text-blue-600 dark:hover:text-blue-400 hover:border-blue-300 dark:hover:border-blue-600 bg-white dark:bg-slate-800 shadow-2xs transition-colors shrink-0"
                title="在新标签页中打开接口文档"
              >
                <span>文档</span>
                <ExternalLink className="h-3 w-3" />
              </a>
            )}
          </div>
        </div>

        {/* 2. 标志性 Postman / Apifox 请求地址栏 (URL Bar) + 预览模式开关 */}
        <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
          {/* 统一地址输入控件 */}
          <div className="flex-1 flex items-center rounded-xl border border-slate-300/90 dark:border-slate-750 bg-white dark:bg-slate-925 shadow-2xs hover:border-slate-400 dark:hover:border-slate-600 focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/15 transition-all overflow-hidden min-w-0">
            {/* HTTP Method Pill / Selector */}
            {isAdhocTab ? (
              <select
                aria-label="HTTP 方法"
                value={adhocMethod}
                onChange={(e) => {
                  const nextMethod = e.target.value.toUpperCase()
                  if (currentTab) {
                    updateTab(currentTab.id, {
                      adhocMethod: nextMethod,
                      isModified: true,
                      api: { ...currentTab.api, http_method: nextMethod },
                    })
                  }
                }}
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

            {/* URL Endpoint Display / Editable Input */}
            <div className="flex-1 flex items-center px-2.5 sm:px-3 py-1.5 font-mono text-xs text-slate-800 dark:text-slate-200 truncate min-w-0 gap-0.5">
              {isAdhocTab ? (
                <input
                  type="text"
                  aria-label="临时请求 URL"
                  value={adhocUrl}
                  onChange={(e) => {
                    if (currentTab) {
                      updateTab(currentTab.id, { adhocUrl: e.target.value, isModified: true })
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      void handleSend()
                    }
                  }}
                  placeholder="输入完整 URL，如 https://httpbin.org/get 或 {{base_url}}/v1/users"
                  className="w-full bg-transparent font-mono text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none"
                />
              ) : usesPartitionedEditor ? (
                <>
                  {openApiUrlInfo?.baseUrl ? (
                    <span className="font-semibold text-slate-700 dark:text-slate-300 truncate max-w-[45%]">
                      {openApiUrlInfo.baseUrl}
                    </span>
                  ) : (
                    <span className="text-amber-600 dark:text-amber-400 text-[11px]">
                      (未配置环境 Base URL)
                    </span>
                  )}
                  <span className="text-blue-600 dark:text-blue-400 font-semibold truncate">
                    {openApiUrlInfo?.resolvedPath || openApiPathTemplate}
                  </span>
                  {openApiUrlInfo?.queryString && (
                    <span className="text-slate-400 dark:text-slate-500 truncate">
                      ?{openApiUrlInfo.queryString}
                    </span>
                  )}
                  {isAliyunAcs3 && (
                    <span className="inline-flex items-center gap-1 ml-2 font-mono text-[10px] px-1.5 py-0.5 rounded bg-orange-50 dark:bg-orange-950/40 text-orange-700 dark:text-orange-300 border border-orange-200 dark:border-orange-800/60 font-semibold shrink-0">
                      <span>ACS3</span>
                      <span className="font-bold">{activeApi?.action || activeApi?.command}</span>
                    </span>
                  )}
                  {openApiUrlInfo && openApiUrlInfo.missingPathParams.length > 0 && (
                    <button
                      type="button"
                      onClick={() => handleSetRequestTab('params')}
                      className="ml-2 inline-flex items-center px-1.5 py-0.2 rounded text-[10px] font-sans font-semibold bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800 shrink-0 cursor-pointer hover:bg-amber-100 dark:hover:bg-amber-900/50"
                      title="点击前往 Params 标签填写必填 Path 参数"
                    >
                      待填 Path: {openApiUrlInfo.missingPathParams.join(', ')}
                    </button>
                  )}
                </>
              ) : (
                <>
                  <span className="text-slate-400 dark:text-slate-500 select-none">https://</span>
                  <span className="font-semibold text-slate-700 dark:text-slate-300 truncate">{endpointHost}</span>
                  <span className="text-slate-400 dark:text-slate-500 select-none">/</span>
                  {!isApi3 && (
                    <span className="text-blue-600 dark:text-blue-400 font-semibold truncate">{fullCommand}</span>
                  )}
                  {isApi3 && (
                    <span className="inline-flex items-center gap-1.5 ml-2 font-mono text-[10px] px-2 py-0.5 rounded bg-emerald-50 dark:bg-emerald-950/40 text-emerald-700 dark:text-emerald-400 border border-emerald-200 dark:border-emerald-800/60 font-semibold shrink-0">
                      <span className="opacity-75">Action:</span>
                      <span className="font-bold">{activeApi?.action || activeApi?.command}</span>
                    </span>
                  )}
                </>
              )}
            </div>

            {(isGenericHttp || isAliyunAcs3) && activeOpenApiEnv && (
              <span
                className="hidden md:inline-flex items-center gap-1 mr-1.5 px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-[10px] font-mono text-slate-600 dark:text-slate-300 border border-slate-200/80 dark:border-slate-700 shrink-0"
                title={`当前环境: ${activeOpenApiEnv.name} (${activeOpenApiEnv.base_url})`}
              >
                {activeOpenApiEnv.tag && (
                  <span className="font-bold text-blue-600 dark:text-blue-400">{activeOpenApiEnv.tag}</span>
                )}
                <span className="truncate max-w-[90px]">{activeOpenApiEnv.name}</span>
              </span>
            )}

            {/* 快速复制接口完整 URL */}
            <button
              type="button"
              onClick={async () => {
                const ok = await copyText(fullUrl)
                showToast({
                  type: ok ? 'success' : 'error',
                  message: ok ? `已复制接口 URL: ${fullUrl}` : '复制失败，请检查剪贴板权限后重试',
                })
              }}
              className="mr-1.5 p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer shrink-0"
              title="复制接口完整 URL"
            >
              <Copy className="h-3.5 w-3.5" />
            </button>

            {/* Header/Params Indicator Pill */}
            <button
              onClick={() => handleSetRequestTab(isApi3 ? 'headers' : 'params')}
              className="mr-2 hidden sm:flex items-center gap-1 px-2 py-0.5 rounded-md bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-750 text-slate-600 dark:text-slate-300 font-mono text-[11px] border border-slate-200/60 dark:border-slate-750 transition-colors cursor-pointer shrink-0"
              title={
                usesPartitionedEditor
                  ? '查看与配置 Path / Query 参数'
                  : isApi3
                  ? '查看与配置 API 3.0 标准 Headers'
                  : '查看与配置 Query 参数'
              }
            >
              {isApi3 ? (
                <>
                  <span className="text-emerald-600 dark:text-emerald-400 font-bold">H</span>
                  <span>{effectiveHeaders.length} headers</span>
                </>
              ) : usesPartitionedEditor ? (
                <>
                  <span className="text-blue-600 dark:text-blue-400 font-bold">?</span>
                  <span>{openApiParamsCount} params</span>
                </>
              ) : (
                <>
                  <span className="text-blue-600 dark:text-blue-400 font-bold">?</span>
                  <span>{effectiveQueryParams.length} params</span>
                </>
              )}
            </button>
          </div>

          <div className="flex items-center gap-2 justify-end shrink-0">
            {/* 单次超时选择器 */}
            <select
              value={timeoutSec}
              onChange={(e) => setTimeoutSec(Number(e.target.value) || 30)}
              aria-label="请求超时时间"
              title="单次请求超时时间（秒）"
              className="hidden sm:block h-9 px-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-850 text-[11px] font-mono text-slate-600 dark:text-slate-300 cursor-pointer shrink-0"
            >
              <option value={10}>10s</option>
              <option value={30}>30s</option>
              <option value={60}>60s</option>
              <option value={120}>120s</option>
            </select>

            {/* 开启 / 关闭预览模式切换开关 (Dry Run Toggle) */}
            <button
              type="button"
              onClick={togglePreviewMode}
              className={`flex-1 sm:flex-initial flex items-center justify-center gap-1.5 h-9 px-3 rounded-xl border text-xs font-semibold transition-all cursor-pointer select-none active:scale-95 shrink-0 ${
                isPreviewMode
                  ? 'bg-violet-50 dark:bg-violet-950/50 text-violet-700 dark:text-violet-300 border-violet-300 dark:border-violet-700 ring-2 ring-violet-500/20 shadow-2xs'
                  : 'bg-slate-50 dark:bg-slate-850 hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700'
              }`}
              title={
                isPreviewMode
                  ? '【预览模式已开启】执行时不发真实网络请求，点击切换为线上真实发包'
                  : '【真实请求模式】点击开启预览模式（仅校验并生成报文，不发网络请求）'
              }
            >
              {isPreviewMode ? (
                <Eye className="h-3.5 w-3.5 text-violet-600 dark:text-violet-400 animate-pulse shrink-0" />
              ) : (
                <EyeOff className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500 shrink-0" />
              )}
              <span className="whitespace-nowrap">{isPreviewMode ? '预览模式 (开启)' : '预览模式'}</span>
              <span
                className={`h-2 w-2 rounded-full transition-colors shrink-0 ${
                  isPreviewMode ? 'bg-violet-600 shadow-xs shadow-violet-500' : 'bg-slate-300 dark:bg-slate-600'
                }`}
              />
            </button>

            {/* 请求中支持一键取消 (AbortController)；否则显示发送 / 预览执行 */}
            {isInvoking ? (
              <Button
                size="sm"
                onClick={() => cancelSingleApi(currentTab?.id)}
                className="flex-1 sm:flex-initial h-9 px-4 sm:px-5 rounded-xl font-bold text-xs gap-1.5 cursor-pointer bg-slate-800 hover:bg-slate-700 dark:bg-slate-200 dark:hover:bg-slate-300 text-white dark:text-slate-900 shrink-0"
                title="立即中止当前进行中的请求"
              >
                <X className="h-3.5 w-3.5 shrink-0" />
                <span className="whitespace-nowrap">取消请求</span>
              </Button>
            ) : (
              <Button
                size="sm"
                onClick={handleSend}
                disabled={
                  usesPartitionedEditor
                    ? Boolean(effectiveRequestDraft?.bodyMode === 'json' && effectiveRequestDraft?.bodyJsonError)
                    : requestTab === 'body' && bodyMode === 'json' && !!jsonError
                }
                className={`flex-1 sm:flex-initial h-9 px-4 sm:px-5 rounded-xl font-bold text-xs gap-1.5 cursor-pointer active:scale-95 transition-all text-white shrink-0 ${
                  isPreviewMode
                    ? 'bg-violet-600 hover:bg-violet-700 active:bg-violet-800 shadow-xs shadow-violet-500/20'
                    : 'bg-orange-500 hover:bg-orange-600 active:bg-orange-700 shadow-xs shadow-orange-500/20'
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
                <span className="whitespace-nowrap">
                  {isPreviewMode ? '预览执行' : '发送'}
                </span>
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

        {/* 预览模式生效中的安全提示横条 */}
        {isPreviewMode && (
          <div className="flex items-center justify-between rounded-lg bg-violet-50/90 dark:bg-violet-950/60 border border-violet-200/90 dark:border-violet-800/80 px-3 py-1.5 text-xs text-violet-800 dark:text-violet-200">
            <div className="flex items-center gap-2">
              <span className="flex h-2 w-2 relative">
                <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-violet-400 opacity-75"></span>
                <span className="relative inline-flex rounded-full h-2 w-2 bg-violet-600"></span>
              </span>
              <span>
                <strong>预览模式已开启</strong>：点击「预览执行」将仅在本地校验入参并构建请求报文，<strong>绝对不发网络请求</strong>，可安全演练。
              </span>
            </div>
            <button
              onClick={() => setPreviewMode(false)}
              className="text-[11px] text-violet-600 dark:text-violet-400 hover:text-violet-900 dark:hover:text-violet-100 underline font-semibold ml-2 cursor-pointer"
            >
              关闭预览模式
            </button>
          </div>
        )}
      </div>

      {/* 3. Resizable 上下双窗格（上为请求编辑器，下为响应检查器） */}
      <div className="flex-1 overflow-hidden relative flex flex-col">
        <Group groupRef={workbenchGroupRef} orientation="vertical" className="flex-1 min-h-0">
          {/* 上窗格：Request Editor */}
          <Panel id="request-panel" defaultSize={52} minSize={20}>
            <div className="flex h-full flex-col bg-white dark:bg-slate-900 overflow-hidden">
              {/* Request Tabs Header */}
              <div className="flex flex-wrap items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/50 px-2 sm:px-4 gap-y-1">
                <div className="flex items-center gap-1 -mb-px overflow-x-auto scrollbar-none py-0.5">
                  <button
                    onClick={() => handleSetRequestTab('params')}
                    className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                      requestTab === 'params'
                        ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                        : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                    }`}
                  >
                    <span>Params</span>
                    <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500 bg-slate-200/60 dark:bg-slate-800 px-1 rounded-full">
                      {usesPartitionedEditor ? openApiParamsCount : effectiveQueryParams.length}
                    </span>
                  </button>

                  <button
                    onClick={() => handleSetRequestTab('body')}
                    className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                      requestTab === 'body'
                        ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                        : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                    }`}
                  >
                    <span>Body</span>
                    <span
                      className={`font-mono text-[10px] px-1 rounded font-semibold ${
                        usesPartitionedEditor && effectiveRequestDraft?.bodyMode === 'none'
                          ? 'text-slate-500 dark:text-slate-400 bg-slate-200/70 dark:bg-slate-800'
                          : 'text-emerald-600 dark:text-emerald-400 bg-emerald-50 dark:bg-emerald-950/60'
                      }`}
                    >
                      {usesPartitionedEditor ? effectiveRequestDraft?.bodyMode || 'none' : 'json'}
                    </span>
                  </button>

                  <button
                    onClick={() => handleSetRequestTab('headers')}
                    className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                      requestTab === 'headers'
                        ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                        : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                    }`}
                  >
                    <span>Headers</span>
                    <span
                      className={`font-mono text-[10px] px-1 rounded-full ${
                        isApi3 || usesPartitionedEditor
                          ? 'text-emerald-700 dark:text-emerald-300 bg-emerald-100 dark:bg-emerald-950/60 font-semibold'
                          : 'text-slate-400 dark:text-slate-500 bg-slate-200/60 dark:bg-slate-800'
                      }`}
                    >
                      {usesPartitionedEditor ? openApiHeadersCount : effectiveHeaders.length}
                    </span>
                  </button>

                  {protocolCaps.supports_cookies && (
                    <button
                      onClick={() => handleSetRequestTab('cookies')}
                      className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                        requestTab === 'cookies'
                          ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                          : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                      }`}
                    >
                      <span>Cookies</span>
                      {openApiCookiesCount > 0 && (
                        <span className="font-mono text-[10px] px-1 rounded-full text-blue-600 dark:text-blue-400 bg-blue-50 dark:bg-blue-950/60 font-semibold">
                          {openApiCookiesCount}
                        </span>
                      )}
                    </button>
                  )}

                  {protocolCaps.supports_auth_override && (
                    <button
                      onClick={() => handleSetRequestTab('auth')}
                      className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                        requestTab === 'auth'
                          ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                          : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                      }`}
                    >
                      <span>Auth</span>
                      {effectiveRequestDraft?.auth.mode && effectiveRequestDraft.auth.mode !== 'inherit' ? (
                        <span className="font-mono text-[9px] px-1 rounded bg-amber-100 text-amber-700 dark:bg-amber-950/70 dark:text-amber-300 font-semibold">
                          {effectiveRequestDraft.auth.mode}
                        </span>
                      ) : activeOpenApiEnv?.auth_type && activeOpenApiEnv.auth_type !== 'none' ? (
                        <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                      ) : null}
                    </button>
                  )}

                  <button
                    onClick={() => handleSetRequestTab('assertions')}
                    className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                      requestTab === 'assertions'
                        ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                        : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                    }`}
                  >
                    <CheckCircle2 className="h-3 w-3" />
                    <span>断言</span>
                    {enabledAssertionsCount > 0 && (
                      <span className="font-mono text-[10px] px-1 rounded-full text-emerald-700 dark:text-emerald-300 bg-emerald-50 dark:bg-emerald-950/60 font-semibold">
                        {enabledAssertionsCount}
                      </span>
                    )}
                  </button>

                  {!isAdhocTab && (
                    <button
                      onClick={() => handleSetRequestTab('docs')}
                      className={`flex items-center gap-1.5 px-2.5 sm:px-3 py-2 text-xs font-semibold border-b-2 transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                        requestTab === 'docs'
                          ? 'border-blue-500 text-blue-600 dark:text-blue-400 bg-white dark:bg-slate-900 font-bold'
                          : 'border-transparent text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                      }`}
                    >
                      <Info className="h-3 w-3" />
                      <span>接口文档</span>
                    </button>
                  )}
                </div>

                {/* 分区请求协议顶部快捷重置（Params / Headers / Cookies / Auth；Body 内部自带重置示例按钮） */}
                {usesPartitionedEditor && requestTab !== 'docs' && requestTab !== 'body' && requestTab !== 'assertions' && (
                  <div className="flex items-center gap-2 py-1">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={handleReset}
                      className="h-6 px-2 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 cursor-pointer"
                      title="重置为默认/示例参数"
                    >
                      <RotateCcw className="h-2.5 w-2.5 mr-1" />
                      <span>重置</span>
                    </Button>
                  </div>
                )}

                {/* 腾讯云原生 (IM / API 3.0) Body Tab 专属工具操作栏 */}
                {!usesPartitionedEditor && requestTab === 'body' && (
                  <div className="flex items-center gap-2 py-1">
                    {/* Visual Form / JSON 模式切换 */}
                    <div className="flex items-center rounded-lg bg-slate-200/70 dark:bg-slate-800 p-0.5 text-xs font-medium">
                      <button
                        onClick={() => handleSetBodyMode('form')}
                        className={`flex items-center gap-1 px-2.5 py-0.5 rounded-md text-[11px] font-semibold transition-all cursor-pointer ${
                          bodyMode === 'form'
                            ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 shadow-2xs'
                            : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                        }`}
                      >
                        <FileText className="h-3 w-3" />
                        <span>表单模式</span>
                      </button>
                      <button
                        onClick={() => handleSetBodyMode('json')}
                        className={`flex items-center gap-1 px-2.5 py-0.5 rounded-md text-[11px] font-semibold transition-all cursor-pointer ${
                          bodyMode === 'json'
                            ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-slate-100 shadow-2xs'
                            : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                        }`}
                      >
                        <Code className="h-3 w-3" />
                        <span>JSON (Raw)</span>
                      </button>
                    </div>

                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={handleReset}
                      className="h-6 px-2 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200"
                      title="重置为官方示例参数"
                    >
                      <RotateCcw className="h-2.5 w-2.5 mr-1" />
                      <span>重置</span>
                    </Button>
                  </div>
                )}
              </div>

              {/* Request Tab Contents */}
              <div className="flex-1 overflow-y-auto p-4">
                {/* 分区请求全功能编辑器 (OpenAPI / 阿里云 ACS3) */}
                {usesPartitionedEditor && effectiveRequestDraft && requestTab !== 'docs' && requestTab !== 'assertions' && (
                  <PartitionedRequestEditor
                    api={activeApi}
                    service={activeService}
                    activeTab={requestTab}
                    draft={effectiveRequestDraft}
                    onChange={handleRequestDraftChange}
                    onReset={handleReset}
                    onSwitchTab={(tab) => handleSetRequestTab(tab)}
                  />
                )}

                {/* 零代码响应断言编辑器（支持所有协议与临时请求） */}
                {requestTab === 'assertions' && (
                  <AssertionsEditor
                    rules={activeAssertions}
                    onChange={(next) => {
                      if (currentTab) {
                        updateTab(currentTab.id, { assertions: next, isModified: true })
                      }
                    }}
                  />
                )}

                {/* 1. 腾讯云原生 Params Tab (IM Query / API 3.0 说明) */}
                {!usesPartitionedEditor && requestTab === 'params' && (
                  <div className="space-y-4">
                    {isApi3 ? (
                      <div className="rounded-xl border border-blue-200/80 dark:border-blue-900/50 bg-blue-50/40 dark:bg-blue-950/20 p-4 space-y-3">
                        <div className="flex items-start gap-3">
                          <div className="p-1.5 rounded-lg bg-blue-100 dark:bg-blue-900/60 text-blue-600 dark:text-blue-400 mt-0.5 shrink-0">
                            <Info className="h-4 w-4" />
                          </div>
                          <div className="space-y-1.5 flex-1 min-w-0">
                            <h4 className="text-xs font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-2">
                              <span>腾讯云 API 3.0 (v3 签名) 规范说明</span>
                              <span className="font-mono text-[10px] px-1.5 py-0.2 rounded bg-blue-100 dark:bg-blue-900/60 text-blue-700 dark:text-blue-300 font-normal">
                                POST application/json
                              </span>
                            </h4>
                            <p className="text-xs text-slate-600 dark:text-slate-400 leading-relaxed">
                              依据腾讯云官方文档《
                              <a
                                href="https://cloud.tencent.com/document/api/267/20459"
                                target="_blank"
                                rel="noreferrer"
                                className="text-blue-600 dark:text-blue-400 hover:underline font-medium inline-flex items-center gap-0.5"
                              >
                                <span>公共参数 (文档 20459)</span>
                                <ExternalLink className="h-2.5 w-2.5" />
                              </a>
                              》，使用推荐的签名方法 v3 (TC3-HMAC-SHA256) 发起 POST 请求时：
                            </p>
                            <ul className="text-xs text-slate-600 dark:text-slate-400 space-y-1.5 list-disc list-inside">
                              <li>
                                <strong className="text-slate-700 dark:text-slate-300 font-semibold">系统公共参数</strong>：必须统一放置在 <strong className="text-emerald-600 dark:text-emerald-400 font-semibold">HTTP Headers</strong> 请求头中传递（包括 <code className="px-1 py-0.5 rounded bg-slate-200/60 dark:bg-slate-800 text-[11px] font-mono">X-TC-Action</code>、<code className="px-1 py-0.5 rounded bg-slate-200/60 dark:bg-slate-800 text-[11px] font-mono">X-TC-Version</code>、<code className="px-1 py-0.5 rounded bg-slate-200/60 dark:bg-slate-800 text-[11px] font-mono">X-TC-Region</code>、<code className="px-1 py-0.5 rounded bg-slate-200/60 dark:bg-slate-800 text-[11px] font-mono">Authorization</code> 等）。
                              </li>
                              <li>
                                <strong className="text-slate-700 dark:text-slate-300 font-semibold">URL Query 参数</strong>：POST application/json 请求结构下 <strong className="text-slate-700 dark:text-slate-300 font-semibold">无需传递 Query 参数</strong>，URL 统一指向服务根路径 <code className="px-1 py-0.5 rounded bg-slate-200/60 dark:bg-slate-800 text-[11px] font-mono">https://{endpointHost}/</code>。
                              </li>
                              <li>
                                <strong className="text-slate-700 dark:text-slate-300 font-semibold">业务入参</strong>：统一在 <strong className="text-emerald-600 dark:text-emerald-400 font-semibold">Body</strong> 标签页中传递 JSON 数据。
                              </li>
                            </ul>
                            <p className="text-[11px] text-slate-400 dark:text-slate-500 pt-1">
                              * 注：仅在已淘汰的旧版 v1 签名或 HTTP GET 结构中，公共参数才作为 URL Query 携带。
                            </p>
                          </div>
                        </div>

                        <div className="pt-2 border-t border-blue-200/50 dark:border-blue-900/30 flex items-center justify-between text-xs">
                          <span className="text-slate-500 dark:text-slate-400">
                            查看公共请求头规范与各字段值：
                          </span>
                          <button
                            type="button"
                            onClick={() => handleSetRequestTab('headers')}
                            className="inline-flex items-center gap-1 font-semibold text-blue-600 dark:text-blue-400 hover:text-blue-700 cursor-pointer"
                          >
                            <span>前往 Headers 标签页查看 ({effectiveHeaders.length} 项)</span>
                            <ChevronRight className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>
                    ) : (
                      <>
                        <p className="text-[11px] text-slate-400 dark:text-slate-500">
                          Query 参数将在请求时由系统根据配置自动注入到 URL 后缀中：
                        </p>
                        <ParamGridTable subtle>
                          {effectiveQueryParams.map((p) => (
                            <ParamGridRow
                              key={p.key}
                              enabledSlot={
                                <input
                                  type="checkbox"
                                  checked
                                  readOnly
                                  disabled
                                  className="rounded border-slate-300 dark:border-slate-600 text-orange-500 opacity-70 cursor-not-allowed"
                                />
                              }
                              nameSlot={
                                <span className="font-mono font-semibold text-slate-800 dark:text-slate-200 truncate">
                                  {p.key}
                                </span>
                              }
                              typeSlot={
                                <ParamTypePill
                                  type={p.key === 'sdkappid' || p.key === 'random' ? 'int' : 'string'}
                                />
                              }
                              valueSlot={
                                <span
                                  className="block font-mono text-blue-600 dark:text-blue-400 truncate px-1 font-medium"
                                  title={p.value}
                                >
                                  {p.value}
                                </span>
                              }
                              descSlot={
                                <span className="truncate" title={p.desc}>
                                  {p.desc}
                                </span>
                              }
                              actionSlot={
                                <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                                  自动
                                </span>
                              }
                            />
                          ))}
                        </ParamGridTable>
                      </>
                    )}
                  </div>
                )}

                {/* 2. 腾讯云原生 Body Tab */}
                {!usesPartitionedEditor && requestTab === 'body' && (
                  <div>
                    {bodyMode === 'form' ? (
                      <SchemaTreeForm
                        value={formData}
                        fields={bodyFormFields}
                        rootType="object"
                        resetKey={activeApi?.api_id || ''}
                        onChange={handleTreeFormChange}
                        renderFieldActions={({ field, value: curList, onChange: updateNode }) => {
                          if (!isImRest || field?.name !== 'MsgBody') return null
                          const arr = Array.isArray(curList) ? curList : []
                          return (
                            <div className="inline-flex items-center gap-1">
                              <button
                                type="button"
                                onClick={() =>
                                  updateNode([
                                    ...arr,
                                    { MsgType: 'TIMTextElem', MsgContent: { Text: '' } },
                                  ])
                                }
                                className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700 cursor-pointer"
                              >
                                + 文本消息
                              </button>
                              <button
                                type="button"
                                onClick={() =>
                                  updateNode([
                                    ...arr,
                                    { MsgType: 'TIMCustomElem', MsgContent: { Data: '', Desc: '' } },
                                  ])
                                }
                                className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700 cursor-pointer"
                              >
                                + 自定义消息
                              </button>
                            </div>
                          )
                        }}
                      />
                    ) : (
                      <div className="space-y-2">
                        {isOpenApi && (
                          <p className="text-[11px] text-slate-400 dark:text-slate-500">
                            OpenAPI 模式下，键名匹配 Path / Query / Header 的字段将自动路由至对应 HTTP 位置，其余字段作为 JSON Body 发送。
                          </p>
                        )}
                        <JsonCodeEditor
                          value={jsonText}
                          onChange={handleJsonChange}
                          error={jsonError}
                          height="260px"
                          minHeight="180px"
                          placeholder="请输入请求 JSON 报文..."
                          label="请求包体 (JSON RAW)"
                          showLineNumbers={true}
                        />
                      </div>
                    )}
                  </div>
                )}

                {/* 3. 腾讯云原生 Headers Tab */}
                {!usesPartitionedEditor && requestTab === 'headers' && (
                  <div className="space-y-3">
                      <>
                        <div className="flex items-center justify-between">
                          <p className="text-[11px] text-slate-500 dark:text-slate-400">
                            {isApi3
                              ? '依据官方文档 (20459)，API 3.0 v3 签名的公共参数统一放置在 HTTP Headers 头部中，请求时由 TC3 签名引擎自动组装：'
                              : '腾讯云 IM 服务端通信标准协议请求头：'}
                          </p>
                          {isApi3 && (
                            <a
                              href="https://cloud.tencent.com/document/api/267/20459"
                              target="_blank"
                              rel="noreferrer"
                              className="text-[11px] text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1 font-medium"
                            >
                              <span>官方公共参数文档 (20459)</span>
                              <ExternalLink className="h-3 w-3" />
                            </a>
                          )}
                        </div>
                        <ParamGridTable subtle>
                          {effectiveHeaders.map((h) => (
                            <ParamGridRow
                              key={h.key}
                              enabledSlot={
                                <input
                                  type="checkbox"
                                  checked
                                  readOnly
                                  disabled
                                  className={`rounded border-slate-300 dark:border-slate-600 focus:ring-0 cursor-not-allowed opacity-70 ${
                                    isApi3 ? 'text-emerald-500' : 'text-orange-500'
                                  }`}
                                />
                              }
                              nameSlot={
                                <span className="font-mono font-semibold text-slate-800 dark:text-slate-200 truncate">
                                  {h.key}
                                  {h.required && <span className="text-rose-500 ml-0.5 font-bold">*</span>}
                                </span>
                              }
                              typeSlot={<ParamTypePill type="string" />}
                              valueSlot={
                                <span
                                  className="block font-mono text-blue-600 dark:text-blue-400 truncate px-1 font-medium"
                                  title={h.value}
                                >
                                  {h.value}
                                </span>
                              }
                              descSlot={
                                <span className="truncate" title={h.desc}>
                                  {h.desc}
                                </span>
                              }
                              actionSlot={
                                <span className="text-[10px] text-slate-400 dark:text-slate-500 select-none">
                                  自动
                                </span>
                              }
                            />
                          ))}
                        </ParamGridTable>
                      </>
                  </div>
                )}

                {/* 4. Docs Tab */}
                {requestTab === 'docs' && (
                  <ApiDocsViewer
                    api={activeApi}
                    onApplyExample={handleApplyDocExample}
                    onToggleExpand={() => setIsDocsModalOpen(true)}
                  />
                )}
              </div>
            </div>
          </Panel>

          {!isResponseCollapsed && (
            <>
              {/* Resizable 分隔手柄 */}
              <ResizeHandle
                direction="vertical"
                disableDoubleClick={true}
                onDoubleClick={handleToggleResponseHeight}
                title="双击在展开/还原响应面板之间切换，也可上下拖拽调整高度"
              />

              {/* 下窗格：Response Inspector (Apifox 响应检查面板) */}
              <Panel id="response-panel" defaultSize={48} minSize={20}>
                <div className="flex h-full flex-col bg-slate-50/50 dark:bg-slate-950 text-slate-800 dark:text-slate-100 overflow-hidden">
                  {/* Response Status Header */}
                  <div
                    onDoubleClick={handleToggleResponseHeight}
                    title="双击在展开/还原响应面板之间切换"
                    className="flex flex-wrap items-center justify-between border-t border-b border-slate-200 dark:border-slate-800 bg-white/95 dark:bg-slate-900/90 px-3 sm:px-4 py-2 select-none shadow-2xs cursor-pointer gap-2"
                  >
                    <div className="flex flex-wrap items-center gap-1.5 sm:gap-2 min-w-0">
                      <span className="text-xs font-bold text-slate-800 dark:text-slate-200 flex items-center gap-1.5 shrink-0">
                        <span>Response</span>
                      </span>

                      {invokeResponse && (
                        <div className="flex flex-wrap items-center gap-2">
                          {/* 预览模式徽章 */}
                          {responseInfo.isDryRun ? (
                            <Badge className="font-mono text-[10px] px-2 py-0.5 bg-violet-50 text-violet-700 border border-violet-200 dark:bg-violet-600/30 dark:text-violet-300 dark:border-violet-500/50">
                              <Sparkles className="h-3 w-3 mr-1 text-violet-600 dark:text-violet-400" />
                              PREVIEW (DRY-RUN)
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
                                  <CheckCircle2 className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                                  {responseInfo.statusLabel}
                                </span>
                              ) : (
                                <span className="flex items-center gap-1">
                                  <AlertTriangle className="h-3 w-3 text-rose-600 dark:text-rose-400 shrink-0" />
                                  {responseInfo.statusLabel}
                                </span>
                              )}
                            </Badge>
                          )}

                          {assertionSummary && assertionSummary.total > 0 && (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation()
                                handleSetResponseTab('assertions')
                              }}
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
                                  <span>{`断言 ${assertionSummary.passed}/${assertionSummary.total} 通过`}</span>
                                </>
                              ) : (
                                <>
                                  <AlertTriangle className="h-3 w-3" />
                                  <span>{`断言 ${assertionSummary.failed} 项失败`}</span>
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
                            <span className="font-mono text-[11px] text-slate-600 dark:text-slate-400 flex items-center gap-1 bg-slate-100 dark:bg-slate-850 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-750">
                              <Clock className="h-3 w-3 text-amber-500 dark:text-amber-400" />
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

                      {/* Postman 风格的 Response 调用历史快速回溯 */}
                      {currentTab?.invokeHistory && currentTab.invokeHistory.length > 0 && (
                        <div className="relative" ref={responseHistoryDropdownRef}>
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation()
                              setIsResponseHistoryOpen(!isResponseHistoryOpen)
                            }}
                            className="flex items-center gap-1 text-[11px] font-mono px-2 py-0.5 rounded-lg bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-750 text-slate-700 dark:text-slate-200 border border-slate-200 dark:border-slate-700 transition-colors cursor-pointer select-none shadow-2xs"
                            title="查看当前接口的历史调试响应与回执记录 (Postman风格)"
                          >
                            <History className="h-3 w-3 text-blue-500" />
                            <span>历史响应 ({currentTab.invokeHistory.length})</span>
                            <ChevronDown className="h-3 w-3 opacity-60" />
                          </button>

                          {isResponseHistoryOpen && (
                            <div
                              onClick={(e) => e.stopPropagation()}
                              className="absolute left-0 top-full mt-1.5 w-84 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 shadow-2xl z-50 p-2 space-y-1.5 animate-in fade-in-50 zoom-in-95 duration-100"
                            >
                              <div className="flex items-center justify-between px-1 pb-1.5 text-[10px] font-bold text-slate-400 border-b border-slate-100 dark:border-slate-800">
                                <span>历史调用响应 (最多保留 15 次)</span>
                                <button
                                  type="button"
                                  onClick={() => {
                                    if (currentTab) clearTabInvokeHistory(currentTab.id)
                                    setIsResponseHistoryOpen(false)
                                  }}
                                  className="text-rose-500 hover:text-rose-600 dark:hover:text-rose-400 cursor-pointer"
                                >
                                  清空历史
                                </button>
                              </div>

                              <div className="max-h-64 overflow-y-auto space-y-1 pr-0.5">
                                {currentTab.invokeHistory.map((rec, idx) => {
                                  const isSelected = invokeResponse === rec.response
                                  return (
                                    <div
                                      key={rec.id}
                                      onClick={() => {
                                        if (currentTab) restoreTabInvokeHistory(currentTab.id, rec, false)
                                        setIsResponseHistoryOpen(false)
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
                                        <span className="font-mono text-[11px] text-slate-500 dark:text-slate-400 shrink-0">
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
                                        <span className="font-mono text-[10px] text-slate-400">
                                          {rec.costMs}ms
                                        </span>
                                        <button
                                          type="button"
                                          onClick={(e) => {
                                            e.stopPropagation()
                                            if (currentTab) restoreTabInvokeHistory(currentTab.id, rec, true)
                                            setIsResponseHistoryOpen(false)
                                            showToast({
                                              type: 'success',
                                              message: `已恢复该次请求的入参并切换回执 [${rec.timeStr}]`,
                                            })
                                          }}
                                          className="text-[10px] text-blue-600 dark:text-blue-400 hover:underline px-1 py-0.5 rounded hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer font-medium"
                                          title="同时还原该次请求传入的参数 (Payload)"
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

                    {/* Response Sub-views & Copy Actions */}
                    <div className="flex items-center gap-1.5 sm:gap-2 shrink-0 overflow-x-auto w-full sm:w-auto justify-between sm:justify-end">
                      <div className="flex items-center rounded-lg bg-slate-100 dark:bg-slate-850 p-0.5 text-xs font-medium border border-slate-200 dark:border-slate-750">
                        <button
                          onClick={() => handleSetResponseTab('pretty')}
                          className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                            responseTab === 'pretty'
                              ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                          }`}
                        >
                          Pretty
                        </button>
                        {(activeAssertions.length > 0 || responseTab === 'assertions') && (
                          <button
                            onClick={() => handleSetResponseTab('assertions')}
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
                            onClick={() => handleSetResponseTab('headers')}
                            className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer flex items-center gap-1 ${
                              responseTab === 'headers'
                                ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                            }`}
                          >
                            <span>Headers</span>
                            {responseInfo.responseHeaders && (
                              <span className="font-mono text-[9px] text-slate-400 dark:text-slate-500">
                                {Object.keys(responseInfo.responseHeaders).length}
                              </span>
                            )}
                          </button>
                        )}
                        {((responseInfo.responseCookies && responseInfo.responseCookies.length > 0) ||
                          responseTab === 'cookies') && (
                          <button
                            onClick={() => handleSetResponseTab('cookies')}
                            className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer flex items-center gap-1 ${
                              responseTab === 'cookies'
                                ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                            }`}
                          >
                            <span>Cookies</span>
                            {responseInfo.responseCookies && (
                              <span className="font-mono text-[9px] text-slate-400 dark:text-slate-500">
                                {responseInfo.responseCookies.length}
                              </span>
                            )}
                          </button>
                        )}
                        <button
                          onClick={() => handleSetResponseTab('sent')}
                          className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                            responseTab === 'sent'
                              ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                          }`}
                        >
                          Sent Payload
                        </button>
                        <button
                          onClick={() => handleSetResponseTab('curl')}
                          className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                            responseTab === 'curl'
                              ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                          }`}
                        >
                          cURL
                        </button>
                        <button
                          onClick={() => handleSetResponseTab('raw')}
                          className={`px-2 py-0.5 rounded text-[11px] font-semibold transition-all cursor-pointer ${
                            responseTab === 'raw'
                              ? 'bg-white dark:bg-slate-750 text-slate-900 dark:text-white shadow-2xs'
                              : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                          }`}
                        >
                          Raw
                        </button>
                      </div>

                      {invokeResponse && (
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => {
                            const targetData =
                              responseTab === 'assertions'
                                ? assertionSummary && assertionSummary.total > 0
                                  ? assertionSummary.results
                                      .map(
                                        (r) =>
                                          `[${r.passed ? 'PASS' : 'FAIL'}] ${describeAssertionRule(r.rule)} (实际: ${r.actual || '(空)'}${r.rule.operator === 'exists' ? '' : `, 期望: ${r.expectedResolved || '(空)'}`}) — ${r.message}`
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
                                ? invokeResponse.sent_payload || {}
                                : responseTab === 'raw'
                                ? invokeResponse.response || invokeResponse
                                : responseInfo.prettyPayload ?? invokeResponse
                            handleCopy(
                              typeof targetData === 'string'
                                ? targetData
                                : JSON.stringify(targetData, null, 2)
                            )
                          }}
                          className="h-7 text-xs text-slate-600 hover:text-slate-900 dark:text-slate-300 dark:hover:text-white hover:bg-slate-200/60 dark:hover:bg-slate-800 gap-1 cursor-pointer"
                        >
                          {copied ? (
                            <Check className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                          ) : (
                            <Copy className="h-3 w-3" />
                          )}
                          <span>{copied ? '已复制' : '复制'}</span>
                        </Button>
                      )}

                      {/* 收起 Response 按钮 */}
                      <button
                        onClick={() => setIsResponseCollapsed(true)}
                        className="flex items-center gap-1 px-2 py-1 rounded text-[11px] text-slate-500 hover:text-slate-900 dark:text-slate-400 dark:hover:text-white hover:bg-slate-200/60 dark:hover:bg-slate-800 transition-colors cursor-pointer border border-transparent hover:border-slate-300 dark:hover:border-slate-700 ml-1"
                        title="收起 Response 面板至底部"
                      >
                        <ChevronDown className="h-3.5 w-3.5" />
                        <span>收起</span>
                      </button>
                    </div>
                  </div>

              {/* Response Body Area */}
              <div className="flex-1 min-h-0 flex flex-col p-3 sm:p-4 font-mono text-xs overflow-hidden">
                {invokeResponse || responseTab === 'curl' || responseTab === 'assertions' ? (
                  <div className="flex-1 min-h-0 flex flex-col h-full">
                    {/* 预览模式专有详细说明条 */}
                    {invokeResponse?.dry_run && (
                      <div className="mb-3 shrink-0 rounded-xl bg-violet-50 dark:bg-violet-950/70 border border-violet-200 dark:border-violet-800/80 p-3 text-xs text-violet-800 dark:text-violet-200 font-sans shadow-2xs">
                        <div className="flex items-center gap-2 font-bold text-violet-900 dark:text-violet-300 mb-1">
                          <Sparkles className="h-4 w-4 text-violet-600 dark:text-violet-400" />
                          <span>【预览演练成功】已完成入参校验与结构组装，未发送网络请求</span>
                        </div>
                        <p className="text-[11px] text-violet-700/90 dark:text-violet-300/90 leading-relaxed">
                          当前处于预览模式。已成功验证表单/JSON参数并生成完整的发送报文。您可在上方或下方「Sent Payload」与「cURL」中复核报文，确认无误后可关闭右上角「预览模式」发起真实网络调用。
                        </p>
                      </div>
                    )}

                    {/* 腾讯云 API 3.0 官方错误码智能诊断与排查指引 (基于 Doc 30427) */}
                    {responseInfo.isTencentApi3Error && invokeResponse?.response?.Response?.Error && (
                      <div className="mb-3 shrink-0 rounded-xl bg-rose-50/90 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-900/70 p-3.5 text-xs text-rose-900 dark:text-rose-200 font-sans shadow-2xs space-y-1.5">
                        <div className="flex items-center justify-between">
                          <div className="flex items-center gap-2 font-bold text-rose-900 dark:text-rose-200">
                            <AlertTriangle className="h-4 w-4 text-rose-600 dark:text-rose-400 shrink-0" />
                            <span>【官方错误码诊断】{invokeResponse.response.Response.Error.Code}</span>
                          </div>
                          <Badge variant="outline" className="font-mono text-[9px] bg-rose-100 dark:bg-rose-900/80 text-rose-700 dark:text-rose-300 border-rose-300 dark:border-rose-800">
                            Doc ID 30427 官方规范
                          </Badge>
                        </div>
                        {invokeResponse.response.Response.Error.Message && (
                          <div className="text-[11px] font-mono text-rose-800 dark:text-rose-300 bg-white/70 dark:bg-slate-900/70 p-2 rounded border border-rose-200/50 dark:border-rose-900/40">
                            {invokeResponse.response.Response.Error.Message}
                          </div>
                        )}
                        <div className="flex items-start gap-1.5 text-[11px] text-rose-800 dark:text-rose-200 pt-0.5">
                          <Sparkles className="h-3.5 w-3.5 text-amber-500 shrink-0 mt-0.5" />
                          <span>
                            建议排查：请检查当前入参（流名、域名配置、模板 ID 或时间戳）是否准确，并确认账号具有该接口权限。可在【文档中心 &gt; 公共规范中心】直接检索该错误码官方排查指引。
                          </span>
                        </div>
                      </div>
                    )}

                    {/* OpenAPI / 阿里云 ACS3 非 2xx 或业务异常提示条 */}
                    {usesPartitionedEditor && invokeResponse && !responseInfo.isDryRun && !responseInfo.isOk && (
                      <div className="mb-3 shrink-0 rounded-xl bg-rose-50/90 dark:bg-rose-950/60 border border-rose-200 dark:border-rose-900/70 p-3 text-xs text-rose-900 dark:text-rose-200 font-sans shadow-2xs flex items-start gap-2">
                        <AlertTriangle className="h-4 w-4 text-rose-600 dark:text-rose-400 shrink-0 mt-0.5" />
                        <div className="min-w-0 space-y-0.5">
                          <div className="font-bold">
                            {isAliyunAcs3
                              ? '阿里云 ACS3 调用返回异常'
                              : isCustomHttpRpc
                              ? '自定义服务调用返回异常'
                              : 'OpenAPI 调用返回异常'}：{responseInfo.statusLabel}
                          </div>
                          {responseInfo.errorMessage && (
                            <p className="text-[11px] text-rose-800/90 dark:text-rose-300/90 break-words">
                              {responseInfo.errorMessage}
                            </p>
                          )}
                        </div>
                      </div>
                    )}

                    {responseTab === 'assertions' && (
                      <AssertionsResultView
                        summary={assertionSummary}
                        isDryRun={Boolean(responseInfo.isDryRun)}
                        totalConfigured={activeAssertions.length}
                        onEditRules={() => handleSetRequestTab('assertions')}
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
                          apiName={activeApi?.command || activeApi?.api_id}
                          onClear={() => {
                            if (currentTab) {
                              updateTab(currentTab.id, { invokeResponse: null })
                            }
                            useApiStore.setState({ invokeResponse: null })
                          }}
                          onExtractVariable={(suggestedKey, val, sourcePath) => {
                            setVarPrefill({ key: suggestedKey, value: val, sourcePath })
                            setIsVarsModalOpen(true)
                          }}
                        />
                      )
                    )}

                    {responseTab === 'cookies' && invokeResponse && (
                      <div className="flex-1 min-h-0 overflow-auto">
                        {responseInfo.responseCookies && responseInfo.responseCookies.length > 0 ? (
                          <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900 shadow-2xs">
                            <table className="w-full text-left text-xs">
                              <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 dark:text-slate-400 font-semibold font-sans">
                                <tr>
                                  <th className="py-2 px-3 w-48">Cookie Name</th>
                                  <th className="py-2 px-3">Value</th>
                                  <th className="py-2 px-3">Attributes</th>
                                </tr>
                              </thead>
                              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 font-mono text-[11px]">
                                {responseInfo.responseCookies.map((c, idx) => (
                                  <tr key={`${c.name}-${idx}`} className="hover:bg-slate-50/60 dark:hover:bg-slate-850/60">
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
                          <div className="text-xs text-slate-400 dark:text-slate-500 py-6 text-center font-sans">
                            当前响应未返回 Set-Cookie。
                          </div>
                        )}
                      </div>
                    )}

                    {responseTab === 'headers' && invokeResponse && (
                      <div className="flex-1 min-h-0 overflow-auto">
                        {responseInfo.responseHeaders ? (
                          <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900 shadow-2xs">
                            <table className="w-full text-left text-xs">
                              <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 dark:text-slate-400 font-semibold font-sans">
                                <tr>
                                  <th className="py-2 px-3 w-56">Response Header</th>
                                  <th className="py-2 px-3">Value</th>
                                </tr>
                              </thead>
                              <tbody className="divide-y divide-slate-100 dark:divide-slate-800 font-mono text-[11px]">
                                {Object.entries(responseInfo.responseHeaders).map(([k, v]) => (
                                  <tr key={k} className="hover:bg-slate-50/60 dark:hover:bg-slate-850/60">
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
                          <div className="text-xs text-slate-400 dark:text-slate-500 py-6 text-center font-sans">
                            当前响应无 HTTP Headers 数据。
                          </div>
                        )}
                      </div>
                    )}

                    {responseTab === 'sent' && invokeResponse && (
                      <div className="flex-1 min-h-0 flex flex-col space-y-2 h-full">
                        <p className="text-[11px] text-slate-500 dark:text-slate-400 font-sans shrink-0">
                          {invokeResponse.dry_run ? '预览模式构建出的标准发送报文包体：' : '实际发送至网关的报文数据包：'}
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
                        <div className="flex items-center justify-between font-sans text-[11px] text-slate-500 dark:text-slate-400 shrink-0 flex-wrap gap-2">
                          <div className="flex items-center gap-1.5">
                            <span>可在 Linux/macOS 终端中直接脱机执行：</span>
                            {hasRealCredentials ? (
                              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-400 border border-amber-200/60 dark:border-amber-800/60">
                                <ShieldAlert className="h-3 w-3 text-amber-600 dark:text-amber-400" />
                                包含实时有效管理员凭据
                              </span>
                            ) : invokeResponse?.credentials_redacted ? (
                              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400 border border-slate-200 dark:border-slate-700">
                                <ShieldCheck className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                                企业权限脱敏保护
                              </span>
                            ) : usesPartitionedEditor ? (
                              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300 border border-slate-200 dark:border-slate-700">
                                <ShieldCheck className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                                {isAliyunAcs3
                                  ? 'ACS3 AccessKey 签名凭据由服务端 Vault 自动注入'
                                  : activeOpenApiEnv?.auth_type && activeOpenApiEnv.auth_type !== 'none'
                                  ? '鉴权凭据已脱敏保护（执行时由 Vault 自动注入）'
                                  : '标准 HTTP cURL 命令'}
                              </span>
                            ) : (
                              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium bg-blue-50 text-blue-600 dark:bg-blue-950/40 dark:text-blue-400 border border-blue-200/60 dark:border-blue-800/60">
                                模板（点击预览执行可注入实时签名）
                              </span>
                            )}
                          </div>

                          <div className="flex items-center gap-1.5">
                            {hasRealCredentials && (
                              <button
                                type="button"
                                onClick={() => setShowPlainCurl(!showPlainCurl)}
                                className="flex items-center gap-1 px-2 py-0.5 rounded text-[11px] text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 border border-slate-200 dark:border-slate-750 transition-colors cursor-pointer"
                                title={showPlainCurl ? '隐藏屏幕上的明文签名凭据' : '在屏幕上显示完整明文签名凭据'}
                              >
                                {showPlainCurl ? (
                                  <>
                                    <EyeOff className="h-3 w-3 text-slate-500" />
                                    <span>隐藏明文凭据</span>
                                  </>
                                ) : (
                                  <>
                                    <Eye className="h-3 w-3 text-slate-500" />
                                    <span>显示明文凭据</span>
                                  </>
                                )}
                              </button>
                            )}

                            {hasRealCredentials && (
                              <button
                                type="button"
                                onClick={handleCopyMaskedCurl}
                                className="px-2 py-0.5 rounded text-[11px] text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 border border-slate-200 dark:border-slate-750 transition-colors cursor-pointer"
                                title="复制脱敏后的命令模板，适合提交工单、代码审查或公开分享"
                              >
                                复制脱敏模板
                              </button>
                            )}

                            <Button
                              size="sm"
                              variant="outline"
                              onClick={handleCopyExecutableCurl}
                              className="h-6 px-2.5 text-[11px] font-medium text-orange-600 dark:text-orange-400 hover:text-orange-700 dark:hover:text-orange-300 border-orange-200 dark:border-orange-900/60 hover:bg-orange-50 dark:hover:bg-orange-950/40 gap-1 cursor-pointer"
                              title="复制含有效签名的完整可执行命令，可在终端中直接粘贴脱机运行"
                            >
                              {copiedCurl ? (
                                <>
                                  <Check className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
                                  <span>已复制真实命令</span>
                                </>
                              ) : (
                                <>
                                  <Terminal className="h-3 w-3" />
                                  <span>{hasRealCredentials ? '复制可执行真实命令' : '复制命令'}</span>
                                </>
                              )}
                            </Button>
                          </div>
                        </div>

                        <div className="relative flex-1 min-h-0 flex flex-col">
                          <pre className="flex-1 min-h-0 text-amber-800 dark:text-amber-300 leading-relaxed overflow-auto whitespace-pre bg-white dark:bg-slate-900/60 p-4 rounded-xl border border-slate-200/80 dark:border-slate-800 shadow-2xs font-mono text-xs select-all">
                            {showPlainCurl ? effectiveCurlCommand : maskedCurlCommand}
                          </pre>
                          {!showPlainCurl && hasRealCredentials && (
                            <div className="absolute bottom-2 right-3 pointer-events-none text-[10px] text-slate-400 dark:text-slate-500 bg-white/80 dark:bg-slate-900/80 px-2 py-0.5 rounded backdrop-blur border border-slate-200/50 dark:border-slate-800/50">
                              🔒 屏幕已脱敏保护（复制时包含真实有效凭据）
                            </div>
                          )}
                        </div>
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
                    <Send className="h-8 w-8 text-slate-300 dark:text-slate-700 stroke-1 mb-2 animate-pulse" />
                    <p className="text-xs font-semibold text-slate-600 dark:text-slate-400">
                      {isPreviewMode
                        ? '点击「预览执行」或按 ⌘ + Enter 演练校验（不发网络请求）'
                        : '点击「发送」或按 ⌘ + Enter 获取响应结果'}
                    </p>
                    <p className="text-[11px] text-slate-400 dark:text-slate-600 mt-1">
                      {isPreviewMode
                        ? '预览模式下将执行字段格式验证与完整报文组装，安全无线上副作用'
                        : '支持实时耗时统计 (ms)、状态码判定、数据包尺寸与 cURL 导出'}
                    </p>
                  </div>
                )}
              </div>
            </div>
          </Panel>
            </>
          )}
        </Group>

        {/* 当 Response 面板收起时展示底部状态栏 */}
        {isResponseCollapsed && (
          <div
            onClick={() => setIsResponseCollapsed(false)}
            className="h-10 px-4 bg-slate-100 hover:bg-slate-200/80 dark:bg-slate-900 dark:hover:bg-slate-850 border-t-2 border-blue-500 flex items-center justify-between cursor-pointer select-none transition-colors shrink-0 z-20 shadow-sm"
            title="点击展开 Response 响应面板"
          >
            <div className="flex items-center gap-3">
              <div className="flex items-center gap-1.5 text-xs font-bold text-slate-800 dark:text-slate-200">
                <ChevronUp className="h-4 w-4 text-blue-500 animate-bounce" />
                <span>Response 响应面板</span>
                <span className="text-[10px] text-slate-500 dark:text-slate-400 font-normal">(已收起，点击展开)</span>
              </div>

              {invokeResponse && (
                <div className="flex items-center gap-2">
                  {responseInfo.isDryRun ? (
                    <Badge className="font-mono text-[9px] px-1.5 py-0 bg-violet-50 text-violet-700 border border-violet-200 dark:bg-violet-600/30 dark:text-violet-300 dark:border-violet-500/50">
                      PREVIEW
                    </Badge>
                  ) : responseInfo.isOk ? (
                    <span className="text-[11px] font-mono font-bold text-emerald-600 dark:text-emerald-400 flex items-center gap-1">
                      <CheckCircle2 className="h-3 w-3" />
                      {responseInfo.statusLabel}
                    </span>
                  ) : (
                    <span className="text-[11px] font-mono font-bold text-rose-600 dark:text-rose-400 flex items-center gap-1">
                      <AlertTriangle className="h-3 w-3" />
                      {responseInfo.statusLabel}
                    </span>
                  )}

                  {invokeResponse.cost_ms !== undefined && (
                    <span className="font-mono text-[10px] text-slate-600 dark:text-slate-400 bg-white dark:bg-slate-850 px-1.5 py-0.2 rounded border border-slate-300 dark:border-slate-750">
                      {invokeResponse.cost_ms} ms
                    </span>
                  )}

                  <span className="font-mono text-[10px] text-slate-600 dark:text-slate-400 bg-white dark:bg-slate-850 px-1.5 py-0.2 rounded border border-slate-300 dark:border-slate-750">
                    {responseSize}
                  </span>
                </div>
              )}
            </div>

            <div className="flex items-center gap-1.5 text-xs text-blue-600 hover:text-blue-700 dark:text-blue-400 dark:hover:text-blue-300 font-semibold">
              <span>展开面板</span>
              <Maximize2 className="h-3.5 w-3.5" />
            </div>
          </div>
        )}
      </div>

      {/* 标签页右键菜单 (Context Menu) */}
      <AnimatePresence>
        {contextMenu.visible && contextMenu.tab && (
          <motion.div
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.95 }}
            transition={{ duration: 0.08 }}
            style={{ top: contextMenu.y, left: contextMenu.x }}
            className="fixed z-50 w-52 rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white/95 dark:bg-slate-900/95 p-1 text-xs shadow-2xl backdrop-blur-md select-none"
            onMouseDown={(e) => e.stopPropagation()}
          >
            <div className="px-2.5 py-1 text-[10px] font-bold text-slate-400 dark:text-slate-500 border-b border-slate-100 dark:border-slate-800 mb-0.5 truncate">
              {getCleanApiName(contextMenu.tab.api.name, contextMenu.tab.api.command, contextMenu.tab.api.action)}
            </div>

            <button
              type="button"
              onClick={() => {
                closeTab(contextMenu.tab!.id)
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white cursor-pointer"
            >
              <span>关闭标签页</span>
              <span className="font-mono text-[10px] text-slate-400 dark:text-slate-500">⌘W</span>
            </button>

            <button
              type="button"
              onClick={() => {
                closeTabsToRight(contextMenu.tab!.id)
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white cursor-pointer"
            >
              <span>关闭右侧标签页</span>
            </button>

            <button
              type="button"
              onClick={() => {
                closeOtherTabs(contextMenu.tab!.id)
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white cursor-pointer"
            >
              <span>关闭其他标签页</span>
            </button>

            <button
              type="button"
              onClick={() => {
                closeAllTabs()
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center justify-between px-2.5 py-1.5 rounded-lg text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
            >
              <span>关闭全部标签页</span>
            </button>

            <div className="my-1 border-t border-slate-100 dark:border-slate-800" />

            <button
              type="button"
              onClick={() => {
                setApiId(contextMenu.tab!.api.api_id)
                showToast({
                  type: 'success',
                  message: `已将「${getCleanApiName(contextMenu.tab!.api.name, contextMenu.tab!.api.command, contextMenu.tab!.api.action)}」设为批处理目标接口`,
                  actionLabel: '前往批处理中心 →',
                  onAction: onSwitchToBatch,
                })
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center gap-2 px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white cursor-pointer"
            >
              <Layers className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500" />
              <span>设为批处理目标</span>
            </button>

            <button
              type="button"
              onClick={async () => {
                const cmd = contextMenu.tab!.api.command
                const ok = await copyText(cmd)
                showToast({
                  type: ok ? 'success' : 'error',
                  message: ok ? `已复制命令: ${cmd}` : '复制失败，请检查剪贴板权限后重试',
                })
                setContextMenu((prev) => ({ ...prev, visible: false }))
              }}
              className="flex w-full items-center gap-2 px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white cursor-pointer"
            >
              <Copy className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500" />
              <span>复制 Command</span>
            </button>

            {contextMenu.tab.api.doc_url && (
              <button
                type="button"
                onClick={() => {
                  const docUrl = contextMenu.tab!.api.doc_url
                  if (/^https?:\/\//i.test(docUrl)) {
                    window.open(docUrl, '_blank', 'noopener,noreferrer')
                  }
                  setContextMenu((prev) => ({ ...prev, visible: false }))
                }}
                className="flex w-full items-center gap-2 px-2.5 py-1.5 rounded-lg text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-white cursor-pointer"
              >
                <ExternalLink className="h-3.5 w-3.5 text-slate-400 dark:text-slate-500" />
                <span>查看官方文档</span>
              </button>
            )}
          </motion.div>
        )}
      </AnimatePresence>

      {/* 接口调试面板 - 沉浸式文档放大阅读弹窗 */}
      {isDocsModalOpen && activeApi && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-2 sm:p-6 animate-in fade-in duration-150">
          <div className="w-full max-w-6xl h-[92vh] bg-white dark:bg-slate-900 rounded-2xl shadow-2xl border border-slate-200 dark:border-slate-800 flex flex-col overflow-hidden animate-in zoom-in-95 duration-150">
            <div className="p-4 border-b border-slate-200 dark:border-slate-800 bg-slate-50/90 dark:bg-slate-950/80 flex items-center justify-between">
              <div className="flex items-center gap-2.5 min-w-0">
                <BookOpen className="h-4 w-4 text-orange-500 shrink-0" />
                <h3 className="font-bold text-slate-900 dark:text-slate-100 text-sm truncate">
                  {activeApi.name} - 沉浸式接口文档
                </h3>
                <span className="font-mono text-xs text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-slate-800 px-2 py-0.5 rounded border border-slate-200 dark:border-slate-700 shrink-0 hidden sm:inline">
                  {activeApi.command}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  onClick={() => setIsDocsModalOpen(false)}
                  variant="ghost"
                  className="h-7 px-2.5 text-xs text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 gap-1 cursor-pointer"
                >
                  <Minimize2 className="h-3.5 w-3.5" />
                  <span>退出放大 (ESC)</span>
                </Button>
                <button
                  onClick={() => setIsDocsModalOpen(false)}
                  className="p-1 rounded-lg text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer"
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
            (() => {
              const envTag = activeServiceEnv?.tag || activeService?.activeEnvTag || 'ENV'
              const envName = activeServiceEnv?.name || activeService?.activeEnvName || '默认环境'
              const envHost = usesPartitionedEditor
                ? openApiBaseUrl
                : activeServiceEnv?.base_url || activeService?.baseUrl || endpointHost
              const targetEnvLabel = `[${envTag}] ${envName}${envHost ? `（${envHost}）` : ''}`
              return `即将对 ${targetEnvLabel} 发起真实调用：${pendingHighRiskConfirm.api.api_id}（${pendingHighRiskConfirm.api.command}）。高危操作可能造成不可逆的数据变更或删除，请核对参数后确认执行。`
            })()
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

      {/* 业务变量管理弹窗 */}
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

      {/* cURL 反向导入弹窗 */}
      <ImportCurlModal
        open={isImportCurlOpen}
        onClose={() => setIsImportCurlOpen(false)}
        onImport={(parsed) => {
          if (!activeApi) return
          const base = effectiveRequestDraft || createInitialOpenApiDraft(activeApi)
          const nextDraft = applyParsedCurlToDraft(parsed, base, activeApi)
          handleRequestDraftChange(nextDraft)
          if (isAdhocTab && currentTab) {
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

      {/* 多语言调用代码生成弹窗 */}
      <CodegenModal
        open={isCodegenOpen}
        onClose={() => setIsCodegenOpen(false)}
        maskedCurl={maskedCurlCommand}
        executableCurl={effectiveCurlCommand}
        hasRealCredentials={hasRealCredentials}
        onNotify={(type, message) => showToast({ type, message })}
      />
    </div>
  )
}

export default ApiWorkbenchPanel
