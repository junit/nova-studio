import React, { useMemo, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  Layers,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  Timer,
  X,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { copyText } from '@/lib/clipboard'
import type {
  DocSummary,
  DocSyncErrorItem,
  DocSyncMode,
  DocSyncStatus,
} from './types'

const CATEGORY_META: Record<string, { label: string; className: string }> = {
  rate_limited: {
    label: '频控限流 (567/429)',
    className:
      'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/50 dark:text-amber-300 dark:border-amber-800',
  },
  timeout: {
    label: '请求超时',
    className:
      'bg-orange-50 text-orange-700 border-orange-200 dark:bg-orange-950/50 dark:text-orange-300 dark:border-orange-800',
  },
  network: {
    label: '网络异常',
    className:
      'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800',
  },
  not_found: {
    label: '文档下线/404',
    className:
      'bg-slate-100 text-slate-700 border-slate-300 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
  },
  server_error: {
    label: '服务端 5xx',
    className:
      'bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/50 dark:text-rose-300 dark:border-rose-800',
  },
  parse_error: {
    label: '解析异常',
    className:
      'bg-purple-50 text-purple-700 border-purple-200 dark:bg-purple-950/50 dark:text-purple-300 dark:border-purple-800',
  },
  unknown: {
    label: '其它错误',
    className:
      'bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700',
  },
}

interface DocSyncModalProps {
  open: boolean
  onClose: () => void
  serviceName: string
  summary: DocSummary | null
  syncStatus: DocSyncStatus | null
  syncMode: DocSyncMode
  onSyncModeChange: (mode: DocSyncMode) => void
  concurrency: number
  onConcurrencyChange: (val: number) => void
  onStartBatchSync: (force: boolean, mode: DocSyncMode, concurrency: number) => void
  onRetryFailed: (targetApiIds?: string[], opts?: { mode?: DocSyncMode; concurrency?: number }) => void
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
  concurrency,
  onConcurrencyChange,
  onStartBatchSync,
  onRetryFailed,
  onCancelBatchSync,
}) => {
  const [selectedCategory, setSelectedCategory] = useState<string>('all')
  const [copiedNotice, setCopiedNotice] = useState(false)
  const [showAdvancedOptions, setShowAdvancedOptions] = useState(false)

  const errors = syncStatus?.errors || []
  const errorSummary = useMemo(() => {
    if (syncStatus?.error_summary && Object.keys(syncStatus.error_summary).length > 0) {
      return syncStatus.error_summary
    }
    const counts: Record<string, number> = {}
    for (const err of errors) {
      const cat = err.error_category || 'unknown'
      counts[cat] = (counts[cat] || 0) + 1
    }
    return counts
  }, [syncStatus?.error_summary, errors])

  const filteredErrors = useMemo(() => {
    if (selectedCategory === 'all') return errors
    return errors.filter((e) => (e.error_category || 'unknown') === selectedCategory)
  }, [errors, selectedCategory])

  const topHint = useMemo(() => {
    const firstWithHint = filteredErrors.find((e) => e.hint) || errors.find((e) => e.hint)
    return firstWithHint?.hint || ''
  }, [filteredErrors, errors])

  if (!open) return null

  const hasFailures = Boolean(syncStatus && (syncStatus.error_count > 0 || errors.length > 0))
  const retryableCount =
    syncStatus?.failed_api_ids && syncStatus.failed_api_ids.length > 0
      ? syncStatus.failed_api_ids.length
      : syncStatus?.error_count || errors.length
  const truncatedCount = Math.max(0, (syncStatus?.error_count || 0) - errors.length)

  const handleCopyErrors = async () => {
    const lines = filteredErrors.map((e: DocSyncErrorItem) => {
      const cat = CATEGORY_META[e.error_category || 'unknown']?.label || e.error_category || '错误'
      return `[${cat}] ${e.name} (doc_id=${e.doc_id}${e.api_id ? `, api_id=${e.api_id}` : ''}) - ${e.error}${
        e.hint ? ` | 建议: ${e.hint}` : ''
      }`
    })
    const ok = await copyText(lines.join('\n'))
    if (ok) {
      setCopiedNotice(true)
      window.setTimeout(() => setCopiedNotice(false), 2000)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-xs p-4 animate-in fade-in duration-150">
      <div className="w-full max-w-2xl max-h-[88vh] flex flex-col rounded-2xl bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 p-5 sm:p-6 shadow-2xl gap-4 overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3 shrink-0">
          <div className="flex items-center gap-2.5">
            <div className="p-2 rounded-xl bg-blue-50 dark:bg-blue-950/60 text-blue-600 dark:text-blue-400">
              <Layers className="h-5 w-5" />
            </div>
            <div>
              <h3 className="font-bold text-slate-900 dark:text-slate-100 text-base">
                {serviceName} 文档批量同步
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                自动抓取「{serviceName}」官方文档，遇平台限流时自动降速重试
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

        {/* Scrollable body */}
        <div className="flex-1 min-h-0 overflow-y-auto space-y-3.5 pr-0.5">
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

          {/* 全局冷却提示横幅 */}
          {syncStatus?.is_running && syncStatus.is_cooling_down && (
            <div className="flex items-center gap-2 rounded-xl border border-amber-300 dark:border-amber-800 bg-amber-50/90 dark:bg-amber-950/40 px-3 py-2 text-xs text-amber-800 dark:text-amber-200">
              <Timer className="h-4 w-4 text-amber-600 dark:text-amber-400 shrink-0 animate-pulse" />
              <span>
                触发腾讯云频控 (HTTP 567/429)，全局自动冷却中（约{' '}
                <strong className="font-mono">{syncStatus.cooldown_sec ?? 0}s</strong>
                ），冷却后自动降速续跑…
              </span>
            </div>
          )}

          {/* 同步进度指示器 */}
          {syncStatus && syncStatus.total > 0 && (
            <div className="space-y-2 p-3.5 rounded-xl border border-blue-100 dark:border-blue-900/40 bg-blue-50/40 dark:bg-blue-950/30">
              <div className="flex items-center justify-between text-xs">
                <span className="font-semibold text-slate-800 dark:text-slate-200 flex items-center gap-1.5">
                  {syncStatus.is_running ? (
                    <>
                      <RefreshCw className="h-3 w-3 animate-spin text-blue-600 dark:text-blue-400" />
                      <span>正在后台同步...</span>
                    </>
                  ) : syncStatus.error_count > 0 ? (
                    <>
                      <AlertTriangle className="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" />
                      <span>同步完成（存在失败项）</span>
                    </>
                  ) : (
                    <>
                      <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                      <span>同步完成</span>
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

              <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-600 dark:text-slate-400 pt-0.5">
                <span className="truncate max-w-[260px]">
                  {syncStatus.current_name ? `当前: ${syncStatus.current_name}` : '就绪'}
                </span>
                <div className="flex flex-wrap items-center gap-2 font-mono">
                  <span className="text-emerald-600 dark:text-emerald-400">
                    成功 {syncStatus.success_count}
                  </span>
                  {(syncStatus.skipped_count || 0) > 0 && (
                    <span className="text-slate-500">跳过 {syncStatus.skipped_count}</span>
                  )}
                  <span className={syncStatus.error_count > 0 ? 'text-rose-600 dark:text-rose-400 font-bold' : ''}>
                    失败 {syncStatus.error_count}
                  </span>
                  {(syncStatus.retried_count || 0) > 0 && (
                    <span className="text-blue-600 dark:text-blue-400">
                      重试成功 {syncStatus.retried_count}
                    </span>
                  )}
                  {(syncStatus.rate_limit_hits || 0) > 0 && (
                    <span className="text-amber-600 dark:text-amber-400">
                      限流 {syncStatus.rate_limit_hits} 次
                    </span>
                  )}
                </div>
              </div>
            </div>
          )}

          {/* 高级同步选项（默认折叠） */}
          <div className="rounded-xl bg-slate-50 dark:bg-slate-850 border border-slate-200/80 dark:border-slate-700 text-xs">
            <button
              type="button"
              onClick={() => setShowAdvancedOptions((v) => !v)}
              aria-expanded={showAdvancedOptions}
              className="flex w-full items-center justify-between px-3 py-2 text-left cursor-pointer"
            >
              <span className="inline-flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
                <SlidersHorizontal className="h-3.5 w-3.5 text-slate-400" />
                <span>高级同步选项</span>
              </span>
              <span className="inline-flex items-center gap-1.5 text-[11px] text-slate-500">
                <span className="font-mono">
                  {syncMode === 'html' ? '静态网页' : syncMode === 'api' ? '动态接口' : '智能混合'} · {concurrency} 线程
                </span>
                {showAdvancedOptions ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </span>
            </button>

            {showAdvancedOptions && (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 border-t border-slate-200/80 dark:border-slate-700 p-2.5">
                <div className="flex items-center justify-between gap-2 p-2 rounded-lg bg-white dark:bg-slate-900 border border-slate-200/70 dark:border-slate-700/80 text-xs">
                  <span className="font-semibold text-slate-800 dark:text-slate-200 shrink-0">
                    数据源模式
                  </span>
                  <select
                    aria-label="数据源模式"
                    value={syncMode}
                    disabled={Boolean(syncStatus?.is_running)}
                    onChange={(e) => onSyncModeChange(e.target.value as DocSyncMode)}
                    className="h-7 text-xs rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 text-slate-700 dark:text-slate-200 font-medium focus:outline-none cursor-pointer min-w-0"
                  >
                    <option value="auto">智能混合 (API 优先)</option>
                    <option value="html">静态网页 (HTML 避频控)</option>
                    <option value="api">动态接口 (API 详情)</option>
                  </select>
                </div>

                <div className="flex items-center justify-between gap-2 p-2 rounded-lg bg-white dark:bg-slate-900 border border-slate-200/70 dark:border-slate-700/80 text-xs">
                  <span className="font-semibold text-slate-800 dark:text-slate-200 shrink-0">
                    并发线程
                  </span>
                  <select
                    aria-label="并发线程"
                    value={concurrency}
                    disabled={Boolean(syncStatus?.is_running)}
                    onChange={(e) => onConcurrencyChange(Number(e.target.value))}
                    className="h-7 text-xs rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 text-slate-700 dark:text-slate-200 font-medium focus:outline-none cursor-pointer min-w-0"
                  >
                    <option value={1}>1 线程 · 稳健防 567</option>
                    <option value={2}>2 线程 · 均衡默认</option>
                    <option value={3}>3 线程 · 快速</option>
                  </select>
                </div>
              </div>
            )}
          </div>

          {/* 失败诊断明细与一键重试 */}
          {hasFailures && (
            <div className="rounded-xl border border-rose-200/80 dark:border-rose-900/60 bg-rose-50/40 dark:bg-rose-950/20 p-3 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-bold text-rose-700 dark:text-rose-300">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>
                    失败诊断明细 ({syncStatus?.error_count || errors.length} 项)
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => void handleCopyErrors()}
                    disabled={filteredErrors.length === 0}
                    className="h-7 px-2 text-[11px] gap-1 cursor-pointer"
                  >
                    <Copy className="h-3 w-3" />
                    <span>{copiedNotice ? '已复制' : '复制明细'}</span>
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={Boolean(syncStatus?.is_running)}
                    onClick={() =>
                      onRetryFailed(
                        selectedCategory === 'all'
                          ? undefined
                          : filteredErrors.map((e) => e.api_id || '').filter(Boolean),
                        { mode: syncMode, concurrency: 1 }
                      )
                    }
                    className="h-7 px-2.5 text-[11px] bg-rose-600 hover:bg-rose-500 text-white font-semibold gap-1 cursor-pointer"
                  >
                    <RotateCcw className="h-3 w-3" />
                    <span>
                      {selectedCategory === 'all'
                        ? `一键重试全部失败项 (${retryableCount})`
                        : `重试当前分类 (${filteredErrors.length})`}
                    </span>
                  </Button>
                </div>
              </div>

              {/* 分类汇总筛选 */}
              {Object.keys(errorSummary).length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => setSelectedCategory('all')}
                    className={`px-2 py-0.5 rounded-md text-[10px] font-medium border cursor-pointer ${
                      selectedCategory === 'all'
                        ? 'bg-rose-600 text-white border-rose-600'
                        : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700'
                    }`}
                  >
                    全部 ({errors.length})
                  </button>
                  {Object.entries(errorSummary).map(([cat, count]) => {
                    const meta = CATEGORY_META[cat] || CATEGORY_META.unknown
                    const active = selectedCategory === cat
                    return (
                      <button
                        key={cat}
                        type="button"
                        onClick={() => setSelectedCategory(cat)}
                        className={`px-2 py-0.5 rounded-md text-[10px] font-medium border cursor-pointer ${
                          active
                            ? 'bg-slate-900 text-white border-slate-900 dark:bg-slate-100 dark:text-slate-900'
                            : meta.className
                        }`}
                      >
                        {meta.label} ({count})
                      </button>
                    )
                  })}
                </div>
              )}

              {topHint && (
                <p className="text-[11px] text-amber-800 dark:text-amber-200 bg-amber-50/80 dark:bg-amber-950/40 border border-amber-200/70 dark:border-amber-900/60 rounded-lg px-2.5 py-1.5">
                  处理建议：{topHint}
                </p>
              )}

              {filteredErrors.length > 0 ? (
                <div className="max-h-56 overflow-y-auto rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900">
                  <table className="w-full text-left text-[11px] border-collapse">
                    <thead className="sticky top-0 bg-slate-50 dark:bg-slate-800/90 border-b border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300">
                      <tr>
                        <th className="py-1.5 px-2.5 font-semibold">接口 / Doc ID</th>
                        <th className="py-1.5 px-2 font-semibold whitespace-nowrap">类型</th>
                        <th className="py-1.5 px-2.5 font-semibold">详细原因</th>
                        <th className="py-1.5 px-2 font-semibold text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                      {filteredErrors.map((err, idx) => {
                        const meta = CATEGORY_META[err.error_category || 'unknown'] || CATEGORY_META.unknown
                        return (
                          <tr
                            key={`${err.api_id || err.doc_id}-${idx}`}
                            className="hover:bg-slate-50/70 dark:hover:bg-slate-800/40 align-top"
                          >
                            <td className="py-1.5 px-2.5">
                              <div className="font-semibold text-slate-800 dark:text-slate-200">
                                {err.name || err.api_id || `doc_${err.doc_id}`}
                              </div>
                              <div className="font-mono text-[10px] text-slate-400">
                                #{err.doc_id}
                                {err.attempts && err.attempts > 1 ? ` · 已试 ${err.attempts} 次` : ''}
                              </div>
                            </td>
                            <td className="py-1.5 px-2 whitespace-nowrap">
                              <Badge variant="outline" className={`text-[9px] px-1.5 py-0 ${meta.className}`}>
                                {err.error_code || meta.label}
                              </Badge>
                            </td>
                            <td className="py-1.5 px-2.5 text-slate-600 dark:text-slate-300 break-all font-mono text-[10px]">
                              {err.error}
                            </td>
                            <td className="py-1.5 px-2 text-right whitespace-nowrap">
                              {err.api_id ? (
                                <button
                                  type="button"
                                  disabled={Boolean(syncStatus?.is_running)}
                                  onClick={() => onRetryFailed([err.api_id!], { mode: syncMode, concurrency: 1 })}
                                  className="text-[11px] font-semibold text-blue-600 hover:text-blue-700 dark:text-blue-400 disabled:opacity-40 cursor-pointer"
                                >
                                  重试
                                </button>
                              ) : (
                                <span className="text-slate-300">-</span>
                              )}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="text-[11px] text-slate-500 py-2 text-center">
                  当前筛选分类下暂无失败明细
                </p>
              )}

              {truncatedCount > 0 && (
                <p className="text-[10px] text-slate-500 dark:text-slate-400">
                  {syncStatus?.is_running
                    ? `运行中实时展示最近 ${errors.length} 条错误，任务结束后可查看完整明细（共 ${syncStatus.error_count} 项）。`
                    : `共 ${syncStatus?.error_count} 项失败，表格已展示前 ${errors.length} 项（一键重试仍会覆盖全部失败接口）。`}
                </p>
              )}
            </div>
          )}
        </div>

        {/* 操作按钮 */}
        <div className="flex items-center justify-end gap-2.5 pt-3 border-t border-slate-100 dark:border-slate-800 shrink-0">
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
                onClick={() => onStartBatchSync(false, syncMode, concurrency)}
                className="text-xs border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 cursor-pointer"
              >
                增量同步 (仅未同步项)
              </Button>
              <Button
                onClick={() => onStartBatchSync(true, syncMode, concurrency)}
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
