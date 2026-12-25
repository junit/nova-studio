import React, { useEffect, useMemo, useState } from 'react'
import { CheckCircle2, ChevronDown, Circle, ListTodo, Loader2, XCircle } from 'lucide-react'
import type { PlanTodoItem } from './types'

interface AgentPlanCardProps {
  todos: PlanTodoItem[]
  isStreaming?: boolean
}

export const AgentPlanCard: React.FC<AgentPlanCardProps> = ({ todos, isStreaming = false }) => {
  const hasInProgress = todos.some((item) => item.status === 'in_progress')
  const [expanded, setExpanded] = useState<boolean>(isStreaming || hasInProgress)
  const [userToggled, setUserToggled] = useState<boolean>(false)

  useEffect(() => {
    if (userToggled) return
    if (isStreaming) {
      setExpanded(true)
    } else if (!hasInProgress) {
      setExpanded(false)
    }
  }, [isStreaming, hasInProgress, userToggled])

  const stats = useMemo(() => {
    const active = todos.filter((item) => item.status !== 'cancelled')
    const completed = active.filter((item) => item.status === 'completed').length
    const total = active.length
    const pct = total > 0 ? Math.round((completed / total) * 100) : 0
    return { completed, total, pct }
  }, [todos])

  if (!todos || todos.length === 0) return null

  const isExpanded = isStreaming ? true : expanded

  return (
    <div className="rounded-lg border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/50 overflow-hidden min-w-0 max-w-full">
      <button
        type="button"
        onClick={() => {
          setUserToggled(true)
          setExpanded((prev) => !prev)
        }}
        className="w-full flex items-center justify-between gap-3 px-3 py-2 text-left hover:bg-slate-100/70 dark:hover:bg-slate-800/40 transition-colors cursor-pointer"
      >
        <div className="flex items-center gap-2 min-w-0">
          <ListTodo className="h-3.5 w-3.5 text-blue-600 dark:text-blue-400 shrink-0" />
          <span className="text-xs font-semibold text-slate-800 dark:text-slate-100 truncate">
            任务计划
          </span>
          <span className="text-[11px] text-slate-500 dark:text-slate-400 font-mono shrink-0">
            已完成 {stats.completed}/{stats.total}
          </span>
        </div>

        <div className="flex items-center gap-2.5 shrink-0">
          <div className="hidden sm:block w-20 h-1.5 rounded-full bg-slate-200 dark:bg-slate-700 overflow-hidden">
            <div
              className="h-full rounded-full bg-emerald-500 dark:bg-emerald-400 transition-all duration-300"
              style={{ width: `${stats.pct}%` }}
            />
          </div>
          {!isStreaming && (
            <ChevronDown
              className={`h-3.5 w-3.5 text-slate-400 transition-transform duration-200 ${
                isExpanded ? 'rotate-180' : ''
              }`}
            />
          )}
        </div>
      </button>

      {isExpanded && (
        <ul className="border-t border-slate-200/70 dark:border-slate-800 px-3 py-2 space-y-1.5">
          {todos.map((item) => {
            const isDone = item.status === 'completed'
            const isRunning = item.status === 'in_progress'
            const isCancelled = item.status === 'cancelled'
            return (
              <li key={item.id} className="flex items-start gap-2 text-xs leading-relaxed min-w-0">
                <span className="mt-0.5 shrink-0">
                  {isDone ? (
                    <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                  ) : isRunning ? (
                    <Loader2 className="h-3.5 w-3.5 text-blue-500 animate-spin" />
                  ) : isCancelled ? (
                    <XCircle className="h-3.5 w-3.5 text-slate-400" />
                  ) : (
                    <Circle className="h-3.5 w-3.5 text-slate-300 dark:text-slate-600" />
                  )}
                </span>
                <div className="min-w-0 flex-1">
                  <span
                    className={
                      isCancelled
                        ? 'text-slate-400 dark:text-slate-500 line-through'
                        : isDone
                        ? 'text-slate-600 dark:text-slate-300'
                        : isRunning
                        ? 'text-slate-900 dark:text-slate-100 font-medium'
                        : 'text-slate-700 dark:text-slate-300'
                    }
                  >
                    {item.content}
                  </span>
                  {item.note && (
                    <span className="ml-1.5 text-[11px] text-slate-400 dark:text-slate-500">
                      — {item.note}
                    </span>
                  )}
                </div>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
