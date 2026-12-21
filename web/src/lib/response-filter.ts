export interface JsonQueryResult {
  result: any
  matched: boolean
  error?: string
}

export interface JsonLeafEntry {
  path: string
  suggestedKey: string
  value: string
  rawType: string
}

interface PathToken {
  type: 'prop' | 'index' | 'wildcard'
  key?: string
  index?: number
}

function parseJsonPath(rawQuery: string): PathToken[] {
  let q = rawQuery.trim()
  if (q.startsWith('$')) q = q.slice(1)
  if (q.startsWith('.')) q = q.slice(1)
  if (!q) return []

  const tokens: PathToken[] = []
  let i = 0
  while (i < q.length) {
    if (q[i] === '.') {
      i += 1
      continue
    }
    if (q[i] === '[') {
      const end = q.indexOf(']', i + 1)
      if (end < 0) {
        throw new Error(`路径括号未闭合: ${q.slice(i)}`)
      }
      const inside = q.slice(i + 1, end).trim()
      if (inside === '*') {
        tokens.push({ type: 'wildcard' })
      } else if (/^\d+$/.test(inside)) {
        tokens.push({ type: 'index', index: Number(inside) })
      } else if (
        (inside.startsWith('"') && inside.endsWith('"')) ||
        (inside.startsWith("'") && inside.endsWith("'"))
      ) {
        tokens.push({ type: 'prop', key: inside.slice(1, -1) })
      } else {
        throw new Error(`无效的路径索引: [${inside}]`)
      }
      i = end + 1
      continue
    }
    let end = i
    while (end < q.length && q[end] !== '.' && q[end] !== '[') {
      end += 1
    }
    const seg = q.slice(i, end).trim()
    if (seg === '*') {
      tokens.push({ type: 'wildcard' })
    } else if (seg) {
      tokens.push({ type: 'prop', key: seg })
    }
    i = end
  }
  return tokens
}

function evaluatePath(current: any, tokens: PathToken[], idx: number): { found: boolean; values: any[] } {
  if (idx >= tokens.length) {
    return { found: true, values: [current] }
  }
  if (current === null || current === undefined) {
    return { found: false, values: [] }
  }
  const tok = tokens[idx]
  if (tok.type === 'prop') {
    if (typeof current !== 'object' || Array.isArray(current)) {
      return { found: false, values: [] }
    }
    if (!Object.prototype.hasOwnProperty.call(current, tok.key!)) {
      return { found: false, values: [] }
    }
    return evaluatePath(current[tok.key!], tokens, idx + 1)
  }
  if (tok.type === 'index') {
    if (!Array.isArray(current) || tok.index! >= current.length) {
      return { found: false, values: [] }
    }
    return evaluatePath(current[tok.index!], tokens, idx + 1)
  }
  // wildcard
  const collected: any[] = []
  let anyFound = false
  const items = Array.isArray(current) ? current : typeof current === 'object' ? Object.values(current) : []
  for (const item of items) {
    const sub = evaluatePath(item, tokens, idx + 1)
    if (sub.found) {
      anyFound = true
      collected.push(...sub.values)
    }
  }
  return { found: anyFound, values: collected }
}

function filterByKeyword(node: any, keywordLower: string): { hit: boolean; value: any } {
  if (node === null || node === undefined) {
    const hit = String(node).toLowerCase().includes(keywordLower)
    return { hit, value: node }
  }
  if (typeof node !== 'object') {
    const hit = String(node).toLowerCase().includes(keywordLower)
    return { hit, value: node }
  }
  if (Array.isArray(node)) {
    const kept: any[] = []
    for (const item of node) {
      const sub = filterByKeyword(item, keywordLower)
      if (sub.hit) {
        // When an object item inside a list contains a matching scalar leaf, keep the whole record for debugging context.
        const isRecordWithScalarHit =
          item &&
          typeof item === 'object' &&
          !Array.isArray(item) &&
          Object.values(item).some((v) => v !== null && typeof v !== 'object' && String(v).toLowerCase().includes(keywordLower))
        kept.push(isRecordWithScalarHit ? item : sub.value)
      }
    }
    return { hit: kept.length > 0, value: kept }
  }
  const keptObj: Record<string, any> = {}
  let anyHit = false
  for (const [k, v] of Object.entries(node)) {
    if (k.toLowerCase().includes(keywordLower)) {
      keptObj[k] = v
      anyHit = true
    } else {
      const sub = filterByKeyword(v, keywordLower)
      if (sub.hit) {
        keptObj[k] = sub.value
        anyHit = true
      }
    }
  }
  return { hit: anyHit, value: keptObj }
}

/**
 * Filter a parsed JSON response using either JSONPath (`$.data.items[*].id`, `.Error.Code`)
 * or case-insensitive recursive keyword matching.
 */
export function queryJsonResponse(data: any, rawQuery: string): JsonQueryResult {
  const q = String(rawQuery || '').trim()
  if (!q) {
    return { result: data, matched: false }
  }

  if (q.startsWith('$') || q.startsWith('.')) {
    try {
      const tokens = parseJsonPath(q)
      if (tokens.length === 0) return { result: data, matched: true }
      const hasWildcard = tokens.some((t) => t.type === 'wildcard')
      const res = evaluatePath(data, tokens, 0)
      if (!res.found) {
        return { result: hasWildcard ? [] : null, matched: true, error: '未匹配到路径' }
      }
      return {
        result: hasWildcard ? res.values : res.values[0],
        matched: true,
      }
    } catch (e: any) {
      return { result: data, matched: false, error: e?.message || '路径格式无效' }
    }
  }

  const filtered = filterByKeyword(data, q.toLowerCase())
  if (!filtered.hit) {
    return { result: Array.isArray(data) ? [] : {}, matched: true, error: '未匹配到关键词' }
  }
  return { result: filtered.value, matched: true }
}

function toSnakeVarName(rawKey: string): string {
  const cleaned = rawKey
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .replace(/[^a-zA-Z0-9_.-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .toLowerCase()
  if (!cleaned) return 'extracted_val'
  return /^[a-z_]/.test(cleaned) ? cleaned.slice(0, 48) : `v_${cleaned.slice(0, 46)}`
}

/**
 * Flatten JSON response leaves into selectable entries for 1-click "Extract to Variable".
 */
export function extractJsonLeafEntries(data: any, maxEntries: number = 120): JsonLeafEntry[] {
  const out: JsonLeafEntry[] = []
  const walk = (node: any, path: string, lastKey: string, depth: number) => {
    if (out.length >= maxEntries || depth > 8) return
    if (node === null || node === undefined) return
    if (typeof node !== 'object') {
      const valStr = String(node)
      if (valStr.length > 512) return
      out.push({
        path,
        suggestedKey: toSnakeVarName(lastKey),
        value: valStr,
        rawType: typeof node,
      })
      return
    }
    if (Array.isArray(node)) {
      const limit = Math.min(node.length, 20)
      for (let i = 0; i < limit; i++) {
        walk(node[i], `${path}[${i}]`, `${lastKey}_${i}`, depth + 1)
      }
      return
    }
    for (const [k, v] of Object.entries(node)) {
      const safeProp = /^[A-Za-z_][A-Za-z0-9_]*$/.test(k) ? `.${k}` : `["${k}"]`
      walk(v, `${path}${safeProp}`, k, depth + 1)
    }
  }
  walk(data, '$', 'value', 0)
  return out
}
