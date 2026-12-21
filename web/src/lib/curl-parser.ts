import type { ApiMeta } from '../stores/apiStore'
import type {
  OpenApiAuthOverride,
  OpenApiBodyMode,
  OpenApiFormDataRow,
  OpenApiKvRow,
  OpenApiRequestDraft,
} from './workbench-protocol'

export interface ParsedCurlRequest {
  method: string
  url: string
  origin: string
  path: string
  queryParams: Array<{ key: string; value: string }>
  headers: Array<{ key: string; value: string }>
  cookies: Array<{ key: string; value: string }>
  bodyMode: OpenApiBodyMode
  contentType: string
  bodyText: string
  bodyJson: any
  urlEncoded: Array<{ key: string; value: string }>
  formData: Array<{ key: string; type: 'text' | 'file'; value: string; filename?: string }>
  authOverride?: OpenApiAuthOverride
  warnings: string[]
}

function tokenizeShell(raw: string): string[] {
  const normalized = String(raw || '').replace(/\\\r?\n/g, ' ')
  const tokens: string[] = []
  let current = ''
  let inSingle = false
  let inDouble = false
  let hasToken = false

  for (let i = 0; i < normalized.length; i++) {
    const ch = normalized[i]
    if (inSingle) {
      if (ch === "'") {
        inSingle = false
      } else {
        current += ch
      }
      continue
    }
    if (inDouble) {
      if (ch === '\\' && i + 1 < normalized.length) {
        const next = normalized[i + 1]
        if (next === '"' || next === '\\' || next === '$' || next === '`') {
          current += next
          i += 1
          continue
        }
      }
      if (ch === '"') {
        inDouble = false
      } else {
        current += ch
      }
      continue
    }

    if (ch === "'") {
      inSingle = true
      hasToken = true
      continue
    }
    if (ch === '"') {
      inDouble = true
      hasToken = true
      continue
    }
    if (ch === '\\' && i + 1 < normalized.length) {
      current += normalized[i + 1]
      hasToken = true
      i += 1
      continue
    }
    if (/\s/.test(ch)) {
      if (hasToken) {
        tokens.push(current)
        current = ''
        hasToken = false
      }
      continue
    }
    current += ch
    hasToken = true
  }
  if (hasToken) tokens.push(current)
  return tokens
}

function splitFirst(str: string, sep: string): [string, string] | null {
  const idx = str.indexOf(sep)
  if (idx < 0) return null
  return [str.slice(0, idx).trim(), str.slice(idx + sep.length).trim()]
}

export function parseCurlCommand(raw: string): ParsedCurlRequest {
  const warnings: string[] = []
  const tokens = tokenizeShell(raw)
  if (tokens.length === 0) {
    throw new Error('cURL 命令不能为空')
  }
  let start = 0
  if (tokens[0].toLowerCase() === 'curl') start = 1

  let explicitMethod = ''
  let useGet = false
  let url = ''
  const headers: Array<{ key: string; value: string }> = []
  const cookies: Array<{ key: string; value: string }> = []
  const dataParts: string[] = []
  const urlEncodedParts: string[] = []
  const formParts: Array<{ key: string; type: 'text' | 'file'; value: string; filename?: string }> = []
  let basicUser = ''

  for (let i = start; i < tokens.length; i++) {
    const tok = tokens[i]
    const next = () => {
      if (i + 1 < tokens.length) {
        i += 1
        return tokens[i]
      }
      return ''
    }

    if (tok === '-X' || tok === '--request') {
      explicitMethod = next().toUpperCase()
    } else if (tok.startsWith('-X') && tok.length > 2) {
      explicitMethod = tok.slice(2).toUpperCase()
    } else if (tok === '-H' || tok === '--header') {
      const hRaw = next()
      const pair = splitFirst(hRaw, ':')
      if (pair && pair[0]) headers.push({ key: pair[0], value: pair[1] })
    } else if (tok === '-b' || tok === '--cookie') {
      const cRaw = next()
      for (const seg of cRaw.split(';')) {
        const pair = splitFirst(seg, '=')
        if (pair && pair[0]) cookies.push({ key: pair[0], value: pair[1] })
      }
    } else if (tok === '-u' || tok === '--user') {
      basicUser = next()
    } else if (tok === '-G' || tok === '--get') {
      useGet = true
    } else if (tok === '--url') {
      url = next()
    } else if (
      tok === '-d' ||
      tok === '--data' ||
      tok === '--data-raw' ||
      tok === '--data-binary' ||
      tok === '--data-ascii'
    ) {
      dataParts.push(next())
    } else if (tok === '--data-urlencode') {
      urlEncodedParts.push(next())
    } else if (tok === '-F' || tok === '--form') {
      const fRaw = next()
      const pair = splitFirst(fRaw, '=')
      if (pair && pair[0]) {
        if (pair[1].startsWith('@')) {
          const filePath = pair[1].slice(1).split(';')[0].trim()
          const filename = filePath.split(/[\\/]/).pop() || 'upload.bin'
          formParts.push({ key: pair[0], type: 'file', value: '', filename })
          warnings.push(`文件字段 "${pair[0]}" (${filename}) 需要在表单中重新选择本地文件`)
        } else {
          formParts.push({ key: pair[0], type: 'text', value: pair[1] })
        }
      }
    } else if (
      tok === '-L' ||
      tok === '--location' ||
      tok === '-k' ||
      tok === '--insecure' ||
      tok === '-s' ||
      tok === '--silent' ||
      tok === '-S' ||
      tok === '--show-error' ||
      tok === '-v' ||
      tok === '--verbose' ||
      tok === '-i' ||
      tok === '--include' ||
      tok === '--compressed'
    ) {
      // Known boolean curl flags
    } else if (tok.startsWith('-')) {
      // Skip value for common flags that take an argument
      if (['-o', '--output', '-A', '--user-agent', '-e', '--referer', '--connect-timeout', '-m', '--max-time'].includes(tok)) {
        next()
      }
    } else if (!url && (tok.startsWith('http://') || tok.startsWith('https://') || tok.startsWith('/'))) {
      url = tok
    } else if (!url && tok.includes('.') && !tok.includes(' ')) {
      url = `https://${tok}`
    }
  }

  if (!url) {
    throw new Error('未在 cURL 命令中找到有效的请求 URL')
  }

  // Parse URL origin, path, and query params
  let origin = ''
  let path = '/'
  const queryParams: Array<{ key: string; value: string }> = []
  try {
    const parsedUrl = new URL(url.startsWith('/') ? `https://placeholder.local${url}` : url)
    origin = url.startsWith('/') ? '' : parsedUrl.origin
    path = parsedUrl.pathname || '/'
    parsedUrl.searchParams.forEach((v, k) => {
      queryParams.push({ key: k, value: v })
    })
  } catch {
    const qIdx = url.indexOf('?')
    path = qIdx >= 0 ? url.slice(0, qIdx) : url
  }

  // Extract Cookie header if provided via -H
  const filteredHeaders: Array<{ key: string; value: string }> = []
  let contentType = ''
  let authOverride: OpenApiAuthOverride | undefined = undefined
  if (basicUser) {
    const pair = splitFirst(basicUser, ':')
    authOverride = {
      mode: 'basic',
      username: pair ? pair[0] : basicUser,
      password: pair ? pair[1] : '',
    }
  }

  for (const h of headers) {
    const lower = h.key.toLowerCase()
    if (lower === 'cookie') {
      for (const seg of h.value.split(';')) {
        const pair = splitFirst(seg, '=')
        if (pair && pair[0]) cookies.push({ key: pair[0], value: pair[1] })
      }
      continue
    }
    if (lower === 'content-type') {
      contentType = h.value
      continue
    }
    if (lower === 'authorization' && !authOverride) {
      if (/^bearer\s+/i.test(h.value)) {
        authOverride = { mode: 'bearer', token: h.value.replace(/^bearer\s+/i, '').trim() }
        continue
      }
      if (/^basic\s+/i.test(h.value)) {
        const b64 = h.value.replace(/^basic\s+/i, '').trim()
        try {
          const decoded = atob(b64)
          const pair = splitFirst(decoded, ':')
          authOverride = {
            mode: 'basic',
            username: pair ? pair[0] : decoded,
            password: pair ? pair[1] : '',
          }
          continue
        } catch {
          warnings.push('无法解码 Authorization: Basic 凭据，已保留在原始请求头中')
        }
      }
    }
    if (lower === 'x-api-key' && !authOverride && h.value) {
      authOverride = {
        mode: 'api_key',
        apiKeyIn: 'header',
        apiKeyName: h.key,
        apiKeyValue: h.value,
      }
      continue
    }
    filteredHeaders.push(h)
  }

  // Determine body mode and method
  let bodyMode: OpenApiBodyMode = 'none'
  let bodyText = ''
  let bodyJson: any = undefined
  const urlEncoded: Array<{ key: string; value: string }> = []
  const rawCombined = dataParts.join('&')

  if (useGet && (rawCombined || urlEncodedParts.length > 0)) {
    const sp = new URLSearchParams([...dataParts, ...urlEncodedParts].join('&'))
    sp.forEach((v, k) => queryParams.push({ key: k, value: v }))
  } else if (formParts.length > 0) {
    bodyMode = 'form-data'
    if (!contentType) contentType = 'multipart/form-data'
  } else if (
    urlEncodedParts.length > 0 ||
    contentType.toLowerCase().includes('application/x-www-form-urlencoded')
  ) {
    bodyMode = 'urlencoded'
    if (!contentType) contentType = 'application/x-www-form-urlencoded'
    const combined = [...dataParts, ...urlEncodedParts].join('&')
    if (combined) {
      const sp = new URLSearchParams(combined)
      sp.forEach((v, k) => urlEncoded.push({ key: k, value: v }))
    }
  } else if (rawCombined) {
    bodyText = rawCombined
    const ctLower = contentType.toLowerCase()
    const looksJson =
      ctLower.includes('json') ||
      rawCombined.trim().startsWith('{') ||
      rawCombined.trim().startsWith('[')
    if (looksJson) {
      try {
        bodyJson = JSON.parse(rawCombined)
        bodyMode = 'json'
        if (!contentType) contentType = 'application/json'
      } catch {
        bodyMode = 'raw'
        if (!contentType) contentType = 'text/plain'
      }
    } else {
      bodyMode = 'raw'
      if (!contentType) contentType = 'text/plain'
    }
  }

  const method =
    explicitMethod ||
    (useGet ? 'GET' : bodyMode !== 'none' ? 'POST' : 'GET')

  return {
    method,
    url,
    origin,
    path,
    queryParams,
    headers: filteredHeaders,
    cookies,
    bodyMode,
    contentType,
    bodyText,
    bodyJson,
    urlEncoded,
    formData: formParts,
    authOverride,
    warnings,
  }
}

export function applyParsedCurlToDraft(
  parsed: ParsedCurlRequest,
  baseDraft: OpenApiRequestDraft,
  _api?: ApiMeta | null
): OpenApiRequestDraft {
  const mkId = (prefix: string, idx: number) =>
    `${prefix}_curl_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 6)}`

  const queryParams: OpenApiKvRow[] = parsed.queryParams.map((q, idx) => ({
    id: mkId('q', idx),
    enabled: true,
    key: q.key,
    value: q.value,
  }))
  const headers: OpenApiKvRow[] = parsed.headers.map((h, idx) => ({
    id: mkId('h', idx),
    enabled: true,
    key: h.key,
    value: h.value,
  }))
  const cookies: OpenApiKvRow[] = parsed.cookies.map((c, idx) => ({
    id: mkId('c', idx),
    enabled: true,
    key: c.key,
    value: c.value,
  }))
  const bodyUrlEncoded: OpenApiKvRow[] = parsed.urlEncoded.map((u, idx) => ({
    id: mkId('ue', idx),
    enabled: true,
    key: u.key,
    value: u.value,
  }))
  const bodyFormData: OpenApiFormDataRow[] = parsed.formData.map((f, idx) => ({
    id: mkId('fd', idx),
    enabled: true,
    key: f.key,
    type: f.type,
    value: f.value,
    filename: f.filename,
  }))

  return {
    ...baseDraft,
    queryParams: queryParams.length > 0 ? queryParams : baseDraft.queryParams,
    headers: headers.length > 0 ? headers : baseDraft.headers,
    cookies: cookies.length > 0 ? cookies : baseDraft.cookies,
    auth: parsed.authOverride ? parsed.authOverride : baseDraft.auth,
    bodyMode: parsed.bodyMode,
    contentType: parsed.contentType || baseDraft.contentType,
    bodyJsonText:
      parsed.bodyMode === 'json' && parsed.bodyJson !== undefined
        ? JSON.stringify(parsed.bodyJson, null, 2)
        : baseDraft.bodyJsonText,
    bodyJsonError: null,
    bodyRawText: parsed.bodyMode === 'raw' ? parsed.bodyText : baseDraft.bodyRawText,
    bodyUrlEncoded: bodyUrlEncoded.length > 0 ? bodyUrlEncoded : baseDraft.bodyUrlEncoded,
    bodyFormData: bodyFormData.length > 0 ? bodyFormData : baseDraft.bodyFormData,
  }
}
