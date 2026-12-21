import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertCircle,
  Ban,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Eye,
  EyeOff,
  ListPlus,
  Plus,
  Search,
  Trash2,
  X,
} from 'lucide-react'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import type {
  ApiField,
  ApiItemSchema,
  ApiSchemaDiscriminator,
  ApiSchemaVariant,
} from '@/stores/apiStore'
import {
  additionalPropsToField,
  coerceInputNumber,
  createDefaultItemForList,
  createDefaultValueForField,
  createDefaultValueForVariant,
  deleteKeyAtPath,
  detectActiveVariantIndex,
  duplicateArrayItemAtPath,
  formatPathKey,
  inferFieldKind,
  insertArrayItemAtPath,
  itemSchemaToField,
  mergeObjectRows,
  parseEnumOptionValue,
  type PathSegment,
  removeArrayItemAtPath,
  renameKeyAtPath,
  type SchemaFieldKind,
  type SchemaValidationIssue,
  setValueAtPath,
  validateValueAgainstSchema,
} from '@/lib/schema-form'

export interface SchemaFieldActionContext {
  field?: ApiField
  path: PathSegment[]
  value: any
  onChange: (next: any) => void
}

export interface SchemaTreeFormProps {
  value: any
  fields: ApiField[]
  rootType?: 'object' | 'array'
  rootItemSchema?: ApiItemSchema
  rootAdditionalProperties?: boolean | Record<string, any>
  rootVariants?: ApiSchemaVariant[]
  rootDiscriminator?: ApiSchemaDiscriminator
  /** Changing this key clears stashed disabled values and resets expansion state. */
  resetKey?: string
  onChange: (nextValue: any) => void
  onValidationChange?: (issues: SchemaValidationIssue[]) => void
  renderFieldActions?: (ctx: SchemaFieldActionContext) => React.ReactNode
}

const TREE_GRID_COLS =
  'grid grid-cols-[28px_minmax(0,1fr)] sm:grid-cols-[28px_228px_72px_minmax(0,1fr)_52px] lg:grid-cols-[28px_240px_72px_minmax(220px,1.3fr)_minmax(150px,0.85fr)_52px] items-center gap-x-2 px-2.5'

const CUSTOM_TYPE_OPTIONS: Array<{ value: SchemaFieldKind; label: string }> = [
  { value: 'string', label: 'string' },
  { value: 'integer', label: 'integer' },
  { value: 'number', label: 'number' },
  { value: 'boolean', label: 'boolean' },
  { value: 'object', label: 'object' },
  { value: 'array', label: 'array' },
  { value: 'null', label: 'null' },
]

function defaultForCustomType(t: SchemaFieldKind): any {
  if (t === 'integer' || t === 'number') return 0
  if (t === 'boolean') return false
  if (t === 'object') return {}
  if (t === 'array') return []
  if (t === 'null') return null
  return ''
}

function shortTypeBadge(
  kind: SchemaFieldKind,
  field?: Partial<ApiField> | null
): string {
  if (kind === 'null') return 'null'
  if (kind === 'integer') return 'int'
  if (kind === 'number') return 'num'
  if (kind === 'boolean') return 'bool'
  if (kind === 'array') return 'array'
  if (kind === 'object') {
    if (field?.additional_properties && (!field.sub_fields || field.sub_fields.length === 0)) {
      return 'map'
    }
    return 'object'
  }
  return field?.format ? `str·${field.format}` : 'string'
}

function buildFieldTooltip(field?: ApiField): string | undefined {
  if (!field) return undefined
  const parts: string[] = []
  if (field.help_text) parts.push(field.help_text)
  if (field.format) parts.push(`格式: ${field.format}`)
  const c = field.constraints
  if (c) {
    if (typeof c.minimum === 'number') parts.push(`最小值: ${c.minimum}`)
    if (typeof c.maximum === 'number') parts.push(`最大值: ${c.maximum}`)
    if (typeof c.minLength === 'number') parts.push(`最短长度: ${c.minLength}`)
    if (typeof c.maxLength === 'number') parts.push(`最长长度: ${c.maxLength}`)
    if (typeof c.pattern === 'string') parts.push(`正则: ${c.pattern}`)
    if (typeof c.minItems === 'number') parts.push(`最少项数: ${c.minItems}`)
    if (typeof c.maxItems === 'number') parts.push(`最多项数: ${c.maxItems}`)
  }
  return parts.length > 0 ? parts.join(' | ') : undefined
}

function buildInlineDescription(
  field?: ApiField,
  isCustom?: boolean,
  isArrayItem?: boolean
): string {
  if (isArrayItem) return ''
  if (!field) return isCustom ? '自定义字段' : ''

  const parts: string[] = []
  const label = (field.label || '').trim()
  const help = (field.help_text || '').trim()
  const hasDistinctLabel = Boolean(label && label !== field.name)

  if (hasDistinctLabel && help) {
    parts.push(help.startsWith(label) ? help : `${label} · ${help}`)
  } else if (help) {
    parts.push(help)
  } else if (hasDistinctLabel) {
    parts.push(label)
  }

  const c = field.constraints
  if (c) {
    if (typeof c.minimum === 'number' && typeof c.maximum === 'number') {
      parts.push(`${c.minimum}~${c.maximum}`)
    } else {
      if (typeof c.minimum === 'number') parts.push(`≥ ${c.minimum}`)
      if (typeof c.maximum === 'number') parts.push(`≤ ${c.maximum}`)
    }
    if (typeof c.minLength === 'number' && typeof c.maxLength === 'number') {
      parts.push(c.minLength === c.maxLength ? `${c.minLength} 字符` : `${c.minLength}~${c.maxLength} 字符`)
    } else {
      if (typeof c.minLength === 'number') parts.push(`≥ ${c.minLength} 字符`)
      if (typeof c.maxLength === 'number') parts.push(`≤ ${c.maxLength} 字符`)
    }
    if (typeof c.minItems === 'number' && typeof c.maxItems === 'number') {
      parts.push(`${c.minItems}~${c.maxItems} 项`)
    } else {
      if (typeof c.minItems === 'number') parts.push(`≥ ${c.minItems} 项`)
      if (typeof c.maxItems === 'number') parts.push(`≤ ${c.maxItems} 项`)
    }
  }

  if (parts.length === 0 && isCustom) return '自定义字段'
  return parts.join(' · ')
}

const PasswordInlineInput: React.FC<{
  value: string
  placeholder?: string
  disabled?: boolean
  onChange: (val: string) => void
}> = ({ value, placeholder, disabled, onChange }) => {
  const [visible, setVisible] = useState(false)
  return (
    <div className="relative flex-1 min-w-0">
      <Input
        type={visible ? 'text' : 'password'}
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="h-7 pr-7 text-xs font-mono bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 focus-visible:ring-blue-500"
      />
      <button
        type="button"
        onClick={() => setVisible((v) => !v)}
        className="absolute right-1.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
        title={visible ? '隐藏' : '显示'}
      >
        {visible ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
      </button>
    </div>
  )
}

const InlineCustomKeyEditor: React.FC<{
  initialKey: string
  disabled?: boolean
  onCommit: (nextKey: string) => void
}> = ({ initialKey, disabled, onCommit }) => {
  const [draft, setDraft] = useState(initialKey)
  useEffect(() => {
    setDraft(initialKey)
  }, [initialKey])

  const commit = () => {
    const clean = draft.trim()
    if (!clean) {
      setDraft(initialKey)
      return
    }
    if (clean !== initialKey) {
      onCommit(clean)
    }
  }

  return (
    <input
      type="text"
      value={draft}
      disabled={disabled}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === 'Enter') {
          e.currentTarget.blur()
        } else if (e.key === 'Escape') {
          setDraft(initialKey)
          e.currentTarget.blur()
        }
      }}
      className="h-6 px-1.5 rounded border border-dashed border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:border-blue-500 w-28 sm:w-36 min-w-0"
      placeholder="字段名"
      aria-label="自定义字段名"
    />
  )
}

const AddKeyBar: React.FC<{
  placeholder?: string
  defaultType?: SchemaFieldKind
  compact?: boolean
  onAdd: (key: string, kind: SchemaFieldKind) => void
}> = ({ placeholder = '添加自定义字段名...', defaultType = 'string', compact = false, onAdd }) => {
  const [open, setOpen] = useState(false)
  const [keyInput, setKeyInput] = useState('')
  const [kind, setKind] = useState<SchemaFieldKind>(defaultType)

  const handleSubmit = () => {
    const clean = keyInput.trim()
    if (!clean) return
    onAdd(clean, kind)
    setKeyInput('')
    setOpen(false)
  }

  if (!open) {
    return (
      <button
        type="button"
        onClick={() => setOpen(true)}
        className={`inline-flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-blue-600 dark:text-slate-400 dark:hover:text-blue-400 cursor-pointer transition-colors ${
          compact ? 'px-1.5 py-0.5 rounded hover:bg-slate-100 dark:hover:bg-slate-800' : 'px-2.5 py-1.5'
        }`}
      >
        <Plus className="h-3 w-3" />
        <span>{compact ? '属性' : '添加自定义字段'}</span>
      </button>
    )
  }

  return (
    <div className="flex flex-wrap items-center gap-1.5 px-2.5 py-1.5 bg-slate-50/70 dark:bg-slate-800/40 rounded-md">
      <Input
        value={keyInput}
        onChange={(e) => setKeyInput(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') handleSubmit()
          else if (e.key === 'Escape') setOpen(false)
        }}
        placeholder={placeholder}
        autoFocus
        className="h-7 w-40 text-xs font-mono bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 focus-visible:ring-blue-500"
      />
      <select
        value={kind}
        onChange={(e) => setKind(e.target.value as SchemaFieldKind)}
        className="h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-1.5 text-[11px] font-mono text-slate-700 dark:text-slate-200"
      >
        {CUSTOM_TYPE_OPTIONS.map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
      <Button
        type="button"
        size="sm"
        onClick={handleSubmit}
        disabled={!keyInput.trim()}
        className="h-7 px-2.5 text-[11px] bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
      >
        确定
      </Button>
      <button
        type="button"
        onClick={() => setOpen(false)}
        className="p-1 text-slate-400 hover:text-slate-600 cursor-pointer"
        title="取消"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  )
}

export const SchemaTreeForm: React.FC<SchemaTreeFormProps> = ({
  value,
  fields,
  rootType,
  rootItemSchema,
  rootAdditionalProperties,
  rootVariants,
  rootDiscriminator,
  resetKey,
  onChange,
  onValidationChange,
  renderFieldActions,
}) => {
  const isRootArray = rootType === 'array' || Array.isArray(value)
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const [searchQuery, setSearchQuery] = useState('')
  const [showIssuesOnly, setShowIssuesOnly] = useState(false)
  const [batchModalPath, setBatchModalPath] = useState<PathSegment[] | null>(null)
  const [batchText, setBatchText] = useState('')

  // Stash previous values when unchecking a field or toggling to null so re-enabling restores them
  const disabledStashRef = useRef<Record<string, any>>({})
  const nonNullStashRef = useRef<Record<string, any>>({})
  const prevResetKeyRef = useRef<string | undefined>(resetKey)

  useEffect(() => {
    if (prevResetKeyRef.current !== resetKey) {
      prevResetKeyRef.current = resetKey
      disabledStashRef.current = {}
      nonNullStashRef.current = {}
      setExpanded({})
      setSearchQuery('')
      setShowIssuesOnly(false)
      setBatchModalPath(null)
      setBatchText('')
    }
  }, [resetKey])

  // Active root-level oneOf/anyOf variant
  const activeRootVariantIdx = useMemo(() => {
    if (!rootVariants || rootVariants.length < 2) return 0
    return detectActiveVariantIndex(value, rootVariants, rootDiscriminator)
  }, [value, rootVariants, rootDiscriminator])

  const effectiveRootFields = useMemo(() => {
    if (rootVariants && rootVariants.length > 1) {
      return rootVariants[activeRootVariantIdx]?.fields || fields
    }
    return fields
  }, [rootVariants, activeRootVariantIdx, fields])

  const effectiveRootAdditionalProps = useMemo(() => {
    if (rootVariants && rootVariants.length > 1) {
      return rootVariants[activeRootVariantIdx]?.additional_properties ?? rootAdditionalProperties
    }
    return rootAdditionalProperties
  }, [rootVariants, activeRootVariantIdx, rootAdditionalProperties])

  // Validation
  const issues = useMemo(
    () =>
      validateValueAgainstSchema(value, effectiveRootFields, {
        rootType: isRootArray ? 'array' : 'object',
        rootItemSchema,
        rootVariants,
        rootDiscriminator,
      }),
    [value, effectiveRootFields, isRootArray, rootItemSchema, rootVariants, rootDiscriminator]
  )

  const issuesByPath = useMemo(() => {
    const map = new Map<string, string[]>()
    for (const iss of issues) {
      const list = map.get(iss.pathKey) || []
      list.push(iss.message)
      map.set(iss.pathKey, list)
    }
    return map
  }, [issues])

  useEffect(() => {
    onValidationChange?.(issues)
  }, [issues, onValidationChange])

  const isNodeExpanded = (pathKey: string, depth: number): boolean => {
    if (Object.prototype.hasOwnProperty.call(expanded, pathKey)) {
      return expanded[pathKey]
    }
    // Auto-expand nodes containing validation errors
    if (issues.some((iss) => iss.pathKey === pathKey || iss.pathKey.startsWith(`${pathKey}.`) || iss.pathKey.startsWith(`${pathKey}[`))) {
      return true
    }
    return depth <= 1
  }

  const toggleExpand = (pathKey: string, depth: number) => {
    setExpanded((prev) => ({
      ...prev,
      [pathKey]: !isNodeExpanded(pathKey, depth),
    }))
  }

  const collectExpandablePaths = (
    node: any,
    declaredFields: ApiField[] | undefined,
    path: PathSegment[],
    out: string[],
    depth: number
  ) => {
    if (depth > 6) return
    if (Array.isArray(node)) {
      if (path.length > 0) out.push(formatPathKey(path))
      node.forEach((item, idx) => {
        if (item && typeof item === 'object') {
          collectExpandablePaths(item, undefined, [...path, idx], out, depth + 1)
        }
      })
    } else if (node && typeof node === 'object') {
      if (path.length > 0) out.push(formatPathKey(path))
      for (const [k, v] of Object.entries(node)) {
        if (v && typeof v === 'object') {
          const f = declaredFields?.find((df) => df.name === k)
          collectExpandablePaths(v, f?.sub_fields, [...path, k], out, depth + 1)
        }
      }
    }
  }

  const setAllExpanded = (state: boolean) => {
    const keys: string[] = []
    collectExpandablePaths(value, effectiveRootFields, [], keys, 0)
    // Also include declared complex root fields even if omitted
    for (const f of effectiveRootFields) {
      const k = inferFieldKind(f)
      if (k === 'object' || k === 'array') {
        keys.push(formatPathKey([f.name]))
      }
    }
    const next: Record<string, boolean> = {}
    for (const k of keys) next[k] = state
    setExpanded(next)
  }

  const handleTogglePresent = (
    path: PathSegment[],
    nextPresent: boolean,
    field?: ApiField,
    currentVal?: any
  ) => {
    const pathKey = formatPathKey(path)
    if (!nextPresent) {
      disabledStashRef.current[pathKey] = currentVal
      onChange(deleteKeyAtPath(value, path))
    } else {
      const restored = Object.prototype.hasOwnProperty.call(disabledStashRef.current, pathKey)
        ? disabledStashRef.current[pathKey]
        : createDefaultValueForField(field)
      delete disabledStashRef.current[pathKey]
      onChange(setValueAtPath(value, path, restored))
    }
  }

  const handleToggleNull = (
    path: PathSegment[],
    isCurrentlyNull: boolean,
    field?: ApiField,
    currentVal?: any
  ) => {
    const pathKey = formatPathKey(path)
    if (!isCurrentlyNull) {
      if (currentVal !== undefined) {
        nonNullStashRef.current[pathKey] = currentVal
      }
      onChange(setValueAtPath(value, path, null))
    } else {
      const restored = Object.prototype.hasOwnProperty.call(nonNullStashRef.current, pathKey)
        ? nonNullStashRef.current[pathKey]
        : createDefaultValueForField(field)
      delete nonNullStashRef.current[pathKey]
      onChange(setValueAtPath(value, path, restored))
    }
  }

  const handleAddKeyToObject = (
    parentPath: PathSegment[],
    key: string,
    kind: SchemaFieldKind,
    apSchema?: boolean | Record<string, any>
  ) => {
    const nextVal =
      apSchema && typeof apSchema === 'object' && kind === inferFieldKind({ type: String(apSchema.type || 'string') })
        ? createDefaultValueForField(additionalPropsToField(apSchema, key))
        : defaultForCustomType(kind)
    const parentKey = formatPathKey(parentPath)
    if (parentPath.length > 0) {
      setExpanded((prev) => ({ ...prev, [parentKey]: true }))
    }
    onChange(setValueAtPath(value, [...parentPath, key], nextVal))
  }

  const handleApplyBatch = () => {
    if (!batchModalPath) return
    const items = batchText
      .split(/[,，\n]/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (items.length > 0) {
      let next = value
      for (const item of items) {
        next = insertArrayItemAtPath(next, batchModalPath, item)
      }
      const pk = formatPathKey(batchModalPath)
      if (batchModalPath.length > 0) {
        setExpanded((prev) => ({ ...prev, [pk]: true }))
      }
      onChange(next)
    }
    setBatchText('')
    setBatchModalPath(null)
  }

  const renderPrimitiveEditor = (
    kind: SchemaFieldKind,
    curVal: any,
    path: PathSegment[],
    field?: ApiField,
    disabled?: boolean
  ) => {
    // 1. Enum dropdown (strictly preserves number / boolean / null / string types!)
    if (Array.isArray(field?.enum) && field.enum.length > 0) {
      const strVal = curVal === null ? 'null' : curVal === undefined ? '' : String(curVal)
      const inEnum = field.enum.some((opt) => (opt === null ? 'null' : String(opt)) === strVal)
      return (
        <select
          value={strVal}
          disabled={disabled}
          onChange={(e) => {
            const nextTyped = parseEnumOptionValue(e.target.value, field.enum!)
            onChange(setValueAtPath(value, path, nextTyped))
          }}
          className="h-7 flex-1 min-w-0 max-w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
        >
          {!inEnum && curVal !== undefined && (
            <option value={strVal}>{strVal} (自定义)</option>
          )}
          {field.enum.map((opt) => {
            const optKey = opt === null ? 'null' : String(opt)
            return (
              <option key={optKey} value={optKey}>
                {opt === null ? 'null' : String(opt)}
                {typeof opt !== 'string' ? ` (${typeof opt})` : ''}
              </option>
            )
          })}
        </select>
      )
    }

    // 2. Boolean segmented toggle
    if (kind === 'boolean') {
      return (
        <div className="inline-flex items-center rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 p-0.5 shrink-0">
          {[true, false].map((boolOpt) => {
            const active = curVal === boolOpt
            return (
              <button
                key={String(boolOpt)}
                type="button"
                disabled={disabled}
                onClick={() => onChange(setValueAtPath(value, path, boolOpt))}
                className={`px-2.5 py-0.5 text-[11px] font-mono rounded transition-colors cursor-pointer disabled:opacity-50 ${
                  active
                    ? 'bg-blue-600 text-white font-semibold shadow-2xs'
                    : 'text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-700'
                }`}
              >
                {String(boolOpt)}
              </button>
            )
          })}
        </div>
      )
    }

    // 3. Number / Integer input (lossless for 64-bit safe-integer overflow)
    if (kind === 'number' || kind === 'integer') {
      return (
        <Input
          type="number"
          step={kind === 'integer' ? '1' : 'any'}
          disabled={disabled}
          value={curVal === undefined || curVal === null ? '' : String(curVal)}
          onChange={(e) => {
            const nextNum = coerceInputNumber(e.target.value, kind === 'integer')
            // Keep key with "" or 0 instead of silently deleting when cleared
            onChange(setValueAtPath(value, path, nextNum === undefined ? '' : nextNum))
          }}
          placeholder={field?.placeholder || (kind === 'integer' ? '整数' : '数值')}
          className="h-7 flex-1 min-w-0 text-xs font-mono bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 focus-visible:ring-blue-500"
        />
      )
    }

    // 4. Null literal display
    if (kind === 'null') {
      return (
        <span className="inline-flex items-center h-7 px-2 rounded-md border border-slate-200 dark:border-slate-700 bg-slate-100/80 dark:bg-slate-800/80 text-[11px] font-mono text-slate-500 dark:text-slate-400 italic">
          null
        </span>
      )
    }

    // 5. String formats & multiline
    const strVal = curVal === undefined || curVal === null ? '' : String(curVal)
    const fmt = (field?.format || '').toLowerCase()
    if (fmt === 'password') {
      return (
        <PasswordInlineInput
          value={strVal}
          disabled={disabled}
          placeholder={field?.placeholder || '请输入敏感值'}
          onChange={(next) => onChange(setValueAtPath(value, path, next))}
        />
      )
    }
    if (fmt === 'date') {
      return (
        <Input
          type="date"
          disabled={disabled}
          value={strVal}
          onChange={(e) => onChange(setValueAtPath(value, path, e.target.value))}
          className="h-7 flex-1 min-w-0 text-xs font-mono bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 focus-visible:ring-blue-500"
        />
      )
    }
    if (fmt === 'date-time') {
      return (
        <div className="flex items-center gap-1 flex-1 min-w-0">
          <Input
            type="text"
            disabled={disabled}
            value={strVal}
            placeholder={field?.placeholder || 'YYYY-MM-DDTHH:mm:ssZ'}
            onChange={(e) => onChange(setValueAtPath(value, path, e.target.value))}
            className="h-7 flex-1 min-w-0 text-xs font-mono bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 focus-visible:ring-blue-500"
          />
          <button
            type="button"
            disabled={disabled}
            onClick={() => onChange(setValueAtPath(value, path, new Date().toISOString()))}
            className="h-7 px-2 rounded-md border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 hover:bg-slate-100 dark:hover:bg-slate-700 text-[10px] font-medium text-slate-600 dark:text-slate-300 inline-flex items-center gap-1 shrink-0 cursor-pointer disabled:opacity-50"
            title="填入当前 UTC ISO 时间戳"
          >
            <Clock className="h-3 w-3" />
            此刻
          </button>
        </div>
      )
    }

    const isMultiline =
      strVal.includes('\n') ||
      (typeof field?.constraints?.maxLength === 'number' && field.constraints.maxLength > 200)
    if (isMultiline) {
      return (
        <textarea
          rows={2}
          disabled={disabled}
          value={strVal}
          placeholder={field?.placeholder || `请输入 ${field?.label || ''}`}
          onChange={(e) => onChange(setValueAtPath(value, path, e.target.value))}
          className="flex-1 min-w-0 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 text-xs font-mono text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
        />
      )
    }

    return (
      <Input
        type="text"
        disabled={disabled}
        value={strVal}
        placeholder={field?.placeholder || (field?.name ? `请输入 ${field.name}` : '请输入值')}
        onChange={(e) => onChange(setValueAtPath(value, path, e.target.value))}
        className="h-7 flex-1 min-w-0 text-xs font-mono bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 focus-visible:ring-blue-500"
      />
    )
  }

  const matchesFilter = (key: string, field?: ApiField, pathKey?: string): boolean => {
    if (showIssuesOnly && pathKey) {
      const hasIssue =
        issuesByPath.has(pathKey) ||
        issues.some(
          (i) => i.pathKey.startsWith(`${pathKey}.`) || i.pathKey.startsWith(`${pathKey}[`)
        )
      if (!hasIssue) return false
    }
    const q = searchQuery.trim().toLowerCase()
    if (!q) return true
    if (key.toLowerCase().includes(q)) return true
    if (field?.label?.toLowerCase().includes(q)) return true
    if (field?.help_text?.toLowerCase().includes(q)) return true
    return false
  }

  const renderObjectChildren = (
    objVal: any,
    declaredFields: ApiField[],
    parentPath: PathSegment[],
    depth: number,
    apSchema?: boolean | Record<string, any>
  ) => {
    const rows = mergeObjectRows(declaredFields, objVal, disabledStashRef.current, parentPath)
    const visibleRows =
      depth === 0 ? rows.filter((r) => matchesFilter(r.key, r.field, formatPathKey([...parentPath, r.key]))) : rows
    const allowAdd = true

    return (
      <div className="divide-y divide-slate-100 dark:divide-slate-800/80">
        {visibleRows.map((row) => {
          const rowPath: PathSegment[] = [...parentPath, row.key]
          const apField =
            !row.field && apSchema && typeof apSchema === 'object'
              ? additionalPropsToField(apSchema, row.key)
              : undefined
          const effectiveField = row.field || apField
          return renderNodeRow({
            keyLabel: row.key,
            field: effectiveField,
            nodeValue: row.value,
            path: rowPath,
            depth,
            present: row.present,
            isCustom: row.isCustom,
            isArrayItem: false,
            parentPath,
            parentApSchema: apSchema,
          })
        })}

        {visibleRows.length === 0 && (
          <div
            className="py-2 pr-3 text-[11px] text-slate-400 dark:text-slate-500"
            style={{ paddingLeft: `${46 + Math.min(depth, 6) * 16}px` }}
          >
            {rows.length > 0 ? '没有匹配的字段' : '空对象 { }'}
          </div>
        )}

        {allowAdd && (
          <div
            className="py-0.5 pr-3"
            style={{ paddingLeft: `${depth > 0 ? 46 + Math.min(depth, 6) * 16 : 10}px` }}
          >
            <AddKeyBar
              compact={depth > 0}
              defaultType={
                apSchema && typeof apSchema === 'object'
                  ? inferFieldKind({ type: String(apSchema.type || 'string') })
                  : 'string'
              }
              placeholder={apSchema ? '新增 Map 键名...' : '添加自定义字段名...'}
              onAdd={(newKey, kind) => handleAddKeyToObject(parentPath, newKey, kind, apSchema)}
            />
          </div>
        )}
      </div>
    )
  }

  const renderArrayChildren = (
    arrVal: any[],
    field: ApiField | undefined,
    parentPath: PathSegment[],
    depth: number
  ) => {
    const itemFieldBase = itemSchemaToField(field?.item_schema, 'item')
    const itemKindFallback = itemFieldBase ? inferFieldKind(itemFieldBase) : undefined
    const isPrimitiveList =
      arrVal.length > 0
        ? arrVal.every((it) => it === null || typeof it !== 'object')
        : Boolean(
            itemKindFallback && itemKindFallback !== 'object' && itemKindFallback !== 'array'
          )

    return (
      <div className="divide-y divide-slate-100 dark:divide-slate-800/80">
        {arrVal.map((item, idx) => {
          const itemPath: PathSegment[] = [...parentPath, idx]
          return renderNodeRow({
            keyLabel: `#${idx + 1}`,
            field: itemFieldBase || undefined,
            nodeValue: item,
            path: itemPath,
            depth,
            present: true,
            isCustom: false,
            isArrayItem: true,
            arrayIndex: idx,
            parentPath,
          })
        })}

        {arrVal.length === 0 && (
          <div
            className="py-2 pr-3 text-[11px] text-slate-400 dark:text-slate-500"
            style={{ paddingLeft: `${46 + Math.min(depth, 6) * 16}px` }}
          >
            空数组 [ ]
          </div>
        )}

        <div
          className="flex flex-wrap items-center gap-2 py-1.5 pr-2.5 bg-slate-50/40 dark:bg-slate-800/20"
          style={{ paddingLeft: `${depth > 0 ? 46 + Math.min(depth, 6) * 16 : 10}px` }}
        >
          <button
            type="button"
            onClick={() => {
              const newItem = createDefaultItemForList(field, arrVal, depth)
              const pk = formatPathKey(parentPath)
              if (parentPath.length > 0) {
                setExpanded((prev) => ({ ...prev, [pk]: true }))
              }
              onChange(insertArrayItemAtPath(value, parentPath, newItem))
            }}
            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            添加项
          </button>

          {isPrimitiveList && (
            <button
              type="button"
              onClick={() => {
                setBatchModalPath(parentPath)
                setBatchText('')
              }}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] font-medium text-slate-500 dark:text-slate-400 hover:text-slate-800 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
              title="按逗号或换行批量粘贴多项"
            >
              <ListPlus className="h-3 w-3" />
              批量添加
            </button>
          )}
        </div>
      </div>
    )
  }

  const renderNodeRow = (opts: {
    keyLabel: string
    field?: ApiField
    nodeValue: any
    path: PathSegment[]
    depth: number
    present: boolean
    isCustom: boolean
    isArrayItem: boolean
    arrayIndex?: number
    parentPath: PathSegment[]
    parentApSchema?: boolean | Record<string, any>
  }): React.ReactNode => {
    const {
      keyLabel,
      field,
      nodeValue,
      path,
      depth,
      present,
      isCustom,
      isArrayItem,
      arrayIndex,
      parentPath,
    } = opts
    const pathKey = formatPathKey(path)
    const rowIssues = issuesByPath.get(pathKey) || []

    // Resolve oneOf/anyOf variants if declared
    const hasVariants = Boolean(field?.variants && field.variants.length > 1)
    const activeVariantIdx = hasVariants
      ? detectActiveVariantIndex(nodeValue, field!.variants!, field?.discriminator)
      : 0
    const activeVariant = hasVariants ? field!.variants![activeVariantIdx] : undefined

    const effectiveField: ApiField | undefined = activeVariant
      ? {
          ...(field as ApiField),
          type: activeVariant.type,
          format: activeVariant.format ?? field?.format,
          enum: activeVariant.enum ?? field?.enum,
          constraints: activeVariant.constraints ?? field?.constraints,
          sub_fields: activeVariant.fields,
          item_schema: activeVariant.item_schema,
          additional_properties: activeVariant.additional_properties,
        }
      : field

    const isNullVal = present && nodeValue === null
    const kind: SchemaFieldKind = isNullVal
      ? 'null'
      : inferFieldKind(effectiveField, nodeValue)
    const isExpandable = kind === 'object' || kind === 'array'
    const expandedNow = isExpandable && present && isNodeExpanded(pathKey, depth)
    const tooltip = buildFieldTooltip(field)
    const inlineDesc = buildInlineDescription(field, isCustom, isArrayItem)
    const canToggleNull =
      Boolean(effectiveField?.nullable) || isNullVal || isCustom

    const objValue = nodeValue && typeof nodeValue === 'object' && !Array.isArray(nodeValue) ? nodeValue : {}
    const arrValue = Array.isArray(nodeValue) ? nodeValue : []
    const childCount =
      kind === 'object' ? Object.keys(objValue).length : kind === 'array' ? arrValue.length : 0

    const fieldActions = renderFieldActions?.({
      field: effectiveField,
      path,
      value: nodeValue,
      onChange: (next) => onChange(setValueAtPath(value, path, next)),
    })

    const guideX = 54 + Math.min(depth, 6) * 16

    return (
      <div
        key={pathKey}
        className={`${!present ? 'bg-slate-50/40 dark:bg-slate-900/40' : ''}`}
      >
        <div
          className={`${TREE_GRID_COLS} py-1.5 text-xs transition-colors hover:bg-slate-50/80 dark:hover:bg-slate-800/40 ${
            rowIssues.length > 0 ? 'bg-rose-50/40 dark:bg-rose-950/15' : ''
          }`}
        >
          {/* Col 1: Fixed-left Checkbox */}
          <div className="flex items-center justify-center">
            {!isArrayItem ? (
              <input
                type="checkbox"
                checked={present}
                onChange={(e) => handleTogglePresent(path, e.target.checked, field, nodeValue)}
                className="rounded border-slate-300 dark:border-slate-600 text-blue-600 focus:ring-blue-500 cursor-pointer shrink-0"
                title={present ? '取消勾选将不在请求中发送此字段（保留已填值）' : '勾选以包含此字段'}
              />
            ) : (
              <span className="w-3.5" />
            )}
          </div>

          {/* Col 2: Parameter Name (indented strictly INSIDE this column) */}
          <div
            className="flex items-center gap-1 min-w-0"
            style={{ paddingLeft: `${Math.min(depth, 6) * 16}px` }}
          >
            {isExpandable ? (
              <button
                type="button"
                disabled={!present}
                onClick={() => toggleExpand(pathKey, depth)}
                className="p-0.5 rounded hover:bg-slate-200/70 dark:hover:bg-slate-700 text-slate-500 cursor-pointer disabled:opacity-30 shrink-0"
                title={expandedNow ? '折叠' : '展开'}
              >
                {expandedNow ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
              </button>
            ) : (
              <span className="w-4 shrink-0" />
            )}

            <div className={`flex items-center gap-1 min-w-0 flex-1 ${!present ? 'opacity-55' : ''}`}>
              {isCustom && !isArrayItem ? (
                <InlineCustomKeyEditor
                  initialKey={keyLabel}
                  disabled={!present}
                  onCommit={(nextKey) => {
                    onChange(renameKeyAtPath(value, parentPath, keyLabel, nextKey))
                  }}
                />
              ) : (
                <span
                  title={tooltip}
                  className={`font-mono font-medium truncate ${
                    isArrayItem
                      ? 'text-[11px] text-slate-500 dark:text-slate-400'
                      : field?.deprecated
                      ? 'line-through text-slate-400 dark:text-slate-500'
                      : 'text-slate-800 dark:text-slate-200'
                  }`}
                >
                  {keyLabel}
                </span>
              )}

              {field?.required && (
                <span className="text-rose-500 font-bold shrink-0" title="必填字段">
                  *
                </span>
              )}

              {field?.label && field.label !== keyLabel && !isArrayItem && (
                <span
                  title={tooltip}
                  className="text-[11px] text-slate-400 dark:text-slate-500 truncate hidden sm:inline lg:hidden"
                >
                  {field.label}
                </span>
              )}
            </div>
          </div>

          {/* Col 3: Fixed-width Type badge */}
          <div className="hidden sm:flex items-center min-w-0">
            <span
              className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 border border-slate-200/70 dark:border-slate-700/70 truncate max-w-full"
              title={tooltip}
            >
              {shortTypeBadge(kind, effectiveField)}
            </span>
          </div>

          {/* Col 4: Value editor / container summary */}
          <div className={`col-span-2 sm:col-span-1 flex flex-wrap items-center gap-1.5 min-w-0 mt-1 sm:mt-0 ${!present ? 'opacity-50' : ''}`}>
            <span
              className="sm:hidden font-mono text-[10px] px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 border border-slate-200/70 dark:border-slate-700/70 shrink-0"
              title={tooltip}
            >
              {shortTypeBadge(kind, effectiveField)}
            </span>
            {hasVariants && present && (
              <select
                value={activeVariantIdx}
                onChange={(e) => {
                  const nextIdx = Number(e.target.value)
                  const nextVariant = field!.variants![nextIdx]
                  if (nextVariant) {
                    const nextVal = createDefaultValueForVariant(nextVariant, depth + 1)
                    setExpanded((prev) => ({ ...prev, [pathKey]: true }))
                    onChange(setValueAtPath(value, path, nextVal))
                  }
                }}
                className="h-7 rounded-md border border-blue-200 dark:border-blue-800 bg-blue-50/50 dark:bg-blue-950/30 px-1.5 text-[11px] font-mono text-blue-700 dark:text-blue-300 shrink-0 cursor-pointer"
                title="切换 oneOf / anyOf 结构分支"
              >
                {field!.variants!.map((v, i) => (
                  <option key={`${v.title}-${i}`} value={i}>
                    {v.title}
                  </option>
                ))}
              </select>
            )}

            {isExpandable ? (
              <div className="flex items-center gap-2 min-w-0 flex-1">
                <button
                  type="button"
                  disabled={!present}
                  onClick={() => toggleExpand(pathKey, depth)}
                  className="text-[11px] font-mono text-slate-500 dark:text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer disabled:opacity-50"
                >
                  {kind === 'object' ? `{ ${childCount} 个字段 }` : `[ ${childCount} 项 ]`}
                </button>
                {present && kind === 'array' && (
                  <button
                    type="button"
                    onClick={() => {
                      const newItem = createDefaultItemForList(effectiveField, arrValue, depth)
                      setExpanded((prev) => ({ ...prev, [pathKey]: true }))
                      onChange(insertArrayItemAtPath(value, path, newItem))
                    }}
                    className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-medium text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer"
                  >
                    <Plus className="h-2.5 w-2.5" />
                    添加项
                  </button>
                )}
                {fieldActions}
              </div>
            ) : (
              renderPrimitiveEditor(kind, nodeValue, path, effectiveField, !present)
            )}
          </div>

          {/* Col 5: Description (desktop wide screens) */}
          <div
            className={`hidden lg:flex items-center min-w-0 text-[11px] text-slate-500 dark:text-slate-400 ${!present ? 'opacity-50' : ''}`}
            title={tooltip || inlineDesc || undefined}
          >
            {inlineDesc ? <span className="truncate">{inlineDesc}</span> : null}
          </div>

          {/* Col 6: Fixed-width Actions */}
          <div className="hidden sm:flex items-center justify-end gap-0.5">
            {present && canToggleNull && (
              <button
                type="button"
                onClick={() => handleToggleNull(path, isNullVal, effectiveField, nodeValue)}
                className={`p-1 rounded transition-colors cursor-pointer ${
                  isNullVal
                    ? 'bg-slate-200 dark:bg-slate-700 text-slate-800 dark:text-slate-100'
                    : 'text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800'
                }`}
                title={isNullVal ? '恢复非空值' : '显式设为 null'}
              >
                <Ban className="h-3 w-3" />
              </button>
            )}

            {isArrayItem && typeof arrayIndex === 'number' && (
              <>
                <button
                  type="button"
                  onClick={() => onChange(duplicateArrayItemAtPath(value, parentPath, arrayIndex))}
                  className="p-1 rounded text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
                  title="复制此项"
                >
                  <Copy className="h-3 w-3" />
                </button>
                <button
                  type="button"
                  onClick={() => onChange(removeArrayItemAtPath(value, parentPath, arrayIndex))}
                  className="p-1 rounded text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
                  title="删除此项"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              </>
            )}

            {!isArrayItem && isCustom && (
              <button
                type="button"
                onClick={() => {
                  delete disabledStashRef.current[pathKey]
                  onChange(deleteKeyAtPath(value, path))
                }}
                className="p-1 rounded text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
                title="删除自定义字段"
              >
                <Trash2 className="h-3 w-3" />
              </button>
            )}
          </div>
        </div>

        {/* Inline validation messages aligned under Value column */}
        {rowIssues.length > 0 && (
          <div className={`${TREE_GRID_COLS} pb-1.5`}>
            <div className="col-span-2 sm:col-start-4 sm:col-span-2 lg:col-start-4 lg:col-span-3 text-[11px] text-rose-600 dark:text-rose-400 flex items-center gap-1">
              <AlertCircle className="h-3 w-3 shrink-0" />
              <span>{rowIssues.join('；')}</span>
            </div>
          </div>
        )}

        {/* Expanded nested children with subtle left guide line inside Name column */}
        {expandedNow && kind === 'object' && (
          <div
            className="border-t border-slate-100 dark:border-slate-800/80"
            style={{
              backgroundImage: `linear-gradient(to right, transparent ${guideX}px, rgba(148,163,184,0.22) ${guideX}px, rgba(148,163,184,0.22) ${guideX + 1}px, transparent ${guideX + 1}px)`,
            }}
          >
            {renderObjectChildren(
              objValue,
              effectiveField?.sub_fields || [],
              path,
              depth + 1,
              effectiveField?.additional_properties
            )}
          </div>
        )}

        {expandedNow && kind === 'array' && (
          <div
            className="border-t border-slate-100 dark:border-slate-800/80"
            style={{
              backgroundImage: `linear-gradient(to right, transparent ${guideX}px, rgba(148,163,184,0.22) ${guideX}px, rgba(148,163,184,0.22) ${guideX + 1}px, transparent ${guideX + 1}px)`,
            }}
          >
            {renderArrayChildren(arrValue, effectiveField, path, depth + 1)}
          </div>
        )}
      </div>
    )
  }

  const rootRowCount = isRootArray
    ? Array.isArray(value)
      ? value.length
      : 0
    : mergeObjectRows(effectiveRootFields, value, disabledStashRef.current, []).length

  return (
    <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 overflow-hidden">
      {/* Compact toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 bg-slate-50/80 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-[11px]">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <span className="font-mono text-slate-500 dark:text-slate-400">
            {isRootArray ? `顶层数组 [${rootRowCount}]` : `${rootRowCount} 个字段`}
          </span>

          {rootVariants && rootVariants.length > 1 && (
            <label className="inline-flex items-center gap-1 text-slate-500 dark:text-slate-400">
              <span>结构分支:</span>
              <select
                value={activeRootVariantIdx}
                onChange={(e) => {
                  const nextIdx = Number(e.target.value)
                  const nextVar = rootVariants[nextIdx]
                  if (nextVar) {
                    onChange(createDefaultValueForVariant(nextVar, 0))
                  }
                }}
                className="h-6 rounded border border-blue-200 dark:border-blue-800 bg-blue-50/60 dark:bg-blue-950/40 px-1.5 text-[11px] font-mono text-blue-700 dark:text-blue-300 cursor-pointer"
              >
                {rootVariants.map((v, i) => (
                  <option key={`${v.title}-${i}`} value={i}>
                    {v.title}
                  </option>
                ))}
              </select>
            </label>
          )}

          {issues.length > 0 && (
            <button
              type="button"
              onClick={() => setShowIssuesOnly((v) => !v)}
              className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium cursor-pointer transition-colors ${
                showIssuesOnly
                  ? 'bg-rose-600 text-white'
                  : 'bg-rose-50 dark:bg-rose-950/40 text-rose-600 dark:text-rose-400 border border-rose-200 dark:border-rose-800/60'
              }`}
              title="点击仅筛选存在校验提示的字段"
            >
              <AlertCircle className="h-3 w-3" />
              <span>{issues.length} 项校验提示</span>
            </button>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          {!isRootArray && rootRowCount > 8 && (
            <div className="relative">
              <Search className="h-3 w-3 text-slate-400 absolute left-2 top-1/2 -translate-y-1/2" />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="筛选字段..."
                className="h-6 w-32 sm:w-40 pl-6 pr-2 rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-[11px] focus:outline-none focus:border-blue-500"
              />
            </div>
          )}
          <button
            type="button"
            onClick={() => setAllExpanded(true)}
            className="px-1.5 py-0.5 rounded text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer"
          >
            展开
          </button>
          <button
            type="button"
            onClick={() => setAllExpanded(false)}
            className="px-1.5 py-0.5 rounded text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer"
          >
            折叠
          </button>
        </div>
      </div>

      {/* Quiet fixed-column table header */}
      <div
        className={`hidden sm:grid ${TREE_GRID_COLS} py-1.5 bg-slate-50/50 dark:bg-slate-900/80 border-b border-slate-200/80 dark:border-slate-800 text-[10px] font-semibold tracking-wider text-slate-400 dark:text-slate-500`}
      >
        <span className="text-center">启用</span>
        <span>参数名</span>
        <span>类型</span>
        <span>参数值</span>
        <span className="hidden lg:inline">说明</span>
        <span className="text-right">操作</span>
      </div>

      {/* Tree table body */}
      {isRootArray
        ? renderArrayChildren(
            Array.isArray(value) ? value : [],
            rootItemSchema
              ? {
                  name: 'root',
                  label: 'root',
                  type: 'list',
                  required: false,
                  default: undefined,
                  placeholder: '',
                  help_text: '',
                  aliases: [],
                  item_schema: rootItemSchema,
                }
              : undefined,
            [],
            0
          )
        : renderObjectChildren(
            value && typeof value === 'object' && !Array.isArray(value) ? value : {},
            effectiveRootFields,
            [],
            0,
            effectiveRootAdditionalProps
          )}

      {/* Batch paste modal for primitive lists */}
      {batchModalPath && (
        <div className="border-t border-slate-200 dark:border-slate-800 bg-slate-50 dark:bg-slate-850 p-3 space-y-2">
          <div className="flex items-center justify-between text-xs">
            <span className="font-semibold text-slate-700 dark:text-slate-200">
              批量添加项到 <code className="font-mono text-blue-600 dark:text-blue-400">{formatPathKey(batchModalPath)}</code>
            </span>
            <button
              type="button"
              onClick={() => setBatchModalPath(null)}
              className="text-slate-400 hover:text-slate-600 cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          <textarea
            rows={3}
            value={batchText}
            onChange={(e) => setBatchText(e.target.value)}
            placeholder="使用逗号或换行分隔多个值，例如:&#10;tag_a&#10;tag_b, tag_c"
            className="w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-2 text-xs font-mono focus:outline-none focus:ring-1 focus:ring-blue-500"
          />
          <div className="flex justify-end gap-2">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => setBatchModalPath(null)}
              className="h-7 text-xs cursor-pointer"
            >
              取消
            </Button>
            <Button
              type="button"
              size="sm"
              onClick={handleApplyBatch}
              disabled={!batchText.trim()}
              className="h-7 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer"
            >
              加入数组
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}
