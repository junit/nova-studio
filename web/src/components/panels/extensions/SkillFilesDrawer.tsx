import React, { useCallback, useEffect, useRef, useState } from 'react'
import { FolderOpen, Loader2, X } from 'lucide-react'
import { SkillFileBrowser, type SkillVersion } from '../agent/SkillPackagePanel'
import { type ExtAsset, extRequest } from './types'

const STORAGE_KEY = 'nova_skill_files_drawer_width'
const DEFAULT_WIDTH = 860
const MIN_WIDTH = 480
const MAX_WIDTH = 1200

function readSavedWidth(): number {
  try {
    if (typeof localStorage === 'undefined') return DEFAULT_WIDTH
    const raw = Number(localStorage.getItem(STORAGE_KEY))
    if (Number.isFinite(raw) && raw >= MIN_WIDTH && raw <= MAX_WIDTH) return raw
  } catch {
    // Ignore storage errors.
  }
  return DEFAULT_WIDTH
}

interface SkillFilesDrawerProps {
  open: boolean
  asset: ExtAsset | null
  initialVersion?: SkillVersion | null
  onClose: () => void
}

export const SkillFilesDrawer: React.FC<SkillFilesDrawerProps> = ({
  open,
  asset,
  initialVersion = null,
  onClose,
}) => {
  const [width, setWidth] = useState<number>(readSavedWidth)
  const [versions, setVersions] = useState<SkillVersion[]>([])
  const [selectedId, setSelectedId] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [dragging, setDragging] = useState(false)
  const reqEpochRef = useRef(0)

  const clampWidth = useCallback((next: number) => {
    const viewportCap = typeof window !== 'undefined' ? Math.max(MIN_WIDTH, window.innerWidth - 40) : MAX_WIDTH
    return Math.round(Math.min(Math.min(MAX_WIDTH, viewportCap), Math.max(MIN_WIDTH, next)))
  }, [])

  useEffect(() => {
    if (!open || !asset) return
    if (initialVersion) {
      setVersions([initialVersion])
      setSelectedId(initialVersion.id)
      setError('')
      setLoading(false)
      return
    }
    const at = ++reqEpochRef.current
    setLoading(true)
    setError('')
    void extRequest<{ versions: SkillVersion[] }>(`/skill-packages/${encodeURIComponent(asset.id)}/versions`, {
      cache: 'no-store',
    })
      .then((res) => {
        if (at !== reqEpochRef.current) return
        const list = Array.isArray(res?.versions) ? res.versions : []
        setVersions(list)
        const installedId = asset.install?.version_id
        setSelectedId(
          installedId && list.some((v) => v.id === installedId) ? installedId : list[0]?.id || '',
        )
      })
      .catch((err: any) => {
        if (at !== reqEpochRef.current) return
        setVersions([])
        setError(String(err?.message || err))
      })
      .finally(() => {
        if (at === reqEpochRef.current) setLoading(false)
      })
  }, [open, asset, initialVersion])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, onClose])

  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault()
    const startX = event.clientX
    const startWidth = width
    setDragging(true)

    const onMove = (moveEvent: PointerEvent) => {
      setWidth(clampWidth(startWidth + (startX - moveEvent.clientX)))
    }
    const onUp = (upEvent: PointerEvent) => {
      const finalWidth = clampWidth(startWidth + (startX - upEvent.clientX))
      setWidth(finalWidth)
      setDragging(false)
      try {
        localStorage.setItem(STORAGE_KEY, String(finalWidth))
      } catch {
        // Ignore storage errors.
      }
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
  }

  if (!open || !asset) return null

  const activeVersion = versions.find((v) => v.id === selectedId) || versions[0] || null
  const fileCount = activeVersion ? Object.keys(activeVersion.manifest?.files || {}).length : 0

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`${asset.name} 技能文件预览`}
      className="fixed inset-0 z-[60] flex justify-end bg-slate-900/45 backdrop-blur-[1px]"
      onClick={onClose}
    >
      <div
        style={{ width: `min(100vw, ${width}px)` }}
        className="relative flex h-full flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
        onClick={(e) => e.stopPropagation()}
      >
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="调整技能文件抽屉宽度"
          onPointerDown={startResize}
          className={`absolute inset-y-0 left-0 z-10 w-1.5 -translate-x-1/2 cursor-col-resize transition-colors ${
            dragging ? 'bg-blue-500/70' : 'hover:bg-blue-400/60'
          }`}
        />

        <header className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-blue-50 text-blue-600 dark:bg-blue-950/60 dark:text-blue-300">
              <FolderOpen className="h-4 w-4" />
            </span>
            <div className="min-w-0">
              <h2 className="truncate text-sm font-semibold text-slate-900 dark:text-slate-100">
                {asset.name} · 文件浏览器
              </h2>
              <p className="text-[11px] text-slate-500 dark:text-slate-400">
                {fileCount > 0 ? `${fileCount} 个文件` : '加载中'} · 拖拽左边缘可调整宽度
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            {versions.length > 1 && (
              <select
                aria-label="选择预览版本"
                value={selectedId}
                onChange={(e) => setSelectedId(e.target.value)}
                className="h-8 rounded-lg border border-slate-200 bg-white px-2 text-xs text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
              >
                {versions.map((v, idx) => (
                  <option key={v.id} value={v.id}>
                    版本 {versions.length - idx}
                    {idx === 0 ? ' · 最新' : ''}
                    {v.id === asset.install?.version_id ? ' · 已安装' : ''}
                  </option>
                ))}
              </select>
            )}
            <button
              type="button"
              aria-label="关闭文件浏览器"
              onClick={onClose}
              className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200 cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-20 text-xs text-slate-500">
              <Loader2 className="h-4 w-4 animate-spin text-blue-500" />
              正在加载技能版本文件…
            </div>
          ) : error ? (
            <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950/40 dark:text-rose-300">
              {error}
            </div>
          ) : activeVersion ? (
            <SkillFileBrowser
              key={`${asset.id}:${activeVersion.id}`}
              assetId={asset.id}
              version={activeVersion}
            />
          ) : (
            <p className="py-12 text-center text-xs text-slate-500">此技能暂无可预览的版本。</p>
          )}
        </div>
      </div>
    </div>
  )
}
