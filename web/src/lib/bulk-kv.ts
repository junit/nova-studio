import type { OpenApiKvRow } from './workbench-protocol'

/**
 * Serialize editable Key-Value rows into Bulk Edit text (`key: value`).
 * Disabled rows are prefixed with `// ` so toggling back preserves state.
 */
export function kvRowsToBulkText(rows: OpenApiKvRow[]): string {
  return (rows || [])
    .filter((r) => r.key.trim() !== '' || r.value !== '')
    .map((r) => {
      const line = `${r.key.trim()}: ${r.value ?? ''}`
      return r.enabled ? line : `// ${line}`
    })
    .join('\n')
}

function splitBulkLine(rawLine: string): { key: string; value: string } | null {
  const colonIdx = rawLine.indexOf(':')
  const eqIdx = rawLine.indexOf('=')
  let sepIdx = -1
  if (colonIdx > 0 && eqIdx > 0) {
    sepIdx = colonIdx < eqIdx ? colonIdx : eqIdx
  } else if (colonIdx > 0) {
    sepIdx = colonIdx
  } else if (eqIdx > 0) {
    sepIdx = eqIdx
  }
  if (sepIdx <= 0) return null
  const key = rawLine.slice(0, sepIdx).trim()
  const value = rawLine.slice(sepIdx + 1).trim()
  if (!key) return null
  return { key, value }
}

/**
 * Parse Bulk Edit text back into `OpenApiKvRow[]`, preserving schema metadata
 * (required/description/type/enumValues/style/explode/declared) from matching existing rows.
 */
export function bulkTextToKvRows(
  text: string,
  existingRows: OpenApiKvRow[],
  prefix: string = 'kv'
): OpenApiKvRow[] {
  const byKey = new Map<string, OpenApiKvRow[]>()
  for (const row of existingRows || []) {
    const k = row.key.trim()
    if (!k) continue
    const list = byKey.get(k) || []
    list.push(row)
    byKey.set(k, list)
  }

  const out: OpenApiKvRow[] = []
  const lines = String(text || '').split(/\r?\n/)
  let idx = 0
  for (const raw of lines) {
    const trimmed = raw.trim()
    if (!trimmed) continue

    let enabled = true
    let content = trimmed
    if (trimmed.startsWith('//')) {
      enabled = false
      content = trimmed.slice(2).trim()
    } else if (trimmed.startsWith('#')) {
      enabled = false
      content = trimmed.slice(1).trim()
    }

    const parsed = splitBulkLine(content)
    if (!parsed) continue

    const pool = byKey.get(parsed.key)
    const prev = pool && pool.length > 0 ? pool.shift() : undefined
    if (prev) {
      out.push({
        ...prev,
        enabled,
        key: parsed.key,
        value: parsed.value,
      })
    } else {
      out.push({
        id: `${prefix}_bulk_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 6)}`,
        enabled,
        key: parsed.key,
        value: parsed.value,
      })
    }
    idx += 1
  }
  return out
}
