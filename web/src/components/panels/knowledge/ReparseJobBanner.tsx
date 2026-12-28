import React from 'react'
import { Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { ReparseJobState } from './useReparseJob'

interface ReparseJobBannerProps {
  job: ReparseJobState
  unitLabel?: string
  onCancel?: () => void
  className?: string
}

export const ReparseJobBanner: React.FC<ReparseJobBannerProps> = ({
  job,
  unitLabel = '篇',
  onCancel,
  className = '',
}) => {
  const doneCount = job.completed_docs + job.cancelled_docs
  const totalCount = Math.max(0, job.queued_docs)
  const percent = totalCount > 0 ? Math.min(100, Math.round((doneCount / totalCount) * 100)) : 0

  return (
    <div
      className={`flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-200 bg-sky-50/80 px-3.5 py-2.5 text-xs text-sky-900 dark:border-sky-900/60 dark:bg-sky-950/40 dark:text-sky-200 ${className}`.trim()}
    >
      <div className="flex min-w-0 flex-1 items-center gap-2.5">
        <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-sky-600 dark:text-sky-400" />
        <div className="min-w-0 flex-1 space-y-1">
          <div className="tabular-nums">
            正在后台重解析 {doneCount} / {totalCount} {unitLabel}
            {job.failed_count > 0 ? `（失败 ${job.failed_count} ${unitLabel}）` : ''}
          </div>
          {totalCount > 0 && (
            <div className="h-1 w-full max-w-[220px] overflow-hidden rounded-full bg-sky-200/70 dark:bg-sky-900/70">
              <div
                className="h-full rounded-full bg-sky-600 transition-all duration-300 dark:bg-sky-400"
                style={{ width: `${percent}%` }}
              />
            </div>
          )}
        </div>
      </div>
      {onCancel && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={onCancel}
          className="h-7 shrink-0 border-sky-300 bg-white/80 px-2.5 text-[11px] text-sky-800 hover:bg-sky-100 dark:border-sky-800 dark:bg-slate-900/60 dark:text-sky-200 cursor-pointer"
        >
          取消
        </Button>
      )}
    </div>
  )
}
