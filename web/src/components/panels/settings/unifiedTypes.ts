import type { OpenApiTreeEndpoint } from '@/lib/openapi-tree'

export interface UnifiedConfigEnv {
  env_id: string
  name: string
  tag: string
  visibility: 'tenant' | 'personal' | string
  remark: string
  endpoint: string
  region: string
  provider_profile_id: string
  auth_scheme: string
  auth_config: Record<string, any>
  has_credentials: boolean
  extra: Record<string, any>
  is_active: boolean
}

export interface UnifiedConfigEndpoint extends OpenApiTreeEndpoint {
  action?: string
  command?: string
  field_count?: number
}

export interface UnifiedConfigService {
  service_id: string
  name: string
  short_name: string
  description: string
  protocol_id: string
  provider: string
  is_builtin: boolean
  business_group: string
  tags: string[]
  summary_fields: Array<[string, string]>
  spec_url: string
  supports_sync: boolean
  supports_custom_endpoints: boolean
  supports_risk_override: boolean
  api_count: number
  high_risk_count: number
  active_env_id: string
  active_env_name: string
  active_env_tag: string
  base_url: string
  capabilities: Record<string, any>
  environments: UnifiedConfigEnv[]
  endpoints?: UnifiedConfigEndpoint[]
}

export const AUTH_SCHEME_LABELS: Record<string, string> = {
  none: '无需鉴权',
  tc_im_usersig: 'IM UserSig',
  tc3_hmac_sha256: '腾讯云 TC3',
  aliyun_acs3: '阿里云 ACS3',
  aws_sigv4: 'AWS SigV4',
  gcp_service_account: 'GCP SA JWT',
  oauth2_client_credentials: 'OAuth2 换票',
  endpoint_login: '登录接口换票',
  hmac_template: 'HMAC 签名',
  bearer: 'Bearer Token',
  api_key: 'API Key',
  basic: 'Basic Auth',
  headers: '自定义请求头',
  provider_profile: '共享凭据',
}

export const PROTOCOL_BADGE_META: Record<string, { label: string; cls: string }> = {
  tc_im_v4: {
    label: '内置 · IM',
    cls: 'border-blue-200 text-blue-700 dark:border-blue-800 dark:text-blue-300',
  },
  tc_api3: {
    label: '内置 · TC3',
    cls: 'border-emerald-200 text-emerald-700 dark:border-emerald-800 dark:text-emerald-300',
  },
  openapi_http: {
    label: 'OpenAPI',
    cls: 'border-purple-200 text-purple-700 dark:border-purple-800 dark:text-purple-300',
  },
  aliyun_acs3: {
    label: '阿里云',
    cls: 'border-orange-200 text-orange-700 dark:border-orange-800 dark:text-orange-300',
  },
  custom_http_rpc: {
    label: '自定义 RPC',
    cls: 'border-indigo-200 text-indigo-700 dark:border-indigo-800 dark:text-indigo-300',
  },
}

export function protocolBadgeMeta(protoId: string) {
  return (
    PROTOCOL_BADGE_META[protoId] || {
      label: protoId || 'HTTP',
      cls: 'border-slate-200 text-slate-600 dark:border-slate-700 dark:text-slate-300',
    }
  )
}
