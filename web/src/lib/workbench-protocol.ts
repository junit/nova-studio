import type { ApiField, ApiMeta, CloudService, OpenApiEnvSummary } from '../stores/apiStore'

export type ApiProtocol = 'openapi' | 'api3' | 'rest'

export const HTTP_STATUS_TEXT: Record<number, string> = {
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
  api?: Pick<ApiMeta, 'protocol' | 'service_type'> | null,
  service?: Pick<CloudService, 'protocol' | 'id'> | null
): ApiProtocol {
  const rawProto = (api?.protocol || service?.protocol || '').trim().toLowerCase()
  if (rawProto === 'openapi') return 'openapi'
  if (rawProto === 'rest') return 'rest'
  if (rawProto === 'api3') return 'api3'
  const serviceId = (api?.service_type || service?.id || 'im').trim().toLowerCase()
  return serviceId === 'im' ? 'rest' : 'api3'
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
  return raw.replace(/\/+$/, '')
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

export function extractPathTemplateVars(pathTemplate: string): string[] {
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

export interface PartitionedOpenApiFields {
  pathFields: ApiField[]
  queryFields: ApiField[]
  headerFields: ApiField[]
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
  const bodyFields: ApiField[] = []
  const seenPathVars = new Set<string>()

  for (const field of effectiveFields) {
    const rawLoc = paramLocations[field.name]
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

  return { pathFields, queryFields, headerFields, bodyFields }
}

export function getDefaultRequestTab(
  api?: Pick<ApiMeta, 'protocol' | 'http_method' | 'path_template' | 'command' | 'param_locations' | 'fields'> | null
): 'params' | 'body' {
  if (!api || (api.protocol || '').toLowerCase() !== 'openapi') {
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
    if (val === undefined || val === null || String(val) === '') {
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

function escapeSingleQuotedShellArg(value: string): string {
  return value.replace(/'/g, `'\\''`)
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
  const lines: string[] = [`curl -X ${method} "${preview.fullUrl}"`]

  const authType = (opts.authType || 'none').toLowerCase()
  const authCfg = opts.authConfig || {}
  if (authType === 'bearer') {
    lines.push('  -H "Authorization: Bearer <token>"')
  } else if (authType === 'basic') {
    lines.push('  -H "Authorization: Basic <credentials>"')
  } else if (authType === 'api_key' && String(authCfg.in || 'header').toLowerCase() !== 'query') {
    lines.push(`  -H "${String(authCfg.name || 'X-API-Key')}: <api_key>"`)
  } else if (authType === 'headers') {
    lines.push('  -H "X-Custom-Auth: <vault_headers>"')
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
        lines.push(`  -H "${key}: ${String(val).replace(/"/g, '\\"')}"`)
      }
    } else if (loc === 'body') {
      bodyPayload[key] = val
    }
  }

  const hasBody = Object.keys(bodyPayload).length > 0 && !BODYLESS_METHODS.has(method)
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
      /(token|secret|key|auth)$/.test(headerName)
    ) {
      if (headerVal.toLowerCase().startsWith('tc3-hmac-sha256')) {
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

  // 3. Mask TC3 Authorization
  masked = masked.replace(
    /(-H\s*["']Authorization:\s*TC3-HMAC-SHA256\s+Credential=)([^/]+)(\/[^"']*)(["'])/g,
    (fullMatch, p1, secId, rest, p4) => {
      if (isPlaceholderCredential(secId)) return fullMatch
      const maskedSecId = secId.length > 8 ? `${secId.slice(0, 4)}...${secId.slice(-4)}` : '****'
      return `${p1}${maskedSecId}${rest.replace(/Signature=[^"',\s]+/, 'Signature=******')}${p4}`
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
    (invokeResponse.protocol === 'openapi' || invokeResponse.response?._protocol === 'openapi'
      ? 'openapi'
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

  if (invokeResponse.status === 'error' && !resp) {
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

  if (resolvedProto === 'openapi') {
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
