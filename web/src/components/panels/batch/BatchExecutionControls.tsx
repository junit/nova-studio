import React, { useEffect, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Eye,
  Info,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { BatchGuidance, BatchPreflightResult } from '@/stores/batchStore'
import {
  formatExtractFieldSpecs,
  parseExtractFieldSpec,
  type ExtractFieldRule,
} from '@/lib/batch-protocol'

interface BatchExecutionControlsProps {
  guidance: BatchGuidance | null
  delaySec: number
  onDelaySecChange: (sec: number) => void
  concurrency: number
  onConcurrencyChange: (val: number) => void
  extractFields: ExtractFieldRule[]
  onExtractFieldsChange: (fields: ExtractFieldRule[]) => void
  isDryRun: boolean
  onDryRunChange: (dry: boolean) => void
  isRunning: boolean
  isPaused: boolean
  failedItemsCount: number
  highRiskConfirmed: boolean
  onHighRiskConfirmedChange: (checked: boolean) => void
  onSelectNativeAlternative: (apiId: string) => void
  itemsCount: number
  preflightResult: BatchPreflightResult | null
  isPreflighting: boolean
  onRunPreflight: () => void
  onStart: () => void
  onPause: () => void
  onResume: () => void
  onRequestStop: () => void
  onRetryFailed: () => void
}

export const BatchExecutionControls: React.FC<BatchExecutionControlsProps> = ({
  guidance,
  delaySec,
  onDelaySecChange,
  concurrency,
  onConcurrencyChange,
  extractFields,
  onExtractFieldsChange,
  isDryRun,
  onDryRunChange,
  isRunning,
  isPaused,
  failedItemsCount,
  highRiskConfirmed,
  onHighRiskConfirmedChange,
  onSelectNativeAlternative,
  itemsCount,
  preflightResult,
  isPreflighting,
  onRunPreflight,
  onStart,
  onPause,
  onResume,
  onRequestStop,
  onRetryFailed,
}) => {
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [extractDraft, setExtractDraft] = useState(() => formatExtractFieldSpecs(extractFields))
  useEffect(() => {
    setExtractDraft(formatExtractFieldSpecs(extractFields))
  }, [extractFields])

  const isHighRisk = guidance?.risk_level === 'HIGH_RISK'
  const isSlowDelayLocked = delaySec >= 0.5
  const isConcurrencyLocked = isHighRisk || isSlowDelayLocked
  const maxConcurrency = isConcurrencyLocked ? 1 : (guidance?.max_concurrency || 5)

  const delayOptions: Array<{ value: number; label: string }> = [
    { value: 0.02, label: '20ms (50 QPS)' },
    { value: 0.05, label: '50ms (20 QPS)' },
    { value: 0.1, label: '100ms (10 QPS)' },
    { value: 0.25, label: '250ms (4 QPS)' },
    { value: 0.5, label: '500ms (2 QPS)' },
    { value: 1.0, label: '1000ms (1 QPS)' },
  ]
  const knownValues = new Set(delayOptions.map((p) => p.value))
  for (const extra of [guidance?.min_delay, guidance?.recommended_delay, delaySec]) {
    if (typeof extra === 'number' && extra > 0 && !knownValues.has(extra)) {
      knownValues.add(extra)
      delayOptions.push({ value: extra, label: `${Math.round(extra * 1000)}ms (${extra}s)` })
    }
  }
  delayOptions.sort((a, b) => a.value - b.value)
  const minDelay = guidance?.min_delay || 0

  const effectiveConcurrency = isConcurrencyLocked ? 1 : concurrency
  const advancedSummary = `${Math.round(delaySec * 1000)}ms · ${effectiveConcurrency} 线程${
    extractFields.length > 0 ? ` · ${extractFields.length} 提取` : ''
  }`

  return (
    <div className="space-y-2.5">
      {/* 统一执行操作栏：常驻可见，避免终端收起时找不到开始按钮 */}
      <div className="flex flex-wrap items-center justify-between gap-2.5 pt-2.5 border-t border-slate-100 dark:border-slate-800/80">
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-1.5 cursor-pointer select-none text-xs text-slate-600 dark:text-slate-300 px-2.5 h-8 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-850">
            <input
              type="checkbox"
              checked={isDryRun}
              onChange={(e) => onDryRunChange(e.target.checked)}
              disabled={isRunning}
              className="rounded border-slate-300 dark:border-slate-700 h-3.5 w-3.5 cursor-pointer accent-violet-600"
            />
            <span
              className={
                isDryRun
                  ? 'text-violet-700 dark:text-violet-300 font-semibold'
                  : 'text-slate-600 dark:text-slate-300'
              }
            >
              演练模式
            </span>
          </label>

          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={itemsCount === 0 || isPreflighting || isRunning}
            onClick={onRunPreflight}
            className="h-8 gap-1.5 text-xs border-violet-300 text-violet-700 bg-violet-50/60 hover:bg-violet-100 dark:border-violet-800 dark:text-violet-300 dark:bg-violet-950/40 dark:hover:bg-violet-900/50 cursor-pointer shrink-0"
          >
            {isPreflighting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <ShieldCheck className="h-3.5 w-3.5" />
            )}
            <span>预检预览</span>
          </Button>

          <button
            type="button"
            onClick={() => setShowAdvanced((v) => !v)}
            aria-expanded={showAdvanced}
            className="inline-flex items-center gap-1.5 h-8 px-2.5 rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 hover:bg-slate-50 dark:hover:bg-slate-750 text-xs text-slate-600 dark:text-slate-300 cursor-pointer transition-colors"
          >
            <SlidersHorizontal className="h-3.5 w-3.5 text-slate-400" />
            <span className="font-medium">高级执行设置</span>
            <span className="hidden sm:inline font-mono text-[10px] text-slate-400">
              {advancedSummary}
            </span>
            {showAdvanced ? (
              <ChevronUp className="h-3.5 w-3.5 text-slate-400" />
            ) : (
              <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
            )}
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {!isRunning && failedItemsCount > 0 && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={onRetryFailed}
              className="h-8 gap-1.5 px-3 text-xs border-rose-300 text-rose-700 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-300 dark:hover:bg-rose-950/40 cursor-pointer"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              <span>重试失败项 ({failedItemsCount})</span>
            </Button>
          )}

          {!isRunning ? (
            <Button
              type="button"
              size="sm"
              onClick={onStart}
              disabled={itemsCount === 0}
              className={`h-8 gap-1.5 px-4 text-xs font-semibold text-white shadow-xs cursor-pointer ${
                isDryRun ? 'bg-violet-600 hover:bg-violet-700' : 'bg-emerald-600 hover:bg-emerald-700'
              }`}
            >
              {isDryRun ? (
                <>
                  <Eye className="h-3.5 w-3.5" />
                  <span>模拟执行</span>
                </>
              ) : (
                <>
                  <Play className="h-3.5 w-3.5 fill-current" />
                  <span>开始批量调用</span>
                </>
              )}
            </Button>
          ) : (
            <>
              {!isPaused ? (
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={onPause}
                  className="h-8 gap-1 px-3 text-xs bg-amber-500/10 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800 cursor-pointer"
                >
                  <Pause className="h-3.5 w-3.5" />
                  <span>暂停</span>
                </Button>
              ) : (
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={onResume}
                  className="h-8 gap-1 px-3 text-xs bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800 cursor-pointer"
                >
                  <Play className="h-3.5 w-3.5 fill-current" />
                  <span>继续</span>
                </Button>
              )}
              <Button
                type="button"
                variant="destructive"
                size="sm"
                onClick={onRequestStop}
                className="h-8 gap-1 px-3 text-xs cursor-pointer"
              >
                <Square className="h-3.5 w-3.5 fill-current" />
                <span>强制终止</span>
              </Button>
            </>
          )}
        </div>
      </div>

      {/* 高级执行参数折叠区：间隔 + 并发 + 提取字段 */}
      {showAdvanced && (
        <div className="flex flex-wrap items-end gap-2.5 rounded-xl border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40 p-3">
          <div className="flex flex-col gap-1">
            <span className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
              执行间隔
            </span>
            <select
              aria-label="执行间隔"
              value={delaySec}
              onChange={(e) => onDelaySecChange(Number(e.target.value))}
              disabled={isRunning}
              className="h-8 rounded-xl border border-slate-200 bg-white px-2.5 text-xs font-mono font-medium text-slate-800 shadow-2xs focus:outline-none focus:ring-2 focus:ring-blue-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
            >
              {delayOptions.map((opt) => (
                <option
                  key={opt.value}
                  value={opt.value}
                  disabled={minDelay > 0 && opt.value < minDelay}
                >
                  {opt.label}
                  {minDelay > 0 && opt.value < minDelay ? ' (低于风控下限)' : ''}
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <span className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
              并发度{' '}
              {isHighRisk
                ? '(高危锁定 1)'
                : isSlowDelayLocked
                ? '(间隔≥0.5s 锁定 1)'
                : '(1-5)'}
            </span>
            <select
              aria-label="并发度"
              value={isConcurrencyLocked ? 1 : concurrency}
              onChange={(e) => onConcurrencyChange(Number(e.target.value))}
              disabled={isRunning || isConcurrencyLocked}
              className="h-8 rounded-xl border border-slate-200 bg-white px-2.5 text-xs font-mono font-medium text-slate-800 shadow-2xs focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
            >
              {[1, 2, 3, 4, 5].map((n) => (
                <option key={n} value={n} disabled={n > maxConcurrency}>
                  {n} 线程{n === 1 ? ' (串行)' : ''}
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1 flex-1 min-w-[200px]">
            <span className="text-[11px] font-semibold text-slate-600 dark:text-slate-400">
              回执字段提取 (可选，逗号分隔)
            </span>
            <input
              type="text"
              value={extractDraft}
              onChange={(e) => {
                const nextVal = e.target.value
                setExtractDraft(nextVal)
                onExtractFieldsChange(parseExtractFieldSpec(nextVal))
              }}
              disabled={isRunning}
              placeholder="例: req_id=$.Response.RequestId, order_id=$.data.id"
              className="h-8 rounded-xl border border-slate-200 bg-white px-2.5 text-xs font-mono text-slate-800 placeholder:text-slate-400 shadow-2xs focus:outline-none focus:ring-2 focus:ring-blue-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
            />
          </div>
        </div>
      )}

      {/* 预检结果与首行脱敏预览卡片 */}
      {preflightResult && (
        <div
          className={`rounded-xl border p-3 text-xs space-y-2 ${
            preflightResult.invalid_count > 0
              ? 'border-amber-300 bg-amber-50/70 text-amber-900 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200'
              : 'border-emerald-300 bg-emerald-50/70 text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200'
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-semibold">
              {preflightResult.invalid_count > 0 ? (
                <AlertTriangle className="h-4 w-4 text-amber-600 dark:text-amber-400" />
              ) : (
                <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
              )}
              <span>
                预检完成（共 {preflightResult.total} 行）：通过 {preflightResult.valid_count} 行 · 异常{' '}
                {preflightResult.invalid_count} 行
              </span>
            </div>
            <Badge variant="outline" className="font-mono text-[10px]">
              {preflightResult.http_method} · {preflightResult.protocol_id}
            </Badge>
          </div>

          {preflightResult.issues.length > 0 && (
            <div className="text-[11px] font-mono space-y-0.5 max-h-24 overflow-y-auto bg-white/70 dark:bg-slate-900/60 rounded-lg p-2 border border-amber-200 dark:border-amber-900/60">
              {preflightResult.issues.slice(0, 8).map((issue) => (
                <div key={issue.row_index}>
                  第 {issue.row_index} 行: {issue.errors.join('；')}
                </div>
              ))}
            </div>
          )}

          {preflightResult.first_preview?.preview_url && (
            <div className="bg-slate-900 text-slate-100 rounded-lg p-2.5 font-mono text-[11px] space-y-1 overflow-x-auto">
              <div className="flex items-center gap-1.5 text-emerald-400 text-[10px]">
                <Play className="h-3 w-3" />
                <span>首行脱敏编译预览</span>
              </div>
              <div className="break-all text-slate-200">
                {preflightResult.first_preview.method || preflightResult.http_method}{' '}
                {preflightResult.first_preview.preview_url}
              </div>
              {preflightResult.first_preview.curl_command && (
                <pre className="text-[10px] text-slate-400 whitespace-pre-wrap break-all max-h-28 overflow-y-auto">
                  {preflightResult.first_preview.curl_command}
                </pre>
              )}
            </div>
          )}
          {preflightResult.preview_error && (
            <div className="text-[11px] text-rose-600 dark:text-rose-400">
              {preflightResult.preview_error}
            </div>
          )}
        </div>
      )}

      {/* 智能风控与 QPS 建议横条 */}
      {guidance && (
        <div className="space-y-2">
          {guidance.risk_level === 'HIGH_RISK' && (
            <div className="rounded-xl border border-rose-300 dark:border-rose-900/60 bg-rose-50/80 dark:bg-rose-950/40 p-3 text-xs text-rose-800 dark:text-rose-200 flex items-start gap-2.5 shadow-2xs">
              <AlertTriangle className="h-4 w-4 text-rose-600 dark:text-rose-400 shrink-0 mt-0.5" />
              <div className="space-y-0.5 flex-1">
                <p className="font-bold flex items-center gap-1.5">
                  <span>高危管控接口警示</span>
                  <Badge variant="destructive" className="text-[9px] px-1 py-0 font-mono">
                    严格限制
                  </Badge>
                </p>
                <p className="text-[11px] leading-relaxed opacity-90">{guidance.tip}</p>
                <label className="mt-2 flex items-start gap-2 cursor-pointer select-none text-[11px] font-semibold">
                  <input
                    type="checkbox"
                    checked={highRiskConfirmed}
                    onChange={(e) => onHighRiskConfirmedChange(e.target.checked)}
                    disabled={isRunning || isDryRun}
                    className="mt-0.5 h-3.5 w-3.5 rounded border-rose-300 accent-rose-600"
                  />
                  <span>我已核对目标范围，并确认执行该高危批量操作</span>
                </label>
              </div>
            </div>
          )}

          {guidance.native_alternative && (
            <div className="rounded-xl border border-indigo-200 dark:border-indigo-900/60 bg-indigo-50/70 dark:bg-indigo-950/40 p-3 text-xs text-indigo-900 dark:text-indigo-200 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 shadow-2xs">
              <div className="flex items-center gap-2">
                <Sparkles className="h-4 w-4 text-indigo-600 dark:text-indigo-400 shrink-0" />
                <span className="leading-relaxed">{guidance.tip}</span>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => onSelectNativeAlternative(guidance.native_alternative!.api_id)}
                className="h-7 px-2.5 text-xs font-semibold text-indigo-700 dark:text-indigo-300 border-indigo-300 dark:border-indigo-700 hover:bg-indigo-100 cursor-pointer shrink-0 gap-1"
              >
                <span>切换至「{guidance.native_alternative.name}」</span>
                <ArrowRight className="h-3 w-3" />
              </Button>
            </div>
          )}

          {guidance.risk_level === 'AI_EXPENSIVE' && (
            <div className="rounded-xl border border-purple-200 dark:border-purple-900/60 bg-purple-50/70 dark:bg-purple-950/40 p-3 text-xs text-purple-900 dark:text-purple-200 flex items-center gap-2.5 shadow-2xs">
              <Info className="h-4 w-4 text-purple-600 dark:text-purple-400 shrink-0" />
              <span className="leading-relaxed">{guidance.tip}</span>
            </div>
          )}

          {guidance.risk_level === 'SINGLETON' && (
            <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-slate-850 p-2.5 text-xs text-slate-600 dark:text-slate-300 flex items-center gap-2">
              <Info className="h-3.5 w-3.5 text-slate-400 shrink-0" />
              <span>{guidance.tip}</span>
            </div>
          )}

          {guidance.rate_limit && (
            <div className="flex items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400 bg-slate-50 dark:bg-slate-850 px-3 py-1.5 rounded-lg border border-slate-200/70 dark:border-slate-800">
              <Clock className="h-3.5 w-3.5 text-amber-500 shrink-0" />
              <span>
                官方调用频控：<strong>{guidance.rate_limit}</strong>
                {guidance.min_delay > 0.05 && (
                  <span className="text-amber-600 dark:text-amber-400 ml-1">
                    (已自动保护最低间隔 ≥{guidance.min_delay}s)
                  </span>
                )}
              </span>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
