import type { ApiField, ApiMeta, CloudService, OpenApiEnvSummary } from '../stores/apiStore'
import type { ApiProtocol, OpenApiRequestDraft, ProtocolCapabilities } from './workbench-protocol'
import { quoteShellSingle } from './safe-url.ts'
import {
  buildAliyunAcs3CurlFromDraft,
  buildAliyunAcs3Headers,
  buildOpenApiAuthHeaders,
  buildOpenApiCurlFromDraft,
} from './workbench-protocol.ts'

export interface ProtocolParamRow {
  key: string
  value: string
  desc: string
  required?: boolean
  type?: string
}

export interface ProtocolErrorDiagnostic {
  title: string
  badge?: string
  errorCode?: string
  message?: string
  suggestion: string
  tone: 'error' | 'warning'
}

export interface ProtocolParamsNotice {
  title: string
  badge?: string
  summary: string
  bullets: string[]
  footnote?: string
  ctaLabel?: string
  ctaTab?: 'headers' | 'params' | 'body'
}

export interface ProtocolFieldQuickAction {
  id: string
  label: string
  sampleItem: Record<string, any>
}

export interface ProtocolEndpointDisplay {
  schemePrefix?: string
  host: string
  path?: string
  queryString?: string
  badge?: { label?: string; value: string; tone: 'emerald' | 'orange' | 'blue' }
  missingPathParams?: string[]
  missingBaseUrl?: boolean
}

export interface ProtocolAdapterContext {
  api: ApiMeta
  service: CloudService | null
  activeEnv: OpenApiEnvSummary | null
  endpointHost: string
  fullCommand: string
  fullUrl: string
  httpMethod: string
  openApiBaseUrl: string
  openApiPathTemplate: string
  draft: OpenApiRequestDraft | null
  jsonText: string
  defaultSdkAppId: string
  defaultRegion: string
  hasBody: boolean
}

export type DocSourceKind = 'tencent_scraper' | 'openapi_spec' | 'schema_meta'
export type DocTreeSyncKind = 'im_tree' | 'live_catalog' | null

export interface ProtocolDocConfig {
  sourceKind: DocSourceKind
  libraryBadgeLabel: string
  protocolDisplayLabel: (httpMethod: string) => string
  endpointLabel: string
  formatEndpointPath: (api: ApiMeta, baseUrl: string, pathTemplate: string) => string
  urlParamsSectionTitle: string
  supportsDocScraper: boolean
  supportsTreeSync: DocTreeSyncKind
  supportsSpecSync: boolean
  supportsCommonSpecs: boolean
  externalDocLabel: string
}

export interface ProtocolUiAdapter {
  id: string
  matches: (protocol: ApiProtocol, caps?: ProtocolCapabilities) => boolean
  getEndpointDisplay: (ctx: ProtocolAdapterContext) => ProtocolEndpointDisplay
  getAutoHeaders: (ctx: ProtocolAdapterContext) => ProtocolParamRow[]
  getAutoQueryParams: (ctx: ProtocolAdapterContext) => ProtocolParamRow[]
  getParamsEmptyNotice: (ctx: ProtocolAdapterContext) => ProtocolParamsNotice | null
  buildCurl: (ctx: ProtocolAdapterContext) => string
  getFieldQuickActions: (field?: ApiField) => ProtocolFieldQuickAction[]
  getDocConfig: (api: ApiMeta | null, service: CloudService | null) => ProtocolDocConfig
  getErrorDiagnostic: (params: {
    invokeResponse: any
    isOk: boolean
    isDryRun: boolean
    statusLabel: string
    errorMessage?: string
    serviceId?: string
  }) => ProtocolErrorDiagnostic | null
}

const tencentImRestAdapter: ProtocolUiAdapter = {
  id: 'tc_im_v4',
  matches: (protocol) => protocol === 'rest',
  getEndpointDisplay: (ctx) => ({
    schemePrefix: 'https://',
    host: ctx.endpointHost,
    path: `/${ctx.fullCommand}`,
  }),
  getAutoHeaders: () => [
    {
      key: 'Content-Type',
      value: 'application/json;charset=utf-8',
      desc: '腾讯云 IM 要求必须为 UTF-8 编码的 JSON 报文',
      required: true,
      type: 'string',
    },
    {
      key: 'Accept',
      value: 'application/json',
      desc: '期望返回 JSON 格式结果',
      required: true,
      type: 'string',
    },
  ],
  getAutoQueryParams: (ctx) => [
    {
      key: 'sdkappid',
      value: String(ctx.activeEnv?.auth_config?.sdkappid || ctx.defaultSdkAppId),
      desc: '应用 SDKAppID，由系统环境自动注入',
      type: 'int',
    },
    {
      key: 'identifier',
      value: String(ctx.activeEnv?.auth_config?.admin_user || 'administrator'),
      desc: '管理员账号 Identifier',
      type: 'string',
    },
    {
      key: 'usersig',
      value: '<服务端实时签发>',
      desc: '基于 SecretKey 计算的管理员签名（Vault 自动注入）',
      type: 'string',
    },
    {
      key: 'random',
      value: '<32 位随机正整数>',
      desc: '防重放随机数，每次发包自动生成',
      type: 'int',
    },
    {
      key: 'contenttype',
      value: 'json',
      desc: '固定取值 json',
      type: 'string',
    },
  ],
  getParamsEmptyNotice: () => null,
  buildCurl: (ctx) => {
    const sdkappid = ctx.activeEnv?.auth_config?.sdkappid || ctx.defaultSdkAppId
    const admin = ctx.activeEnv?.auth_config?.admin_user || 'administrator'
    const queryUrl = `${ctx.fullUrl}?sdkappid=${encodeURIComponent(String(sdkappid))}&identifier=${encodeURIComponent(String(admin))}&usersig=USER_SIG_HERE&random=99999999&contenttype=json`
    return `curl -X POST ${quoteShellSingle(queryUrl)} \\\n  -H 'Content-Type: application/json;charset=utf-8' \\\n  -d ${quoteShellSingle(ctx.jsonText)}`
  },
  getFieldQuickActions: (field) => {
    if (field?.name !== 'MsgBody') return []
    return [
      {
        id: 'im_text_elem',
        label: '+ 文本消息',
        sampleItem: { MsgType: 'TIMTextElem', MsgContent: { Text: '' } },
      },
      {
        id: 'im_custom_elem',
        label: '+ 自定义消息',
        sampleItem: { MsgType: 'TIMCustomElem', MsgContent: { Data: '', Desc: '' } },
      },
    ]
  },
  getDocConfig: (_api, service) => ({
    sourceKind: 'tencent_scraper',
    libraryBadgeLabel: 'IM REST 文档库',
    protocolDisplayLabel: () => 'HTTPS POST (IM REST)',
    endpointLabel: '请求路径:',
    formatEndpointPath: (api) =>
      api.command.startsWith('v4/') ? api.command : `v4/${api.service_name}/${api.command}`,
    urlParamsSectionTitle: 'URL 查询参数说明 (URL Query Parameters)',
    supportsDocScraper: true,
    supportsTreeSync: service?.id === 'im' ? 'im_tree' : null,
    supportsSpecSync: false,
    supportsCommonSpecs: false,
    externalDocLabel: '腾讯云官方文档',
  }),
  getErrorDiagnostic: () => null,
}

const tencentApi3Adapter: ProtocolUiAdapter = {
  id: 'tc_api3',
  matches: (protocol) => protocol === 'api3',
  getEndpointDisplay: (ctx) => ({
    schemePrefix: 'https://',
    host: ctx.endpointHost,
    path: '/',
    badge: {
      label: 'Action:',
      value: ctx.api.action || ctx.api.command,
      tone: 'emerald',
    },
  }),
  getAutoHeaders: (ctx) => {
    const endpoint = ctx.endpointHost
    const action = ctx.api.action || ctx.api.command
    const version = ctx.api.version || ''
    const region = ctx.activeEnv?.region || ctx.defaultRegion
    const secId = ctx.activeEnv?.has_credentials
      ? '已配置加密凭据 (Vault)'
      : '未配置 (请在系统配置中填写)'
    return [
      {
        key: 'Content-Type',
        value: 'application/json; charset=utf-8',
        desc: '报文编码类型 (必选)。API 3.0 POST 统一采用 UTF-8 编码的 JSON 格式',
        required: true,
        type: 'string',
      },
      {
        key: 'Host',
        value: endpoint,
        desc: '目标服务器域名 (必选)。API 3.0 服务接入点',
        required: true,
        type: 'string',
      },
      {
        key: 'X-TC-Action',
        value: action,
        desc: `操作的接口名称 (必选)。例如 ${action}`,
        required: true,
        type: 'string',
      },
      {
        key: 'X-TC-Version',
        value: version,
        desc: `操作的 API 版本 (必选)。本产品当前固定为 ${version}`,
        required: true,
        type: 'string',
      },
      {
        key: 'X-TC-Timestamp',
        value: '$(date +%s) (当前 UNIX 秒级时间戳)',
        desc: '当前 UNIX 时间戳 (必选)。与服务器时间差不能超过 5 分钟',
        required: true,
        type: 'string',
      },
      {
        key: 'X-TC-Region',
        value: region,
        desc: '地域参数 (根据接口要求传递)。标识希望操作哪个地域的数据',
        required: false,
        type: 'string',
      },
      {
        key: 'Authorization',
        value: `TC3-HMAC-SHA256 Credential=${secId}/..., SignedHeaders=content-type;host;x-tc-action, Signature=...`,
        desc: '由 TC3-HMAC-SHA256 签名算法根据密钥、时间戳与报文哈希自动计算',
        required: true,
        type: 'string',
      },
      {
        key: 'X-TC-Language',
        value: 'zh-CN',
        desc: '指定接口返回语言 (可选)。取值：zh-CN 或 en-US',
        required: false,
        type: 'string',
      },
    ]
  },
  getAutoQueryParams: () => [],
  getParamsEmptyNotice: (ctx) => ({
    title: '腾讯云 API 3.0 (v3 签名) 规范说明',
    badge: 'POST application/json',
    summary: '使用 TC3-HMAC-SHA256 签名发起 POST 请求时，公共参数统一放置在 HTTP Headers 中：',
    bullets: [
      '系统公共参数（X-TC-Action / X-TC-Version / X-TC-Region / Authorization）由签名引擎自动注入请求头。',
      `URL Query 无需传递公共参数，请求地址固定指向根路径 https://${ctx.endpointHost}/。`,
      '业务入参统一在 Body 标签页中以 JSON 对象传递。',
    ],
    footnote: '* 仅旧版 v1 签名或 GET 模式下才会通过 Query 传递公共参数。',
    ctaLabel: '前往 Headers 查看',
    ctaTab: 'headers',
  }),
  buildCurl: (ctx) => {
    const endpoint = ctx.endpointHost
    const action = ctx.api.action || ctx.api.command
    const version = ctx.api.version || ''
    const region = ctx.activeEnv?.region || ctx.defaultRegion
    return [
      `curl -X POST ${quoteShellSingle(`https://${endpoint}`)}`,
      `  -H 'Content-Type: application/json; charset=utf-8'`,
      `  -H ${quoteShellSingle(`X-TC-Action: ${action}`)}`,
      `  -H ${quoteShellSingle(`X-TC-Version: ${version}`)}`,
      `  -H ${quoteShellSingle(`X-TC-Region: ${region}`)}`,
      `  -H "X-TC-Timestamp: $(date +%s)"`,
      `  -H 'Authorization: TC3-HMAC-SHA256 Credential=YOUR_SECRET_ID/...'`,
      `  -d ${quoteShellSingle(ctx.jsonText)}`,
    ].join(' \\\n')
  },
  getFieldQuickActions: () => [],
  getDocConfig: (_api, service) => ({
    sourceKind: 'tencent_scraper',
    libraryBadgeLabel: 'API 3.0 文档库',
    protocolDisplayLabel: () => 'HTTPS POST (API 3.0 / TC3)',
    endpointLabel: 'Action:',
    formatEndpointPath: (api) => api.action || api.command,
    urlParamsSectionTitle: '公共请求头与参数规范 (Common Headers & Params)',
    supportsDocScraper: true,
    supportsTreeSync: service?.id === 'live' ? 'live_catalog' : null,
    supportsSpecSync: false,
    supportsCommonSpecs: service?.id === 'live',
    externalDocLabel: '腾讯云官方文档',
  }),
  getErrorDiagnostic: ({ invokeResponse, serviceId }) => {
    const err = invokeResponse?.response?.Response?.Error
    if (!err?.Code) return null
    const isLiveService = String(serviceId || '').toLowerCase() === 'live'
    return {
      title: `官方错误码诊断：${err.Code}`,
      badge: isLiveService ? 'Doc ID 30427' : 'TC3 Error',
      errorCode: String(err.Code),
      message: err.Message ? String(err.Message) : undefined,
      suggestion: isLiveService
        ? '建议排查：请检查流名、域名配置、模板 ID 或时间戳是否准确，并确认账号具备该云直播接口权限。'
        : '建议排查：请结合错误码与 Message 核对请求参数、Region、接口版本及当前账号 CAM 权限策略。',
      tone: 'error',
    }
  },
}

const aliyunAcs3Adapter: ProtocolUiAdapter = {
  id: 'aliyun_acs3',
  matches: (protocol) => protocol === 'aliyun_acs3',
  getEndpointDisplay: (ctx) => ({
    host: ctx.openApiBaseUrl,
    path: ctx.openApiPathTemplate,
    missingBaseUrl: !ctx.openApiBaseUrl,
    badge: {
      label: 'ACS3',
      value: ctx.api.action || ctx.api.command,
      tone: 'orange',
    },
  }),
  getAutoHeaders: (ctx) => buildAliyunAcs3Headers(ctx.api, ctx.service, ctx.hasBody),
  getAutoQueryParams: () => [],
  getParamsEmptyNotice: () => null,
  buildCurl: (ctx) =>
    ctx.draft
      ? buildAliyunAcs3CurlFromDraft({
          baseUrl: ctx.openApiBaseUrl,
          pathTemplate: ctx.openApiPathTemplate,
          httpMethod: ctx.httpMethod,
          draft: ctx.draft,
          api: ctx.api,
          service: ctx.service,
        })
      : '',
  getFieldQuickActions: () => [],
  getDocConfig: () => ({
    sourceKind: 'schema_meta',
    libraryBadgeLabel: '阿里云 ACS3 文档库',
    protocolDisplayLabel: (httpMethod) => `Aliyun ACS3 ${httpMethod}`,
    endpointLabel: 'Action / 路径:',
    formatEndpointPath: (api, baseUrl, pathTemplate) =>
      `${api.action || api.command} · ${baseUrl ? `${baseUrl}${pathTemplate}` : pathTemplate}`,
    urlParamsSectionTitle: '公共签名头与 Query / Path 参数',
    supportsDocScraper: false,
    supportsTreeSync: null,
    supportsSpecSync: false,
    supportsCommonSpecs: false,
    externalDocLabel: '阿里云官方文档',
  }),
  getErrorDiagnostic: ({ isOk, isDryRun, statusLabel, errorMessage }) => {
    if (isDryRun || isOk) return null
    return {
      title: `阿里云 ACS3 调用返回异常：${statusLabel}`,
      message: errorMessage,
      suggestion: '建议排查：请核对产品 Endpoint、API Version、Region 以及阿里云 RAM 权限与 AccessKey 凭据。',
      tone: 'error',
    }
  },
}

const openapiHttpAdapter: ProtocolUiAdapter = {
  id: 'openapi_http',
  matches: (protocol) => protocol === 'openapi' || protocol === 'custom_http_rpc',
  getEndpointDisplay: (ctx) => ({
    host: ctx.openApiBaseUrl,
    path: ctx.openApiPathTemplate,
    missingBaseUrl: !ctx.openApiBaseUrl,
  }),
  getAutoHeaders: (ctx) => buildOpenApiAuthHeaders(ctx.service, ctx.hasBody),
  getAutoQueryParams: () => [],
  getParamsEmptyNotice: () => null,
  buildCurl: (ctx) =>
    ctx.draft
      ? buildOpenApiCurlFromDraft({
          baseUrl: ctx.openApiBaseUrl,
          pathTemplate: ctx.openApiPathTemplate,
          httpMethod: ctx.httpMethod,
          draft: ctx.draft,
          api: ctx.api,
          service: ctx.service,
        })
      : '',
  getFieldQuickActions: () => [],
  getDocConfig: (api, service) => {
    const isCustomRpc =
      api?.protocol === 'custom_http_rpc' || service?.protocol === 'custom_http_rpc'
    if (isCustomRpc) {
      return {
        sourceKind: 'schema_meta',
        libraryBadgeLabel: '自定义服务文档库',
        protocolDisplayLabel: (httpMethod) => `HTTP RPC ${httpMethod}`,
        endpointLabel: '请求路径:',
        formatEndpointPath: (_a, baseUrl, pathTemplate) => `${baseUrl}${pathTemplate}`,
        urlParamsSectionTitle: 'Path / Query / Header 参数说明',
        supportsDocScraper: false,
        supportsTreeSync: null,
        supportsSpecSync: false,
        supportsCommonSpecs: false,
        externalDocLabel: '外部文档',
      }
    }
    return {
      sourceKind: 'openapi_spec',
      libraryBadgeLabel: 'OpenAPI 3.0 文档库',
      protocolDisplayLabel: (httpMethod) => `OpenAPI ${httpMethod}`,
      endpointLabel: '请求路径:',
      formatEndpointPath: (_a, baseUrl, pathTemplate) => `${baseUrl}${pathTemplate}`,
      urlParamsSectionTitle: 'Path / Query / Header 参数说明',
      supportsDocScraper: false,
      supportsTreeSync: null,
      supportsSpecSync: true,
      supportsCommonSpecs: false,
      externalDocLabel: 'OpenAPI Spec',
    }
  },
  getErrorDiagnostic: ({ isOk, isDryRun, statusLabel, errorMessage, serviceId }) => {
    if (isDryRun || isOk) return null
    const label = serviceId === '__adhoc__' ? '临时请求' : '接口'
    return {
      title: `${label}调用返回异常：${statusLabel}`,
      message: errorMessage,
      suggestion: '建议排查：请检查目标 URL、请求方法、参数格式与鉴权配置，或在「Sent Payload / cURL」中复核发出报文。',
      tone: 'error',
    }
  },
}

const ADAPTER_REGISTRY: ProtocolUiAdapter[] = [
  tencentImRestAdapter,
  tencentApi3Adapter,
  aliyunAcs3Adapter,
  openapiHttpAdapter,
]

export function registerProtocolUiAdapter(adapter: ProtocolUiAdapter): void {
  const existingIdx = ADAPTER_REGISTRY.findIndex((item) => item.id === adapter.id)
  if (existingIdx >= 0) {
    ADAPTER_REGISTRY[existingIdx] = adapter
  } else {
    ADAPTER_REGISTRY.unshift(adapter)
  }
}

export function resolveProtocolUiAdapter(
  protocol: ApiProtocol,
  caps?: ProtocolCapabilities
): ProtocolUiAdapter {
  return ADAPTER_REGISTRY.find((item) => item.matches(protocol, caps)) || openapiHttpAdapter
}

export interface ServiceProtocolMeta {
  label: string
  isExternal: boolean
  badgeTone: 'purple' | 'amber' | 'indigo' | 'blue'
}

export function getServiceProtocolMeta(
  service?: Pick<CloudService, 'protocol' | 'provider'> | null
): ServiceProtocolMeta {
  const proto = String(service?.protocol || '').trim().toLowerCase()
  const provider = String(service?.provider || '').trim().toLowerCase()
  if (proto === 'openapi' || proto === 'openapi_http') {
    return { label: 'OpenAPI', isExternal: true, badgeTone: 'purple' }
  }
  if (proto === 'aliyun_acs3' || provider === 'alibaba_cloud') {
    return { label: '阿里云', isExternal: true, badgeTone: 'amber' }
  }
  if (proto === 'custom_http_rpc') {
    return { label: '自定义服务', isExternal: true, badgeTone: 'indigo' }
  }
  if (!proto || proto === 'rest' || proto === 'api3' || proto === 'tc_im_v4' || proto === 'tc_api3') {
    return { label: '腾讯云', isExternal: false, badgeTone: 'blue' }
  }
  return { label: proto.toUpperCase(), isExternal: true, badgeTone: 'indigo' }
}
