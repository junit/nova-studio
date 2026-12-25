export interface ExtAsset {
  id: string
  kind: 'mcp' | 'skill_package' | 'source' | 'stdio_template' | string
  name: string
  visibility: 'personal' | 'shared' | string
  version: number
  enabled: boolean
  owned: boolean
  config: Record<string, any>
  credentials?: Record<string, { configured: boolean }>
  catalog?: { stale: boolean; tool_count?: number; synced_at?: string | null } | null
  install?: { version_id: string; generation: number; enabled: boolean } | null
}

export type ExtFilter = 'all' | 'enabled' | 'personal' | 'shared'

export async function extRequest<T = any>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch('/api/extensions' + path, options)
  const text = await res.text()
  let data: any = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = null
    }
  }
  if (!res.ok) {
    const msg =
      (typeof data?.detail === 'string' && data.detail) ||
      (typeof data?.detail?.message === 'string' && data.detail.message) ||
      (text && text.length < 240 ? text : `请求失败（HTTP ${res.status}）`)
    throw new Error(msg)
  }
  return (data ?? {}) as T
}

export function extTransportLabel(asset: ExtAsset): string {
  const t = asset.config?.transport
  if (t === 'sse') return 'SSE'
  if (t === 'stdio') return '本机'
  return 'HTTP'
}

export function extAuthLabel(asset: ExtAsset): string {
  const auth = String(asset.config?.auth_type || 'none')
  switch (auth) {
    case 'oauth':
      return 'OAuth 2.0'
    case 'bearer':
      return 'Bearer'
    case 'api-key':
      return 'API Key'
    case 'headers':
      return '自定义头'
    case 'client-credentials':
    case 'private-key-jwt':
    case 'enterprise':
      return '企业 OAuth'
    default:
      return '无认证'
  }
}

export function skillBadgeColor(name: string): string {
  const palette = [
    'bg-blue-100 text-blue-700 dark:bg-blue-950/70 dark:text-blue-300',
    'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/70 dark:text-emerald-300',
    'bg-amber-100 text-amber-700 dark:bg-amber-950/70 dark:text-amber-300',
    'bg-purple-100 text-purple-700 dark:bg-purple-950/70 dark:text-purple-300',
    'bg-rose-100 text-rose-700 dark:bg-rose-950/70 dark:text-rose-300',
    'bg-cyan-100 text-cyan-700 dark:bg-cyan-950/70 dark:text-cyan-300',
  ]
  let hash = 0
  for (let i = 0; i < name.length; i++) hash = (hash * 31 + name.charCodeAt(i)) >>> 0
  return palette[hash % palette.length]
}
