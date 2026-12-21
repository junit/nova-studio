import type {
  ApiField,
  ApiItemSchema,
  ApiSchemaConstraints,
  ApiSchemaDiscriminator,
  ApiSchemaVariant,
} from '../stores/apiStore'

export type PathSegment = string | number
export type SchemaFieldKind =
  | 'string'
  | 'number'
  | 'integer'
  | 'boolean'
  | 'object'
  | 'array'
  | 'null'

export interface SchemaValidationIssue {
  pathKey: string
  path: PathSegment[]
  message: string
}

export interface EffectiveObjectRow {
  key: string
  field?: ApiField
  present: boolean
  value: any
  isCustom: boolean
}

export function formatPathKey(path: PathSegment[]): string {
  if (path.length === 0) return '$'
  return path
    .map((seg) => (typeof seg === 'number' ? `[${seg}]` : `.${seg}`))
    .join('')
    .replace(/^\./, '')
}

/**
 * Resolve an HTML <select> string value back to the original typed enum item
 * (preserving numbers, booleans, null, and strings).
 */
export function parseEnumOptionValue(rawValue: string, enumValues: any[]): any {
  for (const opt of enumValues) {
    if (opt === null && rawValue === 'null') return null
    if (String(opt) === rawValue) return opt
  }
  return rawValue
}

/**
 * Parse a numeric input string without losing precision for 64-bit integer IDs.
 */
export function coerceInputNumber(
  raw: string,
  _isInteger: boolean = false
): number | string | undefined {
  const trimmed = raw.trim()
  if (trimmed === '') return undefined
  if (/^[+-]?\d+$/.test(trimmed)) {
    const num = Number(trimmed)
    if (!Number.isSafeInteger(num)) {
      return trimmed
    }
    return num
  }
  const num = Number(trimmed)
  if (!Number.isFinite(num)) return raw
  return num
}

export function inferFieldKind(
  field?: Partial<Pick<ApiField, 'type' | 'format' | 'sub_fields' | 'item_schema' | 'additional_properties'>> | null,
  value?: any
): SchemaFieldKind {
  if (value === null) return 'null'
  const raw = String(field?.type || '').trim().toLowerCase()
  if (raw === 'integer' || raw === 'int' || raw === 'int32' || raw === 'int64' || raw === 'long') {
    return 'integer'
  }
  if (raw === 'number' || raw === 'float' || raw === 'double') {
    return 'number'
  }
  if (raw === 'boolean' || raw === 'bool') {
    return 'boolean'
  }
  if (raw === 'list' || raw === 'array') {
    return 'array'
  }
  if (raw === 'json' || raw === 'object' || raw === 'dict' || raw === 'map') {
    return 'object'
  }
  if (raw === 'string' || raw === 'text') {
    // Allow runtime object/array values to render structurally if metadata says string
    if (Array.isArray(value)) return 'array'
    if (value && typeof value === 'object') return 'object'
    return 'string'
  }
  if (field?.sub_fields && field.sub_fields.length > 0) return 'object'
  if (field?.additional_properties) return 'object'
  if (field?.item_schema) return 'array'
  if (Array.isArray(value)) return 'array'
  if (value && typeof value === 'object') return 'object'
  if (typeof value === 'boolean') return 'boolean'
  if (typeof value === 'number') return Number.isInteger(value) ? 'integer' : 'number'
  return 'string'
}

export function getValueAtPath(root: any, path: PathSegment[]): any {
  let cur = root
  for (const seg of path) {
    if (cur === null || cur === undefined) return undefined
    cur = cur[seg as any]
  }
  return cur
}

function cloneContainer(val: any, nextSeg: PathSegment): any {
  if (typeof nextSeg === 'number') {
    return Array.isArray(val) ? [...val] : []
  }
  return val && typeof val === 'object' && !Array.isArray(val) ? { ...val } : {}
}

export function setValueAtPath(root: any, path: PathSegment[], nextValue: any): any {
  if (path.length === 0) return nextValue
  const [head, ...rest] = path
  const copy = cloneContainer(root, head)
  copy[head as any] = rest.length === 0 ? nextValue : setValueAtPath(copy[head as any], rest, nextValue)
  return copy
}

export function deleteKeyAtPath(root: any, path: PathSegment[]): any {
  if (path.length === 0) return root
  const parentPath = path.slice(0, -1)
  const key = path[path.length - 1]
  const parent = getValueAtPath(root, parentPath)
  if (!parent || typeof parent !== 'object' || Array.isArray(parent)) return root
  const nextParent = { ...parent }
  delete nextParent[String(key)]
  return setValueAtPath(root, parentPath, nextParent)
}

export function renameKeyAtPath(
  root: any,
  parentPath: PathSegment[],
  oldKey: string,
  newKey: string
): any {
  const cleanNew = newKey.trim()
  if (!cleanNew || cleanNew === oldKey) return root
  const parent = getValueAtPath(root, parentPath)
  if (!parent || typeof parent !== 'object' || Array.isArray(parent)) return root
  if (Object.prototype.hasOwnProperty.call(parent, cleanNew)) return root
  const nextParent: Record<string, any> = {}
  for (const [k, v] of Object.entries(parent)) {
    nextParent[k === oldKey ? cleanNew : k] = v
  }
  return setValueAtPath(root, parentPath, nextParent)
}

export function insertArrayItemAtPath(root: any, path: PathSegment[], item: any): any {
  const cur = getValueAtPath(root, path)
  const arr = Array.isArray(cur) ? [...cur, item] : [item]
  return setValueAtPath(root, path, arr)
}

export function removeArrayItemAtPath(root: any, path: PathSegment[], index: number): any {
  const cur = getValueAtPath(root, path)
  if (!Array.isArray(cur)) return root
  const arr = cur.filter((_, i) => i !== index)
  return setValueAtPath(root, path, arr)
}

function deepCloneJson(val: any): any {
  if (val === null || typeof val !== 'object') return val
  if (Array.isArray(val)) return val.map(deepCloneJson)
  const out: Record<string, any> = {}
  for (const [k, v] of Object.entries(val)) {
    out[k] = deepCloneJson(v)
  }
  return out
}

export function duplicateArrayItemAtPath(root: any, path: PathSegment[], index: number): any {
  const cur = getValueAtPath(root, path)
  if (!Array.isArray(cur) || index < 0 || index >= cur.length) return root
  const clone = deepCloneJson(cur[index])
  const arr = [...cur.slice(0, index + 1), clone, ...cur.slice(index + 1)]
  return setValueAtPath(root, path, arr)
}

export function createDefaultValueForVariant(
  variant: ApiSchemaVariant,
  depth: number = 0
): any {
  if (variant.sample !== undefined) return deepCloneJson(variant.sample)
  if (Array.isArray(variant.enum) && variant.enum.length > 0) return variant.enum[0]
  return createDefaultValueForField(
    {
      name: variant.title,
      type: variant.type,
      format: variant.format,
      enum: variant.enum,
      sub_fields: variant.fields,
      item_schema: variant.item_schema,
      additional_properties: variant.additional_properties,
    },
    depth
  )
}

export function createDefaultValueForField(
  field?: Partial<ApiField> | null,
  depth: number = 0
): any {
  if (!field || depth > 7) return ''
  if (field.default !== undefined && field.default !== null) return deepCloneJson(field.default)
  if (Array.isArray(field.enum) && field.enum.length > 0) return field.enum[0]
  if (Array.isArray(field.variants) && field.variants.length > 0) {
    return createDefaultValueForVariant(field.variants[0], depth + 1)
  }
  const kind = inferFieldKind(field)
  if (kind === 'integer' || kind === 'number') return 0
  if (kind === 'boolean') return false
  if (kind === 'object') {
    const obj: Record<string, any> = {}
    for (const sf of field.sub_fields || []) {
      if (sf.required) {
        obj[sf.name] = createDefaultValueForField(sf, depth + 1)
      }
    }
    return obj
  }
  if (kind === 'array') return []
  return ''
}

export function itemSchemaToField(
  itemSchema?: ApiItemSchema | null,
  nameHint: string = 'item'
): ApiField | null {
  if (!itemSchema) return null
  const t = itemSchema.type || (itemSchema.fields && itemSchema.fields.length > 0 ? 'json' : 'string')
  return {
    name: nameHint,
    label: itemSchema.struct_name || nameHint,
    type: t,
    required: false,
    default: undefined,
    placeholder: '',
    help_text: '',
    aliases: [],
    format: itemSchema.format,
    enum: itemSchema.enum,
    nullable: itemSchema.nullable,
    constraints: itemSchema.constraints,
    sub_fields: itemSchema.fields,
    additional_properties: itemSchema.additional_properties,
    item_schema: itemSchema.item_schema,
    variants: itemSchema.variants,
    discriminator: itemSchema.discriminator,
  }
}

export function additionalPropsToField(
  ap: boolean | Record<string, any> | undefined,
  keyName: string
): ApiField | undefined {
  if (!ap || typeof ap !== 'object') return undefined
  return {
    name: keyName,
    label: keyName,
    type: String(ap.type || 'string'),
    required: false,
    default: undefined,
    placeholder: '',
    help_text: '',
    aliases: [],
    format: typeof ap.format === 'string' ? ap.format : undefined,
    enum: Array.isArray(ap.enum) ? ap.enum : undefined,
    nullable: Boolean(ap.nullable),
    constraints: ap.constraints,
    sub_fields: Array.isArray(ap.sub_fields) ? ap.sub_fields : undefined,
    item_schema: ap.item_schema,
    additional_properties: ap.additional_properties,
    variants: Array.isArray(ap.variants) ? ap.variants : undefined,
    discriminator: ap.discriminator,
  }
}

export function createDefaultItemForList(
  field?: Partial<ApiField> | null,
  existingItems?: any[],
  depth: number = 0
): any {
  const itemSchema = field?.item_schema
  if (itemSchema) {
    if (Array.isArray(itemSchema.variants) && itemSchema.variants.length > 0) {
      return createDefaultValueForVariant(itemSchema.variants[0], depth + 1)
    }
    const itemField = itemSchemaToField(itemSchema, 'item')
    if (itemField) {
      const kind = inferFieldKind(itemField)
      if (kind === 'object') {
        const obj: Record<string, any> = {}
        const subFields = itemSchema.fields || []
        for (const sf of subFields) {
          if (sf.required || subFields.length <= 4) {
            obj[sf.name] = createDefaultValueForField(sf, depth + 1)
          }
        }
        return obj
      }
      return createDefaultValueForField(itemField, depth + 1)
    }
  }

  // Fallback: infer item shape from existing sibling item when schema is missing
  if (Array.isArray(existingItems) && existingItems.length > 0) {
    const sample = existingItems[0]
    if (sample && typeof sample === 'object' && !Array.isArray(sample)) {
      const obj: Record<string, any> = {}
      for (const [k, v] of Object.entries(sample)) {
        if (typeof v === 'number') obj[k] = 0
        else if (typeof v === 'boolean') obj[k] = false
        else if (Array.isArray(v)) obj[k] = []
        else if (v && typeof v === 'object') obj[k] = {}
        else obj[k] = ''
      }
      return obj
    }
    if (Array.isArray(sample)) return []
    if (typeof sample === 'number') return 0
    if (typeof sample === 'boolean') return false
  }
  return ''
}

export function detectActiveVariantIndex(
  value: any,
  variants: ApiSchemaVariant[],
  discriminator?: ApiSchemaDiscriminator
): number {
  if (!Array.isArray(variants) || variants.length === 0) return 0

  // 1. Discriminator property check (exact match via mapping or title/const enum)
  if (
    discriminator?.property_name &&
    value &&
    typeof value === 'object' &&
    !Array.isArray(value)
  ) {
    const rawDiscVal = value[discriminator.property_name]
    if (rawDiscVal !== undefined && rawDiscVal !== null) {
      const discStr = String(rawDiscVal)
      const mappedTarget = discriminator.mapping?.[discStr]
      if (mappedTarget) {
        const refTail = mappedTarget.split('/').pop()?.toLowerCase()
        const mappedIdx = variants.findIndex(
          (v) => v.title.toLowerCase() === refTail || v.title.toLowerCase() === mappedTarget.toLowerCase()
        )
        if (mappedIdx >= 0) return mappedIdx
      }
      const constIdx = variants.findIndex((v) => {
        const discField = (v.fields || []).find((f) => f.name === discriminator.property_name)
        return (
          discField?.enum?.some((opt) => String(opt) === discStr) ||
          v.title.toLowerCase() === discStr.toLowerCase()
        )
      })
      if (constIdx >= 0) return constIdx
    }
  }

  // 2. Structural & primitive type scoring
  let bestIdx = 0
  let bestScore = -1
  for (let i = 0; i < variants.length; i++) {
    const v = variants[i]
    const vKind = inferFieldKind({
      type: v.type,
      sub_fields: v.fields,
      item_schema: v.item_schema,
      additional_properties: v.additional_properties,
    })
    let score = 0
    if (value === undefined || value === null) {
      score = 0
    } else if (Array.isArray(value)) {
      score = vKind === 'array' ? 10 : -1
    } else if (typeof value === 'object') {
      if (vKind === 'object') {
        score = 5
        const keys = Object.keys(value)
        const fieldNames = new Set((v.fields || []).map((f) => f.name))
        for (const k of keys) {
          if (fieldNames.has(k)) score += 3
        }
        // Bonus if all required fields of this variant are present
        for (const f of v.fields || []) {
          if (f.required && Object.prototype.hasOwnProperty.call(value, f.name)) {
            score += 2
          }
        }
      }
    } else if (typeof value === 'boolean') {
      score = vKind === 'boolean' ? 10 : -1
    } else if (typeof value === 'number') {
      score = vKind === 'integer' || vKind === 'number' ? 10 : -1
    } else if (typeof value === 'string') {
      score = vKind === 'string' ? 10 : -1
    }
    if (Array.isArray(v.enum) && v.enum.some((opt) => opt === value)) {
      score += 5
    }
    if (score > bestScore) {
      bestScore = score
      bestIdx = i
    }
  }
  return bestIdx
}

export function mergeObjectRows(
  declaredFields: ApiField[],
  currentObj: Record<string, any> | null | undefined,
  disabledStash?: Record<string, any>,
  parentPath: PathSegment[] = []
): EffectiveObjectRow[] {
  const obj = currentObj && typeof currentObj === 'object' && !Array.isArray(currentObj) ? currentObj : {}
  const rows: EffectiveObjectRow[] = []
  const seen = new Set<string>()

  for (const field of declaredFields) {
    seen.add(field.name)
    const present = Object.prototype.hasOwnProperty.call(obj, field.name) && obj[field.name] !== undefined
    const stashKey = formatPathKey([...parentPath, field.name])
    rows.push({
      key: field.name,
      field,
      present,
      value: present ? obj[field.name] : disabledStash?.[stashKey],
      isCustom: false,
    })
  }

  // Extra keys currently present in JSON
  for (const key of Object.keys(obj)) {
    if (seen.has(key)) continue
    seen.add(key)
    rows.push({
      key,
      field: undefined,
      present: true,
      value: obj[key],
      isCustom: true,
    })
  }

  // Also show stashed custom keys at this level so users can re-enable them
  if (disabledStash) {
    const prefix = parentPath.length === 0 ? '' : `${formatPathKey(parentPath)}.`
    for (const [stashKey, stashVal] of Object.entries(disabledStash)) {
      if (prefix && !stashKey.startsWith(prefix)) continue
      const tail = prefix ? stashKey.slice(prefix.length) : stashKey
      if (!tail || tail.includes('.') || tail.includes('[')) continue
      if (seen.has(tail)) continue
      seen.add(tail)
      rows.push({
        key: tail,
        field: undefined,
        present: false,
        value: stashVal,
        isCustom: true,
      })
    }
  }

  return rows
}

function validateConstraints(
  val: any,
  kind: SchemaFieldKind,
  constraints: ApiSchemaConstraints | undefined,
  path: PathSegment[],
  issues: SchemaValidationIssue[]
): void {
  if (!constraints || val === null || val === undefined) return
  const pathKey = formatPathKey(path)

  if (kind === 'number' || kind === 'integer') {
    const num = typeof val === 'number' ? val : Number(val)
    if (Number.isFinite(num)) {
      if (typeof constraints.minimum === 'number' && num < constraints.minimum) {
        issues.push({ pathKey, path, message: `不能小于 ${constraints.minimum}` })
      }
      if (typeof constraints.maximum === 'number' && num > constraints.maximum) {
        issues.push({ pathKey, path, message: `不能大于 ${constraints.maximum}` })
      }
      if (typeof constraints.exclusiveMinimum === 'number' && num <= constraints.exclusiveMinimum) {
        issues.push({ pathKey, path, message: `必须大于 ${constraints.exclusiveMinimum}` })
      }
      if (typeof constraints.exclusiveMaximum === 'number' && num >= constraints.exclusiveMaximum) {
        issues.push({ pathKey, path, message: `必须小于 ${constraints.exclusiveMaximum}` })
      }
    }
  }

  if (kind === 'string' && typeof val === 'string') {
    if (typeof constraints.minLength === 'number' && val.length < constraints.minLength) {
      issues.push({ pathKey, path, message: `长度不能少于 ${constraints.minLength}` })
    }
    if (typeof constraints.maxLength === 'number' && val.length > constraints.maxLength) {
      issues.push({ pathKey, path, message: `长度不能超过 ${constraints.maxLength}` })
    }
    if (typeof constraints.pattern === 'string' && constraints.pattern) {
      try {
        const re = new RegExp(constraints.pattern)
        if (!re.test(val)) {
          issues.push({ pathKey, path, message: `不匹配正则: ${constraints.pattern}` })
        }
      } catch {
        // Ignore invalid schema regex
      }
    }
  }

  if (kind === 'array' && Array.isArray(val)) {
    if (typeof constraints.minItems === 'number' && val.length < constraints.minItems) {
      issues.push({ pathKey, path, message: `至少需要 ${constraints.minItems} 项` })
    }
    if (typeof constraints.maxItems === 'number' && val.length > constraints.maxItems) {
      issues.push({ pathKey, path, message: `最多允许 ${constraints.maxItems} 项` })
    }
  }
}

function validateNode(
  val: any,
  field: Partial<ApiField>,
  path: PathSegment[],
  issues: SchemaValidationIssue[],
  depth: number
): void {
  if (depth > 8 || val === undefined) return
  if (val === null) {
    if (field.nullable === false && field.required) {
      issues.push({ pathKey: formatPathKey(path), path, message: '不允许为 null' })
    }
    return
  }

  const kind = inferFieldKind(field, val)
  validateConstraints(val, kind, field.constraints, path, issues)

  if (kind === 'object' && val && typeof val === 'object' && !Array.isArray(val)) {
    let subFields = field.sub_fields || []
    if (Array.isArray(field.variants) && field.variants.length > 0) {
      const idx = detectActiveVariantIndex(val, field.variants, field.discriminator)
      subFields = field.variants[idx]?.fields || subFields
    }
    for (const sf of subFields) {
      const sfPath = [...path, sf.name]
      const hasKey = Object.prototype.hasOwnProperty.call(val, sf.name) && val[sf.name] !== undefined
      if (!hasKey) {
        if (sf.required) {
          issues.push({ pathKey: formatPathKey(sfPath), path: sfPath, message: '必填参数' })
        }
        continue
      }
      validateNode(val[sf.name], sf, sfPath, issues, depth + 1)
    }
  } else if (kind === 'array' && Array.isArray(val) && field.item_schema) {
    const itemField = itemSchemaToField(field.item_schema, 'item')
    if (itemField) {
      val.forEach((item, idx) => {
        validateNode(item, itemField, [...path, idx], issues, depth + 1)
      })
    }
  }
}

export function validateValueAgainstSchema(
  rootValue: any,
  fields: ApiField[],
  opts?: {
    rootType?: 'object' | 'array'
    rootItemSchema?: ApiItemSchema
    rootVariants?: ApiSchemaVariant[]
    rootDiscriminator?: ApiSchemaDiscriminator
  }
): SchemaValidationIssue[] {
  const issues: SchemaValidationIssue[] = []
  const isRootArray = opts?.rootType === 'array' || Array.isArray(rootValue)
  if (isRootArray) {
    if (Array.isArray(rootValue) && opts?.rootItemSchema) {
      const itemField = itemSchemaToField(opts.rootItemSchema, 'item')
      if (itemField) {
        rootValue.forEach((item, idx) => {
          validateNode(item, itemField, [idx], issues, 0)
        })
      }
    }
    return issues
  }

  let effectiveFields = fields || []
  if (Array.isArray(opts?.rootVariants) && opts.rootVariants.length > 0 && rootValue && typeof rootValue === 'object') {
    const idx = detectActiveVariantIndex(rootValue, opts.rootVariants, opts.rootDiscriminator)
    effectiveFields = opts.rootVariants[idx]?.fields || effectiveFields
  }

  const obj = rootValue && typeof rootValue === 'object' && !Array.isArray(rootValue) ? rootValue : {}
  for (const field of effectiveFields) {
    const path: PathSegment[] = [field.name]
    const hasKey = Object.prototype.hasOwnProperty.call(obj, field.name) && obj[field.name] !== undefined
    if (!hasKey) {
      if (field.required) {
        issues.push({ pathKey: formatPathKey(path), path, message: '必填参数' })
      }
      continue
    }
    validateNode(obj[field.name], field, path, issues, 0)
  }
  return issues
}
