import React from 'react'
import { CheckCircle2, Layers, RefreshCw, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { DocSummary, DocSyncMode, DocSyncStatus } from './types'

interface DocSyncModalProps {
  open: boolean
  onClose: () => void
  serviceName: string
  summary: DocSummary | null
  syncStatus: DocSyncStatus | null
  syncMode: DocSyncMode
  onSyncModeChange: (mode: DocSyncMode) => void
  onStartBatchSync: (force: boolean, mode: DocSyncMode) => void
  onCancelBatchSync: () => void
}

export const DocSyncModal: React.FC<DocSyncModalProps> = ({
  open,
  onClose,
  serviceName,
  summary,
  syncStatus,
  syncMode,
  onSyncModeChange,
  onStartBatchSync,
  onCancelBatchSync,
}) => {
  if (!open) return null

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-xs p-4 animate-in fade-in duration-150">
      <div className="w-full max-w-lg rounded-2xl bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 p-6 shadow-2xl space-y-4">
        <div className="flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3">
          <div className="flex items-center gap-2">
            <div className="p-2 rounded-xl bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400">
              <Layers className="h-5 w-5" />
            </div>
            <div>
              <h3 className="font-bold text-slate-900 dark:text-slate-100 text-base">
                {serviceName} 文档批量同步
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                抓取「{serviceName}」官方文档并完成本地结构化解析
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-lg text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
            title="关闭弹窗"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* 当前概况卡片 */}
        <div className="grid grid-cols-3 gap-2.5 p-3 rounded-xl bg-slate-50 dark:bg-slate-850 border border-slate-200/80 dark:border-slate-700 text-center">
          <div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">接口总计</p>
            <p className="text-base font-bold font-mono text-slate-800 dark:text-slate-200">
              {summary?.total_apis ?? '-'}
            </p>
          </div>
          <div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">已同步文档</p>
            <p className="text-base font-bold font-mono text-emerald-600 dark:text-emerald-400">
              {summary?.synced_count ?? 0}
            </p>
          </div>
          <div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">覆盖率</p>
            <p className="text-base font-bold font-mono text-blue-600 dark:text-blue-400">
              {summary?.synced_percent ?? 0}%
            </p>
          </div>
        </div>

        {/* 同步进度指示器 */}
        {syncStatus && (
          <div className="space-y-2 p-3.5 rounded-xl border border-blue-100 dark:border-blue-900/40 bg-blue-50/40 dark:bg-blue-950/30">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-1.5">
                {syncStatus.is_running ? (
                  <>
                    <RefreshCw className="h-3 w-3 animate-spin text-blue-600 dark:text-blue-400" />
                    <span>正在后台同步...</span>
                  </>
                ) : (
                  <>
                    <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                    <span>同步就绪</span>
                  </>
                )}
              </span>
              <span className="font-mono font-bold text-blue-700 dark:text-blue-300">
                {syncStatus.completed} / {syncStatus.total} ({syncStatus.percent}%)
              </span>
            </div>

            <div className="h-2 w-full rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
              <div
                className="h-full bg-gradient-to-r from-blue-500 to-indigo-600 transition-all duration-300 rounded-full"
                style={{ width: `${syncStatus.percent}%` }}
              />
            </div>

            <div className="flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400 pt-0.5">
              <span className="truncate max-w-[280px]">
                {syncStatus.current_name ? `当前: ${syncStatus.current_name}` : '就绪'}
              </span>
              <span>
                成功: {syncStatus.success_count} · 失败: {syncStatus.error_count}
              </span>
            </div>
          </div>
        )}

        {/* 数据源模式选择 */}
        <div className="flex items-center justify-between gap-3 p-2.5 rounded-xl bg-slate-50 dark:bg-slate-850 border border-slate-200/80 dark:border-slate-700 text-xs">
          <div className="flex flex-col min-w-0">
            <span className="font-semibold text-slate-800 dark:text-slate-200">数据源模式选择</span>
            <span className="text-[11px] text-slate-500 dark:text-slate-400">
              静态网页抓取抗封防限频；动态接口体积小解析快
            </span>
          </div>
          <select
            value={syncMode}
            onChange={(e) => onSyncModeChange(e.target.value as DocSyncMode)}
            className="h-7 text-xs rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 text-slate-700 dark:text-slate-200 font-semibold focus:outline-none cursor-pointer shrink-0"
          >
            <option value="auto">智能混合 (优先 API + 回退 HTML)</option>
            <option value="html">静态网页抓取 (HTML 避频控)</option>
            <option value="api">动态接口 (API 详情)</option>
          </select>
        </div>

        {/* 操作按钮 */}
        <div className="flex items-center justify-end gap-2.5 pt-2 border-t border-slate-100 dark:border-slate-800">
          {syncStatus?.is_running ? (
            <Button
              variant="outline"
              onClick={onCancelBatchSync}
              className="border-rose-200 dark:border-rose-800 text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/40 text-xs cursor-pointer"
            >
              终止任务
            </Button>
          ) : (
            <>
              <Button
                variant="outline"
                onClick={() => onStartBatchSync(false, syncMode)}
                className="text-xs border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 cursor-pointer"
              >
                增量同步 (仅未同步项)
              </Button>
              <Button
                onClick={() => onStartBatchSync(true, syncMode)}
                className="text-xs bg-blue-600 hover:bg-blue-500 text-white font-semibold cursor-pointer"
              >
                全量重新同步 (覆盖所有)
              </Button>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
