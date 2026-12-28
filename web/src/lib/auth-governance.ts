// Pure helpers for scoped API key management and global API rate-limit settings UI.
// Kept free of React so they run directly under `node --experimental-strip-types --test`.

export interface ApiKeyScopeMeta {
  id: string
  title: string
  description: string
}

export interface ApiKeyRecord {
  key_id: string
  key_prefix: string
  name: string
  owner_subject: string
  roles: string[]
  scopes: string[]
  rate_limit_rpm: number
  enabled: boolean
  created_at: number
  updated_at: number
  expires_at: number | null
  last_used_at: number | null
  revoked_at: number | null
  status: 'active' | 'expired' | 'revoked'
}

export interface RateLimitPolicy {
  enabled: boolean
  user_rpm: number
  write_rpm: number
  tenant_rpm: number
}

export interface ApiKeyScopePreset {
  id: string
  label: string
  scopes: string[]
}

export const API_KEY_SCOPE_PRESETS: ReadonlyArray<ApiKeyScopePreset> = [
  {
    id: 'readonly',
    label: '只读查询',
    scopes: ['bots:read', 'knowledge:read', 'workbench:read'],
  },
  {
    id: 'chat_agent',
    label: '智能体对话',
    scopes: ['chat', 'bots:read', 'knowledge:read'],
  },
  {
    id: 'mcp_client',
    label: 'MCP 客户端',
    scopes: ['mcp:use'],
  },
]

export interface CreateApiKeyDraftInput {
  name: string
  scopes: string[]
  expiresInDays?: string
  rateLimitRpm?: string
}

export function validateCreateApiKeyDraft(
  input: CreateApiKeyDraftInput,
): { ok: true; payload: { name: string; scopes: string[]; expires_in_days: number | null; rate_limit_rpm: number } } | { ok: false; error: string } {
  const name = input.name.trim()
  if (!name || name.length > 120) {
    return { ok: false, error: '请输入 1 到 120 个字符的 API Key 名称' }
  }
  const scopes = [...new Set(input.scopes.map((s) => s.trim()).filter(Boolean))]
  if (scopes.length === 0) {
    return { ok: false, error: '请至少选择一个权限作用域' }
  }

  let expiresInDays: number | null = null
  const rawExpires = (input.expiresInDays ?? '').trim()
  if (rawExpires) {
    if (!/^\d+$/.test(rawExpires)) {
      return { ok: false, error: '有效期需为 1 到 3650 之间的整数天数' }
    }
    const parsed = Number(rawExpires)
    if (!Number.isInteger(parsed) || parsed < 1 || parsed > 3650) {
      return { ok: false, error: '有效期需为 1 到 3650 之间的整数天数' }
    }
    expiresInDays = parsed
  }

  let rateLimitRpm = 0
  const rawRpm = (input.rateLimitRpm ?? '').trim()
  if (rawRpm) {
    if (!/^\d+$/.test(rawRpm)) {
      return { ok: false, error: '单 Key 每分钟限额需为 0 到 60000 之间的整数' }
    }
    const parsed = Number(rawRpm)
    if (!Number.isInteger(parsed) || parsed < 0 || parsed > 60_000) {
      return { ok: false, error: '单 Key 每分钟限额需为 0 到 60000 之间的整数' }
    }
    rateLimitRpm = parsed
  }

  return {
    ok: true,
    payload: {
      name,
      scopes,
      expires_in_days: expiresInDays,
      rate_limit_rpm: rateLimitRpm,
    },
  }
}

export function validateRateLimitDraft(
  policy: RateLimitPolicy,
): { ok: true; payload: RateLimitPolicy } | { ok: false; error: string } {
  if (!Number.isInteger(policy.user_rpm) || policy.user_rpm < 1 || policy.user_rpm > 60_000) {
    return { ok: false, error: '每用户 RPM 需为 1 到 60000 之间的整数' }
  }
  if (!Number.isInteger(policy.write_rpm) || policy.write_rpm < 1 || policy.write_rpm > 60_000) {
    return { ok: false, error: '写操作 RPM 需为 1 到 60000 之间的整数' }
  }
  if (!Number.isInteger(policy.tenant_rpm) || policy.tenant_rpm < 1 || policy.tenant_rpm > 300_000) {
    return { ok: false, error: '每租户 RPM 需为 1 到 300000 之间的整数' }
  }
  return {
    ok: true,
    payload: {
      enabled: Boolean(policy.enabled),
      user_rpm: policy.user_rpm,
      write_rpm: policy.write_rpm,
      tenant_rpm: policy.tenant_rpm,
    },
  }
}

export function formatTimestampShort(epochSeconds: number | null | undefined): string {
  if (typeof epochSeconds !== 'number' || !Number.isFinite(epochSeconds) || epochSeconds <= 0) {
    return '—'
  }
  const d = new Date(epochSeconds * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
