import React from 'react'
import { ArrowRight, Radar, X } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { ProactiveSuggestionItem } from './types'

interface ProactiveSuggestionsBannerProps {
  suggestions: ProactiveSuggestionItem[]
  busySuggestionId?: string | null
  chatContainerWidthClass: string
  onAccept: (suggestion: ProactiveSuggestionItem) => Promise<void> | void
  onDismiss: (suggestionId: string) => Promise<void> | void
}

const SEVERITY_STYLES: Record<string, { label: string; className: string }> = {
  urgent: {
    label: '紧急',
    className: 'border-rose-300 dark:border-rose-800 text-rose-700 dark:text-rose-300 bg-rose-50 dark:bg-rose-950/60',
  },
  warning: {
    label: '提醒',
    className: 'border-amber-300 dark:border-amber-800 text-amber-700 dark:text-amber-300 bg-amber-50 dark:bg-amber-950/60',
  },
  info: {
    label: '建议',
    className: 'border-sky-300 dark:border-sky-800 text-sky-700 dark:text-sky-300 bg-white/85 dark:bg-slate-900/60',
  },
}

export const ProactiveSuggestionsBanner: React.FC<ProactiveSuggestionsBannerProps> = ({
  suggestions,
  busySuggestionId = null,
  chatContainerWidthClass,
  onAccept,
  onDismiss,
}) => {
  if (!suggestions || suggestions.length === 0) return null

  const active = suggestions[0]
  const isBusy = busySuggestionId === active.suggestion_id
  const sev = SEVERITY_STYLES[active.severity] || SEVERITY_STYLES.info

  return (
    <div className="px-4 sm:px-6 pb-2">
      <div className={`${chatContainerWidthClass} mx-auto`}>
        <div className="rounded-xl border border-amber-200/90 dark:border-amber-800/70 bg-amber-50/75 dark:bg-amber-950/30 px-3.5 py-2.5 shadow-2xs">
          <div className="flex flex-wrap items-start justify-between gap-2.5">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex items-center gap-1.5 flex-wrap">
                <Radar className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400 shrink-0" />
                <Badge variant="outline" className={`text-[10px] px-1.5 py-0 ${sev.className}`}>
                  巡检{sev.label}
                </Badge>
                <span className="text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
                  {active.title}
                </span>
                {suggestions.length > 1 && (
                  <span className="text-[10px] text-slate-500 dark:text-slate-400">
                    1 / {suggestions.length}
                  </span>
                )}
              </div>
              {active.why && (
                <p className="text-[11px] text-slate-600 dark:text-slate-300 line-clamp-2 leading-relaxed">
                  {active.why}
                </p>
              )}
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              <Button
                size="sm"
                variant="outline"
                disabled={isBusy}
                onClick={() => void onDismiss(active.suggestion_id)}
                className="h-7 px-2.5 text-[11px] rounded-lg border-slate-200 dark:border-slate-700 bg-white/80 dark:bg-slate-900/60 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 gap-1 cursor-pointer"
                title="忽略该建议，后续巡检不再重复提醒"
              >
                <X className="h-3 w-3" />
                <span>忽略</span>
              </Button>
              <Button
                size="sm"
                disabled={isBusy}
                onClick={() => void onAccept(active)}
                className="h-7 px-2.5 text-[11px] rounded-lg bg-amber-600 hover:bg-amber-700 text-white gap-1 cursor-pointer"
              >
                <span>立即处理</span>
                <ArrowRight className="h-3 w-3" />
              </Button>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
