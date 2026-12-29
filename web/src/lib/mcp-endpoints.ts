export interface DynamicHeaderRow {
  key: string
  value: string
  configured?: boolean
}

export const DYNAMIC_HEADER_VARIABLES: ReadonlyArray<{
  token: string
  label: string
  description: string
}> = [
  { token: '{{principal.subject}}', label: '用户 ID', description: '当前调用者主体标识' },
  { token: '{{principal.tenant_id}}', label: '租户 ID', description: '当前租户标识' },
  { token: '{{principal.issuer}}', label: '认证源', description: 'OIDC/登录 Issuer' },
  { token: '{{context.bot_id}}', label: '智能体 ID', description: '当前根智能体 ID' },
  { token: '{{context.delegation_id}}', label: '协同 ID', description: '当前子任务协同标识' },
  { token: '{{context.run_mode}}', label: '运行模式', description: 'readonly 或 readwrite' },
]

export const ALLOWED_DYNAMIC_HEADER_VARS = new Set([
  'principal.subject',
  'principal.tenant_id',
  'principal.issuer',
  'context.bot_id',
  'context.delegation_id',
  'context.run_mode',
])

const RESERVED_HEADER_NAMES = new Set([
  'host',
  'content-length',
  'transfer-encoding',
  'connection',
  'upgrade',
  'cookie',
  'set-cookie',
  'authorization',
  'proxy-authorization',
  'accept',
  'accept-encoding',
  'content-encoding',
  'content-type',
  'last-event-id',
])

const RESERVED_SLUGS = new Set([
  'default',
  'policy',
  'endpoints',
  'health',
  'healthz',
  'admin',
  'status',
])

export interface PublishedMcpEndpoint {
  slug: string
  name: string
  description: string
  enabled: boolean
  policy: {
    enabled: boolean
    mode: 'readonly' | 'standard' | 'full'
    allowed_services: string[]
    allow_apis: string[]
    deny_apis: string[]
    dry_run_only: boolean
    require_high_risk_confirmation: boolean
    expose_direct_tools: boolean
    env_id: string | null
    allowed_env_ids: string[]
  }
  require_api_key: boolean
  allowed_api_key_ids: string[]
  allowed_subjects: string[]
  version?: number
  url?: string
  coverage?: {
    total_apis: number
    allowed_apis: number
    blocked_apis: number
  }
  client_configs?: {
    stdio?: Record<string, unknown>
    streamable_http?: Record<string, unknown>
  }
}

export function validateEndpointSlug(raw: string): { ok: true; slug: string } | { ok: false; error: string } {
  const slug = String(raw || '').trim().toLowerCase()
  if (!/^[a-z0-9][a-z0-9_-]{1,47}$/.test(slug)) {
    return { ok: false, error: '端点标识需为 2-48 位小写字母、数字、连字符或下划线，且以字母或数字开头' }
  }
  if (RESERVED_SLUGS.has(slug)) {
    return { ok: false, error: `端点标识「${slug}」为系统保留名称` }
  }
  return { ok: true, slug }
}

export function validatePublishedEndpointDraft(draft: {
  slug: string
  name: string
  description: string
  enabled: boolean
  mode: 'readonly' | 'standard' | 'full'
  allowedServices: string
  allowApis: string
  denyApis: string
  requireApiKey: boolean
  allowedApiKeyIds: string
  allowedSubjects: string
  dryRunOnly?: boolean
  requireHighRiskConfirmation?: boolean
}): { ok: true; payload: PublishedMcpEndpoint } | { ok: false; error: string } {
  const slugCheck = validateEndpointSlug(draft.slug)
  if (slugCheck.ok === false) return slugCheck
  const name = draft.name.trim()
  if (!name || name.length > 120) {
    return { ok: false, error: '端点名称长度需在 1 到 120 字符之间' }
  }
  const splitList = (raw: string, lowercase = false): string[] =>
    Array.from(
      new Set(
        raw
          .split(/[\n,;]+/)
          .map((s) => (lowercase ? s.trim().toLowerCase() : s.trim()))
          .filter(Boolean),
      ),
    ).slice(0, 64)

  return {
    ok: true,
    payload: {
      slug: slugCheck.slug,
      name,
      description: draft.description.trim().slice(0, 500),
      enabled: Boolean(draft.enabled),
      policy: {
        enabled: Boolean(draft.enabled),
        mode: draft.mode,
        allowed_services: splitList(draft.allowedServices, true),
        allow_apis: splitList(draft.allowApis, false),
        deny_apis: splitList(draft.denyApis, false),
        dry_run_only: Boolean(draft.dryRunOnly),
        require_high_risk_confirmation: draft.requireHighRiskConfirmation ?? true,
        expose_direct_tools: false,
        env_id: null,
        allowed_env_ids: [],
      },
      require_api_key: Boolean(draft.requireApiKey),
      allowed_api_key_ids: splitList(draft.allowedApiKeyIds, false),
      allowed_subjects: splitList(draft.allowedSubjects, false),
    },
  }
}

export function validateDynamicHeaderRows(
  rows: DynamicHeaderRow[],
  staticHeaderNames: string[] = [],
): { ok: true; headers: Record<string, string> } | { ok: false; error: string } {
  const seen = new Set<string>()
  const reservedStatic = new Set(staticHeaderNames.map((n) => n.trim().toLowerCase()).filter(Boolean))
  const headers: Record<string, string> = {}

  for (const row of rows) {
    const key = row.key.trim()
    const value = row.value
    if (!key && !value.trim()) continue
    if (!/^[A-Za-z][A-Za-z0-9-]{0,63}$/.test(key)) {
      return { ok: false, error: `动态请求头名称「${key || '空'}」格式无效` }
    }
    const low = key.toLowerCase()
    if (RESERVED_HEADER_NAMES.has(low) || low.startsWith('mcp-')) {
      return { ok: false, error: `动态请求头「${key}」为保留或禁止覆盖的请求头` }
    }
    if (reservedStatic.has(low)) {
      return { ok: false, error: `动态请求头「${key}」不能与静态凭据请求头重名` }
    }
    if (seen.has(low)) {
      return { ok: false, error: `动态请求头「${key}」重复` }
    }
    seen.add(low)
    if (!value || value.length > 256 || /[\r\n\0]/.test(value)) {
      return { ok: false, error: `动态请求头「${key}」的值模板无效或超长` }
    }
    const varRegex = /\{\{([^{}]+)\}\}/g
    let match: RegExpExecArray | null
    while ((match = varRegex.exec(value)) !== null) {
      const expr = match[1].trim()
      if (!ALLOWED_DYNAMIC_HEADER_VARS.has(expr)) {
        return { ok: false, error: `不支持的动态请求头变量：{{${expr}}}` }
      }
    }
    headers[key] = value
  }
  return { ok: true, headers }
}
