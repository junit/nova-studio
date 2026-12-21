import type { OpenApiRequestDraft } from './workbench-protocol'

export interface WorkbenchVariable {
  var_id: string
  scope_type: 'global' | 'env'
  service_id: string
  env_id: string
  key: string
  value: string
  description?: string
  enabled: boolean
}

export interface InterpolationResult<T> {
  output: T
  usedKeys: string[]
  missingKeys: string[]
}

const VAR_PLACEHOLDER_RE = /\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}/g

/**
 * Merge enabled global variables overlaid by matching enabled env-scoped variables.
 */
export function buildVariableMap(
  vars: WorkbenchVariable[],
  serviceId?: string,
  envId?: string
): Record<string, string> {
  const map: Record<string, string> = {}
  const sid = (serviceId || '').trim().toLowerCase()
  const eid = (envId || '').trim()

  for (const v of vars || []) {
    if (!v.enabled || v.scope_type !== 'global') continue
    map[v.key] = v.value
  }
  for (const v of vars || []) {
    if (!v.enabled || v.scope_type !== 'env') continue
    if (!sid || v.service_id.toLowerCase() !== sid) continue
    if (eid && v.env_id && v.env_id !== eid) continue
    map[v.key] = v.value
  }
  return map
}

export function interpolateString(
  input: string,
  varMap: Record<string, string>
): InterpolationResult<string> {
  const used = new Set<string>()
  const missing = new Set<string>()
  if (typeof input !== 'string' || !input.includes('{{')) {
    return { output: input, usedKeys: [], missingKeys: [] }
  }
  const output = input.replace(VAR_PLACEHOLDER_RE, (fullMatch, rawKey: string) => {
    const key = rawKey.trim()
    if (Object.prototype.hasOwnProperty.call(varMap, key)) {
      used.add(key)
      return varMap[key]
    }
    missing.add(key)
    return fullMatch
  })
  return {
    output,
    usedKeys: Array.from(used),
    missingKeys: Array.from(missing),
  }
}

export function interpolateDeep<T = any>(
  value: T,
  varMap: Record<string, string>
): InterpolationResult<T> {
  const used = new Set<string>()
  const missing = new Set<string>()

  const walk = (node: any): any => {
    if (typeof node === 'string') {
      const res = interpolateString(node, varMap)
      res.usedKeys.forEach((k) => used.add(k))
      res.missingKeys.forEach((k) => missing.add(k))
      return res.output
    }
    if (Array.isArray(node)) {
      return node.map(walk)
    }
    if (node && typeof node === 'object') {
      const out: Record<string, any> = {}
      for (const [k, v] of Object.entries(node)) {
        out[k] = walk(v)
      }
      return out
    }
    return node
  }

  return {
    output: walk(value) as T,
    usedKeys: Array.from(used),
    missingKeys: Array.from(missing),
  }
}

export function interpolateRequestDraft(
  draft: OpenApiRequestDraft,
  varMap: Record<string, string>
): { draft: OpenApiRequestDraft; usedKeys: string[]; missingKeys: string[] } {
  const used = new Set<string>()
  const missing = new Set<string>()
  const track = (res: { usedKeys: string[]; missingKeys: string[] }) => {
    res.usedKeys.forEach((k) => used.add(k))
    res.missingKeys.forEach((k) => missing.add(k))
  }

  const pathParams: Record<string, string> = {}
  for (const [k, v] of Object.entries(draft.pathParams || {})) {
    const r = interpolateString(v, varMap)
    track(r)
    pathParams[k] = r.output
  }

  const mapKv = (rows: OpenApiRequestDraft['queryParams']) =>
    (rows || []).map((row) => {
      if (!row.enabled) return row
      const r = interpolateString(row.value, varMap)
      track(r)
      return { ...row, value: r.output }
    })

  let bodyJsonText = draft.bodyJsonText
  if (draft.bodyMode === 'json' && bodyJsonText.includes('{{')) {
    try {
      const parsed = JSON.parse(bodyJsonText)
      const r = interpolateDeep(parsed, varMap)
      track(r)
      bodyJsonText = JSON.stringify(r.output, null, 2)
    } catch {
      const r = interpolateString(bodyJsonText, varMap)
      track(r)
      bodyJsonText = r.output
    }
  }

  let bodyRawText = draft.bodyRawText
  if (draft.bodyMode === 'raw' && bodyRawText.includes('{{')) {
    const r = interpolateString(bodyRawText, varMap)
    track(r)
    bodyRawText = r.output
  }

  const bodyFormData = (draft.bodyFormData || []).map((row) => {
    if (!row.enabled || row.type === 'file') return row
    const r = interpolateString(row.value, varMap)
    track(r)
    return { ...row, value: r.output }
  })

  return {
    draft: {
      ...draft,
      pathParams,
      queryParams: mapKv(draft.queryParams),
      headers: mapKv(draft.headers),
      cookies: mapKv(draft.cookies),
      bodyJsonText,
      bodyRawText,
      bodyUrlEncoded: mapKv(draft.bodyUrlEncoded),
      bodyFormData,
    },
    usedKeys: Array.from(used),
    missingKeys: Array.from(missing),
  }
}

export interface EffectiveVariableEntry {
  key: string
  value: string
  description?: string
  source: 'env' | 'global' | 'env_override'
  varId: string
  overriddenGlobalValue?: string
}

/**
 * Build an ordered preview of effective variables for the active scope,
 * flagging environment variables that override global variables of the same name.
 */
export function buildEffectiveVariableEntries(
  vars: WorkbenchVariable[],
  serviceId?: string,
  envId?: string
): EffectiveVariableEntry[] {
  const sid = (serviceId || '').trim().toLowerCase()
  const eid = (envId || '').trim()

  const globalMap = new Map<string, WorkbenchVariable>()
  for (const v of vars || []) {
    if (!v.enabled || v.scope_type !== 'global') continue
    globalMap.set(v.key, v)
  }

  const effectiveMap = new Map<string, EffectiveVariableEntry>()
  for (const [key, g] of globalMap.entries()) {
    effectiveMap.set(key, {
      key,
      value: g.value,
      description: g.description,
      source: 'global',
      varId: g.var_id,
    })
  }

  for (const v of vars || []) {
    if (!v.enabled || v.scope_type !== 'env') continue
    if (!sid || v.service_id.toLowerCase() !== sid) continue
    if (eid && v.env_id && v.env_id !== eid) continue
    const shadowed = globalMap.get(v.key)
    effectiveMap.set(v.key, {
      key: v.key,
      value: v.value,
      description: v.description || shadowed?.description,
      source: shadowed ? 'env_override' : 'env',
      varId: v.var_id,
      overriddenGlobalValue: shadowed ? shadowed.value : undefined,
    })
  }

  return Array.from(effectiveMap.values()).sort((a, b) => a.key.localeCompare(b.key))
}
