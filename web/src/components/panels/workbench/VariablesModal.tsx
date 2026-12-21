import React, { useEffect, useState } from 'react'
import { Braces, Plus, Trash2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'
import type { WorkbenchVariable } from '@/lib/workbench-variables'

export interface VariablesModalProps {
  open: boolean
  onClose: () => void
  serviceId: string
  serviceName?: string
  envId: string
  envName?: string
  variables: WorkbenchVariable[]
  prefill?: { key: string; value: string; sourcePath?: string } | null
  onChanged: () => void
  onNotify?: (type: 'success' | 'error' | 'info', message: string) => void
}

export const VariablesModal: React.FC<VariablesModalProps> = ({
  open,
  onClose,
  serviceId,
  serviceName,
  envId,
  envName,
  variables,
  prefill,
  onChanged,
  onNotify,
}) => {
  const hasEnvScope = Boolean(serviceId.trim())
  const [scopeTab, setScopeTab] = useState<'env' | 'global'>(hasEnvScope ? 'env' : 'global')
  const [newKey, setNewKey] = useState('')
  const [newValue, setNewValue] = useState('')
  const [newDesc, setNewDesc] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    if (!hasEnvScope) {
      setScopeTab('global')
    } else if (prefill) {
      setScopeTab('env')
    }
    if (prefill) {
      setNewKey(prefill.key)
      setNewValue(prefill.value)
      setNewDesc(prefill.sourcePath ? `提取自 ${prefill.sourcePath}` : '')
    }
    setError(null)
  }, [open, prefill, hasEnvScope])

  if (!open) return null

  const filtered = variables.filter((v) =>
    scopeTab === 'global' ? v.scope_type === 'global' : v.scope_type === 'env'
  )

  const handleSave = async (item?: {
    var_id?: string
    scope_type: 'env' | 'global'
    key: string
    value: string
    description?: string
    enabled: boolean
  }) => {
    const targetKey = (item ? item.key : newKey).trim()
    if (!targetKey) return
    setSaving(true)
    setError(null)
    try {
      const targetScope = item ? item.scope_type : scopeTab
      const res = await fetch('/api/workbench/variables', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          var_id: item?.var_id,
          scope_type: targetScope,
          service_id: targetScope === 'env' ? serviceId : '',
          env_id: targetScope === 'env' ? envId : '',
          key: targetKey,
          value: item ? item.value : newValue,
          description: item ? item.description || '' : newDesc.trim(),
          enabled: item ? item.enabled : true,
        }),
      })
      if (!res.ok) throw new Error(await extractApiError(res, '保存变量失败'))
      if (!item) {
        setNewKey('')
        setNewValue('')
        setNewDesc('')
        onNotify?.('success', `已保存变量 {{${targetKey}}}`)
      }
      onChanged()
    } catch (e: any) {
      setError(e?.message || '保存变量失败')
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (v: WorkbenchVariable) => {
    try {
      const res = await fetch(`/api/workbench/variables/${encodeURIComponent(v.var_id)}`, {
        method: 'DELETE',
      })
      if (!res.ok) throw new Error(await extractApiError(res, '删除变量失败'))
      onChanged()
      onNotify?.('info', `已删除变量 {{${v.key}}}`)
    } catch (e: any) {
      setError(e?.message || '删除变量失败')
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[1px] p-4">
      <div className="w-full max-w-2xl rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden flex flex-col max-h-[85vh]">
        <div className="flex items-center justify-between px-4 py-3 border-b border-slate-200 dark:border-slate-800">
          <div className="flex items-center gap-2">
            <Braces className="h-4 w-4 text-blue-600 dark:text-blue-400" />
            <h3 className="text-sm font-bold text-slate-800 dark:text-slate-100">
              业务变量管理
            </h3>
            <span className="text-[11px] font-mono text-slate-400">
              请求中通过 {'{{变量名}}'} 自动替换
            </span>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-4 space-y-3 overflow-y-auto flex-1">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center rounded-lg bg-slate-100 dark:bg-slate-800 p-0.5 text-xs">
              {hasEnvScope && (
                <button
                  type="button"
                  onClick={() => setScopeTab('env')}
                  className={`px-3 py-1 rounded-md font-medium cursor-pointer ${
                    scopeTab === 'env'
                      ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white shadow-2xs'
                      : 'text-slate-600 dark:text-slate-400'
                  }`}
                >
                  当前环境 ({serviceName || serviceId} · {envName || envId || 'default'})
                </button>
              )}
              <button
                type="button"
                onClick={() => setScopeTab('global')}
                className={`px-3 py-1 rounded-md font-medium cursor-pointer ${
                  scopeTab === 'global' || !hasEnvScope
                    ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white shadow-2xs'
                    : 'text-slate-600 dark:text-slate-400'
                }`}
              >
                全局共享
              </button>
            </div>
          </div>

          <p className="text-[11px] text-slate-500 dark:text-slate-400">
            用于跨接口复用非敏感业务参数（如 <code className="font-mono">{'{{test_uid}}'}</code>、<code className="font-mono">{'{{order_id}}'}</code>）；密钥与 Token 凭据请仍在「系统配置」加密 Vault 中管理。
          </p>

          {error && (
            <div className="text-xs text-rose-600 dark:text-rose-400 bg-rose-50 dark:bg-rose-950/30 border border-rose-200 dark:border-rose-800 rounded-lg px-3 py-1.5">
              {error}
            </div>
          )}

          {/* Add / Update bar */}
          <div className="grid grid-cols-1 sm:grid-cols-[160px_1fr_140px_auto] gap-2 p-2.5 rounded-xl bg-slate-50 dark:bg-slate-850 border border-slate-200 dark:border-slate-800">
            <Input
              value={newKey}
              onChange={(e) => setNewKey(e.target.value)}
              placeholder="变量名 (如 order_id)"
              className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
            />
            <Input
              value={newValue}
              onChange={(e) => setNewValue(e.target.value)}
              placeholder="变量值"
              className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
            />
            <Input
              value={newDesc}
              onChange={(e) => setNewDesc(e.target.value)}
              placeholder="说明 (可选)"
              className="h-8 text-xs bg-white dark:bg-slate-900"
            />
            <Button
              type="button"
              size="sm"
              disabled={saving || !newKey.trim()}
              onClick={() => void handleSave()}
              className="h-8 px-3 text-xs bg-blue-600 hover:bg-blue-700 text-white cursor-pointer gap-1"
            >
              <Plus className="h-3.5 w-3.5" />
              保存
            </Button>
          </div>

          {/* Existing variables list */}
          {filtered.length > 0 ? (
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 text-[11px]">
                  <tr>
                    <th className="py-2 px-2.5 w-10 text-center">启用</th>
                    <th className="py-2 px-3 w-44">变量名</th>
                    <th className="py-2 px-3">变量值</th>
                    <th className="py-2 px-3 hidden sm:table-cell">说明</th>
                    <th className="py-2 px-2 w-10"></th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {filtered.map((v) => (
                    <tr key={v.var_id} className={v.enabled ? '' : 'opacity-55'}>
                      <td className="py-1.5 px-2.5 text-center">
                        <input
                          type="checkbox"
                          checked={v.enabled}
                          onChange={(e) =>
                            void handleSave({ ...v, enabled: e.target.checked })
                          }
                          className="rounded border-slate-300 text-blue-600 cursor-pointer"
                        />
                      </td>
                      <td className="py-1.5 px-3 font-mono font-semibold text-blue-600 dark:text-blue-400">
                        {`{{${v.key}}}`}
                      </td>
                      <td className="py-1.5 px-3 font-mono text-slate-700 dark:text-slate-200 break-all">
                        {v.value}
                      </td>
                      <td className="py-1.5 px-3 text-slate-500 hidden sm:table-cell">
                        {v.description || ''}
                      </td>
                      <td className="py-1.5 px-2 text-center">
                        <button
                          type="button"
                          onClick={() => void handleDelete(v)}
                          className="p-1 rounded text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
                          title="删除"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-8 text-center text-xs text-slate-400">
              当前作用域暂无业务变量，也可在任意 JSON 响应中点击「提取变量」快速保存。
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
