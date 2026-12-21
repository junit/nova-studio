import React, { useState } from 'react'
import { ChevronDown, ChevronRight, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { CustomEndpointFieldDraft } from './types'

interface EndpointFieldsEditorProps {
  fields: Array<CustomEndpointFieldDraft | Record<string, any>>
  defaultLocation: 'query' | 'body'
  onChange: (nextFields: CustomEndpointFieldDraft[]) => void
}

const normalizeField = (
  raw: CustomEndpointFieldDraft | Record<string, any>,
  fallbackLocation: 'query' | 'body'
): CustomEndpointFieldDraft => ({
  name: String(raw?.name || ''),
  type: String(raw?.type || 'string'),
  location: String(raw?.location || fallbackLocation),
  required: Boolean(raw?.required),
  default: raw?.default,
  help_text: raw?.help_text ? String(raw.help_text) : '',
})

export const EndpointFieldsEditor: React.FC<EndpointFieldsEditorProps> = ({
  fields,
  defaultLocation,
  onChange,
}) => {
  const [expanded, setExpanded] = useState(false)
  const list = fields.map((f) => normalizeField(f, defaultLocation))

  const updateRow = (idx: number, patch: Partial<CustomEndpointFieldDraft>) => {
    const next = list.map((item, i) => (i === idx ? { ...item, ...patch } : item))
    onChange(next)
  }

  const handleAdd = () => {
    setExpanded(true)
    onChange([
      ...list,
      {
        name: '',
        type: 'string',
        location: defaultLocation,
        required: false,
        help_text: '',
      },
    ])
  }

  return (
    <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40 px-2.5 py-1.5 space-y-2">
      <div className="flex items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setExpanded(!expanded)}
          className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-slate-100 cursor-pointer"
        >
          {expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
          <span>参数定义 ({list.length} 个)</span>
        </button>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          onClick={handleAdd}
          className="h-6 px-2 text-[11px] gap-1 cursor-pointer"
        >
          <Plus className="h-3 w-3" />
          <span>添加参数</span>
        </Button>
      </div>

      {expanded && (
        <div className="space-y-1.5 pt-0.5">
          {list.length === 0 ? (
            <p className="text-[11px] text-slate-400">暂无参数，可点击右侧「添加参数」定义表单字段。</p>
          ) : (
            list.map((row, idx) => (
              <div key={idx} className="grid grid-cols-12 gap-1.5 items-center">
                <Input
                  value={row.name}
                  onChange={(e) => updateRow(idx, { name: e.target.value })}
                  placeholder="字段名 (如 OrderId)"
                  className="col-span-3 h-7 text-[11px] font-mono"
                />
                <select
                  value={row.type}
                  onChange={(e) => updateRow(idx, { type: e.target.value })}
                  className="col-span-2 h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-1.5 text-[11px] font-mono"
                >
                  <option value="string">string</option>
                  <option value="integer">integer</option>
                  <option value="number">number</option>
                  <option value="boolean">boolean</option>
                  <option value="array">array</option>
                  <option value="object">object</option>
                </select>
                <select
                  value={row.location}
                  onChange={(e) => updateRow(idx, { location: e.target.value })}
                  className="col-span-2 h-7 rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-1.5 text-[11px]"
                >
                  <option value="query">放 Query</option>
                  <option value="body">放 Body</option>
                  <option value="path">放 Path</option>
                  <option value="header">放 Header</option>
                </select>
                <label className="col-span-1 inline-flex items-center justify-center gap-1 text-[11px] text-slate-600 dark:text-slate-300 cursor-pointer" title="是否必填">
                  <input
                    type="checkbox"
                    checked={row.required}
                    onChange={(e) => updateRow(idx, { required: e.target.checked })}
                    className="rounded border-slate-300"
                  />
                  <span>必填</span>
                </label>
                <Input
                  value={row.help_text || ''}
                  onChange={(e) => updateRow(idx, { help_text: e.target.value })}
                  placeholder="中文说明 / 示例"
                  className="col-span-3 h-7 text-[11px]"
                />
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onClick={() => onChange(list.filter((_, i) => i !== idx))}
                  className="col-span-1 h-7 px-1 text-rose-600 cursor-pointer"
                >
                  <Trash2 className="h-3 w-3" />
                </Button>
              </div>
            ))
          )}
        </div>
      )}
    </div>
  )
}
