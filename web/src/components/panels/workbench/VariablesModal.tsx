import React, { useEffect, useMemo, useState } from 'react'
import {
  Braces,
  Check,
  Copy,
  Layers,
  Pencil,
  Plus,
  Search,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { copyText } from '@/lib/clipboard'
import { extractApiError } from '@/lib/http'
import {
  buildEffectiveVariableEntries,
  type WorkbenchVariable,
} from '@/lib/workbench-variables'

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

const VAR_KEY_RE = /^[A-Za-z_][A-Za-z0-9_.-]{0,63}$/

type ScopeTab = 'env' | 'global' | 'effective'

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
  const [scopeTab, setScopeTab] = useState<ScopeTab>(hasEnvScope ? 'env' : 'global')
  const [search, setSearch] = useState('')
  const [newKey, setNewKey] = useState('')
  const [newValue, setNewValue] = useState('')
  const [newDesc, setNewDesc] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [copiedKey, setCopiedKey] = useState<string | null>(null)

  // Inline editing state
  const [editingId, setEditingId] = useState<string | null>(null)
  const [editValue, setEditValue] = useState('')
  const [editDesc, setEditDesc] = useState('')

  useEffect(() => {
    if (!open) return
    if (!hasEnvScope && scopeTab === 'env') {
      setScopeTab('global')
    } else if (prefill) {
      setScopeTab(hasEnvScope ? 'env' : 'global')
    }
    if (prefill) {
      setNewKey(prefill.key)
      setNewValue(prefill.value)
      setNewDesc(prefill.sourcePath ? `提取自 ${prefill.sourcePath}` : '')
    }
    setEditingId(null)
    setError(null)
  }, [open, prefill, hasEnvScope])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && editingId === null) {
        onClose()
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [open, onClose, editingId])

  const envVars = useMemo(
    () => variables.filter((v) => v.scope_type === 'env'),
    [variables]
  )
  const globalVars = useMemo(
    () => variables.filter((v) => v.scope_type === 'global'),
    [variables]
  )
  const effectiveEntries = useMemo(
    () => buildEffectiveVariableEntries(variables, serviceId, envId),
    [variables, serviceId, envId]
  )

  const filteredScopeVars = useMemo(() => {
    const base = scopeTab === 'global' ? globalVars : envVars
    const q = search.trim().toLowerCase()
    if (!q) return base
    return base.filter(
      (v) =>
        v.key.toLowerCase().includes(q) ||
        v.value.toLowerCase().includes(q) ||
        (v.description || '').toLowerCase().includes(q)
    )
  }, [scopeTab, globalVars, envVars, search])

  const filteredEffective = useMemo(() => {
    const q = search.trim().toLowerCase()
    if (!q) return effectiveEntries
    return effectiveEntries.filter(
      (e) =>
        e.key.toLowerCase().includes(q) ||
        e.value.toLowerCase().includes(q) ||
        (e.description || '').toLowerCase().includes(q)
    )
  }, [effectiveEntries, search])

  const trimmedNewKey = newKey.trim()
  const isNewKeyInvalid = trimmedNewKey.length > 0 && !VAR_KEY_RE.test(trimmedNewKey)
  const existingSameKeyVar = useMemo(() => {
    if (!trimmedNewKey || scopeTab === 'effective') return null
    const list = scopeTab === 'global' || !hasEnvScope ? globalVars : envVars
    return list.find((v) => v.key === trimmedNewKey) || null
  }, [trimmedNewKey, scopeTab, hasEnvScope, globalVars, envVars])

  if (!open) return null

  const handleCopyPlaceholder = async (key: string) => {
    const token = `{{${key}}}`
    const ok = await copyText(token)
    if (!ok) {
      onNotify?.('error', '复制失败，请检查剪贴板权限')
      return
    }
    setCopiedKey(key)
    onNotify?.('info', `已复制引用 ${token}`)
    setTimeout(() => {
      setCopiedKey((prev) => (prev === key ? null : prev))
    }, 1500)
  }

  const handleSave = async (item?: {
    var_id?: string
    scope_type: 'env' | 'global'
    key: string
    value: string
    description?: string
    enabled: boolean
  }) => {
    const targetKey = (item ? item.key : newKey).trim()
    if (!targetKey) {
      setError('请填写变量名')
      return
    }
    if (!VAR_KEY_RE.test(targetKey)) {
      setError('变量名须以字母或下划线开头，仅含字母、数字、下划线、点或连字符（最长 64 位）')
      return
    }
    setSaving(true)
    setError(null)
    try {
      const targetScope: 'env' | 'global' = item
        ? item.scope_type
        : scopeTab === 'global' || !hasEnvScope
        ? 'global'
        : 'env'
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
      } else if (editingId === item.var_id) {
        setEditingId(null)
        onNotify?.('success', `已更新变量 {{${targetKey}}}`)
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
      if (editingId === v.var_id) setEditingId(null)
      onChanged()
      onNotify?.('info', `已删除变量 {{${v.key}}}`)
    } catch (e: any) {
      setError(e?.message || '删除变量失败')
    }
  }

  const startEdit = (v: WorkbenchVariable) => {
    setEditingId(v.var_id)
    setEditValue(v.value)
    setEditDesc(v.description || '')
    setError(null)
  }

  const commitEdit = (v: WorkbenchVariable) => {
    void handleSave({
      ...v,
      value: editValue,
      description: editDesc.trim(),
    })
  }

  const cancelEdit = () => {
    setEditingId(null)
  }

  const currentTotalCount =
    scopeTab === 'effective' ? filteredEffective.length : filteredScopeVars.length
  const currentSourceCount =
    scopeTab === 'effective'
      ? effectiveEntries.length
      : scopeTab === 'global'
      ? globalVars.length
      : envVars.length

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[1px] p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="业务变量管理"
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-4xl rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden flex flex-col max-h-[86vh]"
      >
        {/* Header */}
        <div className="flex items-center justify-between gap-4 px-5 py-3.5 border-b border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-blue-100 dark:bg-blue-950/70 text-blue-600 dark:text-blue-400 shrink-0">
              <Braces className="h-4 w-4" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                  业务变量管理
                </h3>
                <span className="hidden sm:inline-flex items-center px-1.5 py-0.5 rounded bg-slate-200/70 dark:bg-slate-800 text-[10px] font-mono text-slate-600 dark:text-slate-300">
                  {'{{变量名}}'}
                </span>
              </div>
              <p className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                跨接口自动替换 URL、Query、Header 与 Body 中的非敏感占位符
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer shrink-0"
            title="关闭 (Esc)"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Scope tabs & search toolbar */}
        <div className="flex flex-wrap items-center justify-between gap-2.5 px-5 py-3 border-b border-slate-200/80 dark:border-slate-800 shrink-0">
          <div className="flex items-center gap-1 rounded-xl bg-slate-100 dark:bg-slate-800 p-1 text-xs overflow-x-auto">
            {hasEnvScope && (
              <button
                type="button"
                onClick={() => {
                  setScopeTab('env')
                  setEditingId(null)
                }}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg font-medium transition-colors cursor-pointer whitespace-nowrap ${
                  scopeTab === 'env'
                    ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white shadow-2xs font-semibold'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <span>当前环境</span>
                <span className="hidden md:inline text-[10px] font-normal text-slate-400 dark:text-slate-300">
                  {serviceName || serviceId} · {envName || envId || 'default'}
                </span>
                <span className="font-mono text-[10px] px-1.5 py-0.2 rounded-full bg-slate-200/70 dark:bg-slate-600/70 text-slate-600 dark:text-slate-200">
                  {envVars.length}
                </span>
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                setScopeTab('global')
                setEditingId(null)
              }}
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg font-medium transition-colors cursor-pointer whitespace-nowrap ${
                scopeTab === 'global'
                  ? 'bg-white dark:bg-slate-700 text-slate-900 dark:text-white shadow-2xs font-semibold'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <span>全局共享</span>
              <span className="font-mono text-[10px] px-1.5 py-0.2 rounded-full bg-slate-200/70 dark:bg-slate-600/70 text-slate-600 dark:text-slate-200">
                {globalVars.length}
              </span>
            </button>
            <button
              type="button"
              onClick={() => {
                setScopeTab('effective')
                setEditingId(null)
              }}
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg font-medium transition-colors cursor-pointer whitespace-nowrap ${
                scopeTab === 'effective'
                  ? 'bg-white dark:bg-slate-700 text-blue-600 dark:text-blue-300 shadow-2xs font-semibold'
                  : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              <span>生效预览</span>
              <span className="font-mono text-[10px] px-1.5 py-0.2 rounded-full bg-blue-100 dark:bg-blue-900/60 text-blue-700 dark:text-blue-300">
                {effectiveEntries.length}
              </span>
            </button>
          </div>

          <div className="relative w-full sm:w-56">
            <Search className="absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400 pointer-events-none" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索变量名、值或说明..."
              className="h-8 pl-8 pr-7 text-xs bg-slate-50 dark:bg-slate-850"
            />
            {search && (
              <button
                type="button"
                onClick={() => setSearch('')}
                className="absolute right-2 top-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
                title="清空搜索"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Main body */}
        <div className="p-5 space-y-3.5 overflow-y-auto flex-1">
          {prefill && scopeTab !== 'effective' && (
            <div className="flex items-center gap-2 px-3 py-2 rounded-xl bg-blue-50/80 dark:bg-blue-950/40 border border-blue-200/80 dark:border-blue-800/70 text-xs text-blue-800 dark:text-blue-200">
              <Sparkles className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400 shrink-0" />
              <span className="truncate">
                已预填从响应提取的值
                {prefill.sourcePath ? `（来源：${prefill.sourcePath}）` : ''}，确认名称后点击「保存变量」即可生效。
              </span>
            </div>
          )}

          {error && (
            <div className="text-xs text-rose-600 dark:text-rose-400 bg-rose-50 dark:bg-rose-950/30 border border-rose-200 dark:border-rose-800 rounded-xl px-3 py-2">
              {error}
            </div>
          )}

          {/* Add new variable card (only in env / global tabs) */}
          {scopeTab !== 'effective' && (
            <div className="space-y-1.5">
              <div className="grid grid-cols-1 md:grid-cols-[200px_1fr_180px_auto] gap-2 p-3 rounded-xl bg-slate-50/90 dark:bg-slate-850 border border-slate-200/90 dark:border-slate-800">
                <div className="relative flex items-center">
                  <span className="absolute left-2.5 text-[11px] font-mono text-slate-400 pointer-events-none select-none">
                    {'{{'}
                  </span>
                  <Input
                    value={newKey}
                    onChange={(e) => {
                      setNewKey(e.target.value)
                      if (error) setError(null)
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && trimmedNewKey && !isNewKeyInvalid) void handleSave()
                    }}
                    placeholder="order_id"
                    aria-invalid={isNewKeyInvalid}
                    className={`h-8 pl-7 pr-6 text-xs font-mono bg-white dark:bg-slate-900 ${
                      isNewKeyInvalid ? 'border-rose-400 dark:border-rose-600 focus-visible:ring-rose-500' : ''
                    }`}
                  />
                  <span className="absolute right-2.5 text-[11px] font-mono text-slate-400 pointer-events-none select-none">
                    {'}}'}
                  </span>
                </div>
                <Input
                  value={newValue}
                  onChange={(e) => setNewValue(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && trimmedNewKey && !isNewKeyInvalid) void handleSave()
                  }}
                  placeholder="变量值"
                  className="h-8 text-xs font-mono bg-white dark:bg-slate-900"
                />
                <Input
                  value={newDesc}
                  onChange={(e) => setNewDesc(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && trimmedNewKey && !isNewKeyInvalid) void handleSave()
                  }}
                  placeholder="说明（可选）"
                  className="h-8 text-xs bg-white dark:bg-slate-900"
                />
                <Button
                  type="button"
                  size="sm"
                  disabled={saving || !trimmedNewKey || isNewKeyInvalid}
                  onClick={() => void handleSave()}
                  className={`h-8 px-3.5 text-xs text-white cursor-pointer gap-1 shrink-0 ${
                    existingSameKeyVar
                      ? 'bg-amber-600 hover:bg-amber-700'
                      : 'bg-blue-600 hover:bg-blue-700'
                  }`}
                >
                  {existingSameKeyVar ? <Check className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />}
                  {existingSameKeyVar ? '覆盖更新' : '保存变量'}
                </Button>
              </div>
              {isNewKeyInvalid && (
                <p className="text-[11px] text-rose-600 dark:text-rose-400 px-1">
                  变量名须以字母或下划线开头，仅含字母、数字、下划线、点或连字符（最长 64 位）
                </p>
              )}
              {!isNewKeyInvalid && existingSameKeyVar && (
                <p className="text-[11px] text-amber-600 dark:text-amber-400 px-1">
                  当前作用域已存在同名变量 <code className="font-mono">{`{{${trimmedNewKey}}}`}</code>（当前值：{existingSameKeyVar.value || '空'}），提交将直接覆盖。
                </p>
              )}
            </div>
          )}

          {/* Table for env / global tabs */}
          {scopeTab !== 'effective' ? (
            filteredScopeVars.length > 0 ? (
              <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900">
                <table className="w-full text-left text-xs border-collapse">
                  <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 dark:text-slate-400 text-[11px] font-semibold">
                    <tr>
                      <th className="py-2.5 px-3 w-12 text-center">启用</th>
                      <th className="py-2.5 px-3 w-48">变量名</th>
                      <th className="py-2.5 px-3">变量值</th>
                      <th className="py-2.5 px-3 w-52 hidden sm:table-cell">说明</th>
                      <th className="py-2.5 px-3 w-20 text-right">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                    {filteredScopeVars.map((v) => {
                      const isEditing = editingId === v.var_id
                      return (
                        <tr
                          key={v.var_id}
                          className={`transition-colors hover:bg-slate-50/70 dark:hover:bg-slate-800/40 ${
                            v.enabled ? '' : 'opacity-55'
                          }`}
                        >
                          <td className="py-2 px-3 text-center align-middle">
                            <input
                              type="checkbox"
                              checked={v.enabled}
                              onChange={(e) =>
                                void handleSave({ ...v, enabled: e.target.checked })
                              }
                              className="rounded border-slate-300 dark:border-slate-600 text-blue-600 cursor-pointer"
                            />
                          </td>
                          <td className="py-2 px-3 align-middle">
                            <button
                              type="button"
                              onClick={() => void handleCopyPlaceholder(v.key)}
                              className="group inline-flex items-center gap-1.5 font-mono font-semibold text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                              title={`点击复制 {{${v.key}}}`}
                            >
                              <span className="truncate max-w-[140px]">{`{{${v.key}}}`}</span>
                              {copiedKey === v.key ? (
                                <Check className="h-3 w-3 text-emerald-500 shrink-0" />
                              ) : (
                                <Copy className="h-3 w-3 opacity-0 group-hover:opacity-70 shrink-0" />
                              )}
                            </button>
                          </td>
                          <td
                            className="py-2 px-3 font-mono text-slate-700 dark:text-slate-200 align-middle"
                            onDoubleClick={() => !isEditing && startEdit(v)}
                          >
                            {isEditing ? (
                              <Input
                                value={editValue}
                                autoFocus
                                onChange={(e) => setEditValue(e.target.value)}
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter') commitEdit(v)
                                  if (e.key === 'Escape') {
                                    e.preventDefault()
                                    e.stopPropagation()
                                    cancelEdit()
                                  }
                                }}
                                className="h-7 text-xs font-mono"
                              />
                            ) : (
                              <span className="break-all select-text" title="双击快速编辑">
                                {v.value || <span className="text-slate-400 italic">（空）</span>}
                              </span>
                            )}
                          </td>
                          <td
                            className="py-2 px-3 text-slate-500 dark:text-slate-400 hidden sm:table-cell align-middle"
                            onDoubleClick={() => !isEditing && startEdit(v)}
                          >
                            {isEditing ? (
                              <Input
                                value={editDesc}
                                onChange={(e) => setEditDesc(e.target.value)}
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter') commitEdit(v)
                                  if (e.key === 'Escape') {
                                    e.preventDefault()
                                    e.stopPropagation()
                                    cancelEdit()
                                  }
                                }}
                                placeholder="说明（可选）"
                                className="h-7 text-xs"
                              />
                            ) : (
                              <span className="truncate block">{v.description || '—'}</span>
                            )}
                          </td>
                          <td className="py-2 px-3 text-right align-middle">
                            {isEditing ? (
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  disabled={saving}
                                  onClick={() => commitEdit(v)}
                                  className="p-1 rounded-md text-emerald-600 dark:text-emerald-400 hover:bg-emerald-50 dark:hover:bg-emerald-950/40 cursor-pointer"
                                  title="保存修改 (Enter)"
                                >
                                  <Check className="h-3.5 w-3.5" />
                                </button>
                                <button
                                  type="button"
                                  onClick={cancelEdit}
                                  className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
                                  title="取消 (Esc)"
                                >
                                  <X className="h-3.5 w-3.5" />
                                </button>
                              </div>
                            ) : (
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={() => startEdit(v)}
                                  className="p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer"
                                  title="编辑变量"
                                >
                                  <Pencil className="h-3.5 w-3.5" />
                                </button>
                                <button
                                  type="button"
                                  onClick={() => void handleDelete(v)}
                                  className="p-1 rounded-md text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                                  title="删除变量"
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                </button>
                              </div>
                            )}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-10 px-4 text-center text-xs text-slate-400 space-y-1">
                <p className="font-medium text-slate-500 dark:text-slate-400">
                  {search.trim()
                    ? '未找到匹配的变量'
                    : scopeTab === 'global'
                    ? '暂无全局共享变量'
                    : '当前环境暂无专属变量'}
                </p>
                {!search.trim() && (
                  <p className="text-[11px]">
                    可在上方直接添加，或在 JSON 响应结果中点击「提取变量」一键存入。
                  </p>
                )}
              </div>
            )
          ) : filteredEffective.length > 0 ? (
            /* Effective merged preview table */
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-x-auto bg-white dark:bg-slate-900">
              <table className="w-full text-left text-xs border-collapse">
                <thead className="bg-slate-50 dark:bg-slate-850 border-b border-slate-200 dark:border-slate-800 text-slate-500 dark:text-slate-400 text-[11px] font-semibold">
                  <tr>
                    <th className="py-2.5 px-3 w-48">变量名</th>
                    <th className="py-2.5 px-3 w-28">生效来源</th>
                    <th className="py-2.5 px-3">实际生效值</th>
                    <th className="py-2.5 px-3 w-48 hidden sm:table-cell">说明</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {filteredEffective.map((entry) => (
                    <tr
                      key={entry.key}
                      className="hover:bg-slate-50/70 dark:hover:bg-slate-800/40 transition-colors"
                    >
                      <td className="py-2 px-3 align-middle">
                        <button
                          type="button"
                          onClick={() => void handleCopyPlaceholder(entry.key)}
                          className="group inline-flex items-center gap-1.5 font-mono font-semibold text-blue-600 dark:text-blue-400 hover:underline cursor-pointer"
                          title={`点击复制 {{${entry.key}}}`}
                        >
                          <span className="truncate max-w-[140px]">{`{{${entry.key}}}`}</span>
                          {copiedKey === entry.key ? (
                            <Check className="h-3 w-3 text-emerald-500 shrink-0" />
                          ) : (
                            <Copy className="h-3 w-3 opacity-0 group-hover:opacity-70 shrink-0" />
                          )}
                        </button>
                      </td>
                      <td className="py-2 px-3 align-middle whitespace-nowrap">
                        {entry.source === 'env_override' ? (
                          <span
                            className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-50 dark:bg-amber-950/50 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800"
                            title={`覆盖全局值: ${entry.overriddenGlobalValue}`}
                          >
                            覆盖全局
                          </span>
                        ) : entry.source === 'env' ? (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold bg-blue-50 dark:bg-blue-950/50 text-blue-700 dark:text-blue-300 border border-blue-200 dark:border-blue-800">
                            当前环境
                          </span>
                        ) : (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border border-slate-200 dark:border-slate-700">
                            全局共享
                          </span>
                        )}
                      </td>
                      <td className="py-2 px-3 font-mono text-slate-700 dark:text-slate-200 break-all align-middle">
                        <span>{entry.value || <span className="text-slate-400 italic">（空）</span>}</span>
                        {entry.source === 'env_override' && entry.overriddenGlobalValue !== undefined && (
                          <div className="text-[10px] text-slate-400 line-through mt-0.5">
                            全局原值：{entry.overriddenGlobalValue || '（空）'}
                          </div>
                        )}
                      </td>
                      <td className="py-2 px-3 text-slate-500 dark:text-slate-400 hidden sm:table-cell align-middle">
                        {entry.description || '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="rounded-xl border border-dashed border-slate-200 dark:border-slate-800 py-10 text-center text-xs text-slate-400">
              {search.trim() ? '未找到匹配的生效变量' : '当前无已启用的生效变量'}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-2 px-5 py-2.5 border-t border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 text-[11px] text-slate-500 dark:text-slate-400 shrink-0">
          <span>
            优先级：当前环境同名变量覆盖全局；敏感密钥与 Token 请在「系统配置」Vault 中管理。
          </span>
          <span className="font-mono tabular-nums shrink-0">
            显示 {currentTotalCount} / {currentSourceCount}
          </span>
        </div>
      </div>
    </div>
  )
}
