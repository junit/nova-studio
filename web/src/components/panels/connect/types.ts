export interface CatalogServiceSummary {
  service_id: string
  protocol_id: string
  provider: string
  product?: string
  default_version?: string
  name: string
  short_name?: string
  endpoint?: string
  api_count?: number
}

export interface AliyunPreset {
  product: string
  version: string
  service_id: string
  name: string
  description: string
  endpoint: string
  style: string
}

export interface ImportPreviewResult {
  detected_format: string
  base_url: string
  base_url_required?: boolean
  suggested_service_id: string
  suggested_name: string
  suggested_auth?: {
    auth_type?: string
    auth_config?: Record<string, any>
    has_secret?: boolean
  }
  api_count: number
  high_risk_count: number
  endpoints: Array<{
    api_id: string
    command: string
    name: string
    http_method: string
    path_template: string
  }>
}

export interface CustomEndpointFieldDraft {
  name: string
  type: 'string' | 'integer' | 'number' | 'boolean' | 'array' | 'object' | string
  location: 'query' | 'body' | 'path' | 'header' | string
  required: boolean
  default?: any
  help_text?: string
}

export interface CustomEndpointDraft {
  operation_id?: string
  name: string
  action: string
  http_method: string
  path_template: string
  description?: string
  category?: string
  version?: string
  is_destructive?: boolean
  access_level?: string
  fields?: Array<CustomEndpointFieldDraft | Record<string, any>>
  sample_payload?: Record<string, any>
  summary_fields?: Array<[string, string]>
}

export interface CustomServiceEditPayload {
  service_id: string
  name: string
  endpoint?: string
  rpc_profile?: Record<string, any>
  default_params?: Record<string, any>
  summary_fields?: Array<[string, string]>
  active_environment?: {
    env_id?: string
    name?: string
    tag?: string
    endpoint?: string
    provider_profile_id?: string
    auth_scheme?: string
    auth_config?: Record<string, any>
  } | null
  catalog?: Array<Record<string, any>>
}

export interface ServicePresetTemplate {
  preset_id: string
  category: 'saas' | 'cloud' | string
  name: string
  short_name: string
  description: string
  service_id: string
  base_url: string
  provider_hint?: string
  auth_scheme: string
  auth_config: Record<string, any>
  default_params?: Record<string, any>
  rpc_profile?: Record<string, any>
  summary_fields?: Array<[string, string]>
  endpoints: CustomEndpointDraft[]
}

export type CloudProviderChoice = 'alibaba_cloud' | 'tencent_cloud' | 'aws' | 'gcp' | 'azure'

export interface EndpointLoginDraft {
  tokenUrl: string
  username: string
  password: string
  usernameParam: string
  passwordParam: string
  sendAs: 'json' | 'form'
  extraParamsJson: string
  tokenSource: 'json' | 'header' | 'cookie'
  tokenPath: string
  tokenRespHeader: string
  tokenRespCookie: string
  tokenIn: 'header' | 'cookie' | 'query'
  tokenHeader: string
  tokenPrefix: string
  cookieName: string
  tokenParam: string
}

export const PRESET_TAGS = ['PROD', 'DEV', 'TEST', 'STAGE']

export const PROVIDER_LABELS: Record<string, string> = {
  alibaba_cloud: '阿里云',
  tencent_cloud: '腾讯云',
  aws: 'AWS',
  gcp: 'GCP (Google Cloud)',
  azure: 'Microsoft Azure',
  custom_http: '通用 HTTP',
}

export const OAUTH2_TOKEN_PRESET_OPTIONS = [
  { value: '', label: '标准 OAuth2 (POST 表单 client_id / client_secret)' },
  { value: 'wecom', label: '企业微信 (GET Query corpid / corpsecret -> ?access_token)' },
  { value: 'feishu', label: '飞书 (POST JSON app_id / app_secret -> tenant_access_token)' },
  { value: 'dingtalk', label: '钉钉 (POST JSON appKey / appSecret -> accessToken)' },
  { value: 'custom', label: '完全自定义换票参数与字段路径' },
]

export const FORMAT_LABELS: Record<string, string> = {
  openapi3: 'OpenAPI 3.x',
  swagger2: 'Swagger 2.0 (自动转换)',
  postman: 'Postman Collection (自动转换)',
  curl: 'cURL 命令 (自动解析)',
}

export const DEFAULT_ENDPOINT_LOGIN: EndpointLoginDraft = {
  tokenUrl: '',
  username: '',
  password: '',
  usernameParam: 'username',
  passwordParam: 'password',
  sendAs: 'json',
  extraParamsJson: '',
  tokenSource: 'json',
  tokenPath: 'data.token',
  tokenRespHeader: 'Authorization',
  tokenRespCookie: 'JSESSIONID',
  tokenIn: 'header',
  tokenHeader: 'Authorization',
  tokenPrefix: 'Bearer ',
  cookieName: 'JSESSIONID',
  tokenParam: 'token',
}

export function buildEndpointLoginPayload(draft: EndpointLoginDraft): {
  authConfig: Record<string, any>
  authSecrets: Record<string, any>
} {
  const authConfig: Record<string, any> = {
    token_url: draft.tokenUrl.trim(),
    send_as: draft.sendAs,
    client_id_param: draft.usernameParam.trim() || 'username',
    client_secret_param: draft.passwordParam.trim() || 'password',
    token_source: draft.tokenSource,
    token_in: draft.tokenIn,
  }
  if (draft.extraParamsJson.trim()) {
    authConfig.extra_token_params = JSON.parse(draft.extraParamsJson)
  }
  if (draft.tokenSource === 'json') {
    authConfig.token_response_path = draft.tokenPath.trim() || 'data.token'
  } else if (draft.tokenSource === 'header') {
    authConfig.token_response_header = draft.tokenRespHeader.trim() || 'Authorization'
  } else if (draft.tokenRespCookie.trim()) {
    authConfig.token_response_cookie = draft.tokenRespCookie.trim()
  }
  if (draft.tokenIn === 'header') {
    authConfig.token_header = draft.tokenHeader.trim() || 'Authorization'
    authConfig.token_prefix = draft.tokenPrefix
  } else if (draft.tokenIn === 'cookie') {
    if (draft.cookieName.trim()) authConfig.cookie_name = draft.cookieName.trim()
  } else {
    authConfig.token_param = draft.tokenParam.trim() || 'token'
  }
  const authSecrets: Record<string, any> = {}
  if (draft.username.trim()) authSecrets.username = draft.username.trim()
  if (draft.password) authSecrets.password = draft.password
  return { authConfig, authSecrets }
}

export function hydrateEndpointLoginDraft(cfg: Record<string, any>): EndpointLoginDraft {
  return {
    tokenUrl: String(cfg.token_url || ''),
    username: '',
    password: '',
    usernameParam: String(cfg.client_id_param || 'username'),
    passwordParam: String(cfg.client_secret_param || 'password'),
    sendAs: cfg.send_as === 'form' ? 'form' : 'json',
    extraParamsJson: cfg.extra_token_params ? JSON.stringify(cfg.extra_token_params) : '',
    tokenSource: (cfg.token_source as 'json' | 'header' | 'cookie') || 'json',
    tokenPath: String(cfg.token_response_path || 'data.token'),
    tokenRespHeader: String(cfg.token_response_header || 'Authorization'),
    tokenRespCookie: String(cfg.token_response_cookie || 'JSESSIONID'),
    tokenIn: (cfg.token_in as 'header' | 'cookie' | 'query') || 'header',
    tokenHeader: String(cfg.token_header || 'Authorization'),
    tokenPrefix: cfg.token_prefix !== undefined ? String(cfg.token_prefix) : 'Bearer ',
    cookieName: String(cfg.cookie_name || 'JSESSIONID'),
    tokenParam: String(cfg.token_param || 'token'),
  }
}

export function parseSummaryFieldsText(raw: string): Array<[string, string]> {
  const out: Array<[string, string]> = []
  const seen = new Set<string>()
  for (const part of String(raw || '').split(/[,，\n]/)) {
    const item = part.trim()
    if (!item) continue
    const sepIdx = item.includes(':') ? item.indexOf(':') : item.indexOf('：')
    const key = (sepIdx >= 0 ? item.slice(0, sepIdx) : item).trim()
    const label = (sepIdx >= 0 ? item.slice(sepIdx + 1) : key).trim() || key
    if (key && !seen.has(key)) {
      seen.add(key)
      out.push([key, label])
    }
  }
  return out
}

export function formatSummaryFieldsText(pairs?: Array<[string, string]>): string {
  if (!Array.isArray(pairs) || pairs.length === 0) return ''
  return pairs
    .filter((p) => Array.isArray(p) && p[0])
    .map(([k, l]) => (l && l !== k ? `${k}:${l}` : k))
    .join(', ')
}

export interface AuthTestFeedback {
  ok: boolean
  cost_ms?: number
  message: string
}

export async function runAuthTestRequest(payload: {
  auth_scheme: string
  auth_config: Record<string, any>
  auth_secrets: Record<string, any>
  endpoint?: string
  service_id?: string
  env_id?: string
  provider_profile_id?: string
}): Promise<AuthTestFeedback> {
  const res = await fetch('/api/protocols/auth/test-token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  const json = await res.json().catch(() => ({}))
  if (!res.ok) {
    throw new Error(json.detail || '测试鉴权失败')
  }
  const d = json.data || {}
  return {
    ok: Boolean(json.is_ok ?? d.ok),
    cost_ms: d.cost_ms,
    message: String(d.message || (json.is_ok ? '验证通过' : '验证失败')),
  }
}
