import React, { useEffect } from 'react'
import { AlertTriangle, Bot, Layers, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { ModelUsageInfo } from '@/lib/model-registry'

interface Props {
  open: boolean
  modelLabel: string
  usage: ModelUsageInfo | null
  onClose: () => void
  onGoToDefaults?: () => void
}

export const ModelUsageConflictDialog: React.FC<Props> = ({
  open,
  modelLabel,
  usage,
  onClose,
  onGoToDefaults,
}) => {
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open || !usage) return null

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="无法删除正在使用的模型"
      onClick={onClose}
      className="fixed inset-0 z-[70] flex items-center justify-center bg-slate-950/40 p-4 backdrop-blur-[1px]"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-md rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 p-4 dark:border-slate-800">
          <div className="flex items-center gap-2.5">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-amber-50 text-amber-600 dark:bg-amber-950/50 dark:text-amber-400">
              <AlertTriangle className="h-4 w-4" />
            </span>
            <div>
              <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                模型正在使用中
              </h3>
              <p className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
                请先更换引用后再删除「<span className="font-mono">{modelLabel}</span>」
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="cursor-pointer rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3 p-4 text-xs">
          {usage.roles.length > 0 && (
            <div className="rounded-xl border border-slate-200/80 bg-slate-50/60 p-3 dark:border-slate-800 dark:bg-slate-950/50">
              <div className="mb-2 flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
                <Layers className="h-3.5 w-3.5 text-blue-500" />
                <span>全局默认角色</span>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {usage.roles.map((role) => (
                  <span
                    key={role}
                    className="rounded-md border border-blue-200/80 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700 dark:border-blue-900/60 dark:bg-blue-950/40 dark:text-blue-300"
                  >
                    {role}
                  </span>
                ))}
              </div>
            </div>
          )}

          {usage.bots.length > 0 && (
            <div className="rounded-xl border border-slate-200/80 bg-slate-50/60 p-3 dark:border-slate-800 dark:bg-slate-950/50">
              <div className="mb-2 flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
                <Bot className="h-3.5 w-3.5 text-indigo-500" />
                <span>绑定此模型的智能体（{usage.bots.length}）</span>
              </div>
              <ul className="space-y-1 text-[11px] text-slate-600 dark:text-slate-300">
                {usage.bots.map((bot) => (
                  <li key={bot.id} className="flex items-center justify-between gap-2">
                    <span className="truncate font-medium">{bot.name}</span>
                    <span className="font-mono text-[10px] text-slate-400">{bot.id}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-slate-100 p-3.5 dark:border-slate-800">
          {usage.roles.length > 0 && onGoToDefaults && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-8 text-xs cursor-pointer"
              onClick={() => {
                onClose()
                onGoToDefaults()
              }}
            >
              前往默认角色配置
            </Button>
          )}
          <Button type="button" size="sm" className="h-8 text-xs cursor-pointer" onClick={onClose}>
            知道了
          </Button>
        </div>
      </div>
    </div>
  )
}
