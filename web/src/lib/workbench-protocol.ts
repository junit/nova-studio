import type { ApiField, ApiMeta, CloudService, OpenApiEnvSummary } from '../stores/apiStore'
import { escapeSingleQuotedShellArg, quoteShellSingle } from './safe-url.ts'
import { sanitizeInvokeResponseForStorage } from './storage-sanitize.ts'

export type ApiProtocol = 'openapi' | 'api3' | 'rest' | 'aliyun_acs3' | 'custom_http_rpc'
export type ProtocolId =
  | 'tc_im_v4'
  | 'tc_api3'
  | 'openapi_http'
  | 'aliyun_acs3'
  | 'custom_http_rpc'
  | string

export interface ProtocolCapabilities {
  protocol_id: string
  display_name: string
  provider: string
  transport_kind: 'http' | 'grpc' | 'graphql' | 'custom' | string
  credential_scope_mode: 'provider_shared' | 'service_scoped' | 'hybrid' | string
  supports_custom_method: boolean
  supports_path_params: boolean
  supports_query_params: boolean
  supports_custom_headers: boolean
  supports_cookies: boolean
  body_modes: string[]
  auth_schemes: string[]
  supports_auth_override: boolean
  supports_response_headers: boolean
  supports_binary_response: boolean
  supports_doc_sync: boolean
  supports_xml?: boolean
  supports_token_exchange?: boolean
  supports_default_params?: boolean
  pagination_style?: string
  lro_style?: string
}

const DEFAULT_PROTOCOL_CAPABILITIES: Record<string, ProtocolCapabilities> = {
  tc_im_v4: {
    protocol_id: 'tc_im_v4',
    display_name: '腾讯云 IM v4 REST',
    provider: 'tencent_cloud',
    transport_kind: 'http',
    credential_scope_mode: 'service_scoped',
    supports_custom_method: false,
    supports_path_params: false,
    supports_query_params: false,
    supports_custom_headers: false,
    supports_cookies: false,
    body_modes: ['json'],
    auth_schemes: ['tc_im_usersig'],
    supports_auth_override: false,
    supports_response_headers: true,
    supports_binary_response: false,
    supports_doc_sync: true,
  },
  tc_api3: {
    protocol_id: 'tc_api3',
    display_name: '腾讯云 API 3.0',
    provider: 'tencent_cloud',
    transport_kind: 'http',
    credential_scope_mode: 'provider_shared',
    supports_custom_method: false,
    supports_path_params: false,
    supports_query_params: false,
    supports_custom_headers: false,
    supports_cookies: false,
    body_modes: ['json'],
    auth_schemes: ['tc3_hmac_sha256'],
    supports_auth_override: false,
    supports_response_headers: true,
    supports_binary_response: false,
    supports_doc_sync: true,
  },
  openapi_http: {
    protocol_id: 'openapi_http',
    display_name: 'OpenAPI 3.0 / HTTP REST',
    provider: 'generic',
    transport_kind: 'http',
    credential_scope_mode: 'service_scoped',
    supports_custom_method: true,
    supports_path_params: true,
    supports_query_params: true,
    supports_custom_headers: true,
    supports_cookies: true,
    body_modes: ['none', 'json', 'form-data', 'urlencoded', 'raw', 'binary'],
    auth_schemes: [
      'none',
      'bearer',
      'api_key',
      'basic',
      'headers',
      'oauth2_client_credentials',
      'endpoint_login',
      'gcp_service_account',
      'aws_sigv4',
      'hmac_template',
    ],
    supports_auth_override: true,
    supports_response_headers: true,
    supports_binary_response: true,
    supports_doc_sync: true,
  },
  aliyun_acs3: {
    protocol_id: 'aliyun_acs3',
    display_name: '阿里云 OpenAPI (ACS3)',
    provider: 'alibaba_cloud',
    transport_kind: 'http',
    credential_scope_mode: 'provider_shared',
    supports_custom_method: false,
    supports_path_params: true,
    supports_query_params: true,
    supports_custom_headers: true,
    supports_cookies: false,
    body_modes: ['none', 'json', 'urlencoded', 'raw'],
    auth_schemes: ['aliyun_acs3'],
    supports_auth_override: false,
    supports_response_headers: true,
    supports_binary_response: false,
    supports_doc_sync: true,
    supports_default_params: true,
  },
  custom_http_rpc: {
    protocol_id: 'custom_http_rpc',
    display_name: '自定义 HTTP / RPC 协议',
    provider: 'custom',
    transport_kind: 'http',
    credential_scope_mode: 'service_scoped',
    supports_custom_method: true,
    supports_path_params: true,
    supports_query_params: true,
    supports_custom_headers: true,
    supports_cookies: true,
    body_modes: ['none', 'json', 'form-data', 'urlencoded', 'raw', 'binary'],
    auth_schemes: [
      'none',
      'bearer',
      'api_key',
      'basic',
      'headers',
      'oauth2_client_credentials',
      'endpoint_login',
      'gcp_service_account',
      'aws_sigv4',
      'hmac_template',
    ],
    supports_auth_override: true,
    supports_response_headers: true,
    supports_binary_response: true,
    supports_doc_sync: false,
    supports_xml: true,
    supports_token_exchange: true,
    supports_default_params: true,
  },
}

const HTTP_STATUS_TEXT: Record<number, string> = {
  200: 'OK',
  201: 'Created',
  202: 'Accepted',
  204: 'No Content',
  301: 'Moved Permanently',
  302: 'Found',
  304: 'Not Modified',
  400: 'Bad Request',
  401: 'Unauthorized',
  403: 'Forbidden',
  404: 'Not Found',
  405: 'Method Not Allowed',
  409: 'Conflict',
  415: 'Unsupported Media Type',
  422: 'Unprocessable Entity',
  428: 'Precondition Required',
  429: 'Too Many Requests',
  500: 'Internal Server Error',
  502: 'Bad Gateway',
  503: 'Service Unavailable',
  504: 'Gateway Timeout',
}

export function resolveApiProtocol(
  api?: Pick<ApiMeta, 'protocol' | 'protocol_id' | 'service_type'> | null,
  service?: Pick<CloudService, 'protocol' | 'protocolId' | 'id'> | null
): ApiProtocol {
  const rawProto = (
    api?.protocol_id ||
    api?.protocol ||
    service?.protocolId ||
    service?.protocol ||
    ''
  )
    .trim()
    .toLowerCase()
  if (rawProto === 'openapi' || rawProto === 'openapi_http') return 'openapi'
  if (rawProto === 'aliyun_acs3' || rawProto === 'aliyun' || rawProto === 'acs3') return 'aliyun_acs3'
  if (rawProto === 'custom_http_rpc') return 'custom_http_rpc'
  if (rawProto === 'rest' || rawProto === 'tc_im_v4') return 'rest'
  if (rawProto === 'api3' || rawProto === 'tc_api3') return 'api3'
  const serviceId = (api?.service_type || service?.id || 'im').trim().toLowerCase()
  return serviceId === 'im' ? 'rest' : 'api3'
}

export function resolveProtocolCapabilities(
  api?: Pick<ApiMeta, 'protocol' | 'protocol_id' | 'service_type'> | null,
  service?: Pick<CloudService, 'protocol' | 'protocolId' | 'capabilities' | 'id'> | null
): ProtocolCapabilities {
  if (service?.capabilities && service.capabilities.protocol_id) {
    return service.capabilities
  }
  const proto = resolveApiProtocol(api, service)
  if (proto === 'openapi') return DEFAULT_PROTOCOL_CAPABILITIES.openapi_http
  if (proto === 'aliyun_acs3') return DEFAULT_PROTOCOL_CAPABILITIES.aliyun_acs3
  if (proto === 'custom_http_rpc') return DEFAULT_PROTOCOL_CAPABILITIES.custom_http_rpc
  if (proto === 'rest') return DEFAULT_PROTOCOL_CAPABILITIES.tc_im_v4
  return DEFAULT_PROTOCOL_CAPABILITIES.tc_api3
}

export function getApiHttpMethod(api?: Pick<ApiMeta, 'http_method'> | null): string {
  const raw = (api?.http_method || 'POST').trim().toUpperCase()
  return raw || 'POST'
}

export function getMethodBadgeClasses(
  method: string,
  variant: 'pill' | 'compact' | 'active' = 'compact'
): string {
  const upper = (method || 'POST').trim().toUpperCase()
  if (variant === 'active') {
    if (upper === 'GET') return 'bg-emerald-600 text-white shadow-2xs font-bold border-emerald-600'
    if (upper === 'DELETE') return 'bg-rose-600 text-white shadow-2xs font-bold border-rose-600'
    if (upper === 'PUT') return 'bg-amber-600 text-white shadow-2xs font-bold border-amber-600'
    if (upper === 'PATCH') return 'bg-violet-600 text-white shadow-2xs font-bold border-violet-600'
    return 'bg-blue-600 text-white shadow-2xs font-bold border-blue-600'
  }
  if (variant === 'pill') {
    if (upper === 'GET') {
      return 'bg-emerald-500/10 dark:bg-emerald-500/15 text-emerald-700 dark:text-emerald-400 border-slate-200 dark:border-slate-750'
    }
    if (upper === 'PUT') {
      return 'bg-amber-500/10 dark:bg-amber-500/15 text-amber-700 dark:text-amber-400 border-slate-200 dark:border-slate-750'
    }
    if (upper === 'PATCH') {
      return 'bg-violet-500/10 dark:bg-violet-500/15 text-violet-700 dark:text-violet-400 border-slate-200 dark:border-slate-750'
    }
    if (upper === 'DELETE') {
      return 'bg-rose-500/10 dark:bg-rose-500/15 text-rose-700 dark:text-rose-400 border-slate-200 dark:border-slate-750'
    }
    if (upper === 'HEAD' || upper === 'OPTIONS') {
      return 'bg-slate-500/10 dark:bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-750'
    }
    return 'bg-orange-500/10 dark:bg-orange-500/15 text-orange-600 dark:text-orange-400 border-slate-200 dark:border-slate-750'
  }
  // compact (tree items, tabs, dropdowns)
  if (upper === 'GET') {
    return 'bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800'
  }
  if (upper === 'PUT') {
    return 'bg-amber-50 dark:bg-amber-950/60 text-amber-700 dark:text-amber-300 border-amber-200 dark:border-amber-800'
  }
  if (upper === 'PATCH') {
    return 'bg-violet-50 dark:bg-violet-950/60 text-violet-700 dark:text-violet-300 border-violet-200 dark:border-violet-800'
  }
  if (upper === 'DELETE') {
    return 'bg-rose-50 dark:bg-rose-950/60 text-rose-700 dark:text-rose-300 border-rose-200 dark:border-rose-800'
  }
  if (upper === 'HEAD' || upper === 'OPTIONS') {
    return 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-400 border-slate-200 dark:border-slate-700'
  }
  return 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-400 border-slate-200/80 dark:border-slate-750'
}

export function getActiveOpenApiEnv(service?: CloudService | null): OpenApiEnvSummary | null {
  const envs = service?.environments
  if (!Array.isArray(envs) || envs.length === 0) return null
  return (
    envs.find((e) => Boolean(e.is_active)) ||
    (service?.activeEnvId ? envs.find((e) => e.id === service.activeEnvId) : undefined) ||
    envs[0] ||
    null
  )
}

export function resolveOpenApiBaseUrl(
  api?: Pick<ApiMeta, 'endpoint'> | null,
  service?: CloudService | null
): string {
  const activeEnv = getActiveOpenApiEnv(service)
  const raw = (activeEnv?.base_url || service?.baseUrl || api?.endpoint || '').trim()
  if (!raw) return ''
  const withScheme = /^https?:\/\//i.test(raw) ? raw : `https://${raw}`
  return withScheme.replace(/\/+$/, '')
}

export function resolveOpenApiPathTemplate(
  api?: Pick<ApiMeta, 'path_template' | 'command'> | null
): string {
  const rawTemplate = (api?.path_template || '').trim()
  if (rawTemplate) {
    return rawTemplate.startsWith('/') ? rawTemplate : `/${rawTemplate}`
  }
  const rawCommand = (api?.command || '').trim()
  if (!rawCommand) return '/'
  const spaceIdx = rawCommand.indexOf(' ')
  const candidate = spaceIdx >= 0 ? rawCommand.slice(spaceIdx + 1).trim() : rawCommand
  if (!candidate) return '/'
  return candidate.startsWith('/') ? candidate : `/${candidate}`
}

function extractPathTemplateVars(pathTemplate: string): string[] {
  const vars: string[] = []
  const seen = new Set<string>()
  const re = /\{([^{}]+)\}/g
  let m: RegExpExecArray | null
  while ((m = re.exec(pathTemplate || '')) !== null) {
    const name = m[1].trim()
    if (name && !seen.has(name)) {
      seen.add(name)
      vars.push(name)
    }
  }
  return vars
}

const BODYLESS_METHODS = new Set(['GET', 'HEAD', 'OPTIONS', 'DELETE'])
const NO_BODY_METHODS = new Set(['GET', 'HEAD', 'OPTIONS'])

export interface PartitionedOpenApiFields {
  pathFields: ApiField[]
  queryFields: ApiField[]
  headerFields: ApiField[]
  cookieFields: ApiField[]
  bodyFields: ApiField[]
}

export function partitionOpenApiFields(
  api: Pick<ApiMeta, 'http_method' | 'path_template' | 'command' | 'param_locations' | 'fields'> | null | undefined,
  effectiveFields: ApiField[]
): PartitionedOpenApiFields {
  const pathTemplate = resolveOpenApiPathTemplate(api)
  const templateVars = extractPathTemplateVars(pathTemplate)
  const templateVarSet = new Set(templateVars)
  const paramLocations = api?.param_locations || {}
  const httpMethod = getApiHttpMethod(api)

  const pathFields: ApiField[] = []
  const queryFields: ApiField[] = []
  const headerFields: ApiField[] = []
  const cookieFields: ApiField[] = []
  const bodyFields: ApiField[] = []
  const seenPathVars = new Set<string>()

  for (const field of effectiveFields) {
    const rawLoc = paramLocations[field.name] || field.location
    let loc = rawLoc ? rawLoc.toLowerCase() : ''
    if (!loc) {
      if (templateVarSet.has(field.name)) {
        loc = 'path'
      } else if (BODYLESS_METHODS.has(httpMethod)) {
        loc = 'query'
      } else {
        loc = 'body'
      }
    }

    if (loc === 'path') {
      seenPathVars.add(field.name)
      pathFields.push(field.required ? field : { ...field, required: true })
    } else if (loc === 'query') {
      queryFields.push(field)
    } else if (loc === 'header') {
      headerFields.push(field)
    } else if (loc === 'cookie') {
      cookieFields.push(field)
    } else {
      bodyFields.push(field)
    }
  }

  for (const varName of templateVars) {
    if (!seenPathVars.has(varName)) {
      pathFields.push({
        name: varName,
        label: varName,
        type: 'string',
        required: true,
        default: '',
        placeholder: `路径参数 {${varName}}`,
        help_text: `URL 路径模板参数 {${varName}}`,
        aliases: [],
      })
    }
  }

  return { pathFields, queryFields, headerFields, cookieFields, bodyFields }
}

export function getDefaultRequestTab(
  api?: Pick<ApiMeta, 'protocol' | 'protocol_id' | 'service_type' | 'http_method' | 'path_template' | 'command' | 'param_locations' | 'fields' | 'request_body_mode'> | null,
  service?: Pick<CloudService, 'protocol' | 'protocolId' | 'capabilities' | 'id'> | null
): 'params' | 'body' {
  if (!api) return 'body'
  const caps = resolveProtocolCapabilities(api, service)
  if (!caps.supports_path_params && !caps.supports_query_params) {
    return 'body'
  }
  const declaredMode = (api.request_body_mode || '').trim().toLowerCase()
  if (declaredMode === 'none') {
    return 'params'
  }
  if (
    declaredMode === 'binary' ||
    declaredMode === 'form-data' ||
    declaredMode === 'urlencoded' ||
    declaredMode === 'raw' ||
    declaredMode === 'json'
  ) {
    return 'body'
  }
  const partitions = partitionOpenApiFields(api, api.fields || [])
  const hasParams = partitions.pathFields.length > 0 || partitions.queryFields.length > 0
  const httpMethod = getApiHttpMethod(api)
  if (partitions.bodyFields.length === 0 && (hasParams || BODYLESS_METHODS.has(httpMethod))) {
    return 'params'
  }
  return 'body'
}

export interface OpenApiUrlPreview {
  baseUrl: string
  resolvedPath: string
  queryString: string
  fullUrl: string
  missingPathParams: string[]
}

export function buildOpenApiUrlPreview(opts: {
  baseUrl: string
  pathTemplate: string
  paramLocations?: Record<string, string>
  payload: Record<string, any>
  httpMethod: string
}): OpenApiUrlPreview {
  const baseClean = (opts.baseUrl || '').trim().replace(/\/+$/, '')
  const template = (opts.pathTemplate || '/').trim()
  const pathWithSlash = template.startsWith('/') ? template : `/${template}`
  const templateVars = extractPathTemplateVars(pathWithSlash)
  const templateVarSet = new Set(templateVars)
  const paramLocations = opts.paramLocations || {}
  const payload = opts.payload && typeof opts.payload === 'object' ? opts.payload : {}
  const method = (opts.httpMethod || 'POST').trim().toUpperCase()

  const missingPathParams: string[] = []
  let resolvedPath = pathWithSlash

  for (const varName of templateVars) {
    const val = payload[varName]
    if (val === undefined || val === null || String(val).trim() === '') {
      missingPathParams.push(varName)
    } else {
      resolvedPath = resolvedPath
        .split(`{${varName}}`)
        .join(encodeURIComponent(String(val)))
    }
  }

  // Also check any explicit path-located fields not in templateVars just in case
  const queryPairs: string[] = []
  for (const [key, val] of Object.entries(payload)) {
    if (val === undefined || val === null || val === '') continue
    const explicitLoc = paramLocations[key]?.toLowerCase()
    const inferredLoc =
      explicitLoc || (templateVarSet.has(key) ? 'path' : BODYLESS_METHODS.has(method) ? 'query' : 'body')

    if (inferredLoc !== 'query') continue

    if (Array.isArray(val)) {
      for (const item of val) {
        if (item !== undefined && item !== null && String(item) !== '') {
          queryPairs.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(item))}`)
        }
      }
    } else if (typeof val === 'object') {
      queryPairs.push(`${encodeURIComponent(key)}=${encodeURIComponent(JSON.stringify(val))}`)
    } else {
      queryPairs.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(val))}`)
    }
  }

  const queryString = queryPairs.join('&')
  const pathAndQuery = queryString ? `${resolvedPath}?${queryString}` : resolvedPath
  const fullUrl = baseClean ? `${baseClean}${pathAndQuery}` : pathAndQuery

  return {
    baseUrl: baseClean,
    resolvedPath,
    queryString,
    fullUrl,
    missingPathParams,
  }
}

export interface HeaderRow {
  key: string
  value: string
  desc: string
  required?: boolean
}

export function buildOpenApiAuthHeaders(
  service?: CloudService | null,
  hasBody: boolean = false
): HeaderRow[] {
  const rows: HeaderRow[] = []
  if (hasBody) {
    rows.push({
      key: 'Content-Type',
      value: 'application/json; charset=utf-8',
      desc: 'OpenAPI 请求体默认采用 UTF-8 JSON 格式',
      required: true,
    })
  }
  rows.push({
    key: 'Accept',
    value: 'application/json',
    desc: '期望目标服务返回 JSON 格式响应',
    required: false,
  })

  const env = getActiveOpenApiEnv(service)
  const authType = (env?.auth_type || 'none').toLowerCase()
  const authConfig = env?.auth_config || {}
  const hasCreds = Boolean(env?.has_credentials)

  if (authType === 'bearer') {
    rows.push({
      key: 'Authorization',
      value: hasCreds ? 'Bearer <Vault 密钥已配置 · 执行时自动注入>' : 'Bearer <未配置 Token>',
      desc: 'Bearer Token 身份认证头，凭据安全存储在服务端加密 Vault 中，执行时由网关自动注入',
      required: true,
    })
  } else if (authType === 'basic') {
    rows.push({
      key: 'Authorization',
      value: hasCreds ? 'Basic <Vault 账号密钥已配置 · 执行时自动注入>' : 'Basic <未配置 Basic 凭据>',
      desc: 'HTTP Basic 认证头，凭据在服务端加密存储并在请求时编码注入',
      required: true,
    })
  } else if (authType === 'api_key') {
    const loc = String(authConfig.in || 'header').toLowerCase()
    if (loc !== 'query') {
      const headerName = String(authConfig.name || 'X-API-Key')
      rows.push({
        key: headerName,
        value: hasCreds ? '<Vault API Key 已配置 · 执行时自动注入>' : '<未配置 API Key>',
        desc: `API Key 认证请求头 (${headerName})，密钥由服务端 Vault 注入`,
        required: true,
      })
    }
  } else if (authType === 'headers') {
    rows.push({
      key: 'Custom Auth Headers',
      value: hasCreds ? '<Vault 自定义认证头已配置 · 执行时自动注入>' : '<未配置自定义认证头>',
      desc: '在服务环境 Vault 中配置的自定义认证请求头，执行时自动合并发送',
      required: true,
    })
  }

  return rows
}

export function getOpenApiAuthQueryParam(
  service?: CloudService | null
): { key: string; value: string; desc: string } | null {
  const env = getActiveOpenApiEnv(service)
  if (!env || (env.auth_type || '').toLowerCase() !== 'api_key') return null
  const authConfig = env.auth_config || {}
  if (String(authConfig.in || 'header').toLowerCase() !== 'query') return null
  const paramName = String(authConfig.name || 'api_key')
  return {
    key: paramName,
    value: env.has_credentials ? '<Vault API Key 已配置 · 执行时自动附加>' : '<未配置 API Key>',
    desc: '通过 URL Query 参数传递的服务级 API Key，执行时由服务端安全注入',
  }
}

export function buildAliyunAcs3Headers(
  api?: Pick<ApiMeta, 'action' | 'command' | 'version' | 'endpoint'> | null,
  service?: CloudService | null,
  hasBody: boolean = false
): HeaderRow[] {
  const action = api?.action || api?.command || '<Action>'
  const version = api?.version || '<Version>'
  const endpointHost = String(api?.endpoint || service?.baseUrl || 'ecs.cn-hangzhou.aliyuncs.com')
    .replace(/^https?:\/\//i, '')
    .replace(/\/.*$/, '')
  const rows: HeaderRow[] = [
    {
      key: 'Host',
      value: endpointHost,
      desc: '阿里云 OpenAPI 产品接入域名',
      required: true,
    },
    {
      key: 'x-acs-action',
      value: action,
      desc: '阿里云 ACS3 操作名 (Action)',
      required: true,
    },
    {
      key: 'x-acs-version',
      value: version,
      desc: '阿里云 OpenAPI 版本日期',
      required: true,
    },
    {
      key: 'x-acs-date',
      value: '<UTC ISO8601 时间戳，由签名引擎自动注入>',
      desc: 'ACS3-HMAC-SHA256 请求时间戳 (YYYY-MM-DDTHH:MM:SSZ)',
      required: true,
    },
    {
      key: 'x-acs-signature-nonce',
      value: '<随机防重放 Nonce，由签名引擎自动注入>',
      desc: '每次请求唯一随机串，用于防止重放攻击',
      required: true,
    },
    {
      key: 'x-acs-content-sha256',
      value: '<RequestBody SHA256 Hex，由签名引擎计算>',
      desc: '规范化请求体摘要',
      required: true,
    },
    {
      key: 'Authorization',
      value: 'ACS3-HMAC-SHA256 Credential=<AccessKeyId>,SignedHeaders=...,Signature=<Calculated>',
      desc: '阿里云 V3 签名摘要头（执行或预览时自动计算注入）',
      required: true,
    },
  ]
  if (hasBody) {
    rows.unshift({
      key: 'Content-Type',
      value: 'application/json; charset=utf-8',
      desc: '请求体编码格式',
      required: false,
    })
  }
  return rows
}

export function buildAliyunAcs3CurlFromDraft(opts: {
  baseUrl: string
  pathTemplate: string
  httpMethod: string
  draft: OpenApiRequestDraft
  api?: ApiMeta | null
  service?: CloudService | null
}): string {
  const method = (opts.httpMethod || 'POST').trim().toUpperCase()
  const preview = buildOpenApiUrlPreviewFromDraft({
    baseUrl: opts.baseUrl,
    pathTemplate: opts.pathTemplate,
    draft: opts.draft,
    api: opts.api,
    service: opts.service,
  })
  const url = preview.fullUrl || `${opts.baseUrl}${opts.pathTemplate}`
  const action = opts.api?.action || opts.api?.command || 'Action'
  const version = opts.api?.version || ''
  const lines = [
    `curl -X ${method} ${quoteShellSingle(url)}`,
    `  -H ${quoteShellSingle(`x-acs-action: ${action}`)}`,
    ...(version ? [`  -H ${quoteShellSingle(`x-acs-version: ${version}`)}`] : []),
    `  -H "x-acs-date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"`,
    `  -H 'Authorization: ACS3-HMAC-SHA256 Credential=<ACCESS_KEY_ID>,SignedHeaders=...,Signature=<redacted>'`,
  ]
  for (const row of opts.draft.headers || []) {
    if (row.enabled && row.key.trim()) {
      lines.push(`  -H ${quoteShellSingle(`${row.key.trim()}: ${row.value}`)}`)
    }
  }
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && opts.draft.bodyMode !== 'none') {
    const rawBody =
      opts.draft.bodyMode === 'json'
        ? opts.draft.bodyJsonText.trim()
        : opts.draft.bodyMode === 'raw'
        ? opts.draft.bodyRawText.trim()
        : ''
    if (rawBody) {
      lines.push(`  -H "Content-Type: ${opts.draft.contentType || 'application/json'}"`)
      lines.push(`  -d '${escapeSingleQuotedShellArg(rawBody)}'`)
    }
  }
  return lines.join(' \\\n')
}

export function buildOpenApiCurl(opts: {
  baseUrl: string
  pathTemplate: string
  paramLocations?: Record<string, string>
  payload: Record<string, any>
  httpMethod: string
  authType?: string
  authConfig?: Record<string, any>
}): string {
  const method = (opts.httpMethod || 'POST').trim().toUpperCase()
  const preview = buildOpenApiUrlPreview({
    baseUrl: opts.baseUrl,
    pathTemplate: opts.pathTemplate,
    paramLocations: opts.paramLocations,
    payload: opts.payload,
    httpMethod: method,
  })
  const lines: string[] = [`curl -X ${method} ${quoteShellSingle(preview.fullUrl)}`]

  const authType = (opts.authType || 'none').toLowerCase()
  const authCfg = opts.authConfig || {}
  if (authType === 'bearer') {
    lines.push(`  -H 'Authorization: Bearer <token>'`)
  } else if (authType === 'basic') {
    lines.push(`  -H 'Authorization: Basic <credentials>'`)
  } else if (authType === 'api_key' && String(authCfg.in || 'header').toLowerCase() !== 'query') {
    lines.push(`  -H ${quoteShellSingle(`${String(authCfg.name || 'X-API-Key')}: <api_key>`)}`)
  } else if (authType === 'headers') {
    lines.push(`  -H 'X-Custom-Auth: <vault_headers>'`)
  }

  const templateVars = new Set(extractPathTemplateVars(opts.pathTemplate))
  const paramLocations = opts.paramLocations || {}
  const payload = opts.payload && typeof opts.payload === 'object' ? opts.payload : {}
  const bodyPayload: Record<string, any> = {}

  for (const [key, val] of Object.entries(payload)) {
    if (val === undefined || val === null) continue
    const explicitLoc = paramLocations[key]?.toLowerCase()
    const loc = explicitLoc || (templateVars.has(key) ? 'path' : BODYLESS_METHODS.has(method) ? 'query' : 'body')
    if (loc === 'header') {
      if (String(val) !== '') {
        lines.push(`  -H ${quoteShellSingle(`${key}: ${String(val)}`)}`)
      }
    } else if (loc === 'body') {
      bodyPayload[key] = val
    }
  }

  const hasBody = Object.keys(bodyPayload).length > 0 && !NO_BODY_METHODS.has(method)
  if (hasBody) {
    lines.push('  -H "Content-Type: application/json; charset=utf-8"')
    lines.push(`  -d '${escapeSingleQuotedShellArg(JSON.stringify(bodyPayload, null, 2))}'`)
  } else if (!BODYLESS_METHODS.has(method)) {
    lines.push('  -H "Content-Type: application/json; charset=utf-8"')
  }

  return lines.join(' \\\n')
}

function isPlaceholderCredential(raw: string): boolean {
  const val = raw.trim()
  if (!val) return true
  if (val.startsWith('<') && val.endsWith('>')) return true
  if (val === 'USER_SIG_HERE' || val === 'YOUR_SECRET_ID' || val === '...' || val === '******') return true
  if (val.includes('***')) return true
  return false
}

export function hasRealCurlCredentials(curlStr: string): boolean {
  if (!curlStr) return false

  // 1. IM UserSig
  const usersigMatch = curlStr.match(/[?&]usersig=([^&"'\s\\]+)/)
  if (usersigMatch && !isPlaceholderCredential(usersigMatch[1])) {
    return true
  }

  // 2. TC3 Authorization
  const tc3Match = curlStr.match(/Authorization:\s*TC3-HMAC-SHA256\s+Credential=([^/\s"']+)/i)
  if (
    tc3Match &&
    !isPlaceholderCredential(tc3Match[1]) &&
    !curlStr.includes('Credential=YOUR_SECRET_ID') &&
    !curlStr.includes('Credential=<') &&
    !curlStr.includes('Signature=***') &&
    !/\/\.{3}["']/.test(curlStr)
  ) {
    return true
  }

  // 2.5 ACS3 Authorization (Alibaba Cloud)
  const acs3Match = curlStr.match(/Authorization:\s*ACS3-HMAC-SHA256\s+Credential=([^,\s"']+)/i)
  if (
    acs3Match &&
    !isPlaceholderCredential(acs3Match[1]) &&
    !curlStr.includes('Signature=***') &&
    !curlStr.includes('Signature=<')
  ) {
    return true
  }

  // 3. Bearer / Basic Authorization
  const authMatch = curlStr.match(/Authorization:\s*(Bearer|Basic)\s+([^\s"']+)/i)
  if (authMatch && !isPlaceholderCredential(authMatch[2])) {
    return true
  }

  // 4. API Key / Token / Secret Headers (-H 'X-API-Key: xxx' or -H "X-API-Key: xxx")
  const headerRe = /-H\s*["']([^"':]+):\s*([^"']+)["']/gi
  let hm: RegExpExecArray | null
  while ((hm = headerRe.exec(curlStr)) !== null) {
    const headerName = hm[1].trim().toLowerCase()
    const headerVal = hm[2].trim()
    if (
      headerName === 'authorization' ||
      headerName === 'x-api-key' ||
      headerName === 'api-key' ||
      headerName === 'x-acs-security-token' ||
      /(token|secret|key|auth)$/.test(headerName)
    ) {
      if (
        headerVal.toLowerCase().startsWith('tc3-hmac-sha256') ||
        headerVal.toLowerCase().startsWith('acs3-hmac-sha256')
      ) {
        continue
      }
      const strippedVal =
        headerName === 'authorization'
          ? headerVal.replace(/^(?:Bearer|Basic)\s+/i, '').trim()
          : headerVal
      if (!isPlaceholderCredential(strippedVal)) {
        return true
      }
    }
  }

  // 5. Query param secrets (api_key, apikey, token, access_token)
  const queryMatch = curlStr.match(/[?&](?:api_?key|access_token|token)=([^&"'\s\\]+)/i)
  if (queryMatch && !isPlaceholderCredential(queryMatch[1])) {
    return true
  }

  return false
}

function maskSecretValue(val: string): string {
  if (isPlaceholderCredential(val)) return val
  if (val.length > 24) {
    return `${val.slice(0, 10)}...******...${val.slice(-6)}`
  }
  return '******'
}

export function maskCurlCredentials(curlStr: string): string {
  if (!curlStr) return ''
  let masked = curlStr

  // 1. Mask IM UserSig
  masked = masked.replace(/([?&]usersig=)([^&"'\s\\]+)/g, (fullMatch, prefix, sig) => {
    if (isPlaceholderCredential(sig)) return fullMatch
    return `${prefix}${maskSecretValue(sig)}`
  })

  // 2. Mask Query secret parameters
  masked = masked.replace(
    /([?&](?:api_?key|access_token|token)=)([^&"'\s\\]+)/gi,
    (fullMatch, prefix, val) => {
      if (isPlaceholderCredential(val)) return fullMatch
      return `${prefix}******`
    }
  )

  // 3. Mask TC3 & ACS3 Authorization
  masked = masked.replace(
    /(-H\s*["']Authorization:\s*TC3-HMAC-SHA256\s+Credential=)([^/]+)(\/[^"']*)(["'])/g,
    (fullMatch, p1, secId, rest, p4) => {
      if (isPlaceholderCredential(secId)) return fullMatch
      const maskedSecId = secId.length > 8 ? `${secId.slice(0, 4)}...${secId.slice(-4)}` : '****'
      return `${p1}${maskedSecId}${rest.replace(/Signature=[^"',\s]+/, 'Signature=******')}${p4}`
    }
  )
  masked = masked.replace(
    /(-H\s*["']Authorization:\s*ACS3-HMAC-SHA256\s+Credential=)([^,\s"']+)(,[^"']*)(["'])/gi,
    (fullMatch, p1, akId, rest, p4) => {
      if (isPlaceholderCredential(akId)) return fullMatch
      const maskedAkId = akId.length > 8 ? `${akId.slice(0, 4)}...${akId.slice(-4)}` : '****'
      return `${p1}${maskedAkId}${rest.replace(/Signature=[^"',\s]+/, 'Signature=******')}${p4}`
    }
  )

  // 4. Mask Bearer / Basic Authorization headers
  masked = masked.replace(
    /(-H\s*["']Authorization:\s*(?:Bearer|Basic)\s+)([^"']+)(["'])/gi,
    (fullMatch, prefix, token, quote) => {
      if (isPlaceholderCredential(token)) return fullMatch
      return `${prefix}${maskSecretValue(token)}${quote}`
    }
  )

  // 5. Mask API-Key / Secret / Token / Auth custom headers
  masked = masked.replace(
    /(-H\s*["'])([^"':]+)(:\s*)([^"']+)(["'])/gi,
    (fullMatch, prefix, headerName, sep, headerVal, quote) => {
      const lower = headerName.trim().toLowerCase()
      if (lower === 'authorization') return fullMatch
      const isSensitive =
        lower === 'x-api-key' ||
        lower === 'api-key' ||
        lower === 'x-acs-security-token' ||
        /(token|secret|key|auth)$/.test(lower)
      if (!isSensitive || isPlaceholderCredential(headerVal)) {
        return fullMatch
      }
      return `${prefix}${headerName}${sep}******${quote}`
    }
  )

  return masked
}

export interface ClassifiedInvokeResponse {
  isDryRun: boolean
  isOk: boolean
  statusLabel: string
  httpStatus?: number
  errorCode: number | string
  errorMessage?: string
  isTencentApi3Error: boolean
  prettyPayload: any
  responseHeaders: Record<string, string> | null
  responseKind?: OpenApiResponseKind
  responseContentType?: string
  responseBase64?: string
  responseFilename?: string
  responseSizeBytes?: number
  responseCookies?: ResponseCookie[]
  envName?: string
  envTag?: string
  executedUrl?: string
}

function normalizeResponseHeaders(rawHeaders: unknown): Record<string, string> | null {
  if (!rawHeaders || typeof rawHeaders !== 'object' || Array.isArray(rawHeaders)) return null
  const entries = Object.entries(rawHeaders as Record<string, unknown>)
  if (entries.length === 0) return null
  const out: Record<string, string> = {}
  for (const [k, v] of entries) {
    if (v !== undefined && v !== null) {
      out[k] = String(v)
    }
  }
  return Object.keys(out).length > 0 ? out : null
}

export function classifyInvokeResponse(
  invokeResponse: any,
  protocol?: ApiProtocol
): ClassifiedInvokeResponse {
  if (!invokeResponse || typeof invokeResponse !== 'object') {
    return {
      isDryRun: false,
      isOk: false,
      statusLabel: 'ERR',
      errorCode: -1,
      isTencentApi3Error: false,
      prettyPayload: invokeResponse,
      responseHeaders: null,
    }
  }

  const resolvedProto: ApiProtocol =
    protocol ||
    (invokeResponse.protocol === 'openapi' || invokeResponse.response?._protocol === 'openapi' || invokeResponse.protocol_id === 'openapi_http'
      ? 'openapi'
      : invokeResponse.protocol === 'aliyun_acs3' || invokeResponse.response?._protocol === 'aliyun_acs3' || invokeResponse.protocol_id === 'aliyun_acs3'
      ? 'aliyun_acs3'
      : invokeResponse.protocol === 'custom_http_rpc' || invokeResponse.response?._protocol === 'custom_http_rpc' || invokeResponse.protocol_id === 'custom_http_rpc'
      ? 'custom_http_rpc'
      : invokeResponse.response?.Response
      ? 'api3'
      : 'rest')

  const resp = invokeResponse.response
  const isDryRun = Boolean(invokeResponse.dry_run)
  const previewHeaders = normalizeResponseHeaders(invokeResponse.headers)
  const actualHeaders = normalizeResponseHeaders(resp?.ResponseHeaders)

  if (isDryRun) {
    return {
      isDryRun: true,
      isOk: true,
      statusLabel: 'PREVIEW (DRY-RUN)',
      errorCode: 0,
      isTencentApi3Error: false,
      prettyPayload: resp || invokeResponse,
      responseHeaders: actualHeaders || previewHeaders,
      envName: resp?._env_name,
      envTag: resp?._env_tag,
      executedUrl: invokeResponse.preview_url || resp?._url,
    }
  }

  if (invokeResponse.status === 'cancelled') {
    return {
      isDryRun: false,
      isOk: false,
      statusLabel: 'CANCELLED',
      errorCode: 'CANCELLED',
      errorMessage: invokeResponse.message || '请求已手动取消',
      isTencentApi3Error: false,
      prettyPayload: invokeResponse,
      responseHeaders: null,
    }
  }

  if (invokeResponse.status === 'error' && !resp && !invokeResponse.invocation) {
    return {
      isDryRun: false,
      isOk: false,
      statusLabel: invokeResponse.message ? 'FAIL (ERR)' : 'ERROR',
      errorCode: -1,
      errorMessage: invokeResponse.message,
      isTencentApi3Error: false,
      prettyPayload: invokeResponse,
      responseHeaders: null,
    }
  }

  // Canonical InvocationResult path (direct protocol-agnostic envelope without legacy guessing)
  const inv = invokeResponse.invocation
  if (inv && typeof inv === 'object' && inv.status && inv.payload) {
    const invStatus = inv.status || {}
    const invPayload = inv.payload || {}
    const invError = inv.error || null
    const invHeaders = normalizeResponseHeaders(inv.headers)
    const rawKind = typeof invPayload.kind === 'string' ? invPayload.kind.toLowerCase() : undefined
    const responseKind: OpenApiResponseKind | undefined =
      rawKind === 'json' ||
      rawKind === 'xml' ||
      rawKind === 'html' ||
      rawKind === 'text' ||
      rawKind === 'image' ||
      rawKind === 'binary' ||
      rawKind === 'empty'
        ? rawKind
        : undefined
    const responseCookies: ResponseCookie[] | undefined = Array.isArray(inv.cookies)
      ? inv.cookies
          .filter((c: any) => c && typeof c === 'object' && c.name)
          .map((c: any) => ({
            name: String(c.name),
            value: String(c.value ?? ''),
            attributes: c.attributes ? String(c.attributes) : undefined,
          }))
      : undefined
    const envSnap = inv.env_snapshot || {}
    return {
      isDryRun: false,
      isOk: Boolean(inv.ok),
      statusLabel: String(invStatus.label || (inv.ok ? 'OK' : 'FAIL')),
      httpStatus: typeof inv.http_status === 'number' ? inv.http_status : undefined,
      errorCode: inv.ok ? 0 : (invError?.code ?? invStatus.code ?? -1),
      errorMessage: inv.ok ? undefined : String(invError?.message || ''),
      isTencentApi3Error: Boolean(
        resolvedProto === 'api3' && (invPayload?.data?.Response?.Error || resp?.Response?.Error)
      ),
      prettyPayload: invPayload.data !== undefined ? invPayload.data : invokeResponse,
      responseHeaders: invHeaders || actualHeaders || previewHeaders,
      responseKind,
      responseContentType: invPayload.content_type ? String(invPayload.content_type) : undefined,
      responseBase64: typeof invPayload.base64 === 'string' ? invPayload.base64 : undefined,
      responseFilename: typeof invPayload.filename === 'string' ? invPayload.filename : undefined,
      responseSizeBytes: typeof invPayload.size_bytes === 'number' ? invPayload.size_bytes : undefined,
      responseCookies,
      envName: envSnap.env_name || resp?._env_name,
      envTag: envSnap.env_tag || resp?._env_tag,
      executedUrl: inv.executed_url || invokeResponse.preview_url || resp?._url,
    }
  }

  if (resolvedProto === 'openapi' || resolvedProto === 'aliyun_acs3' || resolvedProto === 'custom_http_rpc') {
    const httpStatus =
      typeof resp?.HttpStatus === 'number'
        ? resp.HttpStatus
        : typeof invokeResponse.status_code === 'number'
        ? invokeResponse.status_code
        : undefined
    const isOk =
      httpStatus !== undefined
        ? httpStatus >= 200 && httpStatus < 400
        : resp?.ActionStatus === 'OK' && (resp?.ErrorCode === 0 || resp?.ErrorCode === undefined)
    const statusText = httpStatus !== undefined ? HTTP_STATUS_TEXT[httpStatus] || '' : ''
    const statusLabel =
      httpStatus !== undefined
        ? `${httpStatus}${statusText ? ` ${statusText}` : ''}`
        : isOk
        ? '200 OK'
        : `FAIL (${resp?.ErrorCode ?? 'ERR'})`

    const prettyPayload =
      resp && typeof resp === 'object' && 'Response' in resp ? resp.Response : resp || invokeResponse

    const rawKind = typeof resp?.ResponseKind === 'string' ? resp.ResponseKind.toLowerCase() : undefined
    const responseKind: OpenApiResponseKind | undefined =
      rawKind === 'json' ||
      rawKind === 'xml' ||
      rawKind === 'html' ||
      rawKind === 'text' ||
      rawKind === 'image' ||
      rawKind === 'binary' ||
      rawKind === 'empty'
        ? rawKind
        : undefined
    const responseCookies: ResponseCookie[] | undefined = Array.isArray(resp?.ResponseCookies)
      ? resp.ResponseCookies
          .filter((c: any) => c && typeof c === 'object' && c.name)
          .map((c: any) => ({
            name: String(c.name),
            value: String(c.value ?? ''),
            attributes: c.attributes ? String(c.attributes) : undefined,
          }))
      : undefined

    return {
      isDryRun: false,
      isOk,
      statusLabel,
      httpStatus,
      errorCode: isOk ? 0 : resp?.ErrorCode ?? httpStatus ?? -1,
      errorMessage: !isOk ? resp?.ErrorInfo || (httpStatus ? `HTTP ${httpStatus}` : undefined) : undefined,
      isTencentApi3Error: false,
      prettyPayload,
      responseHeaders: actualHeaders || previewHeaders,
      responseKind,
      responseContentType: typeof resp?.ResponseContentType === 'string' ? resp.ResponseContentType : undefined,
      responseBase64: typeof resp?.ResponseBase64 === 'string' ? resp.ResponseBase64 : undefined,
      responseFilename: typeof resp?.ResponseFilename === 'string' ? resp.ResponseFilename : undefined,
      responseSizeBytes: typeof resp?.ResponseSizeBytes === 'number' ? resp.ResponseSizeBytes : undefined,
      responseCookies: responseCookies && responseCookies.length > 0 ? responseCookies : undefined,
      envName: resp?._env_name,
      envTag: resp?._env_tag,
      executedUrl: resp?._url || invokeResponse.preview_url,
    }
  }

  if (resp?.Response) {
    const tc3Err = resp.Response.Error
    const isOk = !tc3Err
    return {
      isDryRun: false,
      isOk,
      statusLabel: isOk ? '200 OK' : `FAIL (${tc3Err.Code || 'ERR'})`,
      httpStatus: isOk ? 200 : undefined,
      errorCode: isOk ? 0 : tc3Err.Code || resp?.ErrorCode || -1,
      errorMessage: tc3Err?.Message || resp?.ErrorInfo,
      isTencentApi3Error: Boolean(tc3Err),
      prettyPayload: resp,
      responseHeaders: actualHeaders || previewHeaders,
    }
  }

  const isImOk =
    resp?.ActionStatus === 'OK' && (resp?.ErrorCode === 0 || resp?.ErrorCode === undefined)
  return {
    isDryRun: false,
    isOk: isImOk,
    statusLabel: isImOk
      ? '200 OK'
      : `FAIL (${
          resp?.ErrorCode !== undefined
            ? `Code: ${resp.ErrorCode}`
            : `HTTP ${invokeResponse.status_code || 'ERR'}`
        })`,
    httpStatus: isImOk ? 200 : invokeResponse.status_code,
    errorCode: isImOk ? 0 : resp?.ErrorCode ?? -1,
    errorMessage: resp?.ErrorInfo,
    isTencentApi3Error: false,
    prettyPayload: resp || invokeResponse,
    responseHeaders: actualHeaders || previewHeaders,
  }
}

export type OpenApiBodyMode = 'none' | 'json' | 'form-data' | 'urlencoded' | 'binary' | 'raw'
export type OpenApiAuthMode = 'inherit' | 'none' | 'bearer' | 'api_key' | 'basic' | 'headers'
export type OpenApiResponseKind = 'json' | 'xml' | 'html' | 'text' | 'image' | 'binary' | 'empty'
export type RequestDraft = OpenApiRequestDraft

export function createInitialRequestDraft(
  api: ApiMeta,
  caps?: ProtocolCapabilities | null
): RequestDraft {
  const draft = createInitialOpenApiDraft(api)
  if (caps && caps.body_modes.length > 0 && !caps.body_modes.includes(draft.bodyMode)) {
    return {
      ...draft,
      bodyMode: (caps.body_modes[0] as OpenApiBodyMode) || 'none',
    }
  }
  return draft
}

export interface DocExampleTabPatchResult {
  patch: Record<string, any>
  nextDraft?: OpenApiRequestDraft
  targetTab: 'params' | 'body' | 'headers' | 'cookies' | 'auth' | 'assertions' | 'docs'
  toastMessage: string
  toastType: 'success' | 'info'
}

export function buildDocExampleTabPatch(
  api: ApiMeta,
  service: CloudService | null,
  example: { title?: string; content: string; clean_json?: string },
  existingDraft?: OpenApiRequestDraft | null
): DocExampleTabPatchResult {
  const raw = example.clean_json || example.content || ''
  const titleLabel = example.title || '请求示例'
  const protocol = resolveApiProtocol(api, service)
  const caps = resolveProtocolCapabilities(api, service)
  const usesPartitioned =
    caps.supports_path_params || caps.supports_query_params || caps.supports_custom_headers

  if (usesPartitioned) {
    const base = existingDraft || createInitialOpenApiDraft(api)
    try {
      const parsed = JSON.parse(raw)
      const prettyJson = JSON.stringify(parsed, null, 2)
      let nextDraft: OpenApiRequestDraft = {
        ...base,
        pathParams: { ...base.pathParams },
        queryParams: [...base.queryParams],
        headers: [...base.headers],
        cookies: [...base.cookies],
      }
      let targetTab: DocExampleTabPatchResult['targetTab'] = getDefaultRequestTab(api)

      if (Array.isArray(parsed) || typeof parsed !== 'object' || parsed === null) {
        nextDraft = {
          ...nextDraft,
          bodyMode: 'json',
          contentType: nextDraft.contentType || 'application/json',
          bodyJsonText: prettyJson,
          bodyJsonError: null,
          jsonSubMode: 'json',
        }
        targetTab = 'body'
      } else {
        const pathKeys = new Set(Object.keys(nextDraft.pathParams))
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
            nextDraft.pathParams[k] = valStr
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

        if (Object.keys(remainingBody).length > 0) {
          nextDraft.bodyMode = 'json'
          nextDraft.contentType = nextDraft.contentType || 'application/json'
          nextDraft.bodyJsonText = JSON.stringify(remainingBody, null, 2)
          nextDraft.bodyJsonError = null
          targetTab = 'body'
        } else {
          targetTab = 'params'
        }
      }

      return {
        patch: {
          requestDraft: nextDraft,
          isModified: true,
          requestTab: targetTab,
          dataVersion: Date.now(),
        },
        nextDraft,
        targetTab,
        toastMessage: `已载入示例「${titleLabel}」至请求编辑器`,
        toastType: 'success',
      }
    } catch {
      const nextDraft: OpenApiRequestDraft = {
        ...base,
        bodyMode: 'raw',
        bodyRawText: raw,
      }
      return {
        patch: {
          requestDraft: nextDraft,
          isModified: true,
          requestTab: 'body',
          dataVersion: Date.now(),
        },
        nextDraft,
        targetTab: 'body',
        toastMessage: `已载入原始示例「${titleLabel}」至 Body`,
        toastType: 'success',
      }
    }
  }

  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const nextFormData = { ...parsed }
      if (
        protocol === 'rest' &&
        nextFormData.Text === undefined &&
        parsed.MsgBody?.[0]?.MsgContent?.Text !== undefined
      ) {
        nextFormData.Text = parsed.MsgBody[0].MsgContent.Text
      }
      const prettyJson = JSON.stringify(parsed, null, 2)
      return {
        patch: {
          formData: nextFormData,
          jsonText: prettyJson,
          jsonError: null,
          isModified: true,
          requestTab: 'body',
          dataVersion: Date.now(),
        },
        targetTab: 'body',
        toastMessage: `已载入示例「${titleLabel}」至请求体，已自动切至 Body 标签`,
        toastType: 'success',
      }
    }
    const prettyJson = JSON.stringify(parsed, null, 2)
    return {
      patch: {
        jsonText: prettyJson,
        jsonError: null,
        isModified: true,
        requestTab: 'body',
        bodyMode: 'json',
        dataVersion: Date.now(),
      },
      targetTab: 'body',
      toastMessage: `已载入示例「${titleLabel}」至请求体 (JSON 模式)`,
      toastType: 'info',
    }
  } catch {
    return {
      patch: {
        jsonText: raw,
        isModified: true,
        requestTab: 'body',
        bodyMode: 'json',
        dataVersion: Date.now(),
      },
      targetTab: 'body',
      toastMessage: '已将示例文本载入请求体 (JSON Raw 模式)',
      toastType: 'info',
    }
  }
}

export interface OpenApiKvRow {
  id: string
  enabled: boolean
  key: string
  value: string
  description?: string
  required?: boolean
  type?: string
  format?: string
  deprecated?: boolean
  style?: string
  explode?: boolean
  enumValues?: any[]
  declared?: boolean
}

export interface OpenApiFormDataRow {
  id: string
  enabled: boolean
  key: string
  type: 'text' | 'file'
  value: string
  filename?: string
  contentType?: string
  dataBase64?: string
  fileSize?: number
  description?: string
  required?: boolean
  declared?: boolean
  fieldType?: string
  enumValues?: any[]
}

export interface OpenApiBinaryFile {
  filename: string
  contentType: string
  dataBase64: string
  fileSize: number
}

export interface OpenApiAuthOverride {
  mode: OpenApiAuthMode
  token?: string
  apiKeyIn?: 'header' | 'query'
  apiKeyName?: string
  apiKeyValue?: string
  username?: string
  password?: string
  headers?: OpenApiKvRow[]
}

export interface OpenApiRequestDraft {
  pathParams: Record<string, string>
  queryParams: OpenApiKvRow[]
  headers: OpenApiKvRow[]
  cookies: OpenApiKvRow[]
  auth: OpenApiAuthOverride
  bodyMode: OpenApiBodyMode
  contentType: string
  bodyJsonText: string
  bodyJsonError: string | null
  bodyRawText: string
  bodyUrlEncoded: OpenApiKvRow[]
  bodyFormData: OpenApiFormDataRow[]
  bodyBinary: OpenApiBinaryFile | null
  jsonSubMode: 'form' | 'json'
}

export interface ResponseCookie {
  name: string
  value: string
  attributes?: string
}

function makeRowId(prefix: string, name: string, idx: number): string {
  const safe = (name || 'row').replace(/[^a-zA-Z0-9_-]/g, '_')
  return `${prefix}_${safe}_${idx}`
}

function stringifyParamValue(val: any): string {
  if (val === undefined || val === null) return ''
  if (Array.isArray(val)) return val.map((item) => String(item ?? '')).join(', ')
  if (typeof val === 'object') {
    try {
      return JSON.stringify(val)
    } catch {
      return String(val)
    }
  }
  return String(val)
}

function isNormalizedBodyMode(mode: string | undefined): mode is OpenApiBodyMode {
  return (
    mode === 'none' ||
    mode === 'json' ||
    mode === 'form-data' ||
    mode === 'urlencoded' ||
    mode === 'binary' ||
    mode === 'raw'
  )
}

export function createInitialOpenApiDraft(api: ApiMeta): OpenApiRequestDraft {
  const fields = api.fields || []
  const sample = (api.sample_payload && typeof api.sample_payload === 'object' ? api.sample_payload : {}) as Record<string, any>
  const partitions = partitionOpenApiFields(api, fields)
  const httpMethod = getApiHttpMethod(api)

  const pathParams: Record<string, string> = {}
  for (const f of partitions.pathFields) {
    const raw = sample[f.name] !== undefined ? sample[f.name] : f.default
    pathParams[f.name] = stringifyParamValue(raw)
  }

  const queryParams: OpenApiKvRow[] = partitions.queryFields.map((f, idx) => {
    const raw = sample[f.name] !== undefined ? sample[f.name] : f.default
    const valStr = stringifyParamValue(raw)
    return {
      id: makeRowId('q', f.name, idx),
      enabled: Boolean(f.required || valStr !== ''),
      key: f.name,
      value: valStr,
      description: f.help_text || (f.label && f.label !== f.name ? f.label : ''),
      required: Boolean(f.required),
      type: f.type,
      format: f.format || undefined,
      deprecated: f.deprecated || undefined,
      style: f.style || undefined,
      explode: typeof f.explode === 'boolean' ? f.explode : undefined,
      enumValues: Array.isArray(f.enum) && f.enum.length > 0 ? f.enum : undefined,
      declared: true,
    }
  })

  const headers: OpenApiKvRow[] = partitions.headerFields.map((f, idx) => {
    const raw = sample[f.name] !== undefined ? sample[f.name] : f.default
    const valStr = stringifyParamValue(raw)
    return {
      id: makeRowId('h', f.name, idx),
      enabled: Boolean(f.required || valStr !== ''),
      key: f.name,
      value: valStr,
      description: f.help_text || (f.label && f.label !== f.name ? f.label : ''),
      required: Boolean(f.required),
      type: f.type,
      format: f.format || undefined,
      deprecated: f.deprecated || undefined,
      enumValues: Array.isArray(f.enum) && f.enum.length > 0 ? f.enum : undefined,
      declared: true,
    }
  })

  const cookies: OpenApiKvRow[] = partitions.cookieFields.map((f, idx) => {
    const raw = sample[f.name] !== undefined ? sample[f.name] : f.default
    const valStr = stringifyParamValue(raw)
    return {
      id: makeRowId('c', f.name, idx),
      enabled: Boolean(f.required || valStr !== ''),
      key: f.name,
      value: valStr,
      description: f.help_text || (f.label && f.label !== f.name ? f.label : ''),
      required: Boolean(f.required),
      type: f.type,
      format: f.format || undefined,
      deprecated: f.deprecated || undefined,
      enumValues: Array.isArray(f.enum) && f.enum.length > 0 ? f.enum : undefined,
      declared: true,
    }
  })

  const rawBodyMode = (api.request_body_mode || '').trim().toLowerCase()
  let bodyMode: OpenApiBodyMode = 'none'
  if (isNormalizedBodyMode(rawBodyMode)) {
    bodyMode = rawBodyMode
  } else if (!NO_BODY_METHODS.has(httpMethod) && partitions.bodyFields.length > 0) {
    bodyMode = 'json'
  }

  const firstMedia = Array.isArray(api.request_media_types) && api.request_media_types.length > 0
    ? api.request_media_types[0]
    : undefined
  const contentType =
    (api.request_content_type || firstMedia?.media_type || '').trim() ||
    (bodyMode === 'json'
      ? 'application/json'
      : bodyMode === 'urlencoded'
      ? 'application/x-www-form-urlencoded'
      : bodyMode === 'form-data'
      ? 'multipart/form-data'
      : bodyMode === 'binary'
      ? 'application/octet-stream'
      : bodyMode === 'raw'
      ? 'text/plain'
      : '')

  // Derive JSON sample (supports top-level array/object/scalar via request_body_sample)
  let bodyJsonSample: any = undefined
  if (api.request_body_sample !== undefined && api.request_body_sample !== null) {
    if (typeof api.request_body_sample === 'string') {
      try {
        bodyJsonSample = JSON.parse(api.request_body_sample)
      } catch {
        // XML or plain string sample — fall through to media-type JSON sample if present
      }
    } else {
      bodyJsonSample = api.request_body_sample
    }
  }
  if (bodyJsonSample === undefined && Array.isArray(api.request_media_types)) {
    const jsonMedia = api.request_media_types.find((m) => m.body_mode === 'json' && m.sample !== undefined)
    if (jsonMedia) {
      bodyJsonSample = jsonMedia.sample
    }
  }
  if (bodyJsonSample === undefined) {
    const bodyObj: Record<string, any> = {}
    for (const f of partitions.bodyFields) {
      const val = sample[f.name] !== undefined ? sample[f.name] : f.default
      if (val !== undefined && val !== null) {
        bodyObj[f.name] = val
      }
    }
    bodyJsonSample = bodyObj
  }

  const bodyJsonText =
    bodyJsonSample !== undefined ? JSON.stringify(bodyJsonSample, null, 2) : '{}'

  // Derive Raw sample (XML / text / HTML)
  let bodyRawText = ''
  if (Array.isArray(api.request_media_types)) {
    const rawMedia = api.request_media_types.find(
      (m) => m.body_mode === 'raw' && typeof m.sample === 'string' && m.sample.trim() !== ''
    )
    if (rawMedia && typeof rawMedia.sample === 'string') {
      bodyRawText = rawMedia.sample
    }
  }
  if (!bodyRawText && typeof api.request_body_sample === 'string') {
    bodyRawText = api.request_body_sample
  }

  // Derive urlencoded & form-data rows from bodyFields
  const bodyUrlEncoded: OpenApiKvRow[] = partitions.bodyFields.map((f, idx) => {
    const raw = sample[f.name] !== undefined ? sample[f.name] : f.default
    const valStr = stringifyParamValue(raw)
    return {
      id: makeRowId('ue', f.name, idx),
      enabled: Boolean(f.required || valStr !== ''),
      key: f.name,
      value: valStr,
      description: f.help_text || (f.label && f.label !== f.name ? f.label : ''),
      required: Boolean(f.required),
      type: f.type,
      enumValues: Array.isArray(f.enum) && f.enum.length > 0 ? f.enum : undefined,
      declared: true,
    }
  })

  const bodyFormData: OpenApiFormDataRow[] = partitions.bodyFields.map((f, idx) => {
    const isFile =
      (f.type || '').toLowerCase() === 'file' ||
      (f.format || '').toLowerCase() === 'binary' ||
      (f.format || '').toLowerCase() === 'byte'
    const raw = sample[f.name] !== undefined ? sample[f.name] : f.default
    const valStr = isFile ? '' : stringifyParamValue(raw)
    return {
      id: makeRowId('fd', f.name, idx),
      enabled: Boolean(f.required || isFile || valStr !== ''),
      key: f.name,
      type: isFile ? 'file' : 'text',
      value: valStr,
      description: f.help_text || (f.label && f.label !== f.name ? f.label : ''),
      required: Boolean(f.required),
      declared: true,
      fieldType: f.type,
      enumValues: Array.isArray(f.enum) && f.enum.length > 0 ? f.enum : undefined,
    }
  })

  const hasFormSchema =
    partitions.bodyFields.length > 0 ||
    api.request_body_schema_type === 'array' ||
    Array.isArray(bodyJsonSample) ||
    Boolean(api.request_body_additional_properties) ||
    Boolean(api.request_body_variants && api.request_body_variants.length > 0)
  const jsonSubMode: 'form' | 'json' = hasFormSchema ? 'form' : 'json'

  return {
    pathParams,
    queryParams,
    headers,
    cookies,
    auth: {
      mode: 'inherit',
      apiKeyIn: 'header',
      apiKeyName: 'X-API-Key',
    },
    bodyMode,
    contentType,
    bodyJsonText,
    bodyJsonError: null,
    bodyRawText,
    bodyUrlEncoded,
    bodyFormData,
    bodyBinary: null,
    jsonSubMode,
  }
}

const SENSITIVE_DRAFT_HEADER_NAMES = new Set([
  'authorization',
  'proxy-authorization',
  'cookie',
  'set-cookie',
  'x-api-key',
  'x-auth-token',
  'x-access-token',
  'x-tc-token',
  'x-amz-security-token',
  'x-acs-security-token',
  'x-signature',
])

const SENSITIVE_DRAFT_PARAM_RE = /(?:^|[_-])(token|secret|password|passwd|apikey|api_key|access_key|private_key|signature|usersig|auth|cookie|credential)(?:$|[_-])/i
const SENSITIVE_JSON_TEXT_RE = /(?:^|[^a-z0-9])(token|secret|password|passwd|api_?key|access_?key|private_?key|signature|usersig|auth|cookie|credential)(?:$|[^a-z0-9])/i

/**
 * Strip embedded userinfo credentials and sensitive query parameters from a URL before persisting to localStorage.
 */
export function sanitizeUrlForStorage(rawUrl?: string): string {
  const input = String(rawUrl || '').trim()
  if (!input) return ''
  try {
    const isAbsolute = /^[a-z][a-z0-9+.-]*:\/\//i.test(input)
    const parsed = new URL(input, isAbsolute ? undefined : 'http://local.invalid')
    if (isAbsolute) {
      parsed.username = ''
      parsed.password = ''
    }
    for (const key of Array.from(parsed.searchParams.keys())) {
      if (SENSITIVE_DRAFT_PARAM_RE.test(key.trim())) {
        parsed.searchParams.set(key, '')
      }
    }
    return isAbsolute ? parsed.toString() : `${parsed.pathname}${parsed.search}${parsed.hash}`
  } catch {
    return input.replace(/([?&](?:[^=&]*(?:token|secret|password|passwd|api_?key|access_?key|private_?key|signature|usersig|auth|cookie|credential)[^=&]*)=)[^&#]*/gi, '$1')
  }
}

/**
 * Redact sensitive keys from JSON text before persisting to localStorage.
 */
export function sanitizeJsonTextForStorage(raw?: string): string {
  const text = String(raw || '')
  if (!text.trim()) return text
  try {
    const parsed = JSON.parse(text)
    const sanitized = sanitizeInvokeResponseForStorage(parsed)
    return JSON.stringify(sanitized, null, 2)
  } catch {
    return SENSITIVE_JSON_TEXT_RE.test(text) ? '' : text
  }
}

/**
 * Strip binary file blobs and ephemeral override secrets before saving tab drafts to localStorage.
 */
export function sanitizeDraftForStorage(
  draft?: OpenApiRequestDraft
): OpenApiRequestDraft | undefined {
  if (!draft) return undefined
  return {
    ...draft,
    auth: {
      mode: draft.auth.mode === 'inherit' || draft.auth.mode === 'none' ? draft.auth.mode : 'inherit',
      apiKeyIn: draft.auth.apiKeyIn || 'header',
      apiKeyName: draft.auth.apiKeyName || 'X-API-Key',
    },
    headers: (draft.headers || []).map((row) =>
      SENSITIVE_DRAFT_HEADER_NAMES.has((row.key || '').trim().toLowerCase()) ||
      SENSITIVE_DRAFT_PARAM_RE.test((row.key || '').trim())
        ? { ...row, value: '' }
        : row
    ),
    cookies: (draft.cookies || []).map((row) => ({ ...row, value: '' })),
    queryParams: (draft.queryParams || []).map((row) =>
      SENSITIVE_DRAFT_PARAM_RE.test((row.key || '').trim())
        ? { ...row, value: '' }
        : row
    ),
    bodyUrlEncoded: (draft.bodyUrlEncoded || []).map((row) =>
      SENSITIVE_DRAFT_PARAM_RE.test((row.key || '').trim())
        ? { ...row, value: '' }
        : row
    ),
    bodyJsonText: sanitizeJsonTextForStorage(draft.bodyJsonText),
    bodyBinary: null,
    bodyFormData: (draft.bodyFormData || []).map((row) =>
      row.type === 'file'
        ? { ...row, dataBase64: undefined, filename: undefined, fileSize: undefined }
        : SENSITIVE_DRAFT_PARAM_RE.test((row.key || '').trim())
        ? { ...row, value: '' }
        : row
    ),
  }
}

export function buildOpenApiRequestOptions(
  draft: OpenApiRequestDraft,
  api?: ApiMeta | null
): { requestOptions: Record<string, any>; error?: string } {
  const fieldsByName = new Map<string, ApiField>()
  for (const f of api?.fields || []) {
    fieldsByName.set(f.name, f)
  }

  const queryParams = (draft.queryParams || [])
    .filter((r) => r.enabled && r.key.trim() !== '')
    .map((r) => {
      const key = r.key.trim()
      const field = fieldsByName.get(key)
      const isList =
        (r.type || field?.type || '').toLowerCase().includes('list') ||
        (r.type || field?.type || '').toLowerCase().includes('array')
      const style = r.style || field?.style || undefined
      const explode =
        typeof r.explode === 'boolean'
          ? r.explode
          : typeof field?.explode === 'boolean'
          ? field.explode
          : undefined
      let value: any = r.value
      if (isList && typeof r.value === 'string') {
        const sep =
          style === 'spaceDelimited' && explode === false
            ? /\s+/
            : style === 'pipeDelimited' && explode === false
            ? /\|/
            : /[,，]/
        if (sep.test(r.value)) {
          value = r.value
            .split(sep)
            .map((s) => s.trim())
            .filter(Boolean)
        }
      }
      const entry: Record<string, any> = { key, value, enabled: true }
      if (style) entry.style = style
      if (typeof explode === 'boolean') entry.explode = explode
      return entry
    })

  const headers = (draft.headers || [])
    .filter((r) => r.enabled && r.key.trim() !== '')
    .map((r) => ({ key: r.key.trim(), value: r.value, enabled: true }))

  const cookies = (draft.cookies || [])
    .filter((r) => r.enabled && r.key.trim() !== '')
    .map((r) => ({ key: r.key.trim(), value: r.value, enabled: true }))

  let authOverride: Record<string, any> | undefined = undefined
  if (draft.auth && draft.auth.mode !== 'inherit') {
    if (draft.auth.mode === 'none') {
      authOverride = { mode: 'none' }
    } else if (draft.auth.mode === 'bearer') {
      authOverride = { mode: 'bearer', token: draft.auth.token || '' }
    } else if (draft.auth.mode === 'api_key') {
      authOverride = {
        mode: 'api_key',
        in: draft.auth.apiKeyIn || 'header',
        name: (draft.auth.apiKeyName || 'X-API-Key').trim() || 'X-API-Key',
        value: draft.auth.apiKeyValue || '',
      }
    } else if (draft.auth.mode === 'basic') {
      authOverride = {
        mode: 'basic',
        username: draft.auth.username || '',
        password: draft.auth.password || '',
      }
    } else if (draft.auth.mode === 'headers') {
      const hdrMap: Record<string, string> = {}
      for (const h of draft.auth.headers || []) {
        if (h.enabled && h.key.trim()) {
          hdrMap[h.key.trim()] = h.value || ''
        }
      }
      authOverride = {
        mode: 'headers',
        headers: hdrMap,
      }
    }
  }

  const reqOpts: Record<string, any> = {
    path_params: { ...(draft.pathParams || {}) },
    query_params: queryParams,
    headers,
    cookies,
    body_mode: draft.bodyMode,
    content_type: draft.contentType || undefined,
  }
  if (authOverride) {
    reqOpts.auth_override = authOverride
  }

  if (draft.bodyMode === 'json') {
    const trimmed = (draft.bodyJsonText || '').trim()
    if (trimmed) {
      try {
        reqOpts.body_json = JSON.parse(trimmed)
      } catch (e: any) {
        return { requestOptions: reqOpts, error: `JSON 语法错误: ${e.message}` }
      }
    }
  } else if (draft.bodyMode === 'raw') {
    reqOpts.body_raw = draft.bodyRawText || ''
  } else if (draft.bodyMode === 'urlencoded') {
    reqOpts.body_urlencoded = (draft.bodyUrlEncoded || [])
      .filter((r) => r.enabled && r.key.trim() !== '')
      .map((r) => ({ key: r.key.trim(), value: r.value, enabled: true }))
  } else if (draft.bodyMode === 'form-data') {
    reqOpts.body_form_data = (draft.bodyFormData || [])
      .filter((r) => r.enabled && r.key.trim() !== '')
      .map((r) =>
        r.type === 'file'
          ? {
              key: r.key.trim(),
              type: 'file',
              filename: r.filename || 'upload.bin',
              content_type: r.contentType || 'application/octet-stream',
              data_base64: r.dataBase64 || '',
              enabled: true,
            }
          : {
              key: r.key.trim(),
              type: 'text',
              value: r.value,
              enabled: true,
            }
      )
  } else if (draft.bodyMode === 'binary') {
    if (draft.bodyBinary) {
      reqOpts.body_binary = {
        filename: draft.bodyBinary.filename,
        content_type: draft.contentType || draft.bodyBinary.contentType || 'application/octet-stream',
        data_base64: draft.bodyBinary.dataBase64,
      }
    }
  }

  return { requestOptions: reqOpts }
}

function getCustomRpcConfig(api?: ApiMeta | null): Record<string, any> | null {
  if (!api || !api.rpc_profile || typeof api.rpc_profile !== 'object') return null
  return api.rpc_profile
}

export function buildOpenApiUrlPreviewFromDraft(opts: {
  baseUrl: string
  pathTemplate: string
  draft: OpenApiRequestDraft
  api?: ApiMeta | null
  service?: CloudService | null
}): OpenApiUrlPreview {
  const baseClean = (opts.baseUrl || '').trim().replace(/\/+$/, '')
  const rpcCfg = getCustomRpcConfig(opts.api)
  const isCustomRpcMode =
    resolveApiProtocol(opts.api, opts.service) === 'custom_http_rpc' &&
    String(rpcCfg?.dispatch_mode || 'rest').toLowerCase() === 'rpc'
  const template = (isCustomRpcMode ? String(rpcCfg?.rpc_path || opts.pathTemplate || '/') : opts.pathTemplate || '/').trim()
  const pathWithSlash = template.startsWith('/') ? template : `/${template}`
  const templateVars = extractPathTemplateVars(pathWithSlash)

  const missingPathParams: string[] = []
  let resolvedPath = pathWithSlash
  for (const varName of templateVars) {
    const val = opts.draft.pathParams?.[varName]
    if (val === undefined || val === null || String(val).trim() === '') {
      missingPathParams.push(varName)
    } else {
      resolvedPath = resolvedPath
        .split(`{${varName}}`)
        .join(encodeURIComponent(String(val)))
    }
  }

  const fieldsByName = new Map<string, ApiField>()
  for (const f of opts.api?.fields || []) {
    fieldsByName.set(f.name, f)
  }

  const queryPairs: string[] = []
  const existingKeys = new Set<string>()
  for (const row of opts.draft.queryParams || []) {
    if (!row.enabled || !row.key.trim() || row.value === '') continue
    const key = row.key.trim()
    existingKeys.add(key)
    const field = fieldsByName.get(key)
    const isList =
      (row.type || field?.type || '').toLowerCase().includes('list') ||
      (row.type || field?.type || '').toLowerCase().includes('array')
    const style = row.style || field?.style || 'form'
    const explode =
      typeof row.explode === 'boolean'
        ? row.explode
        : typeof field?.explode === 'boolean'
        ? field.explode
        : style !== 'spaceDelimited' && style !== 'pipeDelimited'
    const splitSep =
      style === 'spaceDelimited' && !explode
        ? /\s+/
        : style === 'pipeDelimited' && !explode
        ? /\|/
        : /[,，]/
    if (isList && splitSep.test(row.value)) {
      const items = row.value.split(splitSep).map((s) => s.trim()).filter(Boolean)
      if (!explode) {
        const joiner = style === 'spaceDelimited' ? ' ' : style === 'pipeDelimited' ? '|' : ','
        queryPairs.push(`${encodeURIComponent(key)}=${encodeURIComponent(items.join(joiner))}`)
      } else {
        for (const item of items) {
          queryPairs.push(`${encodeURIComponent(key)}=${encodeURIComponent(item)}`)
        }
      }
    } else {
      queryPairs.push(`${encodeURIComponent(key)}=${encodeURIComponent(row.value)}`)
    }
  }

  if (isCustomRpcMode && rpcCfg) {
    const actionName = String(opts.api?.action || opts.api?.command || '').trim()
    const actionIn = String(rpcCfg.action_in || 'header').trim().toLowerCase()
    const actionParam = String(rpcCfg.action_param || 'action').trim() || 'action'
    if (actionName && actionIn === 'query' && !existingKeys.has(actionParam)) {
      queryPairs.push(`${encodeURIComponent(actionParam)}=${encodeURIComponent(actionName)}`)
    }
    const verVal = String(opts.api?.version || rpcCfg.version || '').trim()
    const verIn = String(rpcCfg.version_in || '').trim().toLowerCase()
    const verParam = String(rpcCfg.version_param || 'X-Version').trim() || 'X-Version'
    if (verVal && verIn === 'query' && !existingKeys.has(verParam)) {
      queryPairs.push(`${encodeURIComponent(verParam)}=${encodeURIComponent(verVal)}`)
    }
  }

  if (opts.draft.auth?.mode === 'api_key' && opts.draft.auth.apiKeyIn === 'query') {
    const keyName = (opts.draft.auth.apiKeyName || 'api_key').trim()
    if (keyName) {
      queryPairs.push(`${encodeURIComponent(keyName)}=<api_key>`)
    }
  } else if (opts.draft.auth?.mode === 'inherit') {
    const qAuth = getOpenApiAuthQueryParam(opts.service)
    if (qAuth) {
      queryPairs.push(`${encodeURIComponent(qAuth.key)}=<vault_api_key>`)
    }
  }

  const queryString = queryPairs.join('&')
  const pathAndQuery = queryString ? `${resolvedPath}?${queryString}` : resolvedPath
  const fullUrl = baseClean ? `${baseClean}${pathAndQuery}` : pathAndQuery
  return {
    baseUrl: baseClean,
    resolvedPath,
    queryString,
    fullUrl,
    missingPathParams,
  }
}

export function buildOpenApiCurlFromDraft(opts: {
  baseUrl: string
  pathTemplate: string
  httpMethod: string
  draft: OpenApiRequestDraft
  api?: ApiMeta | null
  service?: CloudService | null
}): string {
  const method = (opts.httpMethod || 'POST').trim().toUpperCase()
  const preview = buildOpenApiUrlPreviewFromDraft({
    baseUrl: opts.baseUrl,
    pathTemplate: opts.pathTemplate,
    draft: opts.draft,
    api: opts.api,
    service: opts.service,
  })
  const lines: string[] = [`curl -X ${method} ${quoteShellSingle(preview.fullUrl)}`]

  // Auth header
  const auth = opts.draft.auth || { mode: 'inherit' as const }
  if (auth.mode === 'bearer') {
    lines.push(`  -H "Authorization: Bearer ${auth.token ? '<redacted>' : '<token>'}"`)
  } else if (auth.mode === 'basic') {
    lines.push('  -H "Authorization: Basic <credentials>"')
  } else if (auth.mode === 'api_key' && auth.apiKeyIn !== 'query') {
    lines.push(`  -H "${(auth.apiKeyName || 'X-API-Key').trim()}: <api_key>"`)
  } else if (auth.mode === 'headers') {
    for (const h of auth.headers || []) {
      if (h.enabled && h.key.trim()) {
        lines.push(`  -H "${h.key.trim()}: <redacted>"`)
      }
    }
  } else if (auth.mode === 'inherit') {
    const env = getActiveOpenApiEnv(opts.service)
    const authType = (env?.auth_type || 'none').toLowerCase()
    const authCfg = env?.auth_config || {}
    if (authType === 'bearer') {
      lines.push('  -H "Authorization: Bearer <token>"')
    } else if (authType === 'basic') {
      lines.push('  -H "Authorization: Basic <credentials>"')
    } else if (authType === 'api_key' && String(authCfg.in || 'header').toLowerCase() !== 'query') {
      lines.push(`  -H "${String(authCfg.name || 'X-API-Key')}: <api_key>"`)
    } else if (authType === 'headers') {
      lines.push('  -H "X-Custom-Auth: <vault_headers>"')
    }
  }

  // Custom / declared headers + RPC dispatch headers
  let hasContentTypeHeader = false
  const headerNamesLower = new Set<string>()
  for (const h of opts.draft.headers || []) {
    if (!h.enabled || !h.key.trim() || !h.value.trim()) continue
    const kTrim = h.key.trim()
    headerNamesLower.add(kTrim.toLowerCase())
    if (kTrim.toLowerCase() === 'content-type') hasContentTypeHeader = true
    lines.push(`  -H "${kTrim}: ${h.value.replace(/"/g, '\\"')}"`)
  }
  const rpcCfg = getCustomRpcConfig(opts.api)
  const isCustomProto = resolveApiProtocol(opts.api, opts.service) === 'custom_http_rpc'
  const isRpcDispatch = isCustomProto && String(rpcCfg?.dispatch_mode || 'rest').toLowerCase() === 'rpc'
  const actionName = String(opts.api?.action || opts.api?.command || '').trim()
  if (isRpcDispatch && rpcCfg) {
    const actionIn = String(rpcCfg.action_in || 'header').trim().toLowerCase()
    const actionParam = String(rpcCfg.action_param || 'X-Action').trim() || 'X-Action'
    if (actionName && actionIn === 'header' && !headerNamesLower.has(actionParam.toLowerCase())) {
      lines.push(`  -H "${actionParam}: ${actionName}"`)
    }
    const verVal = String(opts.api?.version || rpcCfg.version || '').trim()
    const verIn = String(rpcCfg.version_in || '').trim().toLowerCase()
    const verParam = String(rpcCfg.version_param || 'X-Version').trim() || 'X-Version'
    if (verVal && verIn === 'header' && !headerNamesLower.has(verParam.toLowerCase())) {
      lines.push(`  -H "${verParam}: ${verVal}"`)
    }
  }

  // Cookies
  const enabledCookies = (opts.draft.cookies || []).filter((c) => c.enabled && c.key.trim() !== '')
  if (enabledCookies.length > 0) {
    const cookieStr = enabledCookies.map((c) => `${c.key.trim()}=${c.value}`).join('; ')
    lines.push(`  -H "Cookie: ${cookieStr.replace(/"/g, '\\"')}"`)
  }

  // Body (applying body_envelope / action_in=body when custom_http_rpc is configured)
  const allowBody = !NO_BODY_METHODS.has(method)
  if (allowBody) {
    const envCfg = rpcCfg?.body_envelope
    const hasEnvelope =
      isCustomProto &&
      envCfg &&
      typeof envCfg === 'object' &&
      (Boolean(envCfg.wrapper_key) || Boolean(envCfg.static_fields && Object.keys(envCfg.static_fields).length > 0))
    const injectActionBody =
      isRpcDispatch && String(rpcCfg?.action_in || '').trim().toLowerCase() === 'body' && Boolean(actionName)

    if ((opts.draft.bodyMode === 'json' && opts.draft.bodyJsonText.trim()) || (opts.draft.bodyMode === 'none' && (hasEnvelope || injectActionBody))) {
      let jsonOut = opts.draft.bodyJsonText.trim() || '{}'
      if (hasEnvelope || injectActionBody) {
        try {
          let payloadObj: any = jsonOut ? JSON.parse(jsonOut) : {}
          if (hasEnvelope) {
            const wrapped: Record<string, any> = {}
            if (envCfg.static_fields && typeof envCfg.static_fields === 'object') {
              Object.assign(wrapped, envCfg.static_fields)
            }
            const wrapperKey = String(envCfg.wrapper_key || '').trim()
            if (wrapperKey) {
              wrapped[wrapperKey] = payloadObj
            } else if (payloadObj && typeof payloadObj === 'object' && !Array.isArray(payloadObj)) {
              Object.assign(wrapped, payloadObj)
            }
            payloadObj = wrapped
          }
          if (injectActionBody && payloadObj && typeof payloadObj === 'object' && !Array.isArray(payloadObj)) {
            const actionParam = String(rpcCfg?.action_param || 'action').trim() || 'action'
            if (payloadObj[actionParam] === undefined) {
              payloadObj[actionParam] = actionName
            }
          }
          jsonOut = JSON.stringify(payloadObj)
        } catch {}
      }
      if (!hasContentTypeHeader) {
        lines.push(`  -H "Content-Type: ${opts.draft.contentType || 'application/json; charset=utf-8'}"`)
      }
      lines.push(`  -d '${escapeSingleQuotedShellArg(jsonOut)}'`)
    } else if (opts.draft.bodyMode === 'raw' && opts.draft.bodyRawText) {
      if (!hasContentTypeHeader) {
        lines.push(`  -H "Content-Type: ${opts.draft.contentType || 'text/plain; charset=utf-8'}"`)
      }
      lines.push(`  -d '${escapeSingleQuotedShellArg(opts.draft.bodyRawText)}'`)
    } else if (opts.draft.bodyMode === 'urlencoded') {
      const pairs = (opts.draft.bodyUrlEncoded || []).filter((r) => r.enabled && r.key.trim() !== '')
      if (pairs.length > 0) {
        if (!hasContentTypeHeader) {
          lines.push('  -H "Content-Type: application/x-www-form-urlencoded; charset=utf-8"')
        }
        const encoded = pairs
          .map((r) => `${encodeURIComponent(r.key.trim())}=${encodeURIComponent(r.value)}`)
          .join('&')
        lines.push(`  --data-raw '${escapeSingleQuotedShellArg(encoded)}'`)
      }
    } else if (opts.draft.bodyMode === 'form-data') {
      for (const row of opts.draft.bodyFormData || []) {
        if (!row.enabled || !row.key.trim()) continue
        if (row.type === 'file') {
          lines.push(`  -F "${row.key.trim()}=@${row.filename || 'file.bin'}"`)
        } else {
          lines.push(`  -F "${row.key.trim()}=${row.value.replace(/"/g, '\\"')}"`)
        }
      }
    } else if (opts.draft.bodyMode === 'binary' && opts.draft.bodyBinary) {
      if (!hasContentTypeHeader) {
        lines.push(
          `  -H "Content-Type: ${opts.draft.contentType || opts.draft.bodyBinary.contentType || 'application/octet-stream'}"`
        )
      }
      lines.push(`  --data-binary "@${opts.draft.bodyBinary.filename}"`)
    }
  }

  return lines.join(' \\\n')
}
