import React, { useEffect, useRef } from 'react'
import { motion } from 'framer-motion'
import {
  ChevronDown,
  Clock,
  Download,
  Eye,
  Maximize2,
  Minimize2,
  Pause,
  Play,
  RotateCcw,
  Square,
  Terminal,
  Trash2,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { LogItem } from '@/stores/batchStore'

interface BatchStreamTerminalProps {
  activeTaskId: string | null
  isDryRun: boolean
  isRunning: boolean
  isPaused: boolean
  itemsCount: number
  failedItemsCount: number
  progress: {
    current: number
    total: number
    percent: number
    success: number
    failed: number
  }
  logs: LogItem[]
  isMaximized: boolean
  onDryRunChange: (dry: boolean) => void
  onStart: () => void
  onPause: () => void
  onResume: () => void
  onRequestStop: () => void
  onRetryFailed: () => void
  onExportCsv: (onlyFailed: boolean) => void
  onOpenHistory: () => void
  onClearLogs: () => void
  onToggleHeight: () => void
  onCollapse: () => void
}

export const BatchStreamTerminal: React.FC<BatchStreamTerminalProps> = ({
  activeTaskId,
  isDryRun,
  isRunning,
  isPaused,
  itemsCount,
  failedItemsCount,
  progress,
  logs,
  isMaximized,
  onDryRunChange,
  onStart,
  onPause,
  onResume,
  onRequestStop,
  onRetryFailed,
  onExportCsv,
  onOpenHistory,
  onClearLogs,
  onToggleHeight,
  onCollapse,
}) => {
  const logContainerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (logContainerRef.current) {
      logContainerRef.current.scrollTop = logContainerRef.current.scrollHeight
    }
  }, [logs])

  return (
    <div className="flex h-full flex-col bg-slate-50/80 dark:bg-slate-950 text-slate-800 dark:text-slate-100 overflow-hidden border-t border-slate-200/80 dark:border-slate-800/90">
      <div
        onDoubleClick={onToggleHeight}
        title="双击在展开/还原终端高度之间切换"
        className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 dark:border-slate-800 bg-white/95 dark:bg-slate-900/90 px-4 py-2 select-none shadow-2xs cursor-pointer"
      >
        <div className="flex items-center gap-2">
          <Terminal className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
          <span className="font-mono text-xs font-bold text-slate-800 dark:text-slate-200">
            实时流式终端日志 (SSE Stream)
          </span>
          {activeTaskId && (
            <Badge
              variant="outline"
              className="font-mono text-[10px] text-slate-500 dark:text-slate-400 border-slate-200 dark:border-slate-700"
            >
              ID: {activeTaskId}
            </Badge>
          )}
          {isDryRun && (
            <Badge
              variant="outline"
              className="font-mono text-[10px] text-violet-700 dark:text-violet-300 border-violet-200 dark:border-violet-700/60 bg-violet-50 dark:bg-violet-950/40"
            >
              <Eye className="h-2.5 w-2.5 mr-1 text-violet-600 dark:text-violet-400 inline" />
              预览模式
            </Badge>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label
            onClick={(e) => e.stopPropagation()}
            className="flex items-center gap-1.5 cursor-pointer select-none text-xs text-slate-600 dark:text-slate-300 mr-1"
          >
            <input
              type="checkbox"
              checked={isDryRun}
              onChange={(e) => onDryRunChange(e.target.checked)}
              disabled={isRunning}
              className="rounded border-slate-300 dark:border-slate-700 h-3.5 w-3.5 cursor-pointer accent-violet-600"
            />
            <span className={isDryRun ? 'text-violet-700 dark:text-violet-300 font-semibold' : 'text-slate-500 dark:text-slate-400'}>
              预览模式
            </span>
          </label>

          {!isRunning ? (
            <Button
              size="sm"
              onClick={(e) => {
                e.stopPropagation()
                onStart()
              }}
              disabled={itemsCount === 0}
              className={`h-7 gap-1 px-3 text-xs text-white shadow-xs cursor-pointer ${
                isDryRun ? 'bg-violet-600 hover:bg-violet-700' : 'bg-emerald-600 hover:bg-emerald-700'
              }`}
            >
              {isDryRun ? (
                <>
                  <Eye className="h-3 w-3" />
                  <span>模拟执行</span>
                </>
              ) : (
                <>
                  <Play className="h-3 w-3 fill-current" />
                  <span>开始批量调用</span>
                </>
              )}
            </Button>
          ) : (
            <>
              {!isPaused ? (
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={(e) => {
                    e.stopPropagation()
                    onPause()
                  }}
                  className="h-7 gap-1 px-3 text-xs bg-amber-500/10 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800 cursor-pointer"
                >
                  <Pause className="h-3 w-3" />
                  <span>暂停</span>
                </Button>
              ) : (
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={(e) => {
                    e.stopPropagation()
                    onResume()
                  }}
                  className="h-7 gap-1 px-3 text-xs bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800 cursor-pointer"
                >
                  <Play className="h-3 w-3 fill-current" />
                  <span>继续</span>
                </Button>
              )}
              <Button
                variant="destructive"
                size="sm"
                onClick={(e) => {
                  e.stopPropagation()
                  onRequestStop()
                }}
                className="h-7 gap-1 px-3 text-xs cursor-pointer"
              >
                <Square className="h-3 w-3 fill-current" />
                <span>强制终止</span>
              </Button>
            </>
          )}

          {!isRunning && failedItemsCount > 0 && (
            <Button
              size="sm"
              onClick={(e) => {
                e.stopPropagation()
                onRetryFailed()
              }}
              className="h-7 gap-1 px-2.5 text-xs bg-rose-600 hover:bg-rose-500 text-white cursor-pointer"
            >
              <RotateCcw className="h-3 w-3" />
              <span>重试失败项 ({failedItemsCount})</span>
            </Button>
          )}

          {activeTaskId && progress.failed > 0 && (
            <Button
              variant="outline"
              size="sm"
              onClick={(e) => {
                e.stopPropagation()
                onExportCsv(true)
              }}
              className="h-7 gap-1 px-2.5 text-xs text-rose-700 dark:text-rose-300 border-rose-300 dark:border-rose-800 cursor-pointer"
            >
              <Download className="h-3 w-3" />
              <span>导出失败 CSV</span>
            </Button>
          )}

          {activeTaskId && (
            <Button
              variant="outline"
              size="sm"
              onClick={(e) => {
                e.stopPropagation()
                onExportCsv(false)
              }}
              className="h-7 gap-1 px-2.5 text-xs cursor-pointer"
            >
              <Download className="h-3 w-3" />
              <span>导出对账 CSV</span>
            </Button>
          )}

          {activeTaskId && (
            <Button
              variant="outline"
              size="sm"
              onClick={(e) => {
                e.stopPropagation()
                onOpenHistory()
              }}
              className="h-7 gap-1 px-2.5 text-xs text-blue-700 dark:text-blue-300 border-blue-300 dark:border-blue-800 cursor-pointer"
            >
              <Clock className="h-3 w-3 text-amber-500" />
              <span>查看历史</span>
            </Button>
          )}

          <Button
            variant="ghost"
            size="sm"
            onClick={(e) => {
              e.stopPropagation()
              onClearLogs()
            }}
            title="清空终端屏幕"
            className="h-7 text-xs text-slate-400 hover:text-slate-700 p-1.5 cursor-pointer"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </Button>

          <Button
            variant="ghost"
            size="sm"
            onClick={(e) => {
              e.stopPropagation()
              onToggleHeight()
            }}
            title={isMaximized ? '还原高度' : '最大化终端高度'}
            className="h-7 text-xs text-slate-400 hover:text-slate-700 p-1.5 cursor-pointer"
          >
            {isMaximized ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
          </Button>

          <Button
            variant="ghost"
            size="sm"
            onClick={(e) => {
              e.stopPropagation()
              onCollapse()
            }}
            title="收起控制台到底部状态栏"
            className="h-7 text-xs text-slate-400 hover:text-slate-700 p-1.5 cursor-pointer"
          >
            <ChevronDown className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>

      <div className="flex items-center justify-between border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-900/50 px-4 py-1.5 font-mono text-xs">
        <div className="flex items-center gap-4">
          <span className="text-slate-500 dark:text-slate-400">
            进度: <strong className="text-slate-900 dark:text-white">{progress.percent}%</strong> ({progress.current}/{progress.total})
          </span>
          <span className="text-emerald-600 dark:text-emerald-400">
            成功: <strong>{progress.success}</strong>
          </span>
          <span className={progress.failed > 0 ? 'text-rose-600 dark:text-rose-400 font-bold' : 'text-slate-400'}>
            失败: <strong>{progress.failed}</strong>
          </span>
        </div>
        <div className="w-48 h-2 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden relative">
          <motion.div
            className="h-full bg-gradient-to-r from-blue-500 to-emerald-500"
            initial={{ width: 0 }}
            animate={{ width: `${progress.percent}%` }}
            transition={{ ease: 'easeOut', duration: 0.2 }}
          />
        </div>
      </div>

      <div
        ref={logContainerRef}
        className="flex-1 overflow-y-auto p-4 font-mono text-xs space-y-1.5 select-text bg-slate-50/50 dark:bg-slate-950/70"
      >
        {logs.length === 0 ? (
          <div className="flex h-full items-center justify-center text-slate-400 dark:text-slate-600">
            <span>等待批量调用任务执行...</span>
          </div>
        ) : (
          logs.map((log) => {
            let tagClass =
              'text-blue-700 bg-blue-50 border-blue-200 dark:text-blue-400 dark:bg-blue-950/60 dark:border-blue-800/60'
            if (log.tag === 'SUCCESS')
              tagClass =
                'text-emerald-700 bg-emerald-50 border-emerald-200 dark:text-emerald-400 dark:bg-emerald-950/60 dark:border-emerald-800/60'
            if (log.tag === 'FAILED')
              tagClass =
                'text-rose-700 bg-rose-50 border-rose-200 dark:text-rose-400 dark:bg-rose-950/60 dark:border-rose-800/60'
            if (log.tag === 'WARN')
              tagClass =
                'text-amber-700 bg-amber-50 border-amber-200 dark:text-amber-400 dark:bg-amber-950/60 dark:border-amber-800/60'

            return (
              <div key={log.id} className="flex items-start gap-2.5 leading-relaxed">
                <span className="text-slate-400 dark:text-slate-500 shrink-0 text-[11px]">
                  {log.time}
                </span>
                <span className={`rounded px-1.5 py-0.2 text-[10px] font-bold border shrink-0 ${tagClass}`}>
                  {log.tag}
                </span>
                {log.protocolId && (
                  <span className="rounded px-1 py-0.2 text-[10px] font-mono shrink-0 border border-slate-200 dark:border-slate-700 bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400">
                    {log.protocolId}
                  </span>
                )}
                {log.httpStatus != null && (
                  <span
                    className={`rounded px-1 py-0.2 text-[10px] font-mono shrink-0 border ${
                      log.httpStatus >= 200 && log.httpStatus < 300
                        ? 'text-emerald-700 bg-emerald-50 border-emerald-200 dark:text-emerald-300 dark:bg-emerald-950/40 dark:border-emerald-800'
                        : 'text-rose-700 bg-rose-50 border-rose-200 dark:text-rose-300 dark:bg-rose-950/40 dark:border-rose-800'
                    }`}
                  >
                    HTTP {log.httpStatus}
                  </span>
                )}
                <span className="text-slate-800 dark:text-slate-200 break-all flex-1">
                  {log.msg}
                </span>
                {log.cost !== undefined && (
                  <span className="text-slate-400 dark:text-slate-500 text-[10px] shrink-0 font-mono">
                    {log.cost}ms
                  </span>
                )}
              </div>
            )
          })
        )}
      </div>
    </div>
  )
}
