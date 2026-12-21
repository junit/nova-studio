import React from 'react'
import { Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  ASSERTION_OPERATOR_LABELS,
  ASSERTION_TARGET_LABELS,
  AssertionOperator,
  AssertionRule,
  AssertionTarget,
  createAssertionRule,
} from '@/lib/workbench-assertions'

export interface AssertionsEditorProps {
  rules: AssertionRule[]
  onChange: (rules: AssertionRule[]) => void
}

const TARGET_OPTIONS = Object.entries(ASSERTION_TARGET_LABELS) as Array<[AssertionTarget, string]>
const OPERATOR_OPTIONS = Object.entries(ASSERTION_OPERATOR_LABELS) as Array<[AssertionOperator, string]>

export const AssertionsEditor: React.FC<AssertionsEditorProps> = ({ rules, onChange }) => {
  const addTemplate = (tpl: 'http_200' | 'latency_1000' | 'json_field' | 'header_json' | 'blank') => {
    onChange([...rules, createAssertionRule(tpl)])
  }

  const updateRule = (id: string, patch: Partial<AssertionRule>) => {
    onChange(rules.map((r) => (r.id === id ? { ...r, ...patch } : r)))
  }

  const removeRule = (id: string) => {
    onChange(rules.filter((r) => r.id !== id))
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => addTemplate('http_200')}
            className="h-7 text-[11px] gap-1 cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            <span>HTTP 200</span>
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => addTemplate('latency_1000')}
            className="h-7 text-[11px] gap-1 cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            <span>{'耗时 < 1000ms'}</span>
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => addTemplate('json_field')}
            className="h-7 text-[11px] gap-1 cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            <span>JSON 字段</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => addTemplate('blank')}
            className="h-7 text-[11px] text-slate-600 dark:text-slate-300 gap-1 cursor-pointer"
          >
            <Plus className="h-3 w-3" />
            <span>自定义规则</span>
          </Button>
        </div>
        <p className="text-[11px] text-slate-500 dark:text-slate-400">
          支持 <span className="font-mono">{'{{变量名}}'}</span> 动态替换；预览模式（Dry-Run）自动跳过断言评估。
        </p>
      </div>

      {rules.length === 0 ? (
        <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-900/40 px-4 py-8 text-center space-y-1.5">
          <p className="text-xs font-medium text-slate-600 dark:text-slate-300">尚未配置响应断言规则</p>
          <p className="text-[11px] text-slate-400 dark:text-slate-500">
            点击上方快捷按钮添加状态码、耗时、JSON 路径或响应头校验，每次真实请求后将自动检查并提示通过/失败。
          </p>
        </div>
      ) : (
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900">
          <table className="w-full min-w-[680px] text-left text-xs border-collapse">
            <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-[11px] font-semibold text-slate-500 dark:text-slate-400">
              <tr>
                <th className="py-2 px-2.5 w-12 text-center">启用</th>
                <th className="py-2 px-2.5 w-32">检查目标</th>
                <th className="py-2 px-2.5 w-52">字段 / 路径</th>
                <th className="py-2 px-2.5 w-24">比较方式</th>
                <th className="py-2 px-2.5">期望值</th>
                <th className="py-2 px-2.5 w-12 text-center">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
              {rules.map((rule) => {
                const needsProperty = rule.target === 'json_path' || rule.target === 'header'
                const needsExpected = rule.operator !== 'exists'
                return (
                  <tr
                    key={rule.id}
                    className={rule.enabled ? 'hover:bg-slate-50/70 dark:hover:bg-slate-850/40' : 'opacity-55'}
                  >
                    <td className="py-1.5 px-2.5 text-center">
                      <input
                        type="checkbox"
                        checked={rule.enabled}
                        onChange={(e) => updateRule(rule.id, { enabled: e.target.checked })}
                        aria-label="启用该断言"
                        className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600 cursor-pointer"
                      />
                    </td>
                    <td className="py-1.5 px-2.5">
                      <select
                        value={rule.target}
                        onChange={(e) => {
                          const nextTarget = e.target.value as AssertionTarget
                          updateRule(rule.id, {
                            target: nextTarget,
                            property:
                              nextTarget === 'json_path'
                                ? rule.property || '$.'
                                : nextTarget === 'header'
                                ? rule.property || 'content-type'
                                : '',
                          })
                        }}
                        aria-label="断言检查目标"
                        className="h-7 w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs text-slate-800 dark:text-slate-100"
                      >
                        {TARGET_OPTIONS.map(([val, label]) => (
                          <option key={val} value={val}>
                            {label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="py-1.5 px-2.5">
                      {needsProperty ? (
                        <Input
                          value={rule.property}
                          onChange={(e) => updateRule(rule.id, { property: e.target.value })}
                          placeholder={rule.target === 'json_path' ? '$.ErrorCode' : 'Content-Type'}
                          className="h-7 font-mono text-xs"
                        />
                      ) : (
                        <span className="inline-block px-2 text-slate-400 dark:text-slate-500 select-none">—</span>
                      )}
                    </td>
                    <td className="py-1.5 px-2.5">
                      <select
                        value={rule.operator}
                        onChange={(e) => updateRule(rule.id, { operator: e.target.value as AssertionOperator })}
                        aria-label="断言比较方式"
                        className="h-7 w-full rounded-md border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 text-xs font-mono text-slate-800 dark:text-slate-100"
                      >
                        {OPERATOR_OPTIONS.map(([val, label]) => (
                          <option key={val} value={val}>
                            {label}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="py-1.5 px-2.5">
                      {needsExpected ? (
                        <Input
                          value={rule.expected}
                          onChange={(e) => updateRule(rule.id, { expected: e.target.value })}
                          placeholder="期望值，支持 {{var}}"
                          className="h-7 font-mono text-xs"
                        />
                      ) : (
                        <span className="inline-block px-2 text-[11px] text-slate-400 dark:text-slate-500">
                          无需期望值
                        </span>
                      )}
                    </td>
                    <td className="py-1.5 px-2.5 text-center">
                      <button
                        type="button"
                        onClick={() => removeRule(rule.id)}
                        title="删除此断言"
                        aria-label="删除此断言"
                        className="inline-flex items-center justify-center p-1 rounded text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer transition-colors"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
