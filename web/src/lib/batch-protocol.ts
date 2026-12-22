import type { ApiField, ApiMeta } from '../stores/apiStore'
import {
  buildOpenApiRequestOptions,
  sanitizeDraftForStorage,
  type OpenApiRequestDraft,
} from './workbench-protocol.ts'

export interface ExtractFieldRule {
  alias: string
  path: string
}

export type BatchFieldMappingEntry = string | { __const__: string | number | boolean }

const SENSITIVE_HEADER_NAMES = new Set([
  'authorization',
  'cookie',
  'proxy-authorization',
  'x-api-key',
  'x-amz-security-token',
  'x-acs-security-token',
  'x-tc-token',
  'x-signature',
])

const SENSITIVE_PARAM_RE =
  /(?:^|[_-])(token|secret|password|passwd|apikey|api_key|access_key|secret_key|private_key|signature|usersig|auth|cookie|credential)(?:$|[_-])/i

const MAX_EXTRACT_RULES = 10

function sanitizePlainObjectForTemplate(value: unknown, depth = 0): unknown {
  if (depth > 8 || value === null || value === undefined) return value
  if (Array.isArray(value)) {
    return value.map((item) => sanitizePlainObjectForTemplate(item, depth + 1))
  }
  if (typeof value !== 'object') return value
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
    if (SENSITIVE_PARAM_RE.test(k)) continue
    out[k] = sanitizePlainObjectForTemplate(v, depth + 1)
  }
  return out
}

/**
 * Extract a sanitized base body template from legacy IM / Live Workbench editors.
 */
export function extractBaseRequestOptionsFromLegacyPayload(
  formData?: Record<string, any> | null,
  jsonText?: string | null,
  bodyMode?: 'form' | 'json'
): Record<string, any> | null {
  let raw: Record<string, any> | null = null
  if (bodyMode === 'json' && typeof jsonText === 'string' && jsonText.trim()) {
    try {
      const parsed = JSON.parse(jsonText)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        raw = parsed
      }
    } catch {
      raw = null
    }
  }
  if (!raw && formData && typeof formData === 'object' && !Array.isArray(formData)) {
    raw = formData
  }
  if (!raw) return null
  const sanitized = sanitizePlainObjectForTemplate(raw) as Record<string, any>
  return sanitized && Object.keys(sanitized).length > 0 ? { body_json: sanitized } : null
}

function normalizeMatchToken(raw: string): string {
  return String(raw || '').toLowerCase().replace(/[^a-z0-9]/g, '')
}

/**
 * Automatically align uploaded CSV columns against declared API fields by exact name,
 * aliases, or normalized alphanumeric token.
 */
export function buildAutoFieldMapping(
  columns: string[],
  fields?: Array<Pick<ApiField, 'name' | 'aliases'>> | null
): Record<string, string> {
  const mapping: Record<string, string> = {}
  if (!Array.isArray(columns) || columns.length === 0 || !Array.isArray(fields) || fields.length === 0) {
    return mapping
  }

  const colExact = new Set(columns)
  const colLower = new Map<string, string>()
  const colNorm = new Map<string, string>()
  for (const col of columns) {
    const trimmed = col.trim()
    if (!trimmed) continue
    if (!colLower.has(trimmed.toLowerCase())) colLower.set(trimmed.toLowerCase(), col)
    const norm = normalizeMatchToken(trimmed)
    if (norm && !colNorm.has(norm)) colNorm.set(norm, col)
  }

  for (const field of fields) {
    const fname = String(field.name || '').trim()
    if (!fname) continue
    if (colExact.has(fname)) {
      mapping[fname] = fname
      continue
    }
    const candidates = [fname, ...(Array.isArray(field.aliases) ? field.aliases : [])]
    let matched: string | undefined
    for (const cand of candidates) {
      const clean = String(cand || '').trim()
      if (!clean) continue
      if (colExact.has(clean)) {
        matched = clean
        break
      }
      const lowerMatch = colLower.get(clean.toLowerCase())
      if (lowerMatch) {
        matched = lowerMatch
        break
      }
      const normMatch = colNorm.get(normalizeMatchToken(clean))
      if (normMatch) {
        matched = normMatch
        break
      }
    }
    if (matched) {
      mapping[fname] = matched
    }
  }
  return mapping
}

/**
 * Extract a concise human-readable identifier for a batch row in live logs.
 */
export function extractBatchRowLabel(
  item: Record<string, any> | null | undefined,
  api?: { fields?: Array<Pick<ApiField, 'name' | 'required' | 'location'>> } | null
): string {
  if (!item || typeof item !== 'object') return ''

  if (api?.fields && Array.isArray(api.fields)) {
    const requiredPathOrBody = api.fields.filter(
      (f) => f.required && (f.location === 'path' || f.location === 'query' || !f.location)
    )
    for (const field of requiredPathOrBody) {
      const val = item[field.name]
      if (val !== undefined && val !== null && val !== '' && typeof val !== 'object') {
        return String(val)
      }
    }
  }

  const preferredKeys = [
    'order_id',
    'OrderId',
    'id',
    'StreamName',
    'DomainName',
    'AppName',
    'to_account',
    'To_Account',
    'GroupId',
    'UserID',
    'Account',
    'RegionId',
  ]
  for (const key of preferredKeys) {
    const val = item[key]
    if (val !== undefined && val !== null && val !== '' && typeof val !== 'object') {
      return String(val)
    }
  }
  for (const [key, val] of Object.entries(item)) {
    if (key.startsWith('_')) continue
    if (val !== undefined && val !== null && val !== '' && typeof val !== 'object') {
      return String(val)
    }
  }
  return ''
}

/**
 * Convert a Workbench request draft into a sanitized, secret-free base template
 * suitable for BatchCenter handoff and backend persistence.
 */
export function extractBaseRequestOptionsFromDraft(
  draft?: OpenApiRequestDraft | null,
  api?: ApiMeta | null
): Record<string, any> | null {
  if (!draft) return null
  const safeDraft = sanitizeDraftForStorage(draft)
  if (!safeDraft) return null

  const { requestOptions } = buildOpenApiRequestOptions(safeDraft, api)
  if (!requestOptions || typeof requestOptions !== 'object') return null

  const cleaned: Record<string, any> = {}
  for (const [key, val] of Object.entries(requestOptions)) {
    if (key === 'auth_override') continue
    if (key === 'headers' && Array.isArray(val)) {
      const safeHeaders = val.filter((entry) => {
        const name = String(entry?.key || entry?.name || '').trim()
        return (
          Boolean(name) &&
          !SENSITIVE_HEADER_NAMES.has(name.toLowerCase()) &&
          !SENSITIVE_PARAM_RE.test(name) &&
          String(entry?.value ?? '').trim() !== ''
        )
      })
      if (safeHeaders.length > 0) cleaned.headers = safeHeaders
      continue
    }
    if (key === 'cookies' && Array.isArray(val)) {
      continue
    }
    if (key === 'query_params' && Array.isArray(val)) {
      const nonEmpty = val.filter((entry) => {
        const name = String(entry?.key || '').trim()
        return (
          name !== '' &&
          !SENSITIVE_PARAM_RE.test(name) &&
          String(entry?.value ?? '').trim() !== ''
        )
      })
      if (nonEmpty.length > 0) cleaned.query_params = nonEmpty
      continue
    }
    if (val === undefined || val === null) continue
    if (typeof val === 'string' && val.trim() === '') continue
    if (Array.isArray(val) && val.length === 0) continue
    if (typeof val === 'object' && !Array.isArray(val) && Object.keys(val).length === 0) continue
    cleaned[key] = val
  }

  return Object.keys(cleaned).length > 0 ? cleaned : null
}

/**
 * Parse user input like "order_id=$.data.id, req_id=$.Response.RequestId"
 * into normalized response extraction rules (capped at 10).
 */
export function parseExtractFieldSpec(input: string): ExtractFieldRule[] {
  const raw = String(input || '').trim()
  if (!raw) return []

  const rules: ExtractFieldRule[] = []
  const seen = new Set<string>()
  const parts = raw
    .split(/[\n,;，；]+/)
    .map((s) => s.trim())
    .filter(Boolean)

  for (const part of parts) {
    let alias = ''
    let path = ''
    const eqIdx = part.indexOf('=')
    if (eqIdx > 0) {
      alias = part.slice(0, eqIdx).trim()
      path = part.slice(eqIdx + 1).trim()
    } else {
      path = part
      const stripped = part.replace(/^\$\.?/, '').replace(/\[(\d+)\]/g, '.$1')
      const segs = stripped.split('.').filter(Boolean)
      alias = segs[segs.length - 1] || ''
    }
    const safeAlias = alias.replace(/[^A-Za-z0-9_]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 48)
    if (!safeAlias || !path || seen.has(safeAlias)) continue
    seen.add(safeAlias)
    rules.push({ alias: safeAlias, path })
    if (rules.length >= MAX_EXTRACT_RULES) break
  }
  return rules
}

export function formatExtractFieldSpecs(rules: ExtractFieldRule[]): string {
  if (!Array.isArray(rules) || rules.length === 0) return ''
  return rules.map((r) => `${r.alias}=${r.path}`).join(', ')
}

/**
 * Remove batch execution metadata fields from a result row before reloading or retrying.
 */
export function stripBatchResultMetadata(row: Record<string, any>): Record<string, any> {
  const clean: Record<string, any> = {}
  const reserved = new Set([
    '_status',
    '_err_code',
    '_err_info',
    '_cost_ms',
    '_http_status',
    '_protocol',
    'status',
    'err_code',
    'err_info',
    'cost_ms',
  ])
  for (const [k, v] of Object.entries(row || {})) {
    if (reserved.has(k) || k.startsWith('_ext_')) continue
    clean[k] = v
  }
  return clean
}
