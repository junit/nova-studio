import React, { useEffect, useState } from 'react'
import { AlertTriangle, Check, Loader2, ShieldCheck, Sparkles, X } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { extractApiError } from '@/lib/http'
import type {
  CopilotBatchDraft,
  CopilotDraftResponse,
  CopilotMode,
  CopilotSingleDraft,
} from '@/lib/workbench-copilot'

export interface WorkbenchCopilotModalProps {
  open: boolean
  mode: CopilotMode
  serviceId: string
  apiId: string
  apiName: string
  apiSpec: Record<string, any>
  currentDraft?: Record<string, any> | null
  lastResponse?: Record<string, any> | null
  batchColumns?: string[]
  batchSampleRows?: Array<Record<string, any>>
  existingMapping?: Record<string, any> | null
  onClose: () => void
  onApplySingle?: (
    draft: CopilotSingleDraft,
    options: { applyParams: boolean; applyAssertions: boolean },
  ) => void
  onApplyBatch?: (
    draft: CopilotBatchDraft,
    options: { applyMapping: boolean; applyExtract: boolean; applySampleRows: boolean },
  ) => void
}

const SINGLE_CHIPS = [
  '补全全部必填参数并生成基础断言',
  '根据上次报错分析原因并修正草稿',
  '生成适合只读验证的最小请求参数',
]

const BATCH_CHIPS = [
  '自动对齐已有列与必填字段常量',
  '生成 3 条测试样例行并配置提取字段',
  '为失败排障推荐响应提取规则',
]

export const WorkbenchCopilotModal: React.FC<WorkbenchCopilotModalProps> = ({
  open,
  mode,
  serviceId,
  apiId,
  apiName,
  apiSpec,
  currentDraft,
  lastResponse,
  batchColumns = [],
  batchSampleRows = [],
  existingMapping,
  onClose,
  onApplySingle,
  onApplyBatch,
}) => {
  const [prompt, setPrompt] = useState('')
  const [includeLastResponse, setIncludeLastResponse] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<CopilotDraftResponse | null>(null)
  const [applyParams, setApplyParams] = useState(true)
  const [applyAssertions, setApplyAssertions] = useState(true)
  const [applyMapping, setApplyMapping] = useState(true)
  const [applyExtract, setApplyExtract] = useState(true)
  const [applySampleRows, setApplySampleRows] = useState(false)

  useEffect(() => {
    if (!open) return
    setError('')
    setResult(null)
    const hasErrResp = Boolean(
      lastResponse &&
        ((typeof lastResponse.http_status === 'number' && lastResponse.http_status >= 400) ||
          (lastResponse.error_code && lastResponse.error_code !== '0' && lastResponse.error_code !== 'OK')),
    )
    setIncludeLastResponse(hasErrResp)
    setApplyParams(true)
    setApplyAssertions(true)
    setApplyMapping(true)
    setApplyExtract(true)
    setApplySampleRows(batchColumns.length === 0)
  }, [open, mode, apiId, batchColumns.length, lastResponse])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [open, onClose])

  if (!open) return null

  const chips = mode === 'single' ? SINGLE_CHIPS : BATCH_CHIPS
  const singleDraft =
    result?.mode === 'single' ? (result.draft as CopilotSingleDraft) : null
  const batchDraft =
    result?.mode === 'batch' ? (result.draft as CopilotBatchDraft) : null

  const handleGenerate = async (overridePrompt?: string) => {
    const effPrompt = (overridePrompt ?? prompt).trim()
    if (!effPrompt) {
      setError('请先描述你的填参或映射需求')
      return
    }
    if (overridePrompt) setPrompt(overridePrompt)
    setLoading(true)
    setError('')
    try {
      const res = await fetch('/api/workbench/copilot/draft', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode,
          prompt: effPrompt,
          service_id: serviceId,
          api_id: apiId,
          api_spec: apiSpec,
          current_draft: mode === 'single' ? currentDraft || null : null,
          last_response:
            mode === 'single' && includeLastResponse ? lastResponse || null : null,
          batch_columns: mode === 'batch' ? batchColumns : [],
          batch_sample_rows: mode === 'batch' ? batchSampleRows.slice(0, 3) : [],
          existing_mapping: mode === 'batch' ? existingMapping || null : null,
        }),
      })
      if (!res.ok) {
        throw new Error(await extractApiError(res, `生成草稿失败 (HTTP ${res.status})`))
      }
      const data = (await res.json()) as CopilotDraftResponse
      setResult(data)
      if (data.mode === 'batch') {
        const bd = data.draft as CopilotBatchDraft
        setApplySampleRows(Array.isArray(bd.sample_rows) && bd.sample_rows.length > 0 && batchColumns.length === 0)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '生成草稿失败')
    } finally {
      setLoading(false)
    }
  }

  const handleConfirmApply = () => {
    if (singleDraft && onApplySingle) {
      onApplySingle(singleDraft, { applyParams, applyAssertions })
      onClose()
    } else if (batchDraft && onApplyBatch) {
      onApplyBatch(batchDraft, { applyMapping, applyExtract, applySampleRows })
      onClose()
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[1px] p-3 sm:p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={mode === 'single' ? '接口调试 AI 填参草稿助手' : '批量调用 AI 映射草稿助手'}
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-2xl max-h-[88vh] rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden flex flex-col"
      >
        <div className="flex items-start justify-between gap-3 px-4 py-3 border-b border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 shrink-0">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Sparkles className="h-4 w-4 text-violet-600 dark:text-violet-400 shrink-0" />
              <h3 className="text-sm font-bold text-slate-900 dark:text-slate-100">
                {mode === 'single' ? 'AI 填参草稿助手' : 'AI 批量映射助手'}
              </h3>
              <Badge
                variant="outline"
                className="border-emerald-300 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/50 dark:text-emerald-300 text-[10px] gap-1"
              >
                <ShieldCheck className="h-3 w-3" />
                仅生成草稿 · 绝不自动发包
              </Badge>
            </div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
              目标接口：{apiName || apiId}
              {mode === 'batch' && batchColumns.length > 0 && ` · 当前数据列 ${batchColumns.length} 个`}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭 Copilot 弹窗"
            className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 cursor-pointer shrink-0"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-4 space-y-3 overflow-y-auto flex-1 min-h-0">
          <div className="flex flex-wrap gap-1.5">
            {chips.map((chip) => (
              <button
                key={chip}
                type="button"
                onClick={() => void handleGenerate(chip)}
                className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/70 px-2.5 py-1 text-[11px] text-slate-700 dark:text-slate-200 hover:border-violet-400 hover:text-violet-700 dark:hover:text-violet-300 transition-colors cursor-pointer"
              >
                {chip}
              </button>
            ))}
          </div>

          <textarea
            rows={3}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder={
              mode === 'single'
                ? '描述你想构造的请求，例如：查询最近 7 天订单，limit=20，并检查状态码 200'
                : '描述映射或样例需求，例如：把 csv 的 uid 列映射到 UserID，并生成 3 条测试样例行'
            }
            aria-label="Copilot 需求描述"
            className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-950 p-3 text-xs text-slate-800 dark:text-slate-100 placeholder:text-slate-400 focus:outline-none focus:ring-2 focus:ring-violet-500/20 focus:border-violet-500"
          />

          <div className="flex flex-wrap items-center justify-between gap-2">
            {mode === 'single' && lastResponse ? (
              <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-600 dark:text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={includeLastResponse}
                  onChange={(e) => setIncludeLastResponse(e.target.checked)}
                />
                <span>附带最近一次响应上下文辅助排错（已脱敏）</span>
              </label>
            ) : (
              <span className="text-[11px] text-slate-400">
                敏感请求头（Authorization / Cookie / X-API-Key 等）会自动剥离。
              </span>
            )}
            <Button
              type="button"
              size="sm"
              disabled={loading}
              onClick={() => void handleGenerate()}
              className="h-8 px-3.5 text-xs bg-violet-600 hover:bg-violet-700 text-white cursor-pointer"
            >
              {loading ? (
                <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
              ) : (
                <Sparkles className="mr-1.5 h-3.5 w-3.5" />
              )}
              {loading ? '生成中…' : '生成草稿'}
            </Button>
          </div>

          {error && (
            <div
              role="alert"
              className="flex items-center gap-2 rounded-lg border border-rose-200 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/30 px-3 py-2 text-xs text-rose-700 dark:text-rose-300"
            >
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          {result && (
            <div className="space-y-2.5 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-950/50 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2 text-xs font-semibold text-slate-800 dark:text-slate-100">
                  <Badge
                    variant="outline"
                    className={
                      result.source === 'llm'
                        ? 'border-violet-300 bg-violet-50 text-violet-700 dark:border-violet-800 dark:bg-violet-950/60 dark:text-violet-300 text-[10px]'
                        : 'border-sky-300 bg-sky-50 text-sky-700 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-300 text-[10px]'
                    }
                  >
                    {result.source === 'llm' ? 'AI 生成' : 'Schema 推导'}
                  </Badge>
                  <span>{result.draft.summary}</span>
                </div>
                <span className="font-mono text-[10px] text-slate-400">
                  {result.latency_ms}ms
                </span>
              </div>

              {singleDraft?.diagnosis && (
                <div className="rounded-lg border border-amber-200 dark:border-amber-800/70 bg-amber-50/80 dark:bg-amber-950/40 px-2.5 py-2 text-[11px] text-amber-800 dark:text-amber-200">
                  <strong>排错诊断：</strong>
                  {singleDraft.diagnosis}
                </div>
              )}

              {result.warnings.length > 0 && (
                <div className="space-y-0.5 text-[11px] text-amber-700 dark:text-amber-300">
                  {result.warnings.map((w, i) => (
                    <p key={i}>提示：{w}</p>
                  ))}
                </div>
              )}

              {singleDraft && (
                <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-700 dark:text-slate-200">
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={applyParams}
                      onChange={(e) => setApplyParams(e.target.checked)}
                    />
                    <span>回填参数草稿</span>
                  </label>
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={applyAssertions}
                      onChange={(e) => setApplyAssertions(e.target.checked)}
                    />
                    <span>合并断言建议（{singleDraft.assertions.length} 条）</span>
                  </label>
                </div>
              )}

              {batchDraft && (
                <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-700 dark:text-slate-200">
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={applyMapping}
                      onChange={(e) => setApplyMapping(e.target.checked)}
                    />
                    <span>应用字段映射（{Object.keys(batchDraft.field_mapping || {}).length} 项）</span>
                  </label>
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={applyExtract}
                      onChange={(e) => setApplyExtract(e.target.checked)}
                    />
                    <span>合并提取规则（{batchDraft.extract_fields.length} 条）</span>
                  </label>
                  {batchDraft.sample_rows.length > 0 && (
                    <label className="inline-flex items-center gap-1.5 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={applySampleRows}
                        onChange={(e) => setApplySampleRows(e.target.checked)}
                      />
                      <span>填充测试样例行（{batchDraft.sample_rows.length} 行）</span>
                    </label>
                  )}
                </div>
              )}

              <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-2.5 font-mono text-[11px] text-slate-800 dark:text-slate-200">
                {JSON.stringify(result.draft, null, 2)}
              </pre>
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center justify-end gap-2 px-4 py-3 border-t border-slate-200 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-900 shrink-0">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={onClose}
            className="h-8 text-xs cursor-pointer"
          >
            取消
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={
              !result ||
              (mode === 'single' && !applyParams && !applyAssertions) ||
              (mode === 'batch' && !applyMapping && !applyExtract && !applySampleRows)
            }
            onClick={handleConfirmApply}
            className="h-8 px-4 text-xs bg-violet-600 hover:bg-violet-700 text-white cursor-pointer"
          >
            <Check className="mr-1 h-3.5 w-3.5" />
            {mode === 'single' ? '回填到表单（不发送）' : '应用到批量配置（不执行）'}
          </Button>
        </div>
      </div>
    </div>
  )
}
