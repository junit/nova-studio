import React, { useEffect, useMemo, useState } from 'react'
import { Folder, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { KbFolderNode, KbFolderTree } from './types'

interface KbFolderActionModalProps {
  open: boolean
  mode: 'rename' | 'move'
  initialValue: string
  selectedCount?: number
  folderTree?: KbFolderTree
  busy?: boolean
  onClose: () => void
  onConfirm: (value: string) => void | Promise<void>
}

function collectFolderPaths(nodes: KbFolderNode[]): string[] {
  const out: string[] = []
  for (const node of nodes) {
    out.push(node.path)
    if (node.children && node.children.length > 0) {
      out.push(...collectFolderPaths(node.children))
    }
  }
  return out
}

export const KbFolderActionModal: React.FC<KbFolderActionModalProps> = ({
  open,
  mode,
  initialValue,
  selectedCount = 0,
  folderTree,
  busy = false,
  onClose,
  onConfirm,
}) => {
  const [value, setValue] = useState(initialValue)

  useEffect(() => {
    if (open) {
      setValue(initialValue)
    }
  }, [open, initialValue])

  useEffect(() => {
    if (!open) return
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) {
        onClose()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [open, busy, onClose])

  const folderPaths = useMemo(
    () => (folderTree?.folders?.length ? collectFolderPaths(folderTree.folders) : []),
    [folderTree],
  )

  if (!open) return null

  const trimmed = value.trim()
  const isRenameDisabled = mode === 'rename' && !trimmed

  const handleSubmit = () => {
    if (busy || isRenameDisabled) return
    void onConfirm(trimmed)
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={mode === 'rename' ? '重命名目录' : '移动到目录'}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onClose()
      }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-xs"
    >
      <div className="w-full max-w-md space-y-3 rounded-2xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
          {mode === 'rename'
            ? '重命名 / 移动目录'
            : `移动 ${selectedCount} 份文档到目录`}
        </h3>
        <p className="text-[11px] text-slate-500 dark:text-slate-400">
          {mode === 'rename'
            ? '修改后该目录及其所有子目录下的文档路径将一并更新。'
            : '点击下方已有目录快速选择，或手动输入新目录路径（如 ops/runbooks），留空移回根目录。'}
        </p>

        {mode === 'move' && folderPaths.length > 0 && (
          <div className="flex max-h-28 flex-wrap gap-1.5 overflow-y-auto">
            <button
              type="button"
              disabled={busy}
              onClick={() => setValue('')}
              className={`rounded-lg border px-2 py-1 text-[11px] transition-colors cursor-pointer disabled:opacity-50 ${
                trimmed === ''
                  ? 'border-blue-500 bg-blue-50 font-medium text-blue-700 dark:border-blue-500 dark:bg-blue-950/50 dark:text-blue-300'
                  : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
              }`}
            >
              根目录
            </button>
            {folderPaths.map((path) => (
              <button
                key={path}
                type="button"
                disabled={busy}
                onClick={() => setValue(path)}
                className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 font-mono text-[11px] transition-colors cursor-pointer disabled:opacity-50 ${
                  trimmed === path
                    ? 'border-blue-500 bg-blue-50 font-medium text-blue-700 dark:border-blue-500 dark:bg-blue-950/50 dark:text-blue-300'
                    : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-300'
                }`}
              >
                <Folder className="h-2.5 w-2.5 shrink-0 text-amber-500" />
                <span>{path}</span>
              </button>
            ))}
          </div>
        )}

        <input
          type="text"
          autoFocus
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') handleSubmit()
          }}
          placeholder={mode === 'rename' ? '如 运维手册/直播' : '留空移回根目录'}
          className="h-9 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 font-mono text-xs text-slate-900 focus:border-blue-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
        />

        <div className="flex justify-end gap-2 pt-1">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={onClose}
            className="h-8 text-xs cursor-pointer"
          >
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={busy || isRenameDisabled}
            onClick={handleSubmit}
            className="h-8 bg-blue-600 text-xs text-white hover:bg-blue-500 cursor-pointer"
          >
            {busy && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
            {mode === 'rename' ? '确认更新' : '确认移动'}
          </Button>
        </div>
      </div>
    </div>
  )
}
