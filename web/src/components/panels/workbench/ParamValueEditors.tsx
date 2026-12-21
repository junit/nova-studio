import React, { useMemo, useState } from 'react'
import {
  ChevronDown,
  ChevronRight,
  Clock,
  Eye,
  EyeOff,
  Plus,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SchemaTreeForm } from '@/components/panels/SchemaTreeForm'
import type { ApiField } from '@/stores/apiStore'
import type { OpenApiKvRow } from '@/lib/workbench-protocol'
import {
  inferParamFieldKind,
  parseQueryArrayItems,
  serializeQueryArrayItems,
  tryParseJsonParam,
  type ParamFieldKind,
} from '@/lib/param-value-helpers'

export {
  inferParamFieldKind,
  parseQueryArrayItems,
  serializeQueryArrayItems,
  tryParseJsonParam,
  type ParamFieldKind,
}

function isVariablePlaceholder(val: string): boolean {
  return /^\s*\{\{\s*[A-Za-z_][A-Za-z0-9_.-]*\s*\}\}\s*$/.test(val)
}

function buildNumberPlaceholder(field?: ApiField, key?: string): string {
  const c = field?.constraints
  if (c && typeof c.minimum === 'number' && typeof c.maximum === 'number') {
    return `${c.minimum} ~ ${c.maximum}`
  }
  if (c && typeof c.minimum === 'number') return `≥ ${c.minimum}`
  if (c && typeof c.maximum === 'number') return `≤ ${c.maximum}`
  return `输入数值 ${key || ''}`.trim()
}

interface PrimitiveArrayEditorProps {
  row: OpenApiKvRow
  field?: ApiField
  onChange: (nextValue: string) => void
}

const PrimitiveArrayEditor: React.FC<PrimitiveArrayEditorProps> = ({
  row,
  field,
  onChange,
}) => {
  const [draftItem, setDraftItem] = useState('')
  const style = row.style || field?.style
  const explode = typeof row.explode === 'boolean' ? row.explode : field?.explode
  const items = useMemo(
    () => parseQueryArrayItems(row.value, style, explode),
    [row.value, style, explode]
  )
  const enumCandidates = useMemo(() => {
    const raw =
      (Array.isArray(field?.item_schema?.enum) && field!.item_schema!.enum!) ||
      (Array.isArray(row.enumValues) && row.enumValues) ||
      []
    return raw.map((v) => String(v))
  }, [field?.item_schema?.enum, row.enumValues])

  const commitItems = (next: string[]) => {
    onChange(serializeQueryArrayItems(next, style, explode))
  }

  const addItem = (rawVal: string) => {
    const clean = rawVal.trim()
    if (!clean) return
    commitItems([...items, clean])
    setDraftItem('')
  }

  return (
    <div className="flex flex-wrap items-center gap-1 min-h-7 px-1.5 py-1 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900">
      {items.map((item, idx) => (
        <span
          key={`${item}-${idx}`}
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-300 border border-blue-200/80 dark:border-blue-800/80 font-mono text-[11px] max-w-full"
        >
          <span className="truncate max-w-[140px]">{item}</span>
          <button
            type="button"
            onClick={() => commitItems(items.filter((_, i) => i !== idx))}
            className="text-blue-400 hover:text-rose-500 cursor-pointer shrink-0"
            title="移除该项"
          >
            <X className="h-2.5 w-2.5" />
          </button>
        </span>
      ))}

      {enumCandidates.length > 0 ? (
        <select
          value=""
          onChange={(e) => {
            if (e.target.value) addItem(e.target.value)
          }}
          className="h-5 rounded bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 px-1 text-[10px] font-mono text-slate-600 dark:text-slate-300 cursor-pointer"
        >
          <option value="">+ 选择添加</option>
          {enumCandidates.map((opt) => (
            <option key={opt} value={opt}>
              {opt}
            </option>
          ))}
        </select>
      ) : (
        <div className="inline-flex items-center gap-0.5 flex-1 min-w-[96px]">
          <input
            type="text"
            value={draftItem}
            onChange={(e) => setDraftItem(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ',') {
                e.preventDefault()
                addItem(draftItem)
              } else if (e.key === 'Backspace' && !draftItem && items.length > 0) {
                commitItems(items.slice(0, -1))
              }
            }}
            onBlur={() => {
              if (draftItem.trim()) addItem(draftItem)
            }}
            placeholder={items.length === 0 ? '输入后回车添加...' : '继续添加...'}
            className="h-5 flex-1 min-w-[70px] bg-transparent text-xs font-mono text-slate-800 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none"
          />
          {draftItem.trim() && (
            <button
              type="button"
              onMouseDown={(e) => {
                e.preventDefault()
                addItem(draftItem)
              }}
              className="p-0.5 rounded text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/50 cursor-pointer"
              title="添加"
            >
              <Plus className="h-3 w-3" />
            </button>
          )}
        </div>
      )}
    </div>
  )
}

interface PasswordParamInputProps {
  value: string
  placeholder?: string
  onChange: (val: string) => void
  className?: string
}

const PasswordParamInput: React.FC<PasswordParamInputProps> = ({
  value,
  placeholder,
  onChange,
  className = '',
}) => {
  const [visible, setVisible] = useState(false)
  return (
    <div className="relative flex-1 min-w-0">
      <Input
        type={visible ? 'text' : 'password'}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className={`h-7 pr-7 text-xs font-mono bg-white dark:bg-slate-900 ${className}`}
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

export interface ParamValueControlProps {
  row: OpenApiKvRow
  field?: ApiField
  placeholder?: string
  isJsonExpanded?: boolean
  onToggleJsonExpand?: () => void
  onChange: (nextValue: string) => void
}

export const ParamValueControl: React.FC<ParamValueControlProps> = ({
  row,
  field,
  placeholder,
  isJsonExpanded,
  onToggleJsonExpand,
  onChange,
}) => {
  const kind = inferParamFieldKind(row, field)

  if (kind === 'json_object' || kind === 'json_array') {
    const fallback = kind === 'json_array' ? 'array' : 'object'
    const parsed = tryParseJsonParam(row.value, fallback)
    return (
      <button
        type="button"
        onClick={onToggleJsonExpand}
        className={`w-full h-7 px-2 rounded-md border flex items-center justify-between gap-2 text-xs font-mono cursor-pointer transition-colors ${
          !parsed.valid
            ? 'bg-rose-50/70 dark:bg-rose-950/30 border-rose-300 dark:border-rose-700 text-rose-700 dark:text-rose-300'
            : isJsonExpanded
            ? 'bg-blue-50/80 dark:bg-blue-950/40 border-blue-300 dark:border-blue-700 text-blue-700 dark:text-blue-300'
            : 'bg-white dark:bg-slate-900 border-slate-200 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:border-blue-300 dark:hover:border-blue-700'
        }`}
        title={parsed.valid ? '点击展开/收起动态表单编辑器' : parsed.error}
      >
        <span className="flex items-center gap-1.5 min-w-0 truncate">
          <span
            className={`h-1.5 w-1.5 rounded-full shrink-0 ${
              !parsed.valid
                ? 'bg-rose-500'
                : row.value.trim()
                ? 'bg-emerald-500'
                : 'bg-slate-300 dark:bg-slate-600'
            }`}
          />
          <span className="truncate">{parsed.summary}</span>
        </span>
        <span className="inline-flex items-center gap-0.5 text-[10px] font-sans font-medium text-blue-600 dark:text-blue-400 shrink-0">
          {isJsonExpanded ? (
            <>
              <span>收起</span>
              <ChevronDown className="h-3 w-3" />
            </>
          ) : (
            <>
              <span>编辑</span>
              <ChevronRight className="h-3 w-3" />
            </>
          )}
        </span>
      </button>
    )
  }

  if (kind === 'primitive_array') {
    return <PrimitiveArrayEditor row={row} field={field} onChange={onChange} />
  }

  if (kind === 'enum') {
    const rawOpts =
      (Array.isArray(row.enumValues) && row.enumValues.length > 0 && row.enumValues) ||
      (Array.isArray(field?.enum) && field!.enum!) ||
      []
    const stringOpts = rawOpts.map((v) => String(v))
    const inList = row.value === '' || stringOpts.includes(row.value)
    return (
      <select
        value={row.value}
        onChange={(e) => onChange(e.target.value)}
        className="w-full h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono text-slate-800 dark:text-slate-100"
      >
        <option value="">{row.required ? '-- 请选择枚举值 --' : '(未设置)'}</option>
        {stringOpts.map((opt) => (
          <option key={opt} value={opt}>
            {opt}
          </option>
        ))}
        {!inList && <option value={row.value}>{row.value} (自定义)</option>}
      </select>
    )
  }

  if (kind === 'boolean') {
    return (
      <select
        value={row.value}
        onChange={(e) => onChange(e.target.value)}
        className="w-full h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono text-slate-800 dark:text-slate-100"
      >
        <option value="">(未设置)</option>
        <option value="true">true</option>
        <option value="false">false</option>
      </select>
    )
  }

  if (kind === 'number') {
    const trimmed = row.value.trim()
    const isInvalidNum =
      trimmed !== '' &&
      !isVariablePlaceholder(trimmed) &&
      Number.isNaN(Number(trimmed))
    return (
      <Input
        inputMode="decimal"
        value={row.value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder || buildNumberPlaceholder(field, row.key)}
        title={isInvalidNum ? '请输入合法数值或 {{变量名}}' : undefined}
        className={`h-7 text-xs font-mono bg-white dark:bg-slate-900 ${
          isInvalidNum
            ? 'border-amber-400 dark:border-amber-600 focus-visible:ring-amber-500'
            : row.required && row.enabled && !trimmed
            ? 'border-amber-300 dark:border-amber-700'
            : 'border-slate-200 dark:border-slate-700'
        }`}
      />
    )
  }

  if (kind === 'date' || kind === 'datetime') {
    const isDateTime = kind === 'datetime'
    return (
      <div className="relative flex-1 min-w-0">
        <Input
          value={row.value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={
            placeholder || (isDateTime ? 'YYYY-MM-DDTHH:mm:ssZ' : 'YYYY-MM-DD')
          }
          className={`h-7 pr-7 text-xs font-mono bg-white dark:bg-slate-900 ${
            row.required && row.enabled && !row.value.trim()
              ? 'border-amber-300 dark:border-amber-700'
              : 'border-slate-200 dark:border-slate-700'
          }`}
        />
        <button
          type="button"
          onClick={() => {
            const iso = new Date().toISOString()
            onChange(isDateTime ? iso : iso.slice(0, 10))
          }}
          className="absolute right-1.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 cursor-pointer"
          title={isDateTime ? '填入当前 ISO 时间' : '填入今天日期'}
        >
          <Clock className="h-3.5 w-3.5" />
        </button>
      </div>
    )
  }

  if (kind === 'password') {
    return (
      <PasswordParamInput
        value={row.value}
        placeholder={placeholder || `请输入 ${row.key || '密钥'}`}
        onChange={onChange}
        className={
          row.required && row.enabled && !row.value.trim()
            ? 'border-amber-300 dark:border-amber-700'
            : 'border-slate-200 dark:border-slate-700'
        }
      />
    )
  }

  return (
    <Input
      value={row.value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={placeholder || `请输入 ${row.key || '值'}`}
      className={`h-7 text-xs font-mono bg-white dark:bg-slate-900 ${
        row.required && row.enabled && !row.value.trim()
          ? 'border-amber-300 dark:border-amber-700'
          : 'border-slate-200 dark:border-slate-700'
      }`}
    />
  )
}

export interface ExpandedJsonParamPanelProps {
  row: OpenApiKvRow
  field?: ApiField
  kind: 'json_object' | 'json_array'
  onChange: (nextValue: string) => void
  onClose: () => void
}

export const ExpandedJsonParamPanel: React.FC<ExpandedJsonParamPanelProps> = ({
  row,
  field,
  kind,
  onChange,
  onClose,
}) => {
  const rootType = kind === 'json_array' ? 'array' : 'object'
  const hasSchema = Boolean(
    (field?.sub_fields && field.sub_fields.length > 0) ||
      field?.item_schema ||
      field?.additional_properties
  )
  const [subMode, setSubMode] = useState<'form' | 'json'>(hasSchema ? 'form' : 'json')
  const parsed = useMemo(() => tryParseJsonParam(row.value, rootType), [row.value, rootType])

  const handleFormat = () => {
    if (!parsed.valid) return
    onChange(JSON.stringify(parsed.value, null, 2))
  }

  return (
    <div className="bg-slate-50/90 dark:bg-slate-950/60 border-t border-slate-200/80 dark:border-slate-800 px-3 py-2.5 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-[11px]">
          <span className="font-mono font-semibold text-slate-700 dark:text-slate-200">
            {row.key}
          </span>
          <div className="inline-flex items-center rounded-md bg-slate-200/70 dark:bg-slate-800 p-0.5 text-[10px]">
            <button
              type="button"
              onClick={() => setSubMode('form')}
              className={`px-2 py-0.5 rounded font-medium cursor-pointer transition-colors ${
                subMode === 'form'
                  ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-300 shadow-2xs'
                  : 'text-slate-600 dark:text-slate-400'
              }`}
            >
              动态表单
            </button>
            <button
              type="button"
              onClick={() => setSubMode('json')}
              className={`px-2 py-0.5 rounded font-medium cursor-pointer transition-colors ${
                subMode === 'json'
                  ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-300 shadow-2xs'
                  : 'text-slate-600 dark:text-slate-400'
              }`}
            >
              JSON 源码
            </button>
          </div>
          {!parsed.valid && (
            <span className="text-[10px] text-rose-600 dark:text-rose-400">
              {parsed.error}
            </span>
          )}
        </div>

        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={!parsed.valid}
            onClick={handleFormat}
            className="h-6 px-2 text-[10px] gap-1 text-slate-600 dark:text-slate-300 cursor-pointer"
          >
            <Sparkles className="h-3 w-3" />
            格式化
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => onChange('')}
            className="h-6 px-2 text-[10px] gap-1 text-slate-500 hover:text-rose-600 cursor-pointer"
          >
            <Trash2 className="h-3 w-3" />
            清空
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={onClose}
            className="h-6 px-2 text-[10px] text-slate-500 cursor-pointer"
          >
            收起
          </Button>
        </div>
      </div>

      {subMode === 'form' && parsed.valid ? (
        <div className="rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 overflow-x-auto">
          <SchemaTreeForm
            value={parsed.value}
            fields={field?.sub_fields || []}
            rootType={rootType}
            rootItemSchema={field?.item_schema}
            rootAdditionalProperties={
              field?.additional_properties !== undefined ? field.additional_properties : true
            }
            resetKey={`param_${row.id}`}
            onChange={(nextVal) => onChange(JSON.stringify(nextVal))}
          />
        </div>
      ) : (
        <textarea
          rows={5}
          value={row.value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={
            rootType === 'array'
              ? '[{"key": "value"}]'
              : '{"key": "value"}'
          }
          className={`w-full rounded-lg border bg-white dark:bg-slate-900 p-2.5 text-xs font-mono leading-relaxed text-slate-800 dark:text-slate-100 focus:outline-none focus:ring-1 ${
            parsed.valid
              ? 'border-slate-200 dark:border-slate-700 focus:ring-blue-500'
              : 'border-rose-300 dark:border-rose-700 focus:ring-rose-500'
          }`}
        />
      )}
    </div>
  )
}
