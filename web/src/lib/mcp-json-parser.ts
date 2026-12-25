export interface ParsedMcpJson {
  name: string
  transport: 'streamable-http' | 'sse'
  url: string
  authType: 'none' | 'api-key' | 'bearer' | 'headers'
  apiKeyHeader?: string
  secretValue?: string
  customHeaders?: Array<{ key: string; value: string }>
}

type ParseResult = { ok: true; data: ParsedMcpJson } | { ok: false; error: string }

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function inferTransport(entry: Record<string, unknown>, url: string): 'streamable-http' | 'sse' {
  const rawType = String(entry.type ?? entry.transport ?? '').trim().toLowerCase()
  if (rawType === 'sse') return 'sse'
  try {
    const pathname = new URL(url).pathname.replace(/\/+$/, '').toLowerCase()
    if (pathname.endsWith('/sse')) return 'sse'
  } catch {
    if (url.toLowerCase().includes('/sse')) return 'sse'
  }
  return 'streamable-http'
}

export function parseMcpJsonConfig(rawText: string): ParseResult {
  const trimmed = String(rawText || '').trim()
  if (!trimmed) {
    return { ok: false, error: '请先粘贴 JSON 配置内容' }
  }

  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    return { ok: false, error: 'JSON 格式无效，请检查引号、逗号与括号' }
  }

  if (!isRecord(parsed)) {
    return { ok: false, error: '配置必须是一个 JSON 对象' }
  }

  let name = ''
  let entry: Record<string, unknown> = parsed

  const wrapperKey = isRecord(parsed.mcpServers)
    ? 'mcpServers'
    : isRecord(parsed.servers)
    ? 'servers'
    : null

  if (wrapperKey) {
    const map = parsed[wrapperKey] as Record<string, unknown>
    const keys = Object.keys(map)
    if (keys.length === 0) {
      return { ok: false, error: `${wrapperKey} 中没有找到任何服务配置` }
    }
    const firstKey = keys[0]
    const firstVal = map[firstKey]
    if (!isRecord(firstVal)) {
      return { ok: false, error: `服务「${firstKey}」的配置必须是对象` }
    }
    name = firstKey.trim()
    entry = firstVal
  } else if (typeof parsed.name === 'string') {
    name = parsed.name.trim()
  }

  const rawUrl = typeof entry.url === 'string'
    ? entry.url.trim()
    : typeof entry.serverUrl === 'string'
    ? entry.serverUrl.trim()
    : ''

  if (!rawUrl) {
    if (typeof entry.command === 'string' && entry.command.trim()) {
      return {
        ok: false,
        error: '检测到本地命令 (stdio) 配置，请切换到「安装 npm / PyPI 包」标签页导入。',
      }
    }
    return { ok: false, error: '未找到有效的服务地址 (url)' }
  }

  if (!/^https?:\/\//i.test(rawUrl)) {
    return { ok: false, error: '服务地址 (url) 必须以 http:// 或 https:// 开头' }
  }

  const transport = inferTransport(entry, rawUrl)

  const rawHeaders = isRecord(entry.headers) ? entry.headers : null
  const headerEntries = rawHeaders
    ? Object.entries(rawHeaders)
        .map(([k, v]) => ({ key: String(k).trim(), value: String(v ?? '').trim() }))
        .filter((item) => Boolean(item.key))
    : []

  if (headerEntries.length === 0) {
    return {
      ok: true,
      data: { name, transport, url: rawUrl, authType: 'none' },
    }
  }

  if (headerEntries.length === 1) {
    const only = headerEntries[0]
    const lowerKey = only.key.toLowerCase()
    const bearerMatch = /^bearer\s+(.+)$/i.exec(only.value)
    if (lowerKey === 'authorization' && bearerMatch) {
      return {
        ok: true,
        data: {
          name,
          transport,
          url: rawUrl,
          authType: 'bearer',
          secretValue: bearerMatch[1].trim(),
        },
      }
    }
    if (lowerKey === 'x-api-key' || /(key|token|auth)/.test(lowerKey)) {
      return {
        ok: true,
        data: {
          name,
          transport,
          url: rawUrl,
          authType: 'api-key',
          apiKeyHeader: only.key,
          secretValue: only.value,
        },
      }
    }
  }

  return {
    ok: true,
    data: {
      name,
      transport,
      url: rawUrl,
      authType: 'headers',
      customHeaders: headerEntries,
    },
  }
}
