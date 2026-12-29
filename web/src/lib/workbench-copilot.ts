import type { ApiMeta, CloudService } from '../stores/apiStore'
import type { BatchFieldMappingEntry, ExtractFieldRule } from './batch-protocol.ts'
import type { AssertionOperator, AssertionRule, AssertionTarget } from './workbench-assertions.ts'
import type { OpenApiRequestDraft } from './workbench-protocol.ts'

export type CopilotMode = 'single' | 'batch'

export interface CopilotAssertionDraft {
  target: AssertionTarget
  property: string
  operator: AssertionOperator
  expected: string
}

export interface CopilotSingleDraft {
  summary: string
  diagnosis: string
  body_json: Record<string, any> | null
  path_params: Record<string, string>
  query_params: Array<{ key: string; value: string }>
  headers: Array<{ key: string; value: string }>
  assertions: CopilotAssertionDraft[]
}

export interface CopilotBatchDraft {
  summary: string
  field_mapping: Record<string, BatchFieldMappingEntry>
  extract_fields: ExtractFieldRule[]
  sample_rows: Array<Record<string, any>>
}

export interface CopilotDraftResponse<T = CopilotSingleDraft | CopilotBatchDraft> {
  status: string
  mode: CopilotMode
  source: 'llm' | 'heuristic'
  draft: T
  warnings: string[]
  latency_ms: number
}

const SENSITIVE_HEADER_NAMES = new Set([
  'authorization',
  'cookie',
  'proxy-authorization',
  'x-api-key',
  'x-tc-token',
  'x-acs-security-token',
  'x-amz-security-token',
  'x-signature',
])

export function buildCopilotApiSpec(
  api: ApiMeta | null | undefined,
  service: CloudService | null | undefined,
  httpMethod: string,
  pathTemplate: string,
): Record<string, any> {
  if (!api) return {}
  return {
    api_id: api.api_id || '',
    service_id: api.service_type || service?.id || '',
    protocol: api.protocol_id || api.protocol || service?.protocolId || service?.protocol || '',
    http_method: (httpMethod || api.http_method || 'POST').toUpperCase(),
    path_template: pathTemplate || api.path_template || api.command || '',
    name: api.name || api.action || api.command || api.api_id || '',
    description: api.description || '',
    fields: (api.fields || []).slice(0, 80).map((f) => ({
      name: f.name,
      type: f.type || 'string',
      required: Boolean(f.required),
      location: f.location || api.param_locations?.[f.name] || '',
      description: f.help_text || (f as any).description || '',
      default: f.default,
      example: (f as any).example,
      enum: (f as any).enum,
      aliases: f.aliases || [],
    })),
    sample_payload:
      api.sample_payload && typeof api.sample_payload === 'object' ? api.sample_payload : {},
  }
}

export function sanitizeDraftForCopilot(
  draft: OpenApiRequestDraft | null | undefined,
  formData: Record<string, any> | null | undefined,
  jsonText: string | null | undefined,
  bodyMode: 'form' | 'json',
): Record<string, any> {
  if (draft) {
    let bodyObj: Record<string, any> | null = null
    if (draft.bodyMode === 'json' && draft.bodyJsonText?.trim()) {
      try {
        const parsed = JSON.parse(draft.bodyJsonText)
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          bodyObj = parsed
        }
      } catch {
        bodyObj = null
      }
    }
    return {
      body_json: bodyObj,
      path_params: { ...(draft.pathParams || {}) },
      query_params: (draft.queryParams || [])
        .filter((r) => r.enabled && r.key.trim())
        .map((r) => ({ key: r.key, value: r.value })),
      headers: (draft.headers || [])
        .filter((r) => r.enabled && r.key.trim() && !SENSITIVE_HEADER_NAMES.has(r.key.trim().toLowerCase()))
        .map((r) => ({ key: r.key, value: r.value })),
    }
  }

  let legacyBody: Record<string, any> | null = null
  if (bodyMode === 'json' && typeof jsonText === 'string' && jsonText.trim()) {
    try {
      const parsed = JSON.parse(jsonText)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        legacyBody = parsed
      }
    } catch {
      legacyBody = null
    }
  }
  if (!legacyBody && formData && typeof formData === 'object') {
    legacyBody = { ...formData }
  }
  return {
    body_json: legacyBody,
    path_params: {},
    query_params: [],
    headers: [],
  }
}

export function summarizeLastResponseForCopilot(invokeResponse: any): Record<string, any> | null {
  if (!invokeResponse || typeof invokeResponse !== 'object') return null
  const rawBody = invokeResponse.response ?? invokeResponse
  const httpStatus =
    invokeResponse.invocation?.http_status ??
    invokeResponse.http_status ??
    (rawBody && typeof rawBody === 'object' ? rawBody._http_status : undefined)
  const errorCode =
    invokeResponse.invocation?.error?.code ??
    (rawBody && typeof rawBody === 'object'
      ? rawBody.ErrorCode ?? rawBody.Response?.Error?.Code ?? rawBody.code
      : undefined)
  const errorMessage =
    invokeResponse.invocation?.error?.message ??
    (rawBody && typeof rawBody === 'object'
      ? rawBody.ErrorInfo ?? rawBody.Response?.Error?.Message ?? rawBody.detail ?? rawBody.message
      : undefined)

  return {
    http_status: httpStatus ?? null,
    error_code: errorCode !== undefined && errorCode !== null ? String(errorCode) : '',
    error_message: errorMessage !== undefined && errorMessage !== null ? String(errorMessage) : '',
    body: rawBody,
  }
}

export function applySingleCopilotDraftToPartitioned(
  base: OpenApiRequestDraft,
  draft: CopilotSingleDraft,
  _api?: ApiMeta | null,
): OpenApiRequestDraft {
  const nextPathParams = { ...(base.pathParams || {}) }
  for (const [k, v] of Object.entries(draft.path_params || {})) {
    if (k.trim()) nextPathParams[k.trim()] = String(v ?? '')
  }

  const nextQueryParams = [...(base.queryParams || [])]
  for (const item of draft.query_params || []) {
    const key = String(item.key || '').trim()
    if (!key) continue
    const idx = nextQueryParams.findIndex((r) => r.key === key)
    if (idx >= 0) {
      nextQueryParams[idx] = { ...nextQueryParams[idx], enabled: true, value: String(item.value ?? '') }
    } else {
      nextQueryParams.push({
        id: `q_ai_${Date.now()}_${nextQueryParams.length}`,
        enabled: true,
        key,
        value: String(item.value ?? ''),
      })
    }
  }

  const nextHeaders = [...(base.headers || [])]
  for (const item of draft.headers || []) {
    const key = String(item.key || '').trim()
    if (!key || SENSITIVE_HEADER_NAMES.has(key.toLowerCase())) continue
    const idx = nextHeaders.findIndex((r) => r.key.toLowerCase() === key.toLowerCase())
    if (idx >= 0) {
      nextHeaders[idx] = { ...nextHeaders[idx], enabled: true, value: String(item.value ?? '') }
    } else {
      nextHeaders.push({
        id: `h_ai_${Date.now()}_${nextHeaders.length}`,
        enabled: true,
        key,
        value: String(item.value ?? ''),
      })
    }
  }

  let nextBodyMode = base.bodyMode
  let nextBodyJsonText = base.bodyJsonText
  let nextBodyJsonError = base.bodyJsonError
  if (draft.body_json && typeof draft.body_json === 'object' && !Array.isArray(draft.body_json)) {
    nextBodyMode = 'json'
    nextBodyJsonText = JSON.stringify(draft.body_json, null, 2)
    nextBodyJsonError = null
  }

  return {
    ...base,
    pathParams: nextPathParams,
    queryParams: nextQueryParams,
    headers: nextHeaders,
    bodyMode: nextBodyMode,
    bodyJsonText: nextBodyJsonText,
    bodyJsonError: nextBodyJsonError,
  }
}

export function applySingleCopilotDraftToLegacy(
  baseFormData: Record<string, any>,
  draft: CopilotSingleDraft,
): Record<string, any> {
  const merged: Record<string, any> = { ...(baseFormData || {}) }
  if (draft.body_json && typeof draft.body_json === 'object' && !Array.isArray(draft.body_json)) {
    for (const [k, v] of Object.entries(draft.body_json)) {
      merged[k] = v
    }
  }
  return merged
}

export function mergeCopilotAssertions(
  existing: AssertionRule[],
  incoming: CopilotAssertionDraft[],
): AssertionRule[] {
  const out: AssertionRule[] = [...(existing || [])]
  const keyOf = (r: { target: string; property: string; operator: string; expected: string }) =>
    `${r.target}|${r.property}|${r.operator}|${r.expected}`
  const seen = new Set(out.map(keyOf))
  for (const rule of incoming || []) {
    const k = keyOf(rule)
    if (seen.has(k)) continue
    seen.add(k)
    out.push({
      id: `assert_ai_${Date.now()}_${out.length}`,
      enabled: true,
      target: rule.target,
      property: rule.property || '',
      operator: rule.operator,
      expected: rule.expected || '',
    })
  }
  return out
}

export function applyBatchCopilotDraft(
  existingMapping: Record<string, BatchFieldMappingEntry>,
  existingExtractFields: ExtractFieldRule[],
  draft: CopilotBatchDraft,
  availableColumns: string[],
): {
  fieldMapping: Record<string, BatchFieldMappingEntry>
  extractFields: ExtractFieldRule[]
  droppedColumns: string[]
} {
  const colSet = new Set(availableColumns.map((c) => String(c)))
  const nextMapping: Record<string, BatchFieldMappingEntry> = { ...(existingMapping || {}) }
  const droppedColumns: string[] = []

  for (const [fieldName, target] of Object.entries(draft.field_mapping || {})) {
    if (target && typeof target === 'object' && '__const__' in target) {
      nextMapping[fieldName] = { __const__: target.__const__ }
    } else if (typeof target === 'string' && target.trim()) {
      const col = target.trim()
      if (colSet.size === 0 || colSet.has(col)) {
        nextMapping[fieldName] = col
      } else {
        droppedColumns.push(`${fieldName}->${col}`)
      }
    }
  }

  const nextExtract: ExtractFieldRule[] = [...(existingExtractFields || [])]
  const seenAlias = new Set(nextExtract.map((e) => e.alias))
  for (const rule of draft.extract_fields || []) {
    if (nextExtract.length >= 10) break
    const alias = String(rule.alias || '').trim()
    const path = String(rule.path || '').trim()
    if (!alias || !path || seenAlias.has(alias)) continue
    seenAlias.add(alias)
    nextExtract.push({ alias, path })
  }

  return {
    fieldMapping: nextMapping,
    extractFields: nextExtract.slice(0, 10),
    droppedColumns,
  }
}
