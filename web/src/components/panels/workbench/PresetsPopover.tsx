import React, { useEffect, useRef, useState } from 'react'
import { Bookmark, Check, Plus, RefreshCw, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { extractApiError } from '@/lib/http'

export interface WorkbenchPreset {
  preset_id: string
  service_id: string
  api_id: string
  name: string
  description: string
  payload: Record<string, any>
  request_options: Record<string, any>
  created_at: number
  updated_at: number
}

export interface PresetsPopoverProps {
  serviceId: string
  apiId: string
  getCurrentSnapshot: () => { payload: Record<string, any>; request_options: Record<string, any> }
  onApplyPreset: (preset: WorkbenchPreset) => void
  onNotify?: (type: 'success' | 'error' | 'info', message: string) => void
}

export const PresetsPopover: React.FC<PresetsPopoverProps> = ({
  serviceId,
  apiId,
  getCurrentSnapshot,
  onApplyPreset,
  onNotify,
}) => {
  const [open, setOpen] = useState(false)
  const [presets, setPresets] = useState<WorkbenchPreset[]>([])
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [error, setError] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)

  const loadPresets = async () => {
    if (!serviceId || !apiId) return
    setLoading(true)
    setError(null)
    try {
      const res = await fetch(
        `/api/workbench/presets?service_id=${encodeURIComponent(serviceId)}&api_id=${encodeURIComponent(apiId)}`
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '加载用例失败'))
      }
      const data = await res.json()
      setPresets(Array.isArray(data?.data) ? data.data : [])
    } catch (e: any) {
      setError(e?.message || '加载用例失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void loadPresets()
  }, [serviceId, apiId])

  useEffect(() => {
    const onOutside = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    if (open) document.addEventListener('mousedown', onOutside)
    return () => document.removeEventListener('mousedown', onOutside)
  }, [open])

  const handleSave = async (overwritePreset?: WorkbenchPreset) => {
    const targetName = overwritePreset ? overwritePreset.name : name.trim()
    if (!targetName) return
    setSaving(true)
    setError(null)
    try {
      const snap = getCurrentSnapshot()
      const res = await fetch('/api/workbench/presets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          preset_id: overwritePreset?.preset_id,
          service_id: serviceId,
          api_id: apiId,
          name: targetName,
          description: overwritePreset ? overwritePreset.description : description.trim(),
          payload: snap.payload,
          request_options: snap.request_options,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, '保存用例失败'))
      }
      if (!overwritePreset) {
        setName('')
        setDescription('')
      }
      await loadPresets()
      onNotify?.('success', overwritePreset ? `已更新用例「${targetName}」` : `已保存用例「${targetName}」`)
    } catch (e: any) {
      setError(e?.message || '保存用例失败')
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (preset: WorkbenchPreset) => {
    try {
      const res = await fetch(`/api/workbench/presets/${encodeURIComponent(preset.preset_id)}`, {
        method: 'DELETE',
      })
      if (!res.ok) throw new Error(await extractApiError(res, '删除失败'))
      setPresets((prev) => prev.filter((p) => p.preset_id !== preset.preset_id))
      onNotify?.('info', `已删除用例「${preset.name}」`)
    } catch (e: any) {
      setError(e?.message || '删除失败')
    }
  }

  return (
    <div ref={rootRef} className="relative shrink-0">
      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={() => {
          const next = !open
          setOpen(next)
          if (next) void loadPresets()
        }}
        className="h-7 gap-1 text-[11px] font-semibold text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800 cursor-pointer"
        title="保存或切换该接口的调试用例"
      >
        <Bookmark className="h-3 w-3" />
        <span>用例</span>
        {presets.length > 0 && (
          <span className="font-mono text-[10px] px-1 rounded-full bg-slate-100 dark:bg-slate-700 text-slate-600 dark:text-slate-200">
            {presets.length}
          </span>
        )}
      </Button>

      {open && (
        <div className="absolute right-0 mt-1.5 w-80 max-w-[90vw] rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-xl z-50 p-3 space-y-2.5 text-xs">
          <div className="flex items-center justify-between">
            <span className="font-semibold text-slate-800 dark:text-slate-100">
              调试用例 ({presets.length})
            </span>
            <button
              type="button"
              onClick={() => void loadPresets()}
              className="p-1 rounded text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer"
              title="刷新"
            >
              <RefreshCw className={`h-3 w-3 ${loading ? 'animate-spin' : ''}`} />
            </button>
          </div>

          {error && (
            <div className="text-[11px] text-rose-600 dark:text-rose-400 bg-rose-50 dark:bg-rose-950/30 border border-rose-200 dark:border-rose-800 rounded px-2 py-1">
              {error}
            </div>
          )}

          {/* Save current params form */}
          <div className="space-y-1.5 pb-2 border-b border-slate-100 dark:border-slate-800">
            <div className="flex items-center gap-1.5">
              <Input
                value={name}
                onChange={(e) => setName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && name.trim()) void handleSave()
                }}
                placeholder="新用例名称，如 正常下单"
                className="h-7 text-xs flex-1"
              />
              <Button
                type="button"
                size="sm"
                disabled={saving || !name.trim()}
                onClick={() => void handleSave()}
                className="h-7 px-2.5 text-[11px] bg-blue-600 hover:bg-blue-700 text-white cursor-pointer shrink-0 gap-1"
              >
                <Plus className="h-3 w-3" />
                保存
              </Button>
            </div>
            <Input
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="可选说明"
              className="h-7 text-[11px]"
            />
          </div>

          {/* Saved presets list */}
          <div className="max-h-56 overflow-y-auto divide-y divide-slate-100 dark:divide-slate-800">
            {presets.map((p) => (
              <div
                key={p.preset_id}
                className="flex items-center justify-between gap-2 py-1.5 px-1 hover:bg-slate-50 dark:hover:bg-slate-800/60 rounded group"
              >
                <button
                  type="button"
                  onClick={() => {
                    onApplyPreset(p)
                    setOpen(false)
                    onNotify?.('success', `已载入用例「${p.name}」`)
                  }}
                  className="flex-1 min-w-0 text-left cursor-pointer"
                >
                  <div className="font-medium text-slate-800 dark:text-slate-100 truncate">
                    {p.name}
                  </div>
                  {p.description && (
                    <div className="text-[10px] text-slate-400 truncate">{p.description}</div>
                  )}
                </button>
                <div className="flex items-center gap-0.5 shrink-0">
                  <button
                    type="button"
                    onClick={() => void handleSave(p)}
                    className="p-1 rounded text-slate-400 hover:text-blue-600 hover:bg-blue-50 dark:hover:bg-blue-950/30 cursor-pointer"
                    title="用当前参数覆盖此用例"
                  >
                    <Check className="h-3 w-3" />
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleDelete(p)}
                    className="p-1 rounded text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/30 cursor-pointer"
                    title="删除用例"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </div>
              </div>
            ))}
            {presets.length === 0 && !loading && (
              <div className="py-4 text-center text-[11px] text-slate-400">
                暂无保存用例，填好参数后在上方保存即可复用。
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
