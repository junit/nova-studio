import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Bookmark, Check, Clock, Plus, RefreshCw, Search, Trash2, X } from 'lucide-react'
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

function formatUpdatedAt(ts?: number): string {
  if (!ts || !Number.isFinite(ts)) return ''
  const ms = ts > 1e12 ? ts : ts * 1000
  const date = new Date(ms)
  if (Number.isNaN(date.getTime())) return ''
  const diffSec = Math.floor((Date.now() - ms) / 1000)
  if (diffSec < 60) return '刚刚'
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`
  return `${date.getMonth() + 1}/${date.getDate()} ${String(date.getHours()).padStart(2, '0')}:${String(
    date.getMinutes()
  ).padStart(2, '0')}`
}

const POPOVER_WIDTH = 352
const VIEWPORT_MARGIN = 12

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
  const [search, setSearch] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [position, setPosition] = useState<{ top: number; left: number; width: number }>({
    top: 0,
    left: 0,
    width: POPOVER_WIDTH,
  })

  const triggerRef = useRef<HTMLDivElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)
  const loadEpochRef = useRef(0)
  const loadAbortRef = useRef<AbortController | null>(null)

  const updatePosition = useCallback(() => {
    const el = triggerRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    const vw = window.innerWidth
    const vh = window.innerHeight
    const width = Math.min(POPOVER_WIDTH, vw - VIEWPORT_MARGIN * 2)

    // Default right-aligned to trigger button, clamped inside viewport
    let left = rect.right - width
    if (left < VIEWPORT_MARGIN) left = VIEWPORT_MARGIN
    if (left + width > vw - VIEWPORT_MARGIN) left = vw - width - VIEWPORT_MARGIN

    // Prefer opening below trigger; flip above if bottom space is tight
    const estimatedHeight = popoverRef.current?.offsetHeight || 360
    let top = rect.bottom + 6
    if (top + estimatedHeight > vh - VIEWPORT_MARGIN && rect.top - estimatedHeight - 6 > VIEWPORT_MARGIN) {
      top = rect.top - estimatedHeight - 6
    } else if (top + estimatedHeight > vh - VIEWPORT_MARGIN) {
      top = Math.max(VIEWPORT_MARGIN, vh - estimatedHeight - VIEWPORT_MARGIN)
    }

    setPosition({ top, left, width })
  }, [])

  const loadPresets = useCallback(async () => {
    if (!serviceId || !apiId) return
    loadAbortRef.current?.abort()
    const controller = new AbortController()
    loadAbortRef.current = controller
    const epoch = ++loadEpochRef.current
    setLoading(true)
    setError(null)
    try {
      const res = await fetch(
        `/api/workbench/presets?service_id=${encodeURIComponent(serviceId)}&api_id=${encodeURIComponent(apiId)}`,
        { signal: controller.signal }
      )
      if (!res.ok) {
        throw new Error(await extractApiError(res, '加载用例失败'))
      }
      const data = await res.json()
      if (epoch !== loadEpochRef.current || controller.signal.aborted) return
      setPresets(Array.isArray(data?.data) ? data.data : [])
    } catch (e: any) {
      if (e?.name === 'AbortError' || epoch !== loadEpochRef.current) return
      setError(e?.message || '加载用例失败')
    } finally {
      if (epoch === loadEpochRef.current) {
        setLoading(false)
      }
    }
  }, [serviceId, apiId])

  useEffect(() => {
    setOpen(false)
    setName('')
    setDescription('')
    setSearch('')
    setError(null)
    void loadPresets()
    return () => {
      loadAbortRef.current?.abort()
    }
  }, [loadPresets])

  useLayoutEffect(() => {
    if (!open) return
    updatePosition()
    const raf = requestAnimationFrame(updatePosition)
    return () => cancelAnimationFrame(raf)
  }, [open, presets.length, error, updatePosition])

  useEffect(() => {
    if (!open) return
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as Node
      if (triggerRef.current?.contains(target)) return
      if (popoverRef.current?.contains(target)) return
      setOpen(false)
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    const onViewportChange = () => updatePosition()

    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    window.addEventListener('resize', onViewportChange)
    window.addEventListener('scroll', onViewportChange, true)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('resize', onViewportChange)
      window.removeEventListener('scroll', onViewportChange, true)
    }
  }, [open, updatePosition])

  const filteredPresets = useMemo(() => {
    const q = search.trim().toLowerCase()
    if (!q) return presets
    return presets.filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        (p.description || '').toLowerCase().includes(q)
    )
  }, [presets, search])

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
      onNotify?.(
        'success',
        overwritePreset ? `已更新用例「${targetName}」` : `已保存用例「${targetName}」`
      )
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

  const popoverContent = open ? (
    <div
      ref={popoverRef}
      role="dialog"
      aria-label="调试用例"
      style={{
        position: 'fixed',
        top: `${position.top}px`,
        left: `${position.left}px`,
        width: `${position.width}px`,
      }}
      className="z-[70] rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden text-xs text-slate-800 dark:text-slate-100"
    >
      {/* Header */}
      <div className="flex items-center justify-between px-3 py-2.5 border-b border-slate-100 dark:border-slate-800 bg-slate-50/80 dark:bg-slate-950/60">
        <div className="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Bookmark className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400" />
          <span>调试用例</span>
          <span className="font-mono text-[10px] px-1.5 py-0.2 rounded-full bg-slate-200/70 dark:bg-slate-800 text-slate-600 dark:text-slate-300">
            {presets.length}
          </span>
        </div>
        <div className="flex items-center gap-0.5">
          <button
            type="button"
            onClick={() => void loadPresets()}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer"
            title="刷新用例列表"
          >
            <RefreshCw className={`h-3 w-3 ${loading ? 'animate-spin' : ''}`} />
          </button>
          <button
            type="button"
            onClick={() => setOpen(false)}
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-200/60 dark:hover:bg-slate-800 cursor-pointer"
            title="关闭"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <div className="p-3 space-y-2.5">
        {error && (
          <div className="text-[11px] text-rose-600 dark:text-rose-400 bg-rose-50 dark:bg-rose-950/30 border border-rose-200 dark:border-rose-800 rounded-lg px-2.5 py-1.5">
            {error}
          </div>
        )}

        {/* Save current request form */}
        <div className="space-y-1.5 p-2.5 rounded-lg bg-slate-50/90 dark:bg-slate-850 border border-slate-200/80 dark:border-slate-800">
          <div className="text-[10px] font-semibold text-slate-500 dark:text-slate-400">
            保存当前参数为用例
          </div>
          <div className="flex items-center gap-1.5">
            <Input
              value={name}
              onChange={(e) => setName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && name.trim()) void handleSave()
              }}
              placeholder="用例名称，如 正常下单"
              className="h-7 text-xs flex-1 bg-white dark:bg-slate-900"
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
            onKeyDown={(e) => {
              if (e.key === 'Enter' && name.trim()) void handleSave()
            }}
            placeholder="可选说明（场景/预期结果）"
            className="h-7 text-[11px] bg-white dark:bg-slate-900"
          />
        </div>

        {/* Search when >= 4 presets */}
        {presets.length >= 4 && (
          <div className="relative">
            <Search className="absolute left-2.5 top-2 h-3 w-3 text-slate-400 pointer-events-none" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="筛选用例..."
              className="h-7 pl-7 pr-6 text-[11px]"
            />
            {search && (
              <button
                type="button"
                onClick={() => setSearch('')}
                className="absolute right-2 top-2 text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 cursor-pointer"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>
        )}

        {/* Saved presets list */}
        <div className="max-h-60 overflow-y-auto space-y-1">
          {filteredPresets.map((p) => {
            const updatedLabel = formatUpdatedAt(p.updated_at || p.created_at)
            return (
              <div
                key={p.preset_id}
                className="flex items-start justify-between gap-2 p-2 rounded-lg border border-transparent hover:border-slate-200/80 dark:hover:border-slate-750 hover:bg-slate-50 dark:hover:bg-slate-800/70 transition-colors group"
              >
                <button
                  type="button"
                  onClick={() => {
                    onApplyPreset(p)
                    setOpen(false)
                    onNotify?.('success', `已载入用例「${p.name}」`)
                  }}
                  className="flex-1 min-w-0 text-left cursor-pointer space-y-0.5"
                  title="点击载入该用例参数"
                >
                  <div className="font-medium text-slate-800 dark:text-slate-100 truncate">
                    {p.name}
                  </div>
                  {p.description && (
                    <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                      {p.description}
                    </div>
                  )}
                  {updatedLabel && (
                    <div className="flex items-center gap-1 text-[10px] text-slate-400">
                      <Clock className="h-2.5 w-2.5" />
                      <span>更新于 {updatedLabel}</span>
                    </div>
                  )}
                </button>
                <div className="flex items-center gap-0.5 shrink-0 pt-0.5">
                  <button
                    type="button"
                    disabled={saving}
                    onClick={() => void handleSave(p)}
                    className="p-1 rounded-md text-slate-400 hover:text-blue-600 dark:hover:text-blue-400 hover:bg-blue-50 dark:hover:bg-blue-950/40 cursor-pointer disabled:opacity-40"
                    title="用当前参数覆盖更新此用例"
                  >
                    <Check className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleDelete(p)}
                    className="p-1 rounded-md text-slate-400 hover:text-rose-600 dark:hover:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40 cursor-pointer"
                    title="删除用例"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            )
          })}

          {loading && presets.length === 0 && (
            <div className="py-6 text-center text-[11px] text-slate-400">加载用例中...</div>
          )}

          {!loading && presets.length === 0 && (
            <div className="py-5 px-2 text-center rounded-lg border border-dashed border-slate-200 dark:border-slate-800 text-[11px] text-slate-400 leading-relaxed">
              暂无保存用例
              <div className="mt-0.5 text-[10px]">在上方输入名称即可保存当前请求参数供后续复用。</div>
            </div>
          )}

          {!loading && presets.length > 0 && filteredPresets.length === 0 && (
            <div className="py-4 text-center text-[11px] text-slate-400">未找到匹配的用例</div>
          )}
        </div>
      </div>
    </div>
  ) : null

  return (
    <div ref={triggerRef} className="relative shrink-0">
      <Button
        type="button"
        variant="outline"
        size="sm"
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => {
          const next = !open
          setOpen(next)
          if (next) void loadPresets()
        }}
        className={`h-7 gap-1 text-[11px] font-semibold cursor-pointer ${
          open
            ? 'border-blue-300 dark:border-blue-700 bg-blue-50 dark:bg-blue-950/50 text-blue-700 dark:text-blue-300'
            : 'text-slate-700 dark:text-slate-300 border-slate-200 dark:border-slate-750 bg-white dark:bg-slate-800'
        }`}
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

      {popoverContent && typeof document !== 'undefined'
        ? createPortal(popoverContent, document.body)
        : null}
    </div>
  )
}
