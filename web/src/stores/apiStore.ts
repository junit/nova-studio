import { create } from 'zustand'
import { getServiceMeta } from '@/lib/defaults'
import { readAppStorage, removeAppStorage, writeAppStorage } from '@/lib/storage'
import { extractApiError } from '@/lib/http'
import {
  classifyInvokeResponse,
  createInitialRequestDraft,
  getDefaultRequestTab,
  OpenApiRequestDraft,
  ProtocolCapabilities,
  RequestDraft,
  resolveApiProtocol,
  resolveProtocolCapabilities,
  sanitizeDraftForStorage,
  sanitizeJsonTextForStorage,
  sanitizeUrlForStorage,
} from '@/lib/workbench-protocol'
import type { AssertionRule } from '@/lib/workbench-assertions'

export interface ApiSchemaConstraints {
  minimum?: number
  maximum?: number
  exclusiveMinimum?: number
  exclusiveMaximum?: number
  minLength?: number
  maxLength?: number
  pattern?: string
  minItems?: number
  maxItems?: number
  uniqueItems?: boolean
  multipleOf?: number
}

export interface ApiSchemaDiscriminator {
  property_name: string
  mapping?: Record<string, string>
}

export interface ApiSchemaVariant {
  title: string
  type: string
  description?: string
  format?: string
  enum?: any[]
  nullable?: boolean
  constraints?: ApiSchemaConstraints
  fields?: ApiField[]
  item_schema?: ApiItemSchema
  additional_properties?: boolean | Record<string, any>
  sample?: any
}

export interface ApiItemSchema {
  type?: string
  struct_name?: string
  fields?: ApiField[]
  format?: string
  enum?: any[]
  nullable?: boolean
  constraints?: ApiSchemaConstraints
  additional_properties?: boolean | Record<string, any>
  item_schema?: ApiItemSchema
  variants?: ApiSchemaVariant[]
  discriminator?: ApiSchemaDiscriminator
}

export interface ApiField {
  name: string
  label: string
  type: string
  required: boolean
  default: any
  placeholder: string
  help_text: string
  aliases: string[]
  enum?: any[]
  format?: string
  location?: string
  style?: string
  explode?: boolean
  nullable?: boolean
  read_only?: boolean
  write_only?: boolean
  deprecated?: boolean
  additional_properties?: boolean | Record<string, any>
  constraints?: ApiSchemaConstraints
  variants?: ApiSchemaVariant[]
  discriminator?: ApiSchemaDiscriminator
  struct_name?: string
  sub_fields?: ApiField[]
  item_schema?: ApiItemSchema
}

export interface OpenApiMediaTypeSpec {
  media_type: string
  body_mode: string
  schema_type?: string
  sample?: any
  fields?: ApiField[]
  item_schema?: ApiItemSchema
  additional_properties?: boolean | Record<string, any>
  variants?: ApiSchemaVariant[]
  discriminator?: ApiSchemaDiscriminator
}

export interface ApiMeta {
  api_id: string
  name: string
  service_type?: string
  category: string
  subcategory: string
  path?: string[]
  doc_id?: number
  service_name: string
  command: string
  raw_command?: string
  action?: string
  version?: string
  endpoint?: string
  doc_url: string
  description: string
  is_high_risk?: boolean
  protocol?: string
  protocol_id?: string
  style?: string
  http_method?: string
  path_template?: string
  param_locations?: Record<string, string>
  access_level?: string
  request_content_type?: string
  request_body_mode?: string
  request_body_schema_type?: string
  request_body_sample?: any
  request_body_item_schema?: ApiItemSchema
  request_body_additional_properties?: boolean | Record<string, any>
  request_body_variants?: ApiSchemaVariant[]
  request_body_discriminator?: ApiSchemaDiscriminator
  request_media_types?: OpenApiMediaTypeSpec[]
  response_media_types?: string[]
  response_specs?: Array<Record<string, any>>
  rpc_profile?: Record<string, any>
  security_requirements?: Array<
    | {
        name: string
        type?: string
        scheme?: string
        in?: string
        param_name?: string
        scopes?: string[]
      }
    | Record<string, string[]>
  >
  fields: ApiField[]
  sample_payload: Record<string, any>
}

export function normalizeApiTreeSegments(
  api: ApiMeta,
  service?: CloudService | null
): string[] {
  let segments =
    api.path && api.path.length > 0
      ? [...api.path]
      : ([api.category || '其它分类', api.subcategory].filter(Boolean) as string[])

  const isOpenApi = (api.protocol || '').toLowerCase() === 'openapi'
  if (isOpenApi && segments.length > 1 && segments[segments.length - 1] === '常规') {
    segments = segments.slice(0, -1)
  }

  if (segments.length === 0) {
    segments = ['其它分类']
  }

  if (
    segments.length > 1 &&
    service &&
    (segments[0] === service.name ||
      segments[0] === service.shortName ||
      (service.shortName && service.tag && segments[0] === `${service.shortName} (${service.tag})`))
  ) {
    segments = segments.slice(1)
  }

  return segments
}

export function getCleanApiName(name: string, command?: string, action?: string): string {
  if (!name) return ''
  const target = (action || command || '').trim()
  if (target) {
    const reg = new RegExp(`\\s*[\\(（]${target}[\\)）]\\s*$`, 'i')
    if (reg.test(name)) {
      return name.replace(reg, '').trim()
    }
  }
  return name.replace(/\s*[\(（][a-zA-Z0-9_]+[\)）]\s*$/, '').trim()
}

export interface OpenApiEnvSummary {
  id: string
  name: string
  tag: string
  base_url: string
  auth_type: string
  auth_config?: Record<string, any>
  has_credentials?: boolean
  is_active?: boolean
  region?: string
  provider_profile_id?: string
}

export interface CloudService {
  id: string
  name: string
  shortName: string
  tag: string
  description: string
  iconName: 'message' | 'video' | 'cloud'
  badgeColor: string
  docUrl?: string
  baseUrl?: string
  protocol?: 'rest' | 'api3' | 'openapi' | 'aliyun_acs3' | 'custom_http_rpc'
  protocolId?: string
  provider?: string
  capabilities?: ProtocolCapabilities
  default_version?: string
  api_count?: number
  businessGroup?: string
  tags?: string[]
  activeEnvId?: string
  activeEnvName?: string
  activeEnvTag?: string
  environments?: OpenApiEnvSummary[]
}

export const DEFAULT_CLOUD_SERVICES: CloudService[] = [
  {
    id: 'im',
    name: '即时通信 IM',
    shortName: 'IM',
    tag: 'TIM',
    description: '单聊/群聊/全员推送/会话与资料管理等全量 REST 接口',
    iconName: 'message',
    badgeColor: 'blue',
    docUrl: 'https://cloud.tencent.com/document/product/269/1520',
    protocol: 'rest',
  },
  {
    id: 'live',
    name: '云直播 (CSS)',
    shortName: '云直播',
    tag: 'CSS',
    description: '流管理/导播台/数字人/转码录制等全量 API 3.0 接口',
    iconName: 'video',
    badgeColor: 'emerald',
    docUrl: 'https://cloud.tencent.com/document/product/267/20455',
    protocol: 'api3',
  },
]

export interface InvokeHistoryItem {
  id: string
  timeStr: string
  timestamp: number
  isOk: boolean
  actionStatus: string
  errorCode: number | string
  httpStatus?: number
  statusLabel?: string
  costMs: number
  dryRun: boolean
  payload: Record<string, any>
  response: any
  requestDraftSnapshot?: RequestDraft
  adhocUrl?: string
  adhocMethod?: string
}

export type WorkbenchRequestTab = 'params' | 'body' | 'headers' | 'cookies' | 'auth' | 'assertions' | 'docs'
export type WorkbenchResponseTab = 'pretty' | 'assertions' | 'headers' | 'cookies' | 'sent' | 'curl' | 'raw'

export interface UnifiedProviderProfile {
  profile_id: string
  provider: string
  name: string
  tag: string
  visibility: 'tenant' | 'personal' | string
  region: string
  endpoint: string
  auth_scheme: string
  auth_config?: Record<string, any>
  is_active: boolean
  has_credentials: boolean
  selectable?: boolean
}

export interface UnifiedServiceEnvironment {
  service_id: string
  env_id: string
  protocol_id: string
  name: string
  tag: string
  provider_profile_id?: string
  endpoint: string
  region: string
  auth_scheme: string
  is_active: boolean
  has_credentials: boolean
  selectable?: boolean
}

export interface ApiTab {
  id: string
  apiId: string
  api: ApiMeta
  formData: Record<string, any>
  jsonText: string
  jsonError: string | null
  requestDraft?: RequestDraft
  isModified: boolean
  requestTab: WorkbenchRequestTab
  bodyMode: 'form' | 'json'
  responseTab: WorkbenchResponseTab
  invokeResponse: any
  invokeHistory?: InvokeHistoryItem[]
  isInvoking: boolean
  dataVersion?: number
  assertions?: AssertionRule[]
  isAdhoc?: boolean
  adhocUrl?: string
  adhocMethod?: string
}

export interface ToastMessage {
  id: string
  type?: 'success' | 'info' | 'warning' | 'error'
  message: string
  actionLabel?: string
  onAction?: () => void
}

export type SettingsSection = 'services' | 'accounts' | 'mcp_server' | 'extensions' | 'model' | 'network' | 'security' | 'sandbox' | 'evals'

export interface SettingsNavigationTarget {
  section?: SettingsSection
  serviceId?: string
  subTab?: string
  extensionAssetId?: string
  openDeployment?: boolean
}

interface ApiState {
  apis: ApiMeta[]
  activeApi: ApiMeta | null
  tabs: ApiTab[]
  activeTabId: string | null
  toast: ToastMessage | null
  searchQuery: string
  openCategories: Record<string, boolean>
  isInvoking: boolean
  invokeResponse: any
  isSidebarOpen: boolean
  sidebarWidth: number
  workbenchOrientation: 'vertical' | 'horizontal'
  isPreviewMode: boolean
  activeServiceId: string
  cloudServices: CloudService[]
  protocolCapabilities: Record<string, ProtocolCapabilities>
  unifiedProviderProfiles: UnifiedProviderProfile[]
  unifiedServiceEnvs: UnifiedServiceEnvironment[]
  settingsTarget: SettingsNavigationTarget | null
  settingsDirty: boolean
  serviceConfigRevision: number
  loadedServices: Record<string, boolean>
  loadingServiceApis: Record<string, boolean>
  attemptedServices: Record<string, boolean>
  allApisLoaded: boolean

  fetchServices: () => Promise<void>
  fetchProtocolCapabilities: () => Promise<void>
  fetchUnifiedEnvironments: () => Promise<void>
  setSettingsTarget: (target: SettingsNavigationTarget | null) => void
  clearSettingsTarget: () => void
  setSettingsDirty: (dirty: boolean) => void
  bumpServiceConfigRevision: () => void
  setActiveServiceId: (serviceId: string) => void
  fetchServiceApis: (serviceId: string, opts?: { force?: boolean }) => Promise<ApiMeta[]>
  ensureAllApisLoaded: (opts?: { force?: boolean }) => Promise<ApiMeta[]>
  fetchApis: (serviceId?: string) => Promise<void>
  setActiveApi: (api: ApiMeta) => void
  openTab: (api: ApiMeta, overrides?: Partial<ApiTab>) => void
  openAdhocTab: (initial?: { url?: string; method?: string }) => void
  closeTab: (tabId: string) => void
  closeOtherTabs: (tabId: string) => void
  closeTabsToRight: (tabId: string) => void
  closeAllTabs: () => void
  setActiveTabId: (tabId: string) => void
  updateActiveTab: (updates: Partial<ApiTab>) => void
  updateTab: (tabId: string, updates: Partial<ApiTab>) => void
  showToast: (toast: Omit<ToastMessage, 'id'>, duration?: number) => void
  dismissToast: () => void

  setSearchQuery: (query: string) => void
  toggleCategory: (key: string) => void
  expandAll: () => void
  collapseAll: () => void
  expandAncestorsForApi: (api: ApiMeta) => void
  toggleSidebar: () => void
  setSidebarOpen: (open: boolean) => void
  setSidebarWidth: (width: number) => void
  setWorkbenchOrientation: (orientation: 'vertical' | 'horizontal') => void
  setPreviewMode: (enabled: boolean) => void
  togglePreviewMode: () => void
  recentApiIds: string[]
  getRecentApis: () => ApiMeta[]
  getFrequentApis: () => ApiMeta[]
  invokeSingleApi: (
    apiId: string,
    payload: Record<string, any>,
    dryRun?: boolean,
    options?: {
      confirmHighRisk?: boolean
      approvedHighRiskPaths?: string[]
      requestOptions?: Record<string, any>
      serviceId?: string
      envId?: string
      timeoutSec?: number
      adhocUrl?: string
      adhocMethod?: string
    }
  ) => Promise<any>
  cancelSingleApi: (tabId?: string) => void
  clearTabInvokeHistory: (tabId: string) => void
  restoreTabInvokeHistory: (tabId: string, historyItem: InvokeHistoryItem, restorePayload?: boolean) => void
}

// Active in-flight fetch AbortControllers keyed by tabId (or '__global__')
const activeAbortControllers = new Map<string, AbortController>()

function abortTabRequest(tabId: string) {
  const ctrl = activeAbortControllers.get(tabId)
  if (ctrl) {
    activeAbortControllers.delete(tabId)
    ctrl.abort()
  }
}

// 模糊子序列判定 (如: amw 匹配 admin_msgwithdraw)
function isSubsequence(sub: string, str: string): boolean {
  let s = 0, t = 0
  while (s < sub.length && t < str.length) {
    if (sub[s] === str[t]) s++
    t++
  }
  return s === sub.length
}

/**
 * 智能单输入框多维自适应匹配:
 * 1. 严格全字匹配 (精确命令、ID、中文名)
 * 2. 引号精确搜索 ("admin_msgwithdraw")
 * 3. 连续子串高优先级命中
 * 4. 多词分词并集/交集命中
 * 5. 首字母/子序列缩写匹配 (如 amw, c2c)
 */
export function smartMatchApi(api: ApiMeta, query: string): boolean {
  const q = query.trim().toLowerCase()
  if (!q) return true

  const name = (api.name || '').toLowerCase()
  const cmd = (api.command || '').toLowerCase()
  const id = (api.api_id || '').toLowerCase()
  const desc = (api.description || '').toLowerCase()
  const subcat = (api.subcategory || '').toLowerCase()
  const cat = (api.category || '').toLowerCase()
  const pathTpl = (api.path_template || '').toLowerCase()
  const method = (api.http_method || '').toLowerCase()
  const docId = String(api.doc_id || '')

  // 1. 引号精确子串匹配: 例如 "msgwithdraw"
  if (q.startsWith('"') && q.endsWith('"') && q.length > 2) {
    const raw = q.slice(1, -1)
    return name.includes(raw) || cmd.includes(raw) || id.includes(raw) || pathTpl.includes(raw) || docId === raw
  }

  // 2. 精确全词或文档 ID 命中
  if (
    cmd === q ||
    id === q ||
    name === q ||
    subcat === q ||
    cat === q ||
    pathTpl === q ||
    method === q ||
    cmd.endsWith('/' + q) ||
    docId === q
  ) {
    return true
  }

  // 3. 连续子串匹配
  if (
    cmd.includes(q) ||
    name.includes(q) ||
    id.includes(q) ||
    pathTpl.includes(q) ||
    method.includes(q) ||
    subcat.includes(q) ||
    cat.includes(q) ||
    desc.includes(q) ||
    docId.includes(q)
  ) {
    return true
  }

  // 4. 多词分词匹配 (空格分隔各词均在语料库中出现)
  const tokens = q.split(/\s+/).filter(Boolean)
  if (tokens.length > 1) {
    const corpus = `${name} ${cmd} ${id} ${pathTpl} ${method} ${desc} ${subcat} ${cat} ${docId}`
    if (tokens.every(token => corpus.includes(token))) {
      return true
    }
  }

  // 5. 缩写/模糊子序列匹配 (如 amw 匹配 admin_msgwithdraw, c2c 匹配 c2c_msg_withdraw)
  if (isSubsequence(q, cmd) || isSubsequence(q, name) || isSubsequence(q, id) || isSubsequence(q, pathTpl)) {
    return true
  }

  return false
}

export function initializeFormData(api: ApiMeta): Record<string, any> {
  const result: Record<string, any> = { ...(api.sample_payload || {}) }

type SampleExtractor = (sample: Record<string, any>) => any

const SAMPLE_FIELD_EXTRACTORS: Record<string, SampleExtractor[]> = {
  Text: [
    (s) => s?.MsgBody?.[0]?.MsgContent?.Text,
    (s) => s?.Content,
  ],
  content: [(s) => s?.MsgBody?.[0]?.MsgContent?.Text],
  NewText: [(s) => s?.MsgBody?.[0]?.MsgContent?.Text],
  Tags: [(s) => s?.UserTags?.[0]?.Tags],
  Member_Accounts: [
    (s) => (Array.isArray(s?.MemberList) ? s.MemberList.map((m: any) => m.Member_Account) : undefined),
  ],
  Nick: [(s) => s?.ProfileItem?.find?.((p: any) => p.Tag === 'Tag_Profile_IM_Nick')?.Value],
  FaceUrl: [(s) => s?.ProfileItem?.find?.((p: any) => p.Tag === 'Tag_Profile_IM_Image')?.Value],
  SelfSignature: [
    (s) => s?.ProfileItem?.find?.((p: any) => p.Tag === 'Tag_Profile_IM_SelfSignature')?.Value,
  ],
  MsgSeq: [(s) => s?.MsgSeqList?.[0]?.MsgSeq],
  Key: [(s) => s?.ExtensionList?.[0]?.Key],
  Value: [(s) => s?.ExtensionList?.[0]?.Value],
}

function extractSampleFieldValue(
  sample: Record<string, any> | undefined,
  field: ApiField,
  isOpenApi: boolean
): any {
  if (!isOpenApi && sample) {
    const extractors = SAMPLE_FIELD_EXTRACTORS[field.name]
    if (extractors) {
      for (const extract of extractors) {
        const value = extract(sample)
        if (value !== undefined) return value
      }
    }
  }
  return field.default !== undefined && field.default !== null ? field.default : undefined
}

  const apiProto = resolveApiProtocol(api)
  const isOpenApi = apiProto === 'openapi'
  const isPartitionedHttp = isOpenApi || apiProto === 'aliyun_acs3' || apiProto === 'custom_http_rpc'
  // 针对有定义 fields 的接口，根据 fields 进行字段智能补全与映射
  if (api.fields && api.fields.length > 0) {
    for (const f of api.fields) {
      if (result[f.name] !== undefined) {
        continue
      }
      const extracted = extractSampleFieldValue(api.sample_payload, f, isPartitionedHttp)
      if (extracted !== undefined) {
        result[f.name] = extracted
      }
    }
  }
  return result
}

function getLocalApiHistory(apiId: string): InvokeHistoryItem[] {
  try {
    const raw = readAppStorage(localStorage, `api_hist_${apiId}`)
    return raw ? JSON.parse(raw) : []
  } catch {
    return []
  }
}

import { sanitizeInvokeResponseForStorage } from '@/lib/storage-sanitize'
export { sanitizeInvokeResponseForStorage }

function saveLocalApiHistory(apiId: string, history: InvokeHistoryItem[]) {
  try {
    const sanitized = history.slice(0, 15).map((item) => ({
      ...item,
      payload: sanitizeInvokeResponseForStorage(item.payload) as Record<string, any>,
      response: sanitizeInvokeResponseForStorage(item.response),
      requestDraftSnapshot: sanitizeDraftForStorage(item.requestDraftSnapshot),
      ...(item.adhocUrl !== undefined ? { adhocUrl: sanitizeUrlForStorage(item.adhocUrl) } : {}),
    }))
    writeAppStorage(localStorage, `api_hist_${apiId}`, JSON.stringify(sanitized))
  } catch (e) {
    console.error('Failed to save api history to localStorage', e)
  }
}

function clearLocalApiHistory(apiId: string) {
  try {
    removeAppStorage(localStorage, `api_hist_${apiId}`)
  } catch {}
}

export const CORE_FREQUENT_API_IDS = [
  'c2c_send_msg',          // 单发单聊消息
  'group_send_msg',        // 在群组中发送普通消息
  'group_get_info',        // 获取群详细资料
  'profile_portrait_get',  // 拉取资料
  'group_forbid_send_msg', // 批量禁言和取消禁言
  'c2c_msg_withdraw',      // 撤回单聊消息
]

function getRecentApiIds(): string[] {
  try {
    const raw = readAppStorage(localStorage, 'recent_api_ids')
    return raw ? JSON.parse(raw) : []
  } catch {
    return []
  }
}

function recordRecentApiId(apiId: string) {
  try {
    const list = getRecentApiIds().filter((id) => id !== apiId)
    const updated = [apiId, ...list].slice(0, 20)
    writeAppStorage(localStorage, 'recent_api_ids', JSON.stringify(updated))
  } catch {}
}

interface PersistedTabDraft {
  formData?: Record<string, any>
  jsonText?: string
  requestDraft?: RequestDraft
  isModified?: boolean
  requestTab?: WorkbenchRequestTab
  bodyMode?: 'form' | 'json'
  responseTab?: WorkbenchResponseTab
  assertions?: AssertionRule[]
  isAdhoc?: boolean
  adhocUrl?: string
  adhocMethod?: string
  adhocApi?: ApiMeta
}

interface PersistedTabsState {
  tabIds: string[]
  activeTabId: string | null
  drafts?: Record<string, PersistedTabDraft>
}

function getPersistedTabsState(): PersistedTabsState {
  try {
    const raw = readAppStorage(localStorage, 'open_tabs_state')
    if (raw) {
      const data = JSON.parse(raw)
      return {
        tabIds: Array.isArray(data.tabIds) ? data.tabIds : [],
        activeTabId: data.activeTabId || null,
        drafts: data.drafts || {},
      }
    }
  } catch {}
  return { tabIds: [], activeTabId: null, drafts: {} }
}

function savePersistedTabsState(tabs: ApiTab[], activeTabId: string | null) {
  try {
    const drafts: Record<string, PersistedTabDraft> = {}
    tabs.forEach((t) => {
      const syncedDraft = sanitizeDraftForStorage(t.requestDraft)
      drafts[t.apiId] = {
        formData: sanitizeInvokeResponseForStorage(t.formData) as Record<string, any>,
        jsonText: sanitizeJsonTextForStorage(t.jsonText),
        requestDraft: syncedDraft,
        isModified: t.isModified,
        requestTab: t.requestTab,
        bodyMode: t.bodyMode,
        responseTab: t.responseTab,
        assertions: Array.isArray(t.assertions) ? t.assertions : undefined,
        ...(t.isAdhoc
          ? {
              isAdhoc: true,
              adhocUrl: sanitizeUrlForStorage(t.adhocUrl || ''),
              adhocMethod: t.adhocMethod || 'GET',
              adhocApi: t.api,
            }
          : {}),
      }
    })
    const state: PersistedTabsState = {
      tabIds: tabs.map((t) => t.apiId),
      activeTabId,
      drafts,
    }
    writeAppStorage(localStorage, 'open_tabs_state', JSON.stringify(state))
  } catch {}
}

function getApiCallCounts(): Record<string, number> {
  try {
    const raw = readAppStorage(localStorage, 'api_call_counts')
    return raw ? JSON.parse(raw) : {}
  } catch {
    return {}
  }
}

function incrementApiCallCount(apiId: string) {
  try {
    const counts = getApiCallCounts()
    counts[apiId] = (counts[apiId] || 0) + 1
    writeAppStorage(localStorage, 'api_call_counts', JSON.stringify(counts))
  } catch {}
}

function createTabFromApi(api: ApiMeta): ApiTab {
  const initialData = initializeFormData(api)
  const savedHistory = getLocalApiHistory(api.api_id)
  const lastHistory = savedHistory[0] || null
  const caps = resolveProtocolCapabilities(api)
  const usesPartitioned =
    caps.supports_path_params || caps.supports_query_params || caps.supports_custom_headers
  const draft = usesPartitioned ? createInitialRequestDraft(api, caps) : undefined

  return {
    id: api.api_id,
    apiId: api.api_id,
    api,
    formData: initialData,
    jsonText: JSON.stringify(initialData, null, 2),
    jsonError: null,
    requestDraft: draft,
    isModified: false,
    requestTab: getDefaultRequestTab(api),
    bodyMode: 'form',
    responseTab: 'pretty',
    invokeResponse: lastHistory ? lastHistory.response : null,
    invokeHistory: savedHistory,
    isInvoking: false,
    dataVersion: Date.now(),
  }
}

const inFlightServiceRequests = new Map<string, Promise<ApiMeta[]>>()
let inFlightAllApisRequest: Promise<ApiMeta[]> | null = null

export const useApiStore = create<ApiState>((set, get) => ({
  apis: [],
  activeApi: null,
  tabs: [],
  activeTabId: (typeof localStorage !== 'undefined' ? getPersistedTabsState().activeTabId : null),
  toast: null,
  searchQuery: '',
  openCategories: {}, // 默认收起全部
  isInvoking: false,
  invokeResponse: null,
  isSidebarOpen: typeof window !== 'undefined' ? window.innerWidth >= 1024 : true, // 大屏默认展开，小屏/移动端默认收起
  sidebarWidth: (() => {
    if (typeof localStorage === 'undefined') return 320
    try {
      const saved = Number(readAppStorage(localStorage, 'sidebar_width'))
      if (Number.isFinite(saved) && saved >= 240 && saved <= 520) return Math.round(saved)
    } catch {}
    return 320
  })(),
  workbenchOrientation: (() => {
    if (typeof localStorage === 'undefined') return 'vertical'
    try {
      const saved = readAppStorage(localStorage, 'workbench_split_orientation')
      if (saved === 'horizontal' || saved === 'vertical') return saved
    } catch {}
    return 'vertical'
  })() as 'vertical' | 'horizontal',
  isPreviewMode: false,
  activeServiceId: (typeof localStorage !== 'undefined' && readAppStorage(localStorage, 'active_service')) || 'im',
  cloudServices: DEFAULT_CLOUD_SERVICES,
  protocolCapabilities: {},
  unifiedProviderProfiles: [],
  unifiedServiceEnvs: [],
  settingsTarget: null,
  settingsDirty: false,
  serviceConfigRevision: 0,
  loadedServices: {},
  loadingServiceApis: {},
  attemptedServices: {},
  allApisLoaded: false,
  recentApiIds: getRecentApiIds(),

  fetchServices: async () => {
    try {
      const res = await fetch('/api/services')
      const json = await res.json()
      if (json.status === 'success' && Array.isArray(json.data) && json.data.length > 0) {
        const merged: CloudService[] = json.data.map((srv: any) => {
          const fallback = DEFAULT_CLOUD_SERVICES.find((d) => d.id === srv.id)
          return {
            ...getServiceMeta(DEFAULT_CLOUD_SERVICES, srv.id),
            id: srv.id,
            name: srv.name || fallback?.name || srv.id.toUpperCase(),
            shortName: srv.short_name || srv.shortName || fallback?.shortName || srv.name || srv.id.toUpperCase(),
            tag: srv.tag || fallback?.tag || srv.id.toUpperCase(),
            description: srv.description || fallback?.description || '',
            iconName: (srv.icon_name || fallback?.iconName || 'cloud') as any,
            badgeColor: srv.badge_color || fallback?.badgeColor || 'purple',
            docUrl: srv.doc_url || fallback?.docUrl,
            baseUrl: srv.base_url || srv.baseUrl || '',
            protocol: srv.protocol || fallback?.protocol || (srv.id === 'im' ? 'rest' : 'api3'),
            protocolId: srv.protocol_id || srv.protocolId || undefined,
            provider: srv.provider || srv.capabilities?.provider || undefined,
            capabilities: srv.capabilities || undefined,
            default_version: srv.default_version ?? fallback?.default_version ?? '',
            api_count: typeof srv.api_count === 'number' ? srv.api_count : undefined,
            businessGroup: srv.business_group ?? srv.businessGroup ?? '',
            tags: Array.isArray(srv.tags) ? srv.tags : [],
            activeEnvId: srv.active_env_id ?? srv.activeEnvId ?? undefined,
            activeEnvName: srv.active_env_name ?? srv.activeEnvName ?? undefined,
            activeEnvTag: srv.active_env_tag ?? srv.activeEnvTag ?? undefined,
            environments: Array.isArray(srv.environments) ? srv.environments : undefined,
          }
        })
        set({ cloudServices: merged })

        // 若某些服务已被移除（例如已删除的 OpenAPI 服务），清理其悬空标签页并平滑回退当前服务；临时请求标签始终保留
        const validServiceIds = new Set(merged.map((s) => s.id))
        const stateAfterServices = get()
        const survivingTabs = stateAfterServices.tabs.filter(
          (t) =>
            t.isAdhoc ||
            t.api.service_type === '__adhoc__' ||
            validServiceIds.has(t.api.service_type || 'im')
        )
        if (survivingTabs.length !== stateAfterServices.tabs.length) {
          const activeStillExists = survivingTabs.some((t) => t.id === stateAfterServices.activeTabId)
          const fallbackTab = activeStillExists
            ? survivingTabs.find((t) => t.id === stateAfterServices.activeTabId) || null
            : survivingTabs[survivingTabs.length - 1] || null
          const nextTabId = fallbackTab ? fallbackTab.id : null
          savePersistedTabsState(survivingTabs, nextTabId)
          set({
            tabs: survivingTabs,
            activeTabId: nextTabId,
            activeApi: fallbackTab ? fallbackTab.api : null,
            invokeResponse: fallbackTab ? fallbackTab.invokeResponse ?? null : null,
          })
        }
        const currentSid = get().activeServiceId
        if (currentSid && !validServiceIds.has(currentSid)) {
          const fallbackSid = merged.some((s) => s.id === 'im') ? 'im' : merged[0].id
          get().setActiveServiceId(fallbackSid)
        }
      }
    } catch (e) {
      console.warn('Failed to fetch dynamic services, using default fallback', e)
    }
  },

  setSettingsTarget: (target) => set({ settingsTarget: target }),
  clearSettingsTarget: () => set({ settingsTarget: null }),
  setSettingsDirty: (dirty) => set({ settingsDirty: dirty }),
  bumpServiceConfigRevision: () =>
    set((state) => ({ serviceConfigRevision: state.serviceConfigRevision + 1 })),

  fetchProtocolCapabilities: async () => {
    try {
      const res = await fetch('/api/protocols/capabilities')
      const json = await res.json()
      if (json.status === 'success' && Array.isArray(json.data)) {
        const map: Record<string, ProtocolCapabilities> = {}
        for (const item of json.data) {
          if (item?.protocol_id) {
            map[String(item.protocol_id)] = item as ProtocolCapabilities
          }
        }
        set({ protocolCapabilities: map })
      }
    } catch {}
  },

  fetchUnifiedEnvironments: async () => {
    try {
      const res = await fetch('/api/protocols/environments')
      const json = await res.json()
      if (json.status === 'success' && json.data) {
        set({
          unifiedProviderProfiles: Array.isArray(json.data.provider_profiles)
            ? json.data.provider_profiles
            : [],
          unifiedServiceEnvs: Array.isArray(json.data.service_environments)
            ? json.data.service_environments
            : [],
        })
      }
    } catch {}
  },

  fetchServiceApis: async (serviceId: string, opts?: { force?: boolean }) => {
    const targetSid = serviceId || 'im'
    if (!opts?.force && get().loadedServices[targetSid]) {
      return get().apis.filter((a) => (a.service_type || 'im') === targetSid)
    }
    const existingFlight = !opts?.force ? inFlightServiceRequests.get(targetSid) : undefined
    if (existingFlight) {
      return existingFlight
    }

    const reqPromise = (async (): Promise<ApiMeta[]> => {
      set((state) => ({
        loadingServiceApis: { ...state.loadingServiceApis, [targetSid]: true },
      }))
      try {
        const res = await fetch(`/api/apis?service=${encodeURIComponent(targetSid)}`)
        const json = await res.json()
        if (json.status !== 'success' || !Array.isArray(json.data)) {
          return get().apis.filter((a) => (a.service_type || 'im') === targetSid)
        }
        const cleanedSlice: ApiMeta[] = (json.data as ApiMeta[]).map((a) => ({
          ...a,
          service_type: a.service_type || targetSid,
          name: getCleanApiName(a.name, a.command, a.action),
        }))

        const stateNow = get()
        const preservedOthers = stateNow.apis.filter((a) => (a.service_type || 'im') !== targetSid)
        const mergedApis = [...preservedOthers, ...cleanedSlice]

        // 同步刷新当前服务已打开标签页的 API 元数据（例如 OpenAPI 切换环境或重新同步 Spec 后）
        const freshById = new Map(cleanedSlice.map((a) => [a.api_id, a]))
        const persisted = typeof localStorage !== 'undefined' ? getPersistedTabsState() : { tabIds: [], activeTabId: null, drafts: {} }
        let nextTabs = stateNow.tabs.map((tab) => {
          if ((tab.api.service_type || 'im') !== targetSid) return tab
          const updated = freshById.get(tab.apiId)
          return updated ? { ...tab, api: updated } : tab
        })
        if (persisted.tabIds.length > 0) {
          for (const tid of persisted.tabIds) {
            if (nextTabs.some((t) => t.apiId === tid || t.id === tid)) continue
            const draft = persisted.drafts?.[tid]
            if (draft?.isAdhoc && draft.adhocApi) {
              const adhocTab = createTabFromApi(draft.adhocApi)
              if (draft.formData) adhocTab.formData = draft.formData
              if (draft.jsonText) adhocTab.jsonText = draft.jsonText
              if (draft.requestDraft) adhocTab.requestDraft = draft.requestDraft
              if (draft.isModified !== undefined) adhocTab.isModified = draft.isModified
              if (draft.requestTab) adhocTab.requestTab = draft.requestTab
              if (draft.bodyMode) adhocTab.bodyMode = draft.bodyMode
              if (draft.responseTab) adhocTab.responseTab = draft.responseTab
              if (Array.isArray(draft.assertions)) adhocTab.assertions = draft.assertions
              adhocTab.isAdhoc = true
              adhocTab.adhocUrl = draft.adhocUrl || ''
              adhocTab.adhocMethod = draft.adhocMethod || 'GET'
              nextTabs.push(adhocTab)
              continue
            }
            const matched = freshById.get(tid)
            if (matched) {
              const tab = createTabFromApi(matched)
              if (draft) {
                if (draft.formData) tab.formData = draft.formData
                if (draft.jsonText) tab.jsonText = draft.jsonText
                if (draft.requestDraft) {
                  tab.requestDraft = draft.requestDraft
                }
                if (draft.isModified !== undefined) tab.isModified = draft.isModified
                if (draft.requestTab) tab.requestTab = draft.requestTab
                if (draft.bodyMode) tab.bodyMode = draft.bodyMode
                if (draft.responseTab) tab.responseTab = draft.responseTab
                if (Array.isArray(draft.assertions)) tab.assertions = draft.assertions
              }
              nextTabs.push(tab)
            }
          }
        }

        let nextActiveTabId = stateNow.activeTabId
        const refreshedActiveTab = nextTabs.find((t) => t.id === nextActiveTabId) || null
        let nextActiveApi = refreshedActiveTab
          ? refreshedActiveTab.api
          : stateNow.activeApi && (stateNow.activeApi.service_type || 'im') === targetSid
          ? freshById.get(stateNow.activeApi.api_id) || stateNow.activeApi
          : stateNow.activeApi
        let nextInvokeResponse = stateNow.invokeResponse

        if (get().activeServiceId === targetSid) {
          const serviceTabs = nextTabs.filter((t) => (t.api.service_type || 'im') === targetSid)
          const currentTab = nextTabs.find((t) => t.id === nextActiveTabId)
          if (!currentTab || (currentTab.api.service_type || 'im') !== targetSid) {
            let chosenTab: ApiTab | null = null
            if (persisted.activeTabId) {
              chosenTab =
                serviceTabs.find(
                  (t) => t.apiId === persisted.activeTabId || t.id === persisted.activeTabId
                ) || null
            }
            if (!chosenTab && serviceTabs.length > 0) {
              chosenTab = serviceTabs[serviceTabs.length - 1]
            }
            if (!chosenTab) {
              const defaultApi =
                (targetSid === 'im' ? cleanedSlice.find((a) => a.api_id === 'c2c_send_msg') : undefined) ||
                cleanedSlice[0]
              if (defaultApi) {
                chosenTab = createTabFromApi(defaultApi)
                nextTabs.push(chosenTab)
              }
            }
            if (chosenTab) {
              nextActiveTabId = chosenTab.id
              nextActiveApi = chosenTab.api
              nextInvokeResponse = chosenTab.invokeResponse ?? null
            }
          }
        }

        savePersistedTabsState(nextTabs, nextActiveTabId)
        set((state) => ({
          apis: mergedApis,
          tabs: nextTabs,
          activeTabId: nextActiveTabId,
          activeApi: nextActiveApi,
          invokeResponse: nextInvokeResponse,
          loadedServices: { ...state.loadedServices, [targetSid]: true },
          loadingServiceApis: { ...state.loadingServiceApis, [targetSid]: false },
          attemptedServices: { ...state.attemptedServices, [targetSid]: true },
          recentApiIds: getRecentApiIds(),
        }))
        return cleanedSlice
      } catch (e) {
        console.error(`Failed to fetch APIs for service ${targetSid}`, e)
        set((state) => ({
          loadingServiceApis: { ...state.loadingServiceApis, [targetSid]: false },
          attemptedServices: { ...state.attemptedServices, [targetSid]: true },
        }))
        return get().apis.filter((a) => (a.service_type || 'im') === targetSid)
      } finally {
        if (inFlightServiceRequests.get(targetSid) === reqPromise) {
          inFlightServiceRequests.delete(targetSid)
        }
      }
    })()

    inFlightServiceRequests.set(targetSid, reqPromise)
    return reqPromise
  },

  ensureAllApisLoaded: async (opts?: { force?: boolean }) => {
    if (!opts?.force && get().allApisLoaded) {
      return get().apis
    }
    if (!opts?.force && inFlightAllApisRequest) {
      return inFlightAllApisRequest
    }
    const reqPromise = (async (): Promise<ApiMeta[]> => {
      try {
        const res = await fetch('/api/apis')
        const json = await res.json()
        if (json.status !== 'success' || !Array.isArray(json.data)) {
          return get().apis
        }
        const cleanedAll: ApiMeta[] = (json.data as ApiMeta[]).map((a) => ({
          ...a,
          name: getCleanApiName(a.name, a.command, a.action),
        }))
        const nextLoaded: Record<string, boolean> = { ...get().loadedServices }
        for (const srv of get().cloudServices) {
          nextLoaded[srv.id] = true
        }
        for (const api of cleanedAll) {
          nextLoaded[api.service_type || 'im'] = true
        }
        const allById = new Map(cleanedAll.map((a) => [a.api_id, a]))
        const curState = get()
        const syncedTabs = curState.tabs.map((tab) => {
          const updated = allById.get(tab.apiId)
          return updated ? { ...tab, api: updated } : tab
        })
        const syncedActiveApi = curState.activeApi
          ? allById.get(curState.activeApi.api_id) || curState.activeApi
          : null
        set({
          apis: cleanedAll,
          tabs: syncedTabs,
          activeApi: syncedActiveApi,
          loadedServices: nextLoaded,
          attemptedServices: { ...curState.attemptedServices, ...nextLoaded },
          allApisLoaded: true,
        })
        return cleanedAll
      } catch (e) {
        console.error('Failed to load all APIs', e)
        return get().apis
      } finally {
        if (inFlightAllApisRequest === reqPromise) {
          inFlightAllApisRequest = null
        }
      }
    })()

    inFlightAllApisRequest = reqPromise
    return reqPromise
  },

  setActiveServiceId: (serviceId: string) => {
    if (typeof localStorage !== 'undefined') {
      try {
        writeAppStorage(localStorage, 'active_service', serviceId)
      } catch {}
    }

    const { tabs, apis, activeTabId, loadedServices } = get()
    const targetServiceTabs = tabs.filter((t) => (t.api.service_type || 'im') === serviceId)
    let nextActiveTabId = activeTabId
    let nextActiveApi = get().activeApi
    let newTabs = tabs

    // 若当前激活的 tab 不属于目标服务，切换激活 tab 为目标服务下的 tab
    const currentTab = tabs.find((t) => t.id === activeTabId)
    if (!currentTab || (currentTab.api.service_type || 'im') !== serviceId) {
      if (targetServiceTabs.length > 0) {
        const preferred = targetServiceTabs[targetServiceTabs.length - 1]
        nextActiveTabId = preferred.id
        nextActiveApi = preferred.api
        savePersistedTabsState(tabs, nextActiveTabId)
      } else {
        const serviceApis = apis.filter((a) => (a.service_type || 'im') === serviceId)
        const defaultApi =
          (serviceId === 'im' ? serviceApis.find((a) => a.api_id === 'c2c_send_msg') : undefined) ||
          serviceApis[0]
        if (defaultApi) {
          const newTab = createTabFromApi(defaultApi)
          newTabs = [...tabs, newTab]
          nextActiveTabId = newTab.id
          nextActiveApi = newTab.api
          savePersistedTabsState(newTabs, nextActiveTabId)
        }
      }
    }

    set({
      tabs: newTabs,
      activeServiceId: serviceId,
      activeTabId: nextActiveTabId,
      activeApi: nextActiveApi,
    })

    if (!loadedServices[serviceId]) {
      void get().fetchServiceApis(serviceId)
    }
  },

  getRecentApis: () => {
    const { apis, recentApiIds, activeServiceId } = get()
    const list: ApiMeta[] = []
    for (const rid of recentApiIds) {
      const a = apis.find((x) => x.api_id === rid && (x.service_type || 'im') === activeServiceId)
      if (a && !list.some((item) => item.api_id === a.api_id)) {
        list.push(a)
      }
    }
    return list
  },

  getFrequentApis: () => {
    const { apis, activeServiceId } = get()
    const serviceApis = apis.filter((x) => (x.service_type || 'im') === activeServiceId)
    const counts = getApiCallCounts()
    // 找出当前服务有实际调用记录且频次最高的接口
    const sortedByUsage = Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .map(([id]) => serviceApis.find((x) => x.api_id === id))
      .filter((x): x is ApiMeta => Boolean(x))

    // IM 服务结合官方核心常用高频接口，其余服务从当前服务接口列表补足
    const fallbackApis =
      activeServiceId === 'im'
        ? CORE_FREQUENT_API_IDS.map((id) => serviceApis.find((x) => x.api_id === id)).filter(
            (x): x is ApiMeta => Boolean(x)
          )
        : serviceApis

    // 合并去重并截取前 6 个
    const result: ApiMeta[] = []
    const seen = new Set<string>()
    for (const a of [...sortedByUsage, ...fallbackApis]) {
      if (!seen.has(a.api_id)) {
        seen.add(a.api_id)
        result.push(a)
      }
      if (result.length >= 6) break
    }
    return result
  },

  fetchApis: async (serviceId?: string) => {
    // 异步拉取后端单点真实源 (SSoT) 动态注册的云服务清单
    get().fetchServices().catch(() => {})
    const savedService =
      serviceId ||
      get().activeServiceId ||
      (typeof localStorage !== 'undefined' && readAppStorage(localStorage, 'active_service')) ||
      'im'
    if (!serviceId) {
      // 无参刷新通常发生在 OpenAPI 导入/同步/删除之后，使非当前服务的旧切片失效以便切换时按需获取最新定义
      set({ loadedServices: {}, allApisLoaded: false, openCategories: {} })
    }
    await get().fetchServiceApis(savedService, { force: true })
  },

  setActiveApi: (api: ApiMeta) => {
    get().openTab(api)
  },

  openTab: (api: ApiMeta, overrides?: Partial<ApiTab>) => {
    recordRecentApiId(api.api_id)
    const { tabs } = get()
    const existing = tabs.find(t => t.apiId === api.api_id || t.id === api.api_id)
    let newTabs: ApiTab[]
    let activeId: string
    let activeApi: ApiMeta

    const targetService = api.service_type || 'im'
    if (targetService !== '__adhoc__' && get().activeServiceId !== targetService) {
      try {
        writeAppStorage(localStorage, 'active_service', targetService)
      } catch {}
    }

    if (existing) {
      // 若原标签页保存的 API 元数据较旧（例如当时 fields 为空，或 payload 为空而新 API 具备有效 payload），进行平滑升级
      const shouldUpdatePayload =
        (!existing.formData || Object.keys(existing.formData).length === 0) &&
        api.sample_payload &&
        Object.keys(api.sample_payload).length > 0

      const freshFormData = shouldUpdatePayload ? initializeFormData(api) : existing.formData
      const freshJsonText = shouldUpdatePayload ? JSON.stringify(freshFormData, null, 2) : existing.jsonText

      const updated = {
        ...existing,
        api, // 升级为最新的包含丰富 fields 的 api 对象
        formData: freshFormData,
        jsonText: freshJsonText,
        ...(overrides || {}),
        dataVersion: Date.now(),
      }
      newTabs = tabs.map(t => (t.id === existing.id || t.apiId === existing.apiId) ? updated : t)
      activeId = existing.id
      activeApi = api
      set({
        tabs: newTabs,
        activeTabId: activeId,
        activeApi: activeApi,
        activeServiceId: targetService === '__adhoc__' ? get().activeServiceId : targetService,
        invokeResponse: updated.invokeResponse,
        isInvoking: updated.isInvoking,
        recentApiIds: getRecentApiIds(),
      })
    } else {
      const newTab = { ...createTabFromApi(api), ...(overrides || {}), dataVersion: Date.now() }
      newTabs = [...tabs, newTab]
      activeId = newTab.id
      activeApi = api
      set({
        tabs: newTabs,
        activeTabId: activeId,
        activeApi: activeApi,
        activeServiceId: targetService === '__adhoc__' ? get().activeServiceId : targetService,
        invokeResponse: newTab.invokeResponse,
        isInvoking: false,
        recentApiIds: getRecentApiIds(),
      })
    }
    savePersistedTabsState(newTabs, activeId)
  },

  openAdhocTab: (initial?: { url?: string; method?: string }) => {
    const id = `adhoc_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`
    const method = (initial?.method || 'GET').toUpperCase()
    const api: ApiMeta = {
      api_id: id,
      name: '临时请求',
      service_type: '__adhoc__',
      category: '临时请求',
      subcategory: '',
      service_name: 'Quick HTTP',
      command: 'quick_http',
      protocol: 'openapi',
      protocol_id: 'openapi_http',
      http_method: method,
      path_template: '/',
      doc_url: '',
      description: '临时自由 HTTP 请求调试（无需提前注册服务）',
      fields: [],
      sample_payload: {},
    }
    const newTab: ApiTab = {
      ...createTabFromApi(api),
      isAdhoc: true,
      adhocUrl: initial?.url || '',
      adhocMethod: method,
      assertions: [],
      requestTab: 'params',
    }
    const newTabs = [...get().tabs, newTab]
    savePersistedTabsState(newTabs, newTab.id)
    set({
      tabs: newTabs,
      activeTabId: newTab.id,
      activeApi: api,
      invokeResponse: null,
      isInvoking: false,
    })
  },

  closeTab: (tabId: string) => {
    const { tabs, activeTabId } = get()
    const tabIndex = tabs.findIndex(t => t.id === tabId)
    if (tabIndex === -1) return
    abortTabRequest(tabId)

    const newTabs = tabs.filter(t => t.id !== tabId)
    let nextActiveTabId = activeTabId
    let nextActiveApi = get().activeApi

    if (activeTabId === tabId) {
      if (newTabs.length > 0) {
        const nextIndex = Math.max(0, tabIndex - 1)
        const nextTab = newTabs[nextIndex]
        nextActiveTabId = nextTab.id
        nextActiveApi = nextTab.api
      } else {
        nextActiveTabId = null
        nextActiveApi = null
      }
    }

    const currentTab = newTabs.find(t => t.id === nextActiveTabId)
    savePersistedTabsState(newTabs, nextActiveTabId)
    set({
      tabs: newTabs,
      activeTabId: nextActiveTabId,
      activeApi: nextActiveApi,
      invokeResponse: currentTab?.invokeResponse || null,
      isInvoking: currentTab?.isInvoking || false,
    })
  },

  closeOtherTabs: (tabId: string) => {
    const { tabs } = get()
    const keepTab = tabs.find(t => t.id === tabId)
    if (!keepTab) return
    for (const t of tabs) {
      if (t.id !== tabId) abortTabRequest(t.id)
    }
    savePersistedTabsState([keepTab], keepTab.id)
    set({
      tabs: [keepTab],
      activeTabId: keepTab.id,
      activeApi: keepTab.api,
      invokeResponse: keepTab.invokeResponse,
      isInvoking: keepTab.isInvoking,
    })
  },

  closeTabsToRight: (tabId: string) => {
    const { tabs, activeTabId } = get()
    const index = tabs.findIndex(t => t.id === tabId)
    if (index === -1) return
    for (const t of tabs.slice(index + 1)) {
      abortTabRequest(t.id)
    }
    const newTabs = tabs.slice(0, index + 1)
    let nextActiveTabId = activeTabId
    let nextActiveApi = get().activeApi
    if (!newTabs.some(t => t.id === activeTabId)) {
      nextActiveTabId = tabId
      const current = newTabs.find(t => t.id === tabId)
      nextActiveApi = current ? current.api : null
    }
    const currentTab = newTabs.find(t => t.id === nextActiveTabId)
    savePersistedTabsState(newTabs, nextActiveTabId)
    set({
      tabs: newTabs,
      activeTabId: nextActiveTabId,
      activeApi: nextActiveApi,
      invokeResponse: currentTab?.invokeResponse || null,
      isInvoking: currentTab?.isInvoking || false,
    })
  },

  closeAllTabs: () => {
    for (const key of Array.from(activeAbortControllers.keys())) {
      abortTabRequest(key)
    }
    savePersistedTabsState([], null)
    set({
      tabs: [],
      activeTabId: null,
      activeApi: null,
      invokeResponse: null,
      isInvoking: false,
    })
  },

  setActiveTabId: (tabId: string) => {
    const { tabs } = get()
    const target = tabs.find(t => t.id === tabId || t.apiId === tabId)
    if (target) {
      const isAdhocTarget = Boolean(target.isAdhoc || target.api.service_type === '__adhoc__')
      const targetService = target.api.service_type || 'im'
      if (!isAdhocTarget && get().activeServiceId !== targetService) {
        try {
        writeAppStorage(localStorage, 'active_service', targetService)
        } catch {}
      }

      savePersistedTabsState(tabs, target.id)
      set({
        activeTabId: target.id,
        activeApi: target.api,
        activeServiceId: isAdhocTarget ? get().activeServiceId : targetService,
        invokeResponse: target.invokeResponse,
        isInvoking: target.isInvoking,
      })
    }
  },

  updateActiveTab: (updates: Partial<ApiTab>) => {
    const { activeTabId, tabs } = get()
    if (!activeTabId) return
    const newTabs = tabs.map(t => {
      if (t.id === activeTabId) {
        return { ...t, ...updates }
      }
      return t
    })
    savePersistedTabsState(newTabs, activeTabId)
    set({ tabs: newTabs })
  },

  updateTab: (tabId: string, updates: Partial<ApiTab>) => {
    const { tabs, activeTabId } = get()
    const newTabs = tabs.map(t => {
      if (t.id === tabId) {
        return { ...t, ...updates }
      }
      return t
    })
    savePersistedTabsState(newTabs, activeTabId)
    set({ tabs: newTabs })
  },

  showToast: (toast: Omit<ToastMessage, 'id'>, duration: number = 3500) => {
    const id = Math.random().toString(36).slice(2, 9)
    set({ toast: { ...toast, id } })
    if (duration > 0) {
      setTimeout(() => {
        if (get().toast?.id === id) {
          set({ toast: null })
        }
      }, duration)
    }
  },

  dismissToast: () => set({ toast: null }),

  setSearchQuery: (query: string) => set({ searchQuery: query }),

  toggleCategory: (key: string) => {
    set((state) => ({
      openCategories: {
        ...state.openCategories,
        [key]: !state.openCategories[key],
      },
    }))
  },

  expandAll: () => {
    const { apis, cloudServices } = get()
    const all: Record<string, boolean> = {}
    const rootAliases = new Set<string>()
    for (const srv of cloudServices) {
      if (srv.name) rootAliases.add(srv.name)
      if (srv.shortName) rootAliases.add(srv.shortName)
      if (srv.shortName && srv.tag) rootAliases.add(`${srv.shortName} (${srv.tag})`)
    }
    apis.forEach((a) => {
      const parts = (a.path && a.path.length > 0)
        ? [...a.path]
        : [a.category, a.subcategory].filter(Boolean) as string[]
      let cur = ''
      parts.forEach((p) => {
        cur = cur ? `${cur}:::${p}` : p
        all[cur] = true
      })
      if (parts.length > 1 && rootAliases.has(parts[0])) {
        let curStripped = ''
        parts.slice(1).forEach((p) => {
          curStripped = curStripped ? `${curStripped}:::${p}` : p
          all[curStripped] = true
        })
      }
    })
    set({ openCategories: all })
  },

  collapseAll: () => {
    set({ openCategories: {} })
  },

  expandAncestorsForApi: (api: ApiMeta) => {
    if (!api || api.service_type === '__adhoc__') return
    const { cloudServices, openCategories } = get()
    const svc = cloudServices.find((s) => s.id === (api.service_type || 'im'))
    const segments = normalizeApiTreeSegments(api, svc)
    let changed = false
    const nextOpen = { ...openCategories }
    let cur = ''
    for (const seg of segments) {
      cur = cur ? `${cur}:::${seg}` : seg
      if (!nextOpen[cur]) {
        nextOpen[cur] = true
        changed = true
      }
    }
    if (changed) {
      set({ openCategories: nextOpen })
    }
  },

  toggleSidebar: () => {
    set((state) => ({ isSidebarOpen: !state.isSidebarOpen }))
  },

  setSidebarOpen: (open: boolean) => {
    set({ isSidebarOpen: open })
  },

  setSidebarWidth: (width: number) => {
    const clamped = Math.round(Math.max(240, Math.min(520, width)))
    if (typeof localStorage !== 'undefined') {
      try {
        writeAppStorage(localStorage, 'sidebar_width', String(clamped))
      } catch {}
    }
    set({ sidebarWidth: clamped })
  },

  setWorkbenchOrientation: (orientation: 'vertical' | 'horizontal') => {
    if (typeof localStorage !== 'undefined') {
      try {
        writeAppStorage(localStorage, 'workbench_split_orientation', orientation)
      } catch {}
    }
    set({ workbenchOrientation: orientation })
  },

  setPreviewMode: (enabled: boolean) => set({ isPreviewMode: enabled }),

  togglePreviewMode: () => set((state) => ({ isPreviewMode: !state.isPreviewMode })),

  cancelSingleApi: (tabId?: string) => {
    const targetId = tabId || get().activeTabId || '__global__'
    const ctrl = activeAbortControllers.get(targetId)
    if (ctrl) {
      activeAbortControllers.delete(targetId)
      ctrl.abort()
    }
    const cancelledRes = { status: 'cancelled', message: '请求已手动取消' }
    if (tabId || get().activeTabId) {
      const tid = (tabId || get().activeTabId)!
      get().updateTab(tid, { isInvoking: false, invokeResponse: cancelledRes })
    }
    if (!tabId || get().activeTabId === tabId) {
      set({ isInvoking: false, invokeResponse: cancelledRes })
    }
  },

  invokeSingleApi: async (
    apiId: string,
    payload: Record<string, any>,
    dryRun?: boolean,
    options?: {
      confirmHighRisk?: boolean
      approvedHighRiskPaths?: string[]
      requestOptions?: Record<string, any>
      serviceId?: string
      envId?: string
      timeoutSec?: number
      adhocUrl?: string
      adhocMethod?: string
    }
  ) => {
    const isDry = dryRun !== undefined ? dryRun : get().isPreviewMode
    const { activeTabId, tabs, activeApi } = get()
    const matchedTab = tabs.find((t) => t.id === activeTabId || t.apiId === apiId)
    const isAdhocCall = Boolean(
      options?.adhocUrl ||
      matchedTab?.isAdhoc ||
      matchedTab?.api.service_type === '__adhoc__'
    )
    const tabDraftSnapshot = matchedTab?.requestDraft
      ? sanitizeDraftForStorage(matchedTab.requestDraft)
      : undefined
    const sentAdhocUrl = isAdhocCall ? (options?.adhocUrl || matchedTab?.adhocUrl || '') : undefined
    const sentAdhocMethod = isAdhocCall
      ? (options?.adhocMethod || matchedTab?.adhocMethod || 'GET').toUpperCase()
      : undefined
    if (!isAdhocCall) {
      incrementApiCallCount(apiId)
    }
    const ctrlKey = activeTabId || '__global__'
    const prevCtrl = activeAbortControllers.get(ctrlKey)
    if (prevCtrl) {
      prevCtrl.abort()
    }
    const controller = new AbortController()
    activeAbortControllers.set(ctrlKey, controller)
    if (activeTabId) {
      get().updateTab(activeTabId, { isInvoking: true })
    }
    set({ isInvoking: true, invokeResponse: null })
    try {
      const mergedOpts: Record<string, any> | undefined = options?.requestOptions
        ? { ...options.requestOptions }
        : options?.timeoutSec
        ? {}
        : undefined
      if (mergedOpts && options?.timeoutSec) {
        mergedOpts.timeout = options.timeoutSec
      }
      let invokeUrl = ''
      let requestBody: Record<string, any>
      if (isAdhocCall) {
        invokeUrl = '/api/workbench/adhoc-invoke'
        requestBody = {
          url: options?.adhocUrl || matchedTab?.adhocUrl || '',
          method: (options?.adhocMethod || matchedTab?.adhocMethod || 'GET').toUpperCase(),
          dry_run: isDry,
          request_options: mergedOpts || {},
        }
      } else {
        requestBody = { payload, dry_run: isDry }
        if (mergedOpts) {
          requestBody.request_options = mergedOpts
        }
        if (options?.envId) {
          requestBody.env_id = options.envId
        }
        if (options?.confirmHighRisk) {
          requestBody.confirm_high_risk = true
          requestBody.approved_high_risk_paths = options.approvedHighRiskPaths || [apiId]
        }
        const matchedApi = matchedTab?.api || (activeApi?.api_id === apiId ? activeApi : undefined)
        const resolvedServiceId = (options?.serviceId || matchedApi?.service_type || '').trim()
        invokeUrl = resolvedServiceId
          ? `/api/apis/${encodeURIComponent(resolvedServiceId)}/${encodeURIComponent(apiId)}/invoke`
          : `/api/apis/${encodeURIComponent(apiId)}/invoke`
      }
      const res = await fetch(invokeUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody),
        signal: controller.signal,
      })
      if (res.status === 428) {
        const detail = await extractApiError(res, '该接口属于高危操作，请确认后执行。')
        const confirmResult = {
          status: 'confirmation_required',
          requiresConfirmation: true,
          httpStatus: 428,
          detail,
        }
        if (activeTabId) {
          get().updateTab(activeTabId, { isInvoking: false })
        }
        if (!activeTabId || get().activeTabId === activeTabId) {
          set({ isInvoking: false })
        }
        return confirmResult
      }
      if (!res.ok) {
        const errMessage = await extractApiError(res, `接口调用失败 (${res.status})`)
        throw new Error(errMessage)
      }
      const data = await res.json()
      const now = new Date()
      const timeStr =
        now.toTimeString().split(' ')[0] +
        '.' +
        String(now.getMilliseconds()).padStart(3, '0')
      const { tabs: latestTabs, cloudServices: latestServices, activeApi: latestActiveApi } = get()
      const targetTab = latestTabs.find((t) => t.id === activeTabId || t.apiId === apiId)
      const targetApi = targetTab?.api || (latestActiveApi?.api_id === apiId ? latestActiveApi : undefined)
      const targetService = targetApi
        ? latestServices.find((s) => s.id === (targetApi.service_type || 'im'))
        : undefined
      const classified = classifyInvokeResponse(
        data,
        targetApi ? resolveApiProtocol(targetApi, targetService) : undefined
      )
      const historyItem: InvokeHistoryItem = {
        id: Math.random().toString(36).substring(2, 9),
        timeStr,
        timestamp: Date.now(),
        isOk: classified.isOk,
        actionStatus: data.dry_run
          ? 'PREVIEW'
          : data.response?.ActionStatus || (classified.isOk ? 'OK' : 'FAIL'),
        errorCode: classified.errorCode,
        httpStatus: classified.httpStatus,
        statusLabel: classified.statusLabel,
        costMs: data.cost_ms ?? 0,
        dryRun: Boolean(data.dry_run),
        payload: payload || {},
        response: data,
        requestDraftSnapshot: tabDraftSnapshot,
        adhocUrl: sentAdhocUrl,
        adhocMethod: sentAdhocMethod,
      }

      if (activeAbortControllers.get(ctrlKey) !== controller) {
        return data
      }
      if (activeTabId) {
        const currentTab = get().tabs.find((t) => t.id === activeTabId)
        const prevHistory = currentTab?.invokeHistory || []
        const newHistory = [historyItem, ...prevHistory.filter(h => h.id !== historyItem.id).slice(0, 14)]
        if (currentTab) {
          saveLocalApiHistory(currentTab.apiId, newHistory)
        }
        get().updateTab(activeTabId, {
          invokeResponse: data,
          invokeHistory: newHistory,
          isInvoking: false,
        })
      }
      if (!activeTabId || get().activeTabId === activeTabId) {
        set({ invokeResponse: data, isInvoking: false })
      }
      return data
    } catch (e: any) {
      if (activeAbortControllers.get(ctrlKey) !== controller) {
        return { status: 'cancelled', message: '请求已被新请求替换' }
      }
      if (e?.name === 'AbortError') {
        const cancelledRes = { status: 'cancelled', message: '请求已手动取消' }
        if (activeTabId) {
          get().updateTab(activeTabId, { isInvoking: false, invokeResponse: cancelledRes })
        }
        if (!activeTabId || get().activeTabId === activeTabId) {
          set({ invokeResponse: cancelledRes, isInvoking: false })
        }
        return cancelledRes
      }
      const errRes = { status: 'error', message: e.message || String(e) }
      const now = new Date()
      const timeStr =
        now.toTimeString().split(' ')[0] +
        '.' +
        String(now.getMilliseconds()).padStart(3, '0')
      const historyItem: InvokeHistoryItem = {
        id: Math.random().toString(36).substring(2, 9),
        timeStr,
        timestamp: Date.now(),
        isOk: false,
        actionStatus: 'ERROR',
        errorCode: -1,
        costMs: 0,
        dryRun: Boolean(isDry),
        payload: payload || {},
        response: errRes,
        requestDraftSnapshot: tabDraftSnapshot,
        adhocUrl: sentAdhocUrl,
        adhocMethod: sentAdhocMethod,
      }
      if (activeTabId) {
        const currentTab = get().tabs.find((t) => t.id === activeTabId)
        const prevHistory = currentTab?.invokeHistory || []
        const newHistory = [historyItem, ...prevHistory.filter(h => h.id !== historyItem.id).slice(0, 14)]
        if (currentTab) {
          saveLocalApiHistory(currentTab.apiId, newHistory)
        }
        get().updateTab(activeTabId, {
          invokeResponse: errRes,
          invokeHistory: newHistory,
          isInvoking: false,
        })
      }
      if (!activeTabId || get().activeTabId === activeTabId) {
        set({ invokeResponse: errRes, isInvoking: false })
      }
      return errRes
    } finally {
      if (activeAbortControllers.get(ctrlKey) === controller) {
        activeAbortControllers.delete(ctrlKey)
      }
    }
  },

  clearTabInvokeHistory: (tabId: string) => {
    const currentTab = get().tabs.find((t) => t.id === tabId)
    if (currentTab) {
      clearLocalApiHistory(currentTab.apiId)
    }
    get().updateTab(tabId, { invokeHistory: [] })
  },

  restoreTabInvokeHistory: (tabId: string, historyItem: InvokeHistoryItem, restorePayload = false) => {
    const currentTab = get().tabs.find((t) => t.id === tabId)
    const updates: Partial<ApiTab> = {
      invokeResponse: historyItem.response,
    }
    if (restorePayload) {
      if (historyItem.requestDraftSnapshot) {
        updates.requestDraft = historyItem.requestDraftSnapshot
      }
      if (historyItem.adhocUrl !== undefined) {
        updates.adhocUrl = historyItem.adhocUrl
      }
      if (historyItem.adhocMethod && currentTab) {
        updates.adhocMethod = historyItem.adhocMethod
        updates.api = { ...currentTab.api, http_method: historyItem.adhocMethod }
      }
      if (historyItem.payload) {
        updates.formData = historyItem.payload
        updates.jsonText = JSON.stringify(historyItem.payload, null, 2)
      }
      updates.dataVersion = (currentTab?.dataVersion || 0) + 1
    }
    get().updateTab(tabId, updates)
    set({ invokeResponse: historyItem.response })
  },
}))
