import type { ApiField } from '../stores/apiStore'
import type { OpenApiKvRow } from './workbench-protocol'

export type ParamFieldKind =
  | 'json_object'
  | 'json_array'
  | 'primitive_array'
  | 'enum'
  | 'boolean'
  | 'number'
  | 'date'
  | 'datetime'
  | 'password'
  | 'string'

export function parseQueryArrayItems(
  raw: string,
  style?: string,
  explode?: boolean
): string[] {
  const s = String(raw ?? '')
  if (!s.trim()) return []
  const trimmed = s.trim()
  if (trimmed.startsWith('[')) {
    try {
      const parsed = JSON.parse(trimmed)
      if (Array.isArray(parsed)) {
        return parsed.map((item) =>
          typeof item === 'object' && item !== null ? JSON.stringify(item) : String(item ?? '')
        )
      }
    } catch {}
  }
  const sep =
    style === 'spaceDelimited' && explode === false
      ? /\s+/
      : style === 'pipeDelimited' && explode === false
      ? /\|/
      : /[,，]/
  return s
    .split(sep)
    .map((p) => p.trim())
    .filter(Boolean)
}

export function serializeQueryArrayItems(
  items: string[],
  style?: string,
  explode?: boolean
): string {
  const clean = items.map((s) => s.trim()).filter(Boolean)
  if (clean.length === 0) return ''
  if (style === 'spaceDelimited' && explode === false) return clean.join(' ')
  if (style === 'pipeDelimited' && explode === false) return clean.join('|')
  return clean.join(', ')
}

export function inferParamFieldKind(
  row: Pick<OpenApiKvRow, 'type' | 'format' | 'enumValues'>,
  field?: Partial<ApiField> | null
): ParamFieldKind {
  const t = String(row.type || field?.type || '').trim().toLowerCase()
  const fmt = String(row.format || field?.format || '').trim().toLowerCase()
  const hasEnum = Boolean(
    (Array.isArray(row.enumValues) && row.enumValues.length > 0) ||
      (Array.isArray(field?.enum) && field!.enum!.length > 0)
  )

  if (t === 'json' || t === 'object' || t === 'dict' || t === 'map') {
    return 'json_object'
  }
  if (t.includes('list') || t.includes('array')) {
    const itemType = String(field?.item_schema?.type || '').trim().toLowerCase()
    const hasObjectItems =
      itemType === 'object' ||
      itemType === 'json' ||
      itemType === 'array' ||
      Boolean(field?.item_schema?.fields && field.item_schema.fields.length > 0) ||
      Boolean(field?.item_schema?.variants && field.item_schema.variants.length > 0)
    return hasObjectItems ? 'json_array' : 'primitive_array'
  }
  if (hasEnum) return 'enum'
  if (t === 'boolean' || t === 'bool') return 'boolean'
  if (t === 'integer' || t === 'int' || t === 'number' || t === 'float' || t === 'double') {
    return 'number'
  }
  if (fmt === 'date-time' || fmt === 'datetime') return 'datetime'
  if (fmt === 'date') return 'date'
  if (fmt === 'password') return 'password'
  return 'string'
}

export function tryParseJsonParam(
  raw: string,
  fallback: 'object' | 'array'
): { valid: boolean; value: any; summary: string; error?: string } {
  const trimmed = String(raw ?? '').trim()
  if (!trimmed) {
    return {
      valid: true,
      value: fallback === 'array' ? [] : {},
      summary: fallback === 'array' ? '空数组 [ ]' : '空对象 { }',
    }
  }
  try {
    const parsed = JSON.parse(trimmed)
    if (Array.isArray(parsed)) {
      return { valid: true, value: parsed, summary: `[ ${parsed.length} 项 ]` }
    }
    if (parsed && typeof parsed === 'object') {
      const count = Object.keys(parsed).length
      return { valid: true, value: parsed, summary: count > 0 ? `{ ${count} 个字段 }` : '空对象 { }' }
    }
    return { valid: true, value: parsed, summary: String(parsed) }
  } catch (e: any) {
    return {
      valid: false,
      value: fallback === 'array' ? [] : {},
      summary: 'JSON 格式错误',
      error: e?.message || 'JSON 语法错误',
    }
  }
}
