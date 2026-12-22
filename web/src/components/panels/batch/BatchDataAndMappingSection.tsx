import React, { useMemo, useState } from 'react'
import { AlertTriangle, ChevronDown, ChevronUp, Columns, Wand2 } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Dropzone } from '@/components/common/Dropzone'
import { ApiMeta } from '@/stores/apiStore'
import {
  buildAutoFieldMapping,
  type BatchFieldMappingEntry,
} from '@/lib/batch-protocol'
import type { ProtocolCapabilities } from '@/lib/workbench-protocol'

interface BatchDataAndMappingSectionProps {
  selectedApi: ApiMeta | null
  capabilities?: ProtocolCapabilities | null
  items: any[]
  fieldMapping: Record<string, BatchFieldMappingEntry>
  onFieldMappingChange: (mapping: Record<string, BatchFieldMappingEntry>) => void
}

export const BatchDataAndMappingSection: React.FC<BatchDataAndMappingSectionProps> = ({
  selectedApi,
  capabilities,
  items,
  fieldMapping,
  onFieldMappingChange,
}) => {
  const [isMappingOpen, setIsMappingOpen] = useState(false)
  const showLocationBadges = Boolean(
    capabilities?.supports_path_params ||
      capabilities?.supports_query_params ||
      capabilities?.supports_custom_headers
  )

  const columns = useMemo(() => {
    if (items.length === 0 || !items[0] || typeof items[0] !== 'object') return []
    return Object.keys(items[0])
  }, [items])

  const apiFields = useMemo(
    () => (selectedApi?.fields || []).filter((f) => !f.read_only),
    [selectedApi]
  )

  const missingRequired = useMemo(() => {
    if (items.length === 0) return []
    const colSet = new Set(columns)
    return apiFields
      .filter((f) => f.required && (f.default === undefined || f.default === null))
      .filter((f) => {
        const mapped = fieldMapping[f.name]
        if (typeof mapped === 'string' && mapped && colSet.has(mapped)) return false
        if (mapped && typeof mapped === 'object' && '__const__' in mapped && String(mapped.__const__) !== '') return false
        // Match backend partial mapping semantics: direct column/alias matches still satisfy unmapped fields.
        if (colSet.has(f.name)) return false
        if ((f.aliases || []).some((a) => colSet.has(a))) return false
        return true
      })
  }, [apiFields, columns, fieldMapping, items.length])

  const handleAutoAlign = () => {
    const auto = buildAutoFieldMapping(columns, apiFields)
    onFieldMappingChange(auto)
  }

  const updateMapping = (fieldName: string, rawVal: string) => {
    const next = { ...fieldMapping }
    if (rawVal === '') {
      delete next[fieldName]
    } else if (rawVal.startsWith('__CONST__:')) {
      next[fieldName] = { __const__: rawVal.slice('__CONST__:'.length) }
    } else {
      next[fieldName] = rawVal
    }
    onFieldMappingChange(next)
  }

  return (
    <div className="space-y-3">
      <Dropzone />

      {items.length > 0 && (
        <div className="space-y-2.5 pt-0.5">
          {/* 缺失必填字段提示 */}
          {missingRequired.length > 0 && (
            <div className="rounded-lg border border-amber-300 dark:border-amber-800/70 bg-amber-50/80 dark:bg-amber-950/40 px-3 py-2 text-xs text-amber-800 dark:text-amber-200 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2 min-w-0">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
                <span className="truncate">
                  检测到可能缺失的必填字段：
                  <strong className="font-mono ml-1">
                    {missingRequired.map((f) => f.name).join(', ')}
                  </strong>
                  （可在字段映射中对齐或填入常量，若已在继承模板中填写可忽略）
                </span>
              </div>
              <button
                type="button"
                onClick={() => setIsMappingOpen(true)}
                className="text-[11px] font-semibold text-amber-900 dark:text-amber-100 underline shrink-0 cursor-pointer"
              >
                去映射
              </button>
            </div>
          )}

          {/* 可折叠字段映射面板 */}
          {apiFields.length > 0 && (
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-900/60 overflow-hidden">
              <div
                onClick={() => setIsMappingOpen(!isMappingOpen)}
                className="flex items-center justify-between px-3 py-2 cursor-pointer select-none hover:bg-slate-100/70 dark:hover:bg-slate-800/60 transition-colors"
              >
                <div className="flex items-center gap-2 text-xs font-semibold text-slate-700 dark:text-slate-300">
                  <Columns className="h-3.5 w-3.5 text-blue-500" />
                  <span>字段映射与常量绑定</span>
                  {Object.keys(fieldMapping).length > 0 && (
                    <Badge variant="outline" className="text-[10px] font-mono px-1.5 py-0">
                      已配置 {Object.keys(fieldMapping).length} 项
                    </Badge>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={(e) => {
                      e.stopPropagation()
                      handleAutoAlign()
                      setIsMappingOpen(true)
                    }}
                    className="h-6 px-2 text-[11px] text-blue-600 dark:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/50 cursor-pointer gap-1"
                  >
                    <Wand2 className="h-3 w-3" />
                    <span>智能对齐</span>
                  </Button>
                  {isMappingOpen ? (
                    <ChevronUp className="h-3.5 w-3.5 text-slate-400" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
                  )}
                </div>
              </div>

              {isMappingOpen && (
                <div className="border-t border-slate-200 dark:border-slate-800 p-3 max-h-56 overflow-y-auto space-y-1.5 bg-white dark:bg-slate-900">
                  {apiFields.map((field) => {
                    const entry = fieldMapping[field.name]
                    const isConst = Boolean(entry && typeof entry === 'object' && '__const__' in entry)
                    const selectedCol = typeof entry === 'string' ? entry : ''
                    const constVal = isConst ? String((entry as { __const__: any }).__const__) : ''
                    return (
                      <div
                        key={field.name}
                        className="grid grid-cols-12 items-center gap-2 text-xs"
                      >
                        <div className="col-span-5 flex items-center gap-1.5 min-w-0">
                          <span className="font-mono text-[11px] font-semibold text-slate-800 dark:text-slate-200 truncate">
                            {field.name}
                          </span>
                          {showLocationBadges && field.location && (
                            <Badge variant="outline" className="text-[9px] font-mono px-1 py-0 uppercase shrink-0">
                              {field.location}
                            </Badge>
                          )}
                          {field.required && (
                            <span className="text-rose-500 text-[11px] font-bold shrink-0">*</span>
                          )}
                        </div>
                        <div className="col-span-4">
                          <select
                            value={isConst ? '__CONST__' : selectedCol}
                            onChange={(e) => {
                              const v = e.target.value
                              if (v === '__CONST__') {
                                updateMapping(field.name, '__CONST__:')
                              } else {
                                updateMapping(field.name, v)
                              }
                            }}
                            className="h-7 w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-2 text-[11px] font-mono text-slate-800 dark:text-slate-200"
                          >
                            <option value="">（自动同名/默认）</option>
                            {columns.map((col) => (
                              <option key={col} value={col}>
                                列: {col}
                              </option>
                            ))}
                            <option value="__CONST__">固定常量值...</option>
                          </select>
                        </div>
                        <div className="col-span-3">
                          {isConst ? (
                            <input
                              type="text"
                              value={constVal}
                              onChange={(e) => updateMapping(field.name, `__CONST__:${e.target.value}`)}
                              placeholder="输入固定值"
                              className="h-7 w-full rounded-lg border border-blue-300 dark:border-blue-700 bg-white dark:bg-slate-800 px-2 text-[11px] font-mono"
                            />
                          ) : (
                            <span className="text-[10px] text-slate-400 truncate block">
                              {field.type}
                            </span>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )}

          {/* 数据预览表格 */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between text-xs">
              <span className="font-bold text-slate-700 dark:text-slate-300">
                待处理数据预览 ({items.length} 条记录)
              </span>
              <span className="text-[11px] text-slate-400 dark:text-slate-500">
                仅展示前 5 条，执行时支持 {'{{列名}}'} 模板插值
              </span>
            </div>

            <div className="rounded-xl border border-slate-200 bg-white overflow-x-auto shadow-2xs dark:border-slate-800 dark:bg-slate-900">
              <table className="w-full text-left text-xs border-collapse">
                <thead>
                  <tr className="bg-slate-50 border-b border-slate-200 text-slate-600 font-semibold dark:bg-slate-800/80 dark:border-slate-700 dark:text-slate-300">
                    <th className="py-1.5 px-3 w-12 font-mono text-[10px]">#</th>
                    {columns.map((col) => (
                      <th key={col} className="py-1.5 px-3 font-mono text-[11px]">
                        {col}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 font-mono text-[11px] text-slate-700 dark:divide-slate-800 dark:text-slate-300">
                  {items.slice(0, 5).map((row, idx) => (
                    <tr key={idx} className="hover:bg-slate-50/70 dark:hover:bg-slate-800/60">
                      <td className="py-1.5 px-3 text-slate-400 dark:text-slate-500">{idx + 1}</td>
                      {columns.map((col) => {
                        const rawVal = row[col]
                        const formatted =
                          rawVal !== null && typeof rawVal === 'object'
                            ? JSON.stringify(rawVal)
                            : String(rawVal ?? '')
                        return (
                          <td key={col} className="py-1.5 px-3 truncate max-w-xs" title={formatted}>
                            {formatted}
                          </td>
                        )
                      })}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
